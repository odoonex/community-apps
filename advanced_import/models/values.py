"""Keeps the value of a field as JSON, compares it, and puts it back."""
import base64
import hashlib
import json

from odoo import fields
from odoo.fields import Command


def _owner(record, field):
    """ The record and field that really hold the value of a related field. """
    while field.related and not field.store:
        path, _sep, name = field.related.rpartition('.')
        record = record.mapped(path)[:1] if path else record
        field = record._fields[name]
    return record, field


def _bytes(value):
    """ The content of a binary field: BinaryValue on Odoo 20, base64 before. """
    if not value:
        return b''
    if hasattr(value, 'content'):
        return value.content or b''
    return base64.b64decode(value)


def read_value(record, name):
    """ :return: the JSON value, and the content for a binary field """
    field = record._fields[name]
    if field.type == 'binary':
        content = _bytes(record.with_context(bin_size=False)[name])
        return {'sum': hashlib.sha1(content).hexdigest() if content else False}, content
    if field.translate is True:
        owner, target = _owner(record, field)
        if owner and target.store:
            return {'translations': target._get_stored_translations(owner) or {}}, None
    if field.type == 'properties':
        record.flush_recordset([name])
        record.env.cr.execute(
            'SELECT "%s" FROM "%s" WHERE id = %%s' % (name, record._table), [record.id])
        value = record.env.cr.fetchone()[0]
        return {'properties': json.loads(value) if isinstance(value, str) else value or {}}, None
    if field.type == 'many2many':
        return sorted(record.with_context(active_test=False)[name].ids), None
    value = record[name]
    if field.type == 'many2one':
        return value.id or False, None
    if field.type == 'reference':
        return '%s,%s' % (value._name, value.id) if value else False, None
    if field.type == 'date':
        return fields.Date.to_string(value) or False, None
    if field.type == 'datetime':
        return fields.Datetime.to_string(value) or False, None
    if field.type in ('char', 'text', 'html', 'selection'):
        return str(value) if value else False, None
    return value, None


def same(one, other):
    if isinstance(one, float) or isinstance(other, float):
        return abs((one or 0.0) - (other or 0.0)) < 1e-6
    return one == other or (not one and not other and one != 0 and other != 0)


def write_values(record, values):
    """ Write JSON values back. :return: names of the fields that couldn't be put back """
    missing, to_write, translations = [], {}, {}
    for name, value in values.items():
        field = record._fields.get(name)
        if field is None:
            missing.append(name)
        elif field.type == 'binary':
            attachment = record.env['ir.attachment'].sudo().browse(value.get('file') or 0).exists()
            if value.get('sum') and not attachment:
                missing.append(name)
            elif not value.get('sum'):
                to_write[name] = False
            elif isinstance(attachment.raw, bytes):
                to_write[name] = base64.b64encode(attachment.raw)
            else:
                to_write[name] = attachment.raw
        elif isinstance(value, dict) and 'translations' in value:
            translations[name] = value['translations']
        elif isinstance(value, dict) and 'properties' in value:
            to_write[name] = value['properties']
        elif field.type == 'many2one':
            if value and not record.env[field.comodel_name].browse(value).exists():
                missing.append(name)
            else:
                to_write[name] = value
        elif field.type == 'many2many':
            to_write[name] = [Command.set(record.env[field.comodel_name].browse(value).exists().ids)]
        else:
            to_write[name] = value
    for name, langs in translations.items():
        to_write[name] = langs.get('en_US') or False
    if to_write:
        record.with_context(lang=None).write(to_write)
    for name, langs in translations.items():
        owner, target = _owner(record, record._fields[name])
        now = target._get_stored_translations(owner) or {}
        wanted = {
            lang: langs.get(lang) or False
            for lang in {*now, *langs} - {'en_US'}
            if langs.get(lang) != now.get(lang)
        }
        installed = {code for code, _name in record.env['res.lang'].get_installed()}
        wanted = {lang: text for lang, text in wanted.items() if lang in installed}
        if wanted and langs:
            owner.update_field_translations(target.name, wanted)
    return missing
