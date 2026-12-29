from odoo import api, fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    expiry_document_count = fields.Integer(compute='_compute_expiry_document_count')

    @api.depends_context('uid', 'allowed_company_ids')
    def _compute_expiry_document_count(self):
        """ Count what the reader may see, with the documents of the people at a company. """
        self.expiry_document_count = 0
        partners = self.with_context(active_test=False).search_fetch([('id', 'child_of', self.ids)], ['parent_id'])
        groups = self.env['expiry.document']._read_group([('partner_id', 'in', partners.ids)], ['partner_id'], ['__count'])
        for partner, count in groups:
            while partner:
                if partner in self:
                    partner.expiry_document_count += count
                partner = partner.parent_id

    def action_expiry_documents(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('expiry_reminders.expiry_document_action')
        return {**action, 'domain': [('partner_id', 'child_of', self.id)], 'context': {'default_partner_id': self.id}}
