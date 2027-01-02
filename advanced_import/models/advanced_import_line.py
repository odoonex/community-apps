from odoo import fields, models


class AdvancedImportLine(models.Model):
    """ One record that an import made or changed, with what it takes to go back. """
    _name = 'advanced.import.line'
    _description = 'Imported Record'
    _order = 'id'
    _rec_name = 'name'

    import_id = fields.Many2one('advanced.import', required=True, index=True, ondelete='cascade')
    kind = fields.Selection([('created', "New"), ('updated', "Updated")], required=True, readonly=True)
    linked = fields.Boolean(
        "Made on the Way", readonly=True,
        help="Not a row of its own: a line of the record, or a value that the import created.")
    owner_id = fields.Many2one(
        'advanced.import.line', "Belongs To", readonly=True, index='btree_not_null', ondelete='cascade',
        help="The new record that this line came with. They stay together.")
    res_model = fields.Char("Model", required=True, readonly=True)
    res_id = fields.Integer("Record ID", required=True, readonly=True)
    name = fields.Char("Record", readonly=True)
    old_values = fields.Json(readonly=True)
    new_values = fields.Json(readonly=True)
    fields_text = fields.Char("Changed Fields", compute='_compute_fields_text')
    state = fields.Selection([
        ('active', "Imported"),
        ('undone', "Undone"),
        ('kept', "Stays"),
    ], default='active', required=True, readonly=True)
    reason = fields.Char("Why", readonly=True)

    def _compute_fields_text(self):
        for line in self:
            model = self.env.get(line.res_model)
            names = list(line.old_values or {})
            if model is None:
                line.fields_text = ', '.join(names)
                continue
            line.fields_text = ', '.join(
                model._fields[name]._description_string(self.env) if name in model._fields else name
                for name in names
            )

    def action_open(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': self.res_model,
            'res_id': self.res_id,
            'views': [(False, 'form')],
        }
