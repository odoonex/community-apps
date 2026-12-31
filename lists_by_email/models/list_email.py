import json
import logging
import re
from zoneinfo import ZoneInfo

from lxml import etree

from odoo import api, fields, models, modules
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

from .next_moment import next_moment
from .filter_domain import FilterError, read_domain
from .spreadsheet import make_xlsx

_logger = logging.getLogger(__name__)

EXPORT_GROUP = 'base.group_allow_export'
MAX_ROWS = 10_000
MAX_LISTS_PER_RUN = 20
MAX_FAILURES = 3
KEEP_HISTORY = 50
# kinds of columns that don't fit in a cell
SKIPPED_TYPES = ('binary', 'image', 'json', 'properties', 'properties_definition', 'html')
# what a screen may not decide for the person who gets the file
PERSONAL_KEYS = ('lang', 'tz', 'uid', 'allowed_company_ids')


class ListEmail(models.Model):
    """ Sends a saved filter as an Excel file, on a schedule.

    Each person gets a file of their own, made with their own access rights. So
    nobody receives a record that they can't open in Odoo. The owner is never
    told how many records someone else got, because that alone can give away
    something about records that the owner may not see.
    """
    _name = 'list.email'
    _description = 'List by Email'
    _order = 'name, id'

    name = fields.Char(string="Subject", required=True, help="The subject of the email, and the name of the file.")
    active = fields.Boolean(default=True)
    user_id = fields.Many2one(
        'res.users', string="Owner", required=True, default=lambda self: self.env.user, ondelete='cascade', index=True,
        domain=[('share', '=', False)], help="Sets the time zone, and is told when the emails stop.")
    filter_id = fields.Many2one(
        'ir.filters', string="Saved filter", ondelete='set null',
        help="A favorite that you saved in the search bar of a list. Its conditions are worked out again each time.")
    model_name = fields.Selection(related='filter_id.model_id', string="Kind of record")
    screen_name = fields.Char(
        related='filter_id.action_id.name', string="Saved in",
        help="The screen where the filter was saved. Its own conditions count too, like only customer invoices.")
    export_id = fields.Many2one(
        'ir.exports', string="Columns", domain="[('resource', '=', model_name)]", ondelete='set null',
        help="A template that you saved in Odoo's Export window. Leave empty for the columns of the list itself.")
    recipient_ids = fields.Many2many(
        'res.users', string="Send to", default=lambda self: self.env.user,
        domain=lambda self: [('share', '=', False)],
        help="Colleagues who may export from Odoo. Each one only gets the records that they can see themselves.")
    frequency = fields.Selection([
        ('day', "Every day"),
        ('workday', "Monday to Friday"),
        ('week', "Every week"),
        ('month', "Every month"),
    ], default='week', required=True)
    weekday = fields.Selection([
        ('0', "Monday"),
        ('1', "Tuesday"),
        ('2', "Wednesday"),
        ('3', "Thursday"),
        ('4', "Friday"),
        ('5', "Saturday"),
        ('6', "Sunday"),
    ], string="On", default='0', required=True)
    month_day = fields.Integer(
        string="Day of the month", default=1, required=True, help="In a shorter month, it goes out on the last day.")
    hour = fields.Selection(
        [(str(hour), f"{hour:02}:00") for hour in range(24)], string="At", default='8', required=True)
    send_empty = fields.Boolean(string="Also when nothing matches")
    state = fields.Selection([
        ('ready', "On"),
        ('running', "Sending"),
        ('stopped', "Stopped"),
    ], default='ready', required=True, readonly=True, copy=False)
    next_date = fields.Datetime(string="Next email", readonly=True, copy=False)
    failures = fields.Integer(readonly=True, copy=False)
    log_ids = fields.One2many('list.email.log', 'list_id', string="History", readonly=True)
    is_owner = fields.Boolean(compute='_compute_is_mine')
    is_recipient = fields.Boolean(compute='_compute_is_mine')

    @api.depends('user_id', 'recipient_ids')
    @api.depends_context('uid')
    def _compute_is_mine(self):
        for schedule in self:
            schedule.is_owner = schedule.user_id == self.env.user or self.env.user.has_group('base.group_system')
            schedule.is_recipient = self.env.user in schedule.recipient_ids._origin

    @api.onchange('filter_id')
    def _onchange_filter_id(self):
        if self.export_id.resource != self.model_name:
            self.export_id = False
        self.name = self.name or self.filter_id.name

    # ------------------------------------------------------------------
    # Checks
    # ------------------------------------------------------------------

    @api.constrains('month_day')
    def _check_month_day(self):
        if any(not 1 <= schedule.month_day <= 31 for schedule in self):
            raise ValidationError(self.env._("The day of the month is a number from 1 to 31."))

    @api.constrains('user_id')
    def _check_owner(self):
        if self.env.su or self.env.user.has_group('base.group_system'):
            return
        if any(schedule.user_id != self.env.user for schedule in self):
            raise AccessError(self.env._("Only an administrator can set this up in someone else's name."))

    @api.constrains('user_id', 'filter_id', 'export_id')
    def _check_filter(self):
        for schedule in self:
            saved = schedule.sudo().filter_id
            if not saved:
                continue
            if not saved.with_user(schedule.user_id).has_access('read'):
                raise ValidationError(self.env._("This saved filter belongs to someone else."))
            schedule._read_filter(schedule.user_id)
            schedule._read_screen(schedule.user_id)
            if schedule.export_id and schedule.sudo().export_id.resource != saved.model_id:
                raise ValidationError(self.env._("These columns are for another kind of record than the saved filter."))

    @api.constrains('recipient_ids')
    def _check_recipients(self):
        for schedule in self:
            if not schedule.recipient_ids:
                raise ValidationError(self.env._("Choose at least one person to send it to."))
            refused = schedule.sudo().recipient_ids.filtered(lambda user: not self._may_receive(user))
            if refused:
                raise ValidationError(self.env._(
                    "Only active employees who may export from Odoo can get a list by email. That isn't so for: "
                    "%(names)s. An administrator can turn it on for them, under Allow export.",
                    names=', '.join(refused.mapped('name'))))

    @api.model
    def _may_receive(self, user):
        user = user.sudo()
        return user.active and user._is_internal() and user.has_group(EXPORT_GROUP)

    # ------------------------------------------------------------------
    # Schedule
    # ------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        schedules = super().create(vals_list)
        schedules._plan()
        return schedules

    def write(self, vals):
        res = super().write(vals)
        if vals.get('active') or not {'frequency', 'weekday', 'month_day', 'hour', 'user_id'}.isdisjoint(vals):
            self._plan()
        return res

    def _plan(self):
        """ Set the next moment, and ask Odoo to wake up for it. """
        now = fields.Datetime.now()
        for schedule in self:
            schedule.next_date = next_moment(
                now, schedule.frequency, int(schedule.weekday), schedule.month_day, int(schedule.hour),
                self._timezone(schedule.sudo().user_id))
        cron = self.env.ref('lists_by_email.cron_send', raise_if_not_found=False)
        moments = sorted(set(self.mapped('next_date')))
        if cron and moments:
            cron.sudo()._trigger(at=moments)

    @api.model
    def _timezone(self, user):
        try:
            return ZoneInfo(user.tz or 'UTC')
        except (KeyError, ValueError, OSError):
            return ZoneInfo('UTC')

    def _commit(self):
        """ Keep what is done, so that nothing goes out twice. """
        if not modules.module.current_test:
            self.env.cr.commit()

    @api.model
    def _cron_send(self):
        for schedule in self.search([('state', '=', 'running')]):
            # a restart or a time limit cut this one off before any email was kept
            schedule._finish([], [self.env._("Odoo stopped while the files were being made.")])
            self._commit()
        due = [('state', '=', 'ready'), ('next_date', '<=', fields.Datetime.now())]
        for _index in range(MAX_LISTS_PER_RUN):
            schedule = self.search(due, order='next_date, id', limit=1)
            if not schedule:
                return
            schedule._run()
            self._commit()
        if self.search_count(due, limit=1):
            self.env.ref('lists_by_email.cron_send')._trigger()

    def _run(self):
        """ Make the file of each person, and put the emails in Odoo's queue. """
        self.ensure_one()
        self._plan()
        self.state = 'running'
        self._commit()
        owner = self.user_id
        if not self._may_receive(owner):
            self._finish([], [self.env._("The owner is archived, or may no longer export from Odoo.")], stop=True)
            return
        if not self.filter_id:
            self._finish([], [self.env._("The saved filter was deleted.")], stop=True)
            return
        if not self.recipient_ids:
            # Odoo leaves archived people out of the field
            self._finish([], [self.env._("Nobody is left to send it to: they were all archived or deleted.")], stop=True)
            return
        done, problems = [], []
        for user in self.recipient_ids:
            if not self._may_receive(user):
                problems.append(self.env._("%(name)s may no longer export from Odoo.", name=user.name))
                continue
            try:
                with self.env.cr.savepoint():
                    self._send_to(user)
                done.append(user.name)
            except Exception as error:  # noqa: BLE001  one person's problem must not stop the others
                _logger.warning("Lists by Email: list %s failed for user %s", self.id, user.id, exc_info=True)
                self.env.invalidate_all()
                if user == owner and isinstance(error, (UserError, AccessError)):
                    problems.append(f'{user.name}: {error}')
                else:
                    # the details could tell the owner something about records they can't see
                    problems.append(self.env._("%(name)s: Odoo couldn't make this file.", name=user.name))
        self._finish(done, problems)

    def _finish(self, done, problems, stop=False):
        failures = 0 if done else self.failures + 1
        stop = stop or failures >= MAX_FAILURES
        lines = [self.env._("Prepared for: %(names)s", names=', '.join(done))] if done else []
        self.write({'state': 'stopped' if stop else 'ready', 'failures': failures})
        self.env['list.email.log'].create({
            'list_id': self.id,
            'state': 'failed' if problems else 'done',
            'note': '\n'.join(lines + problems),
        })
        self.env['list.email.log'].search([('list_id', '=', self.id)], offset=KEEP_HISTORY).unlink()
        if stop and self.user_id.active and self.user_id.email:
            self._queue_mail(self.user_id, 'lists_by_email.mail_stopped', {'problems': problems})

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------

    def action_send_me(self):
        """ Send the list to whoever presses the button, and nobody else. """
        self.ensure_one()
        self.check_access('read')
        user = self.env.user
        if not self._may_receive(user):
            raise UserError(self.env._("You need the right to export from Odoo for this."))
        if not self.sudo().filter_id:
            raise UserError(self.env._("Choose a saved filter first."))
        sent = self.sudo()._send_to(user)
        if sent:
            message = self.env._("Your copy is on its way to %(email)s.", email=user.email)
        else:
            message = self.env._("Nothing matches right now, so there is nothing to send.")
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success' if sent else 'info', 'message': message},
        }

    def action_leave(self):
        """ Let people take themselves off someone else's list. """
        self.ensure_one()
        self.check_access('read')
        schedule, user = self.sudo(), self.env.user
        if user in schedule.recipient_ids:
            # whoever may no longer get it goes too, or the check would stop this
            others = schedule.recipient_ids.filtered(lambda other: other != user and self._may_receive(other))
            if others:
                schedule.recipient_ids = others
            else:
                schedule.active = False
        return {'type': 'ir.actions.act_window_close'} if schedule.user_id == user else {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'views': [(False, 'list'), (False, 'form')],
            'target': 'main',
        }

    def action_restart(self):
        self.write({'state': 'ready', 'failures': 0})
        self._plan()

    # ------------------------------------------------------------------
    # The file
    # ------------------------------------------------------------------

    def _user_env(self, user):
        return self.env(user=user.id, su=False, context={
            'lang': user.lang, 'tz': user.tz, 'allowed_company_ids': user.company_ids.ids,
        })

    def _read_filter(self, user):
        """ Return the saved conditions, worked out for this person today. """
        user = user.sudo()
        saved = self.sudo().filter_id
        if saved.model_id not in self.env or self.env[saved.model_id]._transient:
            raise ValidationError(self.env._("The saved filter is for a kind of record that no longer exists."))
        try:
            return read_domain(
                saved.domain, {'uid': user.id, 'allowed_company_ids': user.company_ids.ids},
                fields.Datetime.now(), self._timezone(user))
        except FilterError as error:
            raise ValidationError(self.env._(
                "The saved filter has a condition that only works on the screen: %(condition)s",
                condition=error)) from error

    def _read_screen(self, user):
        """ Return the conditions, the context and the list view of the screen
        where the filter was saved. Odoo doesn't keep these in the filter:
        "Unpaid", saved in the customer invoices, doesn't mention customers. """
        user = user.sudo()
        saved = self.sudo().filter_id
        names = {'uid': user.id, 'allowed_company_ids': user.company_ids.ids}
        action, inside = saved.action_id, saved.embedded_action_id
        if inside:
            # a tab inside another record, like the tasks of one project
            action = inside.action_id
            names.update(active_id=saved.embedded_parent_res_id, active_ids=[saved.embedded_parent_res_id])
        elif not action:
            return [], {}, False
        problem = self.env._(
            "Only part of the records is shown on the screen where this filter was saved, and a schedule can't work "
            "out which part. Use a menu that shows the full list instead, and save the filter there.")
        if action.type != 'ir.actions.act_window':
            raise ValidationError(problem)
        action = self.env['ir.actions.act_window'].sudo().browse(action.id)
        if action.res_model != saved.model_id:
            return [], {}, False
        try:
            domain = read_domain(action.domain, names, fields.Datetime.now(), self._timezone(user))
        except FilterError as error:
            raise ValidationError(problem) from error
        try:
            context = dict(safe_eval(action.context or '{}', names))
        except Exception:  # noqa: BLE001  it only fine-tunes the columns
            _logger.info("Lists by Email: the context of action %s can't be read", action.id)
            context = {}
        context = {
            key: value for key, value in context.items()
            if key not in PERSONAL_KEYS and not key.startswith('search_default_')
        }
        view_id = next((view_id for view_id, kind in action.views if kind == 'list'), False)
        return domain, context, view_id

    def _read_order(self):
        try:
            terms = json.loads(self.sudo().filter_id.sort or '[]')
        except ValueError:
            return None
        return ', '.join(term for term in terms if isinstance(term, str)) or None

    def _make_table(self, user):
        """ Return ``(labels, rows, more, left_out)``, as this person would see
        them. ``more`` is true when some records were left out, and
        ``left_out`` names the columns that this person may not read. """
        env = self._user_env(user)
        domain, context, view_id = self._read_screen(user)
        Model = env[self.sudo().filter_id.model_id].with_context(**context)
        # the conditions of the screen go first, so that no filter can undo them
        records = Model.search(domain + self._read_filter(user), order=self._read_order(), limit=MAX_ROWS + 1)
        more = len(records) > MAX_ROWS
        records = records[:MAX_ROWS].with_context(import_compat=False)
        paths = [line.name for line in self.sudo().export_id.export_fields if line.name]
        joined, titles = set(), {}
        if not paths:
            titles = self._list_columns(Model, view_id)
            paths = list(titles)
            # one line for each record, with its tags in one cell
            joined = {path for path in paths if Model._fields[path].type in ('one2many', 'many2many')}
        left_out = []
        try:
            rows = self._read_rows(records, paths, joined)
        except AccessError:
            # a list can show the name of a record that its reader can't open,
            # like the plan of an account, but an export can't
            refused = [path for path in paths if not self._can_read(records, path, joined)]
            if len(refused) == len(paths):
                raise
            left_out = [titles.get(path) or self._label(Model, path) for path in refused]
            paths = [path for path in paths if path not in refused]
            rows = self._read_rows(records, paths, joined)
        if len(rows) > MAX_ROWS:
            # a template with order lines gives several lines for each order
            rows, more = rows[:MAX_ROWS], True
        return [titles.get(path) or self._label(Model, path) for path in paths], rows, more, left_out

    @api.model
    def _read_rows(self, records, paths, joined=()):
        if not records:
            return []
        plain = [path for path in paths if path not in joined]
        rows = records.export_data(plain)['datas'] if plain else [[] for _record in records]
        if not joined:
            return rows
        table = []
        for record, row in zip(records, rows):
            cells = dict(zip(plain, row))
            cells.update({path: ', '.join(record[path].mapped('display_name')) for path in paths if path in joined})
            table.append([cells[path] for path in paths])
        return table

    def _can_read(self, records, path, joined):
        try:
            with self.env.cr.savepoint(flush=False):
                self._read_rows(records, [path], joined)
        except AccessError:
            return False
        return True

    @api.model
    def _list_columns(self, Model, view_id=False):
        """ Return the columns that this list shows to this person, each with
        the title that the list gives it, if any. """
        arch = etree.fromstring(Model.get_view(view_id, 'list')['arch'])
        titles = {}
        for node in arch.iterchildren('field'):
            name = node.get('name')
            field = Model._fields.get(name)
            if (
                field and name not in titles
                and field.type not in SKIPPED_TYPES
                and node.get('widget') != 'handle'
                and node.get('optional') != 'hide'
                and not self._is_hidden(node.get('column_invisible'), Model.env.context)
            ):
                titles[name] = node.get('string')
        return titles or {'display_name': None}

    @api.model
    def _is_hidden(self, condition, context):
        if condition in (None, '', '0', 'False'):
            return False
        try:
            return bool(safe_eval(condition, {'context': dict(context)}))
        except Exception:  # noqa: BLE001  it needs something that only the screen has
            return True

    @api.model
    def _label(self, Model, path):
        """ Name a column like Odoo's own export does: "Customer/City". """
        labels = []
        for name in path.split('/'):
            name = name.partition('@')[0]
            field = Model._fields.get(name) if Model is not None else None
            if name == '.id' or (field and name == 'id'):
                labels.append(self.env._("ID") if name == '.id' else self.env._("External ID"))
                continue
            labels.append(field._description_string(Model.env) if field else name)
            Model = Model.env[field.comodel_name] if field and field.relational else None
        return '/'.join(labels)

    # ------------------------------------------------------------------
    # The email
    # ------------------------------------------------------------------

    def _send_to(self, user):
        """ Queue the email of one person. Return False when nothing matches. """
        self.ensure_one()
        user = user.sudo()
        if not user.email:
            raise UserError(self.env._("%(name)s has no email address in Odoo.", name=user.name))
        labels, rows, more, left_out = self._make_table(user)
        if not rows and not self.send_empty:
            return False
        filename = re.sub(r'[^\w .()-]+', '_', self.name).strip(' .')[:80] or 'list'
        self._queue_mail(user, 'lists_by_email.mail_list', {
            'count': len(rows), 'more': more, 'left_out': ', '.join(left_out), 'owner': self.user_id.name,
        }, (f'{filename}.xlsx', make_xlsx(labels, rows)) if rows else None)
        return True

    def _queue_mail(self, user, template, values, file=None):
        """ Put one email in Odoo's queue. It has no author, because an author
        may open the message, and with it someone else's file. """
        self = self.sudo()
        body = self.env['ir.qweb'].with_context(lang=user.lang)._render(template, {
            **values,
            'name': self.name,
            'link': f'{self.get_base_url()}/odoo/list.email/{self.id}',
        })
        mail = self.env['mail.mail'].create({
            'subject': self.name,
            'body_html': body,
            'author_id': False,
            'email_from': self.user_id.email_formatted or self.env.company.email_formatted,
            'recipient_ids': [(4, user.partner_id.id)],
            'auto_delete': True,
        })
        if file:
            # kept with the message, so that Odoo deletes both once it is sent
            mail.attachment_ids = self.env['ir.attachment'].create({
                'name': file[0],
                'raw': file[1],
                'res_model': 'mail.message',
                'res_id': mail.mail_message_id.id,
            })
        self.env.ref('mail.ir_cron_mail_scheduler_action')._trigger()
        return mail
