import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

import psycopg2

from odoo import api, fields, models
from odoo.exceptions import AccessError, RedirectWarning, UserError
from odoo.fields import Command

from .values import read_value, same, write_values

_logger = logging.getLogger(__name__)

CHUNK = 100
DAYS = 90
# records that follow another one by themselves, so they never hold one back
FOLLOWERS = ('ir.model.data', 'mail.followers', 'mail.notification', 'mail.tracking.value')


class AdvancedImport(models.Model):
    """ One import of a file, with the records that it made and changed. """
    _name = 'advanced.import'
    _description = 'Past Import'
    _order = 'id desc'

    name = fields.Char("File", required=True, readonly=True)
    res_model = fields.Char("Model", required=True, readonly=True, index=True)
    model_label = fields.Char("Imported Into", compute='_compute_model_label')
    user_id = fields.Many2one('res.users', "Imported By", required=True, readonly=True, ondelete='cascade')
    company_id = fields.Many2one('res.company', required=True, readonly=True, ondelete='cascade')
    created_count = fields.Integer("New", readonly=True)
    updated_count = fields.Integer("Updated", readonly=True)
    unchanged_count = fields.Integer("Already the Same", readonly=True)
    skipped_count = fields.Integer("Skipped", readonly=True, help="Already in Odoo, and you chose to skip those.")
    stopped = fields.Boolean(
        "Stopped Early", readonly=True, help="The import stopped before the end of the file.")
    stamps = fields.Json(readonly=True, help="When each batch was saved.")
    line_ids = fields.One2many('advanced.import.line', 'import_id', "Records", readonly=True)
    left_out_file = fields.Binary("Rows Left Out", readonly=True, attachment=True)
    left_out_name = fields.Char(readonly=True)
    state = fields.Selection([
        ('done', "Imported"),
        ('part', "Partly Undone"),
        ('undone', "Undone"),
        ('expired', "Too Old to Undo"),
    ], default='done', required=True, readonly=True)
    undo_date = fields.Datetime("Undone On", readonly=True)
    undo_user_id = fields.Many2one('res.users', "Undone By", readonly=True)
    undo_until = fields.Date("Undo Until", compute='_compute_undo_until')
    can_undo = fields.Boolean(compute='_compute_can_undo')

    @api.depends('res_model')
    def _compute_model_label(self):
        for record in self:
            record.model_label = self.env['ir.model'].sudo()._get(record.res_model).name or record.res_model

    def _compute_undo_until(self):
        days = self._keep_days()
        for record in self:
            record.undo_until = record.create_date and record.create_date.date() + timedelta(days=days)

    @api.depends('state', 'res_model')
    def _compute_can_undo(self):
        for record in self:
            record.can_undo = record.state in ('done', 'part') and record.res_model in self.env

    @api.model
    def _keep_days(self):
        setting = self.env['ir.config_parameter'].sudo().search([('key', '=', 'advanced_import.keep_days')], limit=1)
        try:
            return max(int(setting.value or DAYS), 1)
        except ValueError:
            return DAYS

    # ------------------------------------------------------------
    # While importing
    # ------------------------------------------------------------

    def _add_created(self, state, records, linked=False, line_fields=()):
        self.ensure_one()
        Line = self.env['advanced.import.line'].sudo()
        lines = Line.create([self._created_vals(record, linked) for record in records])
        if linked:
            return
        vals_list = []
        owners = dict(zip(records.ids, lines.ids))
        for parent, fname in records._inherits.items():
            floor = state.floor(self.env[parent])
            vals_list += [
                dict(self._created_vals(record[fname], True), owner_id=owners[record.id])
                for record in records if record[fname].id > floor
            ]
        for name in line_fields:
            floor = state.floor(self.env[records._fields[name].comodel_name])
            vals_list += [
                dict(self._created_vals(line, True), owner_id=owners[record.id])
                for record in records.with_context(active_test=False) for line in record[name] if line.id > floor
            ]
        Line.create(vals_list)

    def _created_vals(self, record, linked):
        return {
            'import_id': self.id,
            'kind': 'created',
            'linked': linked,
            'res_model': record._name,
            'res_id': record.id,
            'name': record.sudo().display_name,
        }

    def _add_updated(self, state, changes):
        self.ensure_one()
        vals_list = []
        for number, (record, old, new, contents) in enumerate(changes):
            linked = bool(number) or record._name != self.res_model
            if old is None:
                vals_list.append(self._created_vals(record, True))
                continue
            for name, content in contents.items():
                old[name]['file'] = self.env['ir.attachment'].sudo().create({
                    'name': name,
                    'raw': self._attachment_raw(content),
                    'res_model': self._name,
                    'res_id': self.id,
                }).id
            vals_list.append({
                **self._created_vals(record, linked),
                'kind': 'updated',
                'old_values': old,
                'new_values': new,
            })
        self.env['advanced.import.line'].sudo().create(vals_list)

    @api.model
    def _attachment_raw(self, content):
        try:
            from odoo.tools import BinaryBytes  # noqa: PLC0415 (Odoo 20)
        except ImportError:
            return content
        return BinaryBytes(content)

    def _close_batch(self, state=None, stopped=False):
        """ Count, and remember when this batch was saved, to tell later changes from ours. """
        self.ensure_one()
        self.env.flush_all()
        history = self.sudo()
        counts = dict(self.env['advanced.import.line'].sudo()._read_group(
            [('import_id', '=', self.id), ('linked', '=', False)], ['kind'], ['res_id:count_distinct']))
        stamp = self.env.cr.now().isoformat()
        history.write({
            'created_count': counts.get('created', 0),
            'updated_count': counts.get('updated', 0),
            'unchanged_count': history.unchanged_count + (state.unchanged if state else 0),
            'skipped_count': history.skipped_count + (state.skipped if state else 0),
            'stopped': stopped,
            'stamps': [*(history.stamps or []), stamp],
        })

    # ------------------------------------------------------------
    # Undo
    # ------------------------------------------------------------

    def _check_undo(self):
        self.ensure_one()
        if self.user_id != self.env.user and not self.env.user._is_admin():
            raise AccessError(self.env._("Only the person who imported the file or an administrator can undo it."))
        if self.state not in ('done', 'part'):
            raise UserError(self.env._("This import is already undone, or too old to undo."))
        if self.res_model not in self.env:
            raise UserError(self.env._("The app of these records isn't installed any more."))

    def _as_imported(self):
        """ The environment of the import: its company first, and the person's other companies. """
        user = self.env.user
        if self.company_id not in user.company_ids:
            raise UserError(self.env._(
                "You need access to the company %s to undo this import.", self.company_id.sudo().name))
        companies = self.company_id + (user.company_ids - self.company_id)
        return self.with_context(
            allowed_company_ids=companies.ids, active_test=False, tracking_disable=True,
            mail_notrack=True, lang=self.env.lang)

    def _own_stamps(self):
        return {datetime.fromisoformat(stamp) for stamp in self.sudo().stamps or []}

    def _is_ours(self, moment, stamps):
        if not moment:
            return True
        return any(abs((moment - stamp).total_seconds()) < 1 for stamp in stamps)

    def _undo_plan(self, lines=None):
        """ Say for each record what undoing does. Nothing is changed here.

        :return: {line id: (action, reason)}, with the action `delete`, `restore`, `changed`
            (a new record that somebody changed later), `keep` or `gone`
        """
        self = self._as_imported()  # noqa: PLW0642
        lines = (lines or self.sudo().line_ids).filtered(lambda line: line.state != 'undone')
        plan = {}
        stamps = self._own_stamps()
        created = defaultdict(dict)
        rewritten = defaultdict(set)
        for line in lines:
            if line.kind == 'created':
                created[line.res_model][line.res_id] = line.id
            else:
                for name in line.old_values or {}:
                    rewritten[line.res_model, name].add(line.res_id)
        for model_name, by_record in created.items():
            if model_name not in self.env:
                plan.update(dict.fromkeys(by_record.values(), ('keep', self.env._("its app isn't installed any more"))))
                continue
            records = self.env[model_name].sudo().browse(by_record).exists()
            uses = self._find_uses(records, created, rewritten, stamps)
            for res_id, line_id in by_record.items():
                record = records.browse(res_id)
                if record not in records:
                    plan[line_id] = ('gone', self.env._("already deleted"))
                elif res_id in uses:
                    plan[line_id] = ('keep', self.env._("used by: %s", uses[res_id]))
                elif records._log_access and not self._is_ours(record.write_date, stamps):
                    plan[line_id] = ('changed', self.env._("changed after the import"))
                else:
                    plan[line_id] = ('delete', '')
        self._plan_families(lines, plan)
        # newest first: a record can be updated twice by one file
        pending = {}
        for line in lines.filtered(lambda line: line.kind == 'updated').sorted('id', reverse=True):
            model = self.env.get(line.res_model)
            record = model.sudo().browse(line.res_id).exists() if model is not None else None
            if not record:
                plan[line.id] = ('gone', self.env._("already deleted"))
                continue
            kept = []
            for name, new in (line.new_values or {}).items():
                if name not in record._fields:
                    kept.append(name)
                    continue
                key = (line.res_model, line.res_id, name)
                now = pending[key] if key in pending else read_value(record, name)[0]
                if same(now, new):
                    pending[key] = line.old_values.get(name)
                else:
                    kept.append(name)
                    pending[key] = now
            if kept:
                labels = ', '.join(
                    record._fields[name]._description_string(self.env) if name in record._fields else name
                    for name in kept)
                action = 'keep' if len(kept) == len(line.new_values) else 'restore'
                plan[line.id] = (action, self.env._("changed after the import: %s", labels))
            else:
                plan[line.id] = ('restore', '')
        return plan

    def _plan_families(self, lines, plan):
        """ A record and the lines that came with it stay together or go together. """
        families = defaultdict(list)
        for line in lines:
            if line.owner_id.id in plan and plan[line.owner_id.id][0] != 'gone' and plan[line.id][0] != 'gone':
                families[line.owner_id].append(line)
        strength = ('delete', 'changed', 'keep')
        for owner, members in families.items():
            first = max([owner, *members], key=lambda line: strength.index(plan[line.id][0]))
            action, reason = plan[first.id]
            if action == 'delete':
                continue
            for line in [owner, *members]:
                if plan[line.id][0] != action:
                    plan[line.id] = (action, self.env._("stays with %(name)s (%(reason)s)", name=first.name, reason=reason))

    def _find_uses(self, records, created, rewritten, stamps):
        """ Which of these records other records point to, apart from what came with the import. """
        uses = defaultdict(Counter)
        if not records:
            return {}
        ids = set(records.ids)
        IrFields = self.env['ir.model.fields'].sudo()
        links = IrFields.search([
            ('relation', '=', records._name), ('ttype', 'in', ('many2one', 'many2many')), ('store', '=', True)])
        for link in links:
            model = self.env.get(link.model)
            if (
                model is None or model._transient or model._abstract or not model._auto
                or link.model in FOLLOWERS or link.model.startswith('advanced.import')
                or link.name not in model._fields or not model._fields[link.name].store
            ):
                continue
            own = created.get(link.model, {})
            put_back = rewritten.get((link.model, link.name), ())
            users = model.sudo().with_context(active_test=False).search([(link.name, 'in', list(ids))], order='id')
            for user in users:
                if user.id in own or user.id in put_back:
                    continue
                if model._log_access and (
                    # made together with the record, like the variant of a product
                    self._is_ours(user.create_date, stamps)
                    # not touched since, so the link is the record's own, like a route of a product
                    or self._is_ours(user.write_date, stamps) or (stamps and user.write_date < min(stamps))
                ):
                    continue
                for target in user[link.name].ids:
                    if target in ids:
                        uses[target][link.model] += 1
        for link in IrFields.search([('ttype', '=', 'many2one_reference'), ('store', '=', True)]):
            model = self.env.get(link.model)
            if (
                model is None or model._transient or model._abstract or not model._auto or not model._log_access
                or link.model in FOLLOWERS or link.model.startswith('advanced.import')
                or link.name not in model._fields
            ):
                continue
            model_field = model._fields[link.name].model_field
            domain = [(model_field, '=', records._name), (link.name, 'in', list(ids))]
            if link.model == 'mail.message':
                domain.append(('message_type', 'in', ('comment', 'email')))
            if link.model == 'ir.attachment':
                domain.append(('res_field', '=', False))
            for user in model.sudo().with_context(active_test=False).search(domain, order='id'):
                if user.id not in created.get(link.model, {}) and not self._is_ours(user.create_date, stamps):
                    uses[user[link.name]][link.model] += 1
        label = self.env['ir.model'].sudo()._get
        return {
            res_id: ', '.join('%s (%s)' % (label(name).name, count) for name, count in counter.most_common(3))
            for res_id, counter in uses.items()
        }

    def _undo(self, include_changed=False, seconds=60):
        """ Put the old values back and delete what the import created, as the current user.

        :return: True when done, False when the time ran out and there is more
        """
        self._check_undo()
        self.env.cr.execute('SELECT 1 FROM advanced_import WHERE id = %s FOR UPDATE', [self.id])
        deadline = time.monotonic() + seconds
        self = self._as_imported()  # noqa: PLW0642
        lines = self.sudo().line_ids.filtered(lambda line: line.state != 'undone')
        plan = self._undo_plan(lines)
        by_id = {line.id: line for line in lines}
        for line in lines.filtered(lambda line: line.kind == 'updated').sorted('id', reverse=True):
            action, reason = plan[line.id]
            if action != 'restore':
                line.write({'state': 'undone' if action == 'gone' else 'kept', 'reason': reason})
                continue
            self._restore(line, reason)
            if time.monotonic() > deadline:
                return False
        members = defaultdict(list)
        first, rest = [], []
        for line_id, (action, reason) in plan.items():
            line = by_id[line_id]
            if line.kind != 'created':
                continue
            if action == 'delete' or (action == 'changed' and include_changed):
                if line.owner_id:
                    members[line.owner_id.id].append(line)
                else:
                    (rest if line.linked else first).append(line)
            else:
                line.write({'state': 'undone' if action == 'gone' else 'kept', 'reason': reason})
        # the records first, each with its lines, then the values that were made on the way
        if not self._delete(first, members, deadline) or not self._delete(rest, {}, deadline):
            return False
        orphans = [line for owner, lines in members.items() for line in lines if by_id.get(owner) is None or (
            by_id[owner].state == 'undone' and line.state != 'undone')]
        if not self._delete(orphans, {}, deadline):
            return False
        states = set(self.sudo().line_ids.mapped('state'))
        self.sudo().write({
            'state': 'part' if 'kept' in states else 'undone',
            'undo_date': fields.Datetime.now(),
            'undo_user_id': self.env.uid,
        })
        return True

    def _restore(self, line, reason):
        record = self.env[line.res_model].browse(line.res_id)
        values = {
            name: line.old_values.get(name) for name, new in line.new_values.items()
            if name in record._fields and same(read_value(record.sudo(), name)[0], new)
        }
        try:
            with self.env.cr.savepoint():
                missing = write_values(record, values)
        except (UserError, RedirectWarning, psycopg2.Error, ValueError) as error:
            line.write({'state': 'kept', 'reason': self._error_text(error)})
            return
        if missing:
            labels = ', '.join(
                record._fields[name]._description_string(self.env) if name in record._fields else name
                for name in missing)
            reason = self.env._("the old value doesn't exist any more: %s", labels)
        line.write({'state': 'kept' if reason else 'undone', 'reason': reason})

    def _delete(self, lines, members, deadline):
        """ Delete in chunks, the newest first. What fails gets another try after the others,
        because one record can hold back the next.

        :param members: {line id: lines that go together with it}
        :return: False when the time ran out
        """
        left = sorted(lines, key=lambda line: (line.res_model, -line.res_id))
        while left:
            waiting, errors = left, {}
            left = []
            for start in range(0, len(waiting), CHUNK):
                chunk = waiting[start:start + CHUNK]
                if time.monotonic() > deadline:
                    return False
                if self._unlink(chunk, members) is None:
                    continue
                for line in chunk:
                    error = self._unlink([line], members)
                    if error is not None:
                        errors[line.id] = error
                        left.append(line)
            if len(left) == len(waiting):
                for line in left:
                    line.write({'state': 'kept', 'reason': errors[line.id]})
                    for member in members.get(line.id, ()):
                        member.write({'state': 'kept', 'reason': self.env._("stays with %s", line.name)})
                break
        return True

    def _unlink(self, lines, members):
        """ :return: None, or why it didn't work """
        family = [member for line in lines for member in members.get(line.id, ())]
        error = None
        # most lines go with their record, but some have to go before it
        for order in ((lines, family), (family, lines)) if family else ((lines,),):
            try:
                with self.env.cr.savepoint():
                    for part in order:
                        by_model = defaultdict(list)
                        for line in part:
                            by_model[line.res_model].append(line.res_id)
                        for model_name, ids in by_model.items():
                            self.env[model_name].browse(ids).exists().unlink()
                    self.env['advanced.import.line'].sudo().browse(
                        [line.id for part in order for line in part]).write({'state': 'undone', 'reason': False})
                return None
            except (UserError, RedirectWarning, psycopg2.Error, ValueError) as problem:
                error = error or self._error_text(problem)
        return error

    def _error_text(self, error):
        if isinstance(error, psycopg2.Error):
            _logger.info("Undo of an import: %s", error)
            return self.env._("other records still use it")
        text = error.args[0] if isinstance(error, RedirectWarning) else error
        return ' '.join(str(text).split())[:300]

    # ------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------

    def action_undo(self):
        self._check_undo()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Undo this import?"),
            'res_model': 'advanced.import.undo',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_import_id': self.id},
        }

    def action_open_records(self):
        self.ensure_one()
        lines = self.sudo().line_ids.filtered(
            lambda line: line.res_model == self.res_model and not line.linked and line.state != 'undone')
        return {
            'type': 'ir.actions.act_window',
            'name': self.name,
            'res_model': self.res_model,
            'views': [(False, 'list'), (False, 'form')],
            'domain': [('id', 'in', lines.mapped('res_id'))],
        }

    @api.model
    def action_past_imports(self, res_model=False):
        action = self.env['ir.actions.act_window']._for_xml_id('advanced_import.advanced_import_action')
        if res_model:
            label = self.env['ir.model'].sudo()._get(res_model).name or res_model
            action['name'] = self.env._("Past imports: %s", label)
            action['domain'] = [('res_model', '=', res_model)]
        return action

    @api.autovacuum
    def _gc_old_values(self):
        """ The old values are copies of people's data, so they don't stay for ever. """
        limit = fields.Datetime.now() - timedelta(days=self._keep_days())
        old = self.sudo().search([('create_date', '<', limit), ('state', 'in', ('done', 'part'))], limit=100)
        old |= self.sudo().search([('create_date', '<', limit), ('line_ids', '!=', False)], limit=100)
        if not old:
            return
        self.env['ir.attachment'].sudo().search([
            ('res_model', '=', self._name), ('res_id', 'in', old.ids), ('res_field', 'in', (False, 'left_out_file')),
        ]).unlink()
        old.write({'line_ids': [Command.clear()], 'left_out_name': False})
        old.filtered(lambda record: record.state in ('done', 'part')).state = 'expired'
