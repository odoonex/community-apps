import difflib

from odoo import models
from odoo.release import version_info

from .state import ValuesWithBlanks, get_state

MAX_NAMES = 2000
# Odoo 18 also returns the kind of reference, between the id and the warnings
KIND = (None,) if version_info[0] < 19 else ()


class IrFieldsConverter(models.AbstractModel):
    _inherit = 'ir.fields.converter'

    def for_model(self, model, *args, **kwargs):
        convert = super().for_model(model, *args, **kwargs)
        state = get_state(self.env)
        if not state or self.env.context.get('parent_fields_hierarchy'):
            return convert

        def convert_with_blanks(record, log):
            values = ValuesWithBlanks(convert(record, log))
            values.blanks = frozenset(
                name for name, value in record.items()
                if name in values and (not value or (isinstance(value, dict) and not any(value.values())))
            )
            return values

        return convert_with_blanks

    def db_id_for(self, model, field, subfield, value, *args, **kwargs):
        state = get_state(self.env)
        if not state:
            return super().db_id_for(model, field, subfield, value, *args, **kwargs)
        related = self.env[field.comodel_name]
        creates = subfield is None and (self.env.context.get('name_create_enabled_fields') or {}).get(field.name)
        if creates:
            state.floor(related)
        if state.screen and isinstance(value, str) and value:
            found = self._advanced_lookup(state, related, subfield, value)
            if found:
                return (found, *KIND, [])
        try:
            result = super().db_id_for(model, field, subfield, value, *args, **kwargs)
        except ValueError as error:
            if not state.screen or len(error.args) < 2 or not isinstance(error.args[1], dict):
                raise
            if state.dryrun and self._advanced_is_in_earlier_rows(state, field, subfield, value):
                # a test doesn't keep the rows of earlier batches, the real import does
                return (False, *KIND, [])
            error.args[1]['advanced_reference'] = [field.comodel_name, subfield, value]
            error.args[1]['advanced_hint'] = self._advanced_suggestion(state, related, subfield, value)
            raise
        res_id = result[0]
        made = (related._name, res_id)
        if creates and res_id and res_id > state.floor(related) and state.history and made not in state.made:
            state.made.add(made)
            state.history._add_created(state, related.browse(res_id), linked=True)
        return result

    def _advanced_lookup(self, state, related, subfield, value):
        """ Odoo looks for exactly the same name. Accept extra spaces and other capitals, when
        that leaves one record only. """
        if subfield is not None:
            return False
        key = (related._name, value)
        if key in state.lookups:
            return state.lookups[key]
        flush = self.env.context.get('import_flush')
        if flush:
            flush(model=related._name)
        if related.name_search(name=value, operator='=', limit=1):
            state.lookups[key] = False
            return False
        clean = ' '.join(value.split())
        found = related.name_search(name=clean, operator='=', limit=2) if clean != value else []
        if not found:
            pattern = clean.replace('\\', '\\\\').replace('%', r'\%').replace('_', r'\_')
            # some models also look at other fields, like the code of a country, so compare the name
            found = [
                (res_id, name) for res_id, name in related.name_search(name=pattern, operator='=ilike', limit=10)
                if clean.casefold() in self._advanced_names(related.browse(res_id), name)
            ]
        if len(found) != 1:
            return False
        state.lookups[key] = found[0][0]
        return found[0][0]

    def _advanced_names(self, record, display_name):
        own = record[record._rec_name] if record._rec_name else ''
        return {name.casefold() for name in (own, display_name) if isinstance(name, str)}

    def _advanced_is_in_earlier_rows(self, state, field, subfield, value):
        if field.comodel_name != state.res_model:
            return False
        index = state.references.get(subfield, {}).get(value)
        return index is not None and index < state.start

    def _advanced_suggestion(self, state, related, subfield, value):
        """ A name in Odoo that looks like the one in the file. """
        if subfield is not None:
            return ''
        key = (related._name, value)
        if key not in state.suggestions:
            names = state.suggestions.get(related._name)
            if names is None:
                names = [name for _id, name in related.name_search(name='', limit=MAX_NAMES)]
                state.suggestions[related._name] = names
            lower = {name.lower(): name for name in names if name}
            close = difflib.get_close_matches(value.strip().lower(), lower, n=1, cutoff=0.75)
            state.suggestions[key] = lower[close[0]] if close else ''
        name = state.suggestions[key]
        return self.env._("Did you mean “%s”?", name) if name else ''
