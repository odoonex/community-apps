from odoo import fields, models


class ListEmailLog(models.Model):
    _name = 'list.email.log'
    _description = 'List by Email History'
    _order = 'id desc'

    list_id = fields.Many2one('list.email', required=True, index=True, ondelete='cascade')
    date = fields.Datetime(default=fields.Datetime.now, required=True)
    state = fields.Selection([('done', "Done"), ('failed', "Failed")], required=True)
    note = fields.Text()
