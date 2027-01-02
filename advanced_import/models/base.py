from odoo import models

from .state import CONTEXT_KEY, ImportState, get_state
from .values import read_value, same


class Base(models.AbstractModel):
    _inherit = 'base'

    def load(self, fields, data):
        # the web client sends pictures and files in calls of their own after the rows
        history_id = self.env.context.get('advanced_import_history_id')
        if not history_id or get_state(self.env):
            return super().load(fields, data)
        history = self.env['advanced.import'].browse(history_id).exists()
        if history.state != 'done' or history.user_id != self.env.user or history.res_model != self._name:
            return super().load(fields, data)
        state = ImportState()
        state.history = history
        result = super(Base, self.with_context(**{CONTEXT_KEY: state})).load(fields, data)
        history._close_batch()
        return result

    def _convert_records(self, records, *args, log=lambda message: None, **kwargs):
        state = get_state(self.env)
        if state and state.screen:
            write_log = log

            def log(message):
                # tells a wrong cell from a record that couldn't be saved
                message['advanced_phase'] = 'value'
                write_log(message)
        return super()._convert_records(records, *args, log=log, **kwargs)

    def _load_records(self, data_list, *args, **kwargs):
        state = get_state(self.env)
        if not state or not state.screen or len(data_list) != 1:
            return super()._load_records(data_list, *args, **kwargs)
        try:
            return super()._load_records(data_list, *args, **kwargs)
        except Exception:
            state.failed.add((data_list[0].get('info') or {}).get('record'))
            raise

    def _load_records_create(self, vals_list):
        state = get_state(self.env)
        if not state:
            return super()._load_records_create(vals_list)
        # notes the highest ids now, to know afterwards what came with the new records
        for parent in self._inherits:
            state.floor(self.env[parent])
        line_fields = {
            name for vals in vals_list for name, value in vals.items()
            if value and name in self._fields and self._fields[name].type == 'one2many'
        }
        for name in line_fields:
            state.floor(self.env[self._fields[name].comodel_name])
        records = super()._load_records_create(vals_list)
        state.created += len(records)
        if state.history:
            state.history._add_created(state, records, line_fields=line_fields)
        return records

    def _load_records_write(self, values):
        state = get_state(self.env)
        if not state:
            return super()._load_records_write(values)
        blanks = getattr(values, 'blanks', frozenset())
        if state.dryrun:
            for name in blanks:
                if name in self._fields and self[name]:
                    state.cleared[name] = state.cleared.get(name, 0) + 1
        before = self._advanced_before(values)
        result = super()._load_records_write(values)
        changes = self._advanced_changes(before)
        if changes:
            state.updated += 1
            if state.history:
                state.history._add_updated(state, changes)
        else:
            state.unchanged += 1
        return result

    def _advanced_before(self, values):
        """ What the fields hold before they are written, lines of this record included. """
        self.ensure_one()
        before = {'record': self, 'fields': {}, 'lines': {}, 'children': []}
        for name, value in values.items():
            field = self._fields.get(name)
            if field is None or name == 'id':
                continue
            if field.type != 'one2many':
                before['fields'][name] = read_value(self, name)
                continue
            lines = self.with_context(active_test=False)[name]
            before['lines'][name] = set(lines.ids)
            children = {}
            for command in value or []:
                if command[0] == 1:
                    children.setdefault(command[1], {}).update(command[2])
                elif command[0] == 4 and field.inverse_name:
                    children.setdefault(command[1], {})[field.inverse_name] = self.id
            for child_id, child_values in children.items():
                child = lines.browse(child_id).exists()
                if child:
                    before['children'].append(child._advanced_before(child_values))
        return before

    def _advanced_changes(self, before):
        """ :return: list of (record, {field: old}, {field: new}, {field: content}) for what
            was changed, and (record, None, None, None) for new lines """
        record = before['record']
        old, new, contents = {}, {}, {}
        for name, (value, content) in before['fields'].items():
            now, _content = read_value(record, name)
            if not same(value, now):
                old[name], new[name] = value, now
                if content:
                    contents[name] = content
        changes = [(record, old, new, contents)] if old else []
        for child in before['children']:
            changes += self._advanced_changes(child)
        for name, ids in before['lines'].items():
            lines = record.with_context(active_test=False)[name]
            changes += [(line, None, None, None) for line in lines if line.id not in ids]
        return changes
