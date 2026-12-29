"""How Odoo 20 stores and applies access: a permission gives a group some or all
records of a kind, and a restriction limits everyone."""
from typing import NamedTuple

from odoo import api, models
from odoo.addons.base.models.ir_access import IN_SELECTION
from odoo.fields import Domain
from odoo.tools.safe_eval import safe_eval

OPERATIONS = ('read', 'write', 'create', 'unlink')
MODEL_DOMAIN = [('transient', '=', False), ('abstract', '=', False)]
OWN_CHECKS = ('_access_domain', '_check_access')
MAX_LINKS = 5


class Rule(NamedTuple):
    kind: str  # grant: one must match, limit: all must match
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
        accesses = self.env['ir.access'].sudo().search([
            ('model_id.model', '=', model_name),
            ('operation', 'in', sorted(IN_SELECTION[operation])),
            ('active', '=', True),
        ], order='id')
        return [
            Rule(
                'grant' if access.group_id else 'limit', access._name, access.id, access.name,
                frozenset(access.group_id.ids), (access.domain or '').strip(),
            )
            for access in accesses
        ]

    def _rule_passes(self, rule, record, operation, groups, depth):
        if not rule.domain:
            return True
        domain = Domain(safe_eval(rule.domain, record.env['ir.access']._eval_context()))

        # A rule can say "whoever may read the order": work that out for the
        # same groups, because Odoo would do it for the user's present ones.
        def follow(condition):
            if condition.operator != 'access':
                return condition
            field = record._fields[condition.field_expr]
            target = record if field.name == 'id' else record.env[field.comodel_name]
            if record and field.name != 'id':
                target = record.sudo()[field.name].sudo(False)
                if not target:
                    return Domain.FALSE
            if depth >= MAX_LINKS:
                return Domain(condition.field_expr, '!=', False)
            found = self._decide(target, condition.value, groups, depth=depth + 1)
            return Domain.TRUE if found['ok'] else Domain.FALSE

        domain = domain.map_conditions(follow)
        if not record:
            # some records may match, unless the rule matches nothing at all
            return not domain.optimize(record.sudo()).is_false()
        return bool(record.sudo().with_context(active_test=False).filtered_domain(domain))

    def _parents(self, record):
        """ Return ``(field, record, needs_grant)`` for the records that this
        one extends, like the contact of a user. """
        if not record._check_inherits_access:
            return []
        return [
            (name, record.sudo()[name].sudo(False) if record else record.env[model_name], True)
            for model_name, name in record._inherits.items()
        ]

    def _closure(self, group):
        """ Return the ids of the group and of all groups that come with it. """
        return frozenset((group | group.all_implied_ids).ids)

    def _modules_with_own_check(self, model):
        return sorted({
            cls._module for cls in type(model).mro()
            if getattr(cls, '_module', None) and any(name in vars(cls) for name in OWN_CHECKS)
        })

    def _sees_field(self, record, field):
        """ Ask Odoo whether the user of ``record`` sees one of its fields. An
        app's code can hide a field, or show people their own data. """
        return record._has_field_access(field, 'read')
