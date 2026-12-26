from odoo import api, fields, models

from .odoonex_health_audit import DEFAULT_LIMITS, SEVERITIES


class OdoonexHealthSettings(models.Model):
    """One record, made when it is first needed."""
    _name = 'odoonex.health.settings'
    _description = 'Health Check Settings'

    name = fields.Char(default="Health Check Settings", readonly=True)
    daily_scan = fields.Boolean(
        string='Scan Every Day', compute='_compute_daily_scan', inverse='_inverse_daily_scan',
        help="A scheduled job scans the server every night and keeps the results.")
    alert_user_ids = fields.Many2many(
        'res.users', string='Tell These Administrators',
        domain=lambda self: [('id', 'in', self.env.ref('base.group_system').sudo()[self._users_field()].ids)],
        help="They get an activity in Odoo, and an email when Odoo can send one.")
    alert_severity = fields.Selection(
        SEVERITIES, string='When a New Problem Is at Least', default='high', required=True)
    job_late_minutes = fields.Integer(
        string='A Job Is Late After (Minutes)', compute='_compute_limits', inverse='_inverse_limits')
    mail_stuck_minutes = fields.Integer(
        string='An Email Is Stuck After (Minutes)', compute='_compute_limits', inverse='_inverse_limits')
    backup_max_age_hours = fields.Integer(
        string='A Backup Is Too Old After (Hours)', compute='_compute_limits', inverse='_inverse_limits',
        help="For weekly backups, use 170.")
    keep_days = fields.Integer(
        string='Keep the History For (Days)', default=365, required=True)

    @api.model
    def _users_field(self):
        """The field of a group that also holds the users of the groups above it."""
        return next(
            name for name in ('all_user_ids', 'users') if name in self.env['res.groups']._fields)

    @api.model
    def _get(self):
        settings = self.sudo().search([], limit=1, order='id')
        if not settings:
            # Tell somebody about new problems, also when nobody ever opens the settings.
            admin = self.env.ref('base.user_admin', raise_if_not_found=False)
            chosen = admin.ids if admin and admin.active and admin.has_group('base.group_system') else []
            settings = self.sudo().create({'alert_user_ids': [(6, 0, chosen)]})
        return settings

    @api.model
    def action_open(self):
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Health Check Settings"),
            'res_model': self._name,
            'res_id': self._get().id,
            'view_mode': 'form',
            'views': [(False, 'form')],
        }

    def _get_cron(self):
        return self.env.ref(
            'odoonex_health_check.odoonex_health_scan_cron', raise_if_not_found=False).sudo()

    def _compute_daily_scan(self):
        self.daily_scan = self._get_cron().active

    def _inverse_daily_scan(self):
        for settings in self:
            self._get_cron().active = settings.daily_scan

    def _compute_limits(self):
        audit = self.env['odoonex.health.audit']
        for settings in self:
            for name in DEFAULT_LIMITS:
                settings[name] = audit._get_limit(name)

    def _inverse_limits(self):
        audit = self.env['odoonex.health.audit']
        for settings in self:
            for name in DEFAULT_LIMITS:
                audit._set_parameter(f'odoonex_health_check.{name}', str(settings[name]))
