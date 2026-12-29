"""How Odoo 18 stores and applies access: access rights open a kind of record
to a group, and record rules then limit which records."""
from typing import NamedTuple

from odoo import api, models
from odoo.exceptions import AccessError
from odoo.osv import expression
from odoo.tools.safe_eval import safe_eval

OPERATIONS = ('read', 'write', 'create', 'unlink')
MODEL_DOMAIN = [('transient', '=', False)]
OWN_CHECKS = ('_check_access', 'check_access', 'has_access', '_filtered_access')


class Rule(NamedTuple):
    kind: str  # grant: opens the model, narrow: one must match, limit: all must match
    model: str
    id: int
    name: str
    group_ids: frozenset
    domain: str


class AccessExplainerRules(models.AbstractModel):
    _name = 'access.explainer.rules'
    _description = 'Access Explainer Rules'

    @api.model
    def _rules(self, model_name, operation):
        """ Return the active rules of a model for an operation. """
        domain = [('model_id.model', '=', model_name), (f'perm_{operation}', '=', True), ('active', '=', True)]
        rights = self.env['ir.model.access'].sudo().search(domain, order='id')
        rules = self.env['ir.rule'].sudo().search(domain, order='id')
        return [
            Rule('grant', right._name, right.id, right.name, frozenset(right.group_id.ids), '')
            for right in rights
        ] + [
            Rule(
                'narrow' if rule.groups else 'limit', rule._name, rule.id, rule.name or rule.display_name,
                frozenset(rule.groups.ids), (rule.domain_force or '').strip(),
            )
            for rule in rules
        ]

    def _rule_passes(self, rule, record, operation, groups, depth):
        # without a record, Odoo looks at the access rights only
        if not record or not rule.domain:
            return True
        domain = safe_eval(rule.domain, record.env['ir.rule']._eval_context())
        records = record.sudo().with_context(active_test=False)
        return bool(records.filtered_domain(expression.normalize_domain(domain)))

    def _parents(self, record):
        """ Return ``(field, record, needs_grant)`` for the records that this
        one extends, like the contact of a user. Odoo applies their record
        rules, but not their access rights. """
        if not record:
            return []
        return [(name, record.sudo()[name].sudo(False), False) for name in record._inherits.values()]

    def _closure(self, group):
        """ Return the ids of the group and of all groups that come with it. """
        return frozenset((group | group.trans_implied_ids).ids)

    def _modules_with_own_check(self, model):
        return sorted({
            cls._module for cls in type(model).mro()
            if getattr(cls, '_module', None) and any(name in vars(cls) for name in OWN_CHECKS)
        })

    def _sees_field(self, record, field):
        """ Ask Odoo whether the user of ``record`` sees one of its fields. An
        app's code can hide a field, or show people their own data. """
        try:
            return field.name in record.check_field_access_rights('read', [field.name])
        except AccessError:
            return False
