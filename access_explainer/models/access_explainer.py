from odoo import api, fields, models

from .access_rules import MODEL_DOMAIN, OPERATIONS
from .link import parse_link

# Odoo's own actions that open their screen with code, and what that screen
# shows. A link to one of them is recognized without running the code.
CODE_ACTIONS = {
    'crm.action_your_pipeline': 'crm.lead',
    'project_todo.project_task_preload_action_todo': 'project.task',
    'stock.action_replenishment': 'stock.warehouse.orderpoint',
    'stock.action_view_inventory_tree': 'stock.quant',
    'stock.action_view_quants': 'stock.quant',
}


class AccessExplainer(models.TransientModel):
    _name = 'access.explainer'
    _description = 'Access Explainer'

    user_id = fields.Many2one('res.users', string="Who", context={'active_test': False})
    other_user_id = fields.Many2one(
        'res.users', string="Compare with", context={'active_test': False},
        help="Someone for whom it does work.")
    link = fields.Char(
        string="Link or number", store=False,  # an address can hold a key, so it isn't kept
        help="Paste the address of the record from your browser. It is only read, never opened.")
    model_id = fields.Many2one(
        'ir.model', string="Kind of record", domain=MODEL_DOMAIN)
    record_number = fields.Integer(string="Record number", help="Leave empty to ask about all records of this kind.")
    operation = fields.Selection([
        ('read', "See"),
        ('write', "Edit"),
        ('create', "Create"),
        ('unlink', "Delete"),
    ], string="Can they", default='read', required=True)
    answer = fields.Html(compute='_compute_answer', sanitize=False)

    @api.onchange('link')
    def _onchange_link(self):
        if not self.link:
            return None
        kind, value, record_id = parse_link(self.link)
        model = self._model_of_link(kind, value)
        if model:
            self.model_id = model
        if model or (kind is None and record_id):
            self.record_number = record_id
            return None
        return {'warning': {
            'title': self.env._("This link is not clear"),
            'message': self.env._("Please pick the kind of record yourself, and type its number if you know it."),
        }}

    def _model_of_link(self, kind, value):
        Model = self.env['ir.model']
        action = self.env['ir.actions.actions']
        if kind == 'model':
            return Model._get(value) if value in self.env else Model
        if kind == 'path':
            action = action.sudo().search([('path', '=', value)], limit=1)
        elif kind == 'action' and value.isdigit():
            action = action.sudo().browse(int(value)).exists()
        elif kind == 'action':
            action = self.env.ref(value, raise_if_not_found=False) or action
            if not action._name.startswith('ir.actions.'):
                return Model
        if not action:
            return Model
        action = self.env[action.sudo().type].sudo().browse(action.id)
        if action._name == 'ir.actions.act_window':
            name = action.res_model
        else:
            name = CODE_ACTIONS.get(action.get_external_id()[action.id])
        return Model._get(name) if name in self.env else Model

    @api.depends('user_id', 'other_user_id', 'model_id', 'record_number', 'operation')
    def _compute_answer(self):
        engine = self.env['access.explainer.engine']
        engine._check_administrator()
        operations = dict(self._fields['operation']._description_selection(self.env))
        for wizard in self:
            model_name = wizard.model_id.sudo().model
            if (
                not wizard.user_id or not wizard.operation or model_name not in self.env
                or self.env[model_name]._abstract
            ):
                wizard.answer = False
                continue
            users = wizard.user_id._origin
            if wizard.other_user_id._origin != users:
                users |= wizard.other_user_id._origin
            number = max(wizard.record_number, 0)
            results = [engine._explain(user, model_name, wizard.operation, number) for user in users]
            wizard.answer = self.env['ir.qweb']._render('access_explainer.answer', {
                'results': results,
                'operations': [(name, operations[name]) for name in OPERATIONS],
                'operation': operations[wizard.operation].lower(),
                'difference': self._difference(users, results),
            })

    def _difference(self, users, results):
        """ Name the groups of the user for whom it works that would also help
        the other one. """
        if len(users) != 2 or {result['verdict'] for result in results} != {True, False}:
            return False
        yes = 0 if results[0]['verdict'] else 1
        held = set(users[yes].sudo()._get_group_ids())
        groups = [line['name'] for line in results[1 - yes]['suggestions'] if line['id'] in held]
        if not groups:
            return False
        return self.env._(
            "The difference: %(works)s is in %(groups)s, and %(fails)s isn't. One of these groups is enough.",
            works=users[yes].name, fails=users[1 - yes].name, groups=', '.join(groups))
