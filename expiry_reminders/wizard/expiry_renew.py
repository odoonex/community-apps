from odoo import fields, models
from odoo.exceptions import ValidationError


class ExpiryRenew(models.TransientModel):
    """ Asks for the new date and the new file. """
    _name = 'expiry.renew'
    _description = 'Renew a Document'

    document_id = fields.Many2one('expiry.document', required=True, ondelete='cascade')
    old_date = fields.Date(related='document_id.expiry_date', related_sudo=False, string="Currently valid until")
    expiry_date = fields.Date(string="New last day", required=True)
    file = fields.Binary(string="New file", attachment=False)
    file_name = fields.Char()

    def action_save(self):
        self.ensure_one()
        if self.expiry_date <= self.document_id.expiry_date:
            raise ValidationError(self.env._("The new last day must be later than the current one."))
        self.document_id._renew(self.expiry_date, self.file, self.file_name)
        return {'type': 'ir.actions.act_window_close'}
