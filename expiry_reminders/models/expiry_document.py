import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from odoo import api, fields, models, modules
from odoo.tools import format_date

from .expiry_kind import MAX_DAYS

_logger = logging.getLogger(__name__)

MANAGER_GROUP = 'expiry_reminders.group_expiry_manager'
ACTIVITY_TYPE = 'expiry_reminders.mail_activity_type_renew'
# no reminder in the middle of the night
MORNING = 7
# the reminders, in the order in which they go out
NOT_YET, FIRST, SECOND, LAST_DAY = range(4)


class ExpiryDocument(models.Model):
    """ Something that is only valid until a certain day, and the person who
    has to renew it in time. """
    _name = 'expiry.document'
    _description = 'Expiring Document'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'expiry_date, name, id'
    _check_company_auto = True
    # whoever can see a document can also write a message about it
    _mail_post_access = 'read'

    name = fields.Char(string="Document", required=True, tracking=True)
    active = fields.Boolean(default=True)
    kind_id = fields.Many2one(
        'expiry.kind', string="Kind", required=True, ondelete='restrict', index=True, tracking=True,
        help="Decides when the reminders go out. You can change that below.")
    partner_id = fields.Many2one(
        'res.partner', string="Contact", ondelete='restrict', index=True, check_company=True, tracking=True,
        help="The supplier, insurer or office that the document comes from, or that it is about.")
    number = fields.Char(string="Number", help="The policy, license or certificate number.", copy=False)
    expiry_date = fields.Date(
        string="Valid until", required=True, index=True, tracking=True, help="The last day on which it is valid.")
    user_id = fields.Many2one(
        'res.users', string="Responsible", required=True, default=lambda self: self.env.user, ondelete='restrict',
        index=True, tracking=True, check_company=True, domain=[('share', '=', False)],
        help="Gets the reminders. If this person is archived, the reminders go to the administrators of this app.")
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, index=True)
    file = fields.Binary(string="File", attachment=True, copy=False)
    file_name = fields.Char(copy=False)
    note = fields.Text(string="Notes")

    first_days = fields.Integer(
        string="First reminder", compute='_compute_days', store=True, readonly=False, precompute=True,
        help="Days before the last day.")
    last_days = fields.Integer(
        string="Second reminder", compute='_compute_days', store=True, readonly=False, precompute=True,
        help="Days before the last day. 0 means no second reminder.")
    remind_date = fields.Date(
        string="First reminder on", compute='_compute_remind_date', store=True, index=True, precompute=True)
    step_done = fields.Integer(default=NOT_YET, readonly=True, copy=False)
    reminded_on = fields.Date(string="Last reminder sent", readonly=True, copy=False)
    state = fields.Selection([
        ('valid', "Valid"),
        ('soon', "Expires soon"),
        ('expired', "Expired"),
    ], string="Status", compute='_compute_state')
    days_left = fields.Integer(compute='_compute_state')

    @api.depends('kind_id')
    def _compute_days(self):
        for document in self:
            document.first_days = document.kind_id.first_days
            document.last_days = document.kind_id.last_days

    @api.depends('expiry_date', 'first_days')
    def _compute_remind_date(self):
        for document in self:
            days = min(max(document.first_days, 0), MAX_DAYS)
            document.remind_date = document.expiry_date and document.expiry_date - timedelta(days=days)

    @api.depends('expiry_date', 'remind_date')
    @api.depends_context('tz')
    def _compute_state(self):
        today = fields.Date.context_today(self)
        for document in self:
            document.days_left = document.expiry_date and (document.expiry_date - today).days
            if not document.expiry_date or today < document.remind_date:
                document.state = 'valid'
            else:
                document.state = 'soon' if today <= document.expiry_date else 'expired'

    @api.constrains('first_days', 'last_days')
    def _check_days(self):
        self.env['expiry.kind']._check_reminder_days(self)

    # ------------------------------------------------------------------
    # Changes
    # ------------------------------------------------------------------

    def write(self, vals):
        if vals.get('user_id') and not self.env.su and not self.env.user.has_group(MANAGER_GROUP):
            # whoever hands a document over keeps seeing it, as a follower
            self.message_subscribe(partner_ids=self.env.user.partner_id.ids)
        res = super().write(vals)
        if 'active' in vals and not vals['active']:
            self.sudo().activity_unlink([ACTIVITY_TYPE])
            return res
        if vals.get('active'):
            self.sudo().step_done = NOT_YET
        if vals.get('user_id'):
            self.sudo().with_context(mail_activity_quick_update=True).activity_reschedule(
                [ACTIVITY_TYPE], new_user_id=vals['user_id'])
        if not {'expiry_date', 'kind_id', 'first_days', 'last_days'}.isdisjoint(vals):
            self._plan_again()
        return res

    def _plan_again(self):
        """ After a new date, send the reminders that belong to that date. """
        now = fields.Datetime.now()
        for document in self.sudo():
            step = document._due_step(document._local_time(now).date())
            document.step_done = min(document.step_done, step)
            if step == NOT_YET:
                document.activity_feedback([ACTIVITY_TYPE], feedback=self.env._(
                    "Valid until %(date)s.", date=format_date(self.env, document.expiry_date)))
            else:
                document.activity_reschedule([ACTIVITY_TYPE], date_deadline=document.expiry_date)

    def action_renew(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Renew"),
            'res_model': 'expiry.renew',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_document_id': self.id},
        }

    def _renew(self, expiry_date, file=False, file_name=False):
        """ Start the next period. The earlier file stays in the history. """
        self.ensure_one()
        self.check_access('write')
        old = self.env['ir.attachment'].sudo().search([
            ('res_model', '=', self._name), ('res_id', '=', self.id), ('res_field', '=', 'file'),
        ], limit=1)
        if old:
            self.message_post(
                body=self.env._(
                    "Renewed. This is the earlier file, valid until %(date)s.",
                    date=format_date(self.env, self.expiry_date)),
                attachments=[(self.file_name or self.name, old.raw)])
        self.write({'expiry_date': expiry_date, 'file': file or False, 'file_name': file_name if file else False})

    # ------------------------------------------------------------------
    # Reminders
    # ------------------------------------------------------------------

    def _due_step(self, today):
        """ Return the last reminder that should have gone out by today. """
        self.ensure_one()
        left = (self.expiry_date - today).days
        if left <= 0:
            return LAST_DAY
        if left <= self.last_days:
            return SECOND
        return FIRST if left <= self.first_days else NOT_YET

    def _local_time(self, now):
        """ Return the time where the responsible person is. """
        try:
            zone = ZoneInfo(self.user_id.tz or 'UTC')
        except (KeyError, ValueError, OSError):
            zone = ZoneInfo('UTC')
        return now.replace(tzinfo=ZoneInfo('UTC')).astimezone(zone)

    def _commit(self):
        """ Keep what is done, so that no reminder goes out twice. """
        if not modules.module.current_test:
            self.env.cr.commit()

    @api.model
    def _cron_remind(self):
        now = fields.Datetime.now()
        documents = self.search([
            # a day more, because it can already be tomorrow where someone is
            ('remind_date', '<=', now.date() + timedelta(days=1)),
            ('step_done', '<', LAST_DAY),
        ])
        for document in documents:
            local = document._local_time(now)
            step = document._due_step(local.date())
            if step <= document.step_done or local.hour < MORNING:
                continue
            try:
                with self.env.cr.savepoint():
                    document._remind(step, local.date())
            except Exception:  # noqa: BLE001  one document must not stop the reminders of the others
                _logger.exception("Expiry Reminders: no reminder for document %s", document.id)
                self.env.invalidate_all()
            self._commit()

    def _people_to_remind(self):
        """ Return the responsible person, or the administrators of this app
        when that person left the company. """
        self.ensure_one()

        def can_act(user):
            return user.active and user._is_internal() and self.company_id in user.company_ids

        if can_act(self.user_id):
            return self.user_id
        return self.env['res.users'].search([('all_group_ids', 'in', self.env.ref(MANAGER_GROUP).ids)]).filtered(can_act)

    def _remind(self, step, today):
        """ Put it on someone's list of activities, and tell them. """
        self.ensure_one()
        people = self._people_to_remind()
        # someone who got the activity from a colleague is told as well
        activities = self.activity_search([ACTIVITY_TYPE])
        activities.filtered(lambda activity: not activity.user_id.active).unlink()
        open_with = activities.exists().user_id
        if not open_with:
            for user in people:
                self.with_context(mail_activity_quick_update=True).activity_schedule(
                    ACTIVITY_TYPE, self.expiry_date, user_id=user.id)
        people |= open_with
        if not people:
            # not marked as sent, so that it goes out as soon as there is someone again
            _logger.warning("Expiry Reminders: nobody is left to remind of document %s", self.id)
            return
        for user in people:
            self._notify_person(user, step, today)
        self.write({'step_done': step, 'reminded_on': today})

    def _notify_person(self, user, step, today):
        """ Send one person the reminder, in their language, by email or in
        their Odoo inbox, whichever they chose. """
        document = self.with_context(lang=user.lang)
        days = (document.expiry_date - today).days
        date = format_date(document.env, document.expiry_date)
        if days < 0:
            subject = document.env._("%(name)s expired on %(date)s", name=document.name, date=date)
        elif days == 0:
            subject = document.env._("%(name)s expires today", name=document.name)
        elif days == 1:
            subject = document.env._("%(name)s expires tomorrow", name=document.name)
        else:
            subject = document.env._("%(name)s expires in %(days)s days", name=document.name, days=days)
        upcoming = document.expiry_date - timedelta(days=document.last_days if step == FIRST else 0)
        body = document.env['ir.qweb']._render('expiry_reminders.mail_reminder', {
            'document': document,
            'date': date,
            'expired': days < 0,
            'next_date': step != LAST_DAY and format_date(document.env, upcoming),
            'handed_over': user != document.user_id,
        })
        document.message_notify(
            subject=subject, body=body, partner_ids=user.partner_id.ids,
            email_from=document.company_id.email_formatted or None, email_add_signature=False)
