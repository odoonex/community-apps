from odoo import api, fields, models
from odoo.exceptions import ValidationError

MAX_DAYS = 3650


class ExpiryKind(models.Model):
    """ A kind of document, with the reminders that suit it. """
    _name = 'expiry.kind'
    _description = 'Kind of Document'
    _order = 'sequence, name, id'

    name = fields.Char(string="Kind", required=True, translate=True)
    sequence = fields.Integer(default=10)
    first_days = fields.Integer(string="First reminder (days before)", default=30, required=True)
    last_days = fields.Integer(
        string="Second reminder (days before)", default=7, required=True, help="0 means no second reminder.")

    @api.constrains('first_days', 'last_days')
    def _check_days(self):
        self._check_reminder_days(self)

    @api.model
    def _check_reminder_days(self, records):
        for record in records:
            if not 0 <= record.last_days <= record.first_days <= MAX_DAYS:
                raise ValidationError(self.env._(
                    "The first reminder comes before the second one, so it needs the higher number of days. "
                    "Use numbers from 0 to %(max)s.", max=MAX_DAYS))
