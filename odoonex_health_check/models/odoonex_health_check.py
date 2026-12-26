from datetime import timedelta

from babel.dates import format_timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.tools import str2bool
from odoo.tools.misc import babel_locale_parse, get_lang

LEVELS = [
    ('good', 'Good'),
    ('unknown', 'Not known'),
    ('attention', 'Needs attention'),
    ('problem', 'Problem'),
]
# The last level found in this list decides the overall result.
SEVERITY = [level for level, _label in LEVELS]

DEFAULTS = {
    'job_late_minutes': 60,
    'mail_stuck_minutes': 120,
    'backup_max_age_hours': 26,
}
MAIL_FAILURE_DAYS = 7
# Failures that are about one recipient. Any other one may stop all mail. Odoo
# leaves the failure type empty when it can't reach the mail server.
RECIPIENT_FAILURES = {
    'mail_email_invalid', 'mail_email_missing', 'mail_bl', 'mail_optout', 'mail_dup',
}


class OdoonexHealthCheck(models.TransientModel):
    """The health screen.

    Everything is worked out when the screen is opened. Nothing depends on a
    scheduled job, because the screen has to work when those have stopped.
    """
    _name = 'odoonex.health.check'
    _description = 'Server Health Check'

    checked_at = fields.Datetime(string='Checked', compute='_compute_health')
    overall_level = fields.Selection(LEVELS, string='Overall', compute='_compute_health')
    neutralized = fields.Boolean(compute='_compute_health')

    job_level = fields.Selection(LEVELS, string='Scheduled Jobs', compute='_compute_health')
    job_message = fields.Text(compute='_compute_health')
    late_job_ids = fields.Many2many('ir.cron', string='Late Jobs', compute='_compute_health')
    failing_job_ids = fields.Many2many('ir.cron', string='Failing Jobs', compute='_compute_health')

    mail_level = fields.Selection(LEVELS, string='Outgoing Mail', compute='_compute_health')
    mail_message = fields.Text(compute='_compute_health')

    backup_level = fields.Selection(LEVELS, string='Backups', compute='_compute_health')
    backup_message = fields.Text(compute='_compute_health')
    last_good_backup = fields.Datetime(string='Last Good Backup', compute='_compute_health')

    # Not an @api.model method: the button on the screen passes its record along.
    def action_open(self):
        """Open a fresh check. The menu and the Check Again button use this."""
        self._check_is_admin()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Server Health Check"),
            'res_model': self._name,
            'res_id': self.create({}).id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'main',
        }

    @api.model
    def _check_is_admin(self):
        if not self.env.is_system():
            raise AccessError(self.env._("Only administrators can see the server health check."))

    @api.depends_context('uid', 'lang')
    def _compute_health(self):
        # The access rights already keep others out. This says it once more, and
        # everything below is read with the administrator's own rights.
        self._check_is_admin()
        now = fields.Datetime.now()
        values = {
            'checked_at': now,
            'neutralized': self._is_neutralized(),
            **self._check_jobs(now),
            **self._check_mail(now),
            **self._check_backup(now),
        }
        values['overall_level'] = max(
            (values['job_level'], values['mail_level'], values['backup_level']),
            key=SEVERITY.index)
        for check in self:
            check.update(values)

    # ------------------------------------------------------------------
    # Settings and wording
    # ------------------------------------------------------------------

    @api.model
    def _get_parameter(self, key):
        return self.env['ir.config_parameter'].search([('key', '=', key)], limit=1).value

    @api.model
    def _get_limit(self, name):
        """Read one of our limits, and use its default if it isn't a positive number."""
        try:
            value = int(self._get_parameter(f'odoonex_health_check.{name}') or 0)
        except ValueError:
            value = 0
        return value if 0 < value < 1_000_000 else DEFAULTS[name]

    @api.model
    def _is_neutralized(self):
        return str2bool(self._get_parameter('database.is_neutralized') or '', False)

    @api.model
    def _format_age(self, delta):
        locale = babel_locale_parse(get_lang(self.env).code)
        return format_timedelta(delta, threshold=1.5, locale=locale)

    @api.model
    def _format_size(self, size):
        units = ['bytes', 'KB', 'MB', 'GB', 'TB']
        while size >= 1024 and len(units) > 1:
            size /= 1024
            units.pop(0)
        return f'{size:.0f} {units[0]}' if units[0] == 'bytes' else f'{size:.1f} {units[0]}'

    # ------------------------------------------------------------------
    # Scheduled jobs
    # ------------------------------------------------------------------

    @api.model
    def _check_jobs(self, now):
        limit = now - timedelta(minutes=self._get_limit('job_late_minutes'))
        active_jobs = self.env['ir.cron'].search([('active', '=', True)])
        triggered_jobs = self.env['ir.cron.trigger'].search([('call_at', '<=', limit)]).cron_id
        late = active_jobs.filtered(
            lambda job: job.nextcall <= limit or job in triggered_jobs).sorted('nextcall')
        failing = active_jobs.filtered('failure_count')
        unfinished = self._get_unfinished_jobs(late)
        last_run = max((job.lastcall for job in active_jobs if job.lastcall), default=None)

        level, lines = 'good', []
        if late:
            level = 'attention' if late == unfinished else 'problem'
            lines.append(self.env._(
                "Late: %(count)s of %(total)s scheduled jobs.",
                count=len(late), total=len(active_jobs)))
            if unfinished:
                lines.append(self.env._(
                    "Started but not finished: %s of the late jobs. Either the run still goes on, or "
                    "something cut it off, like a time limit or a restart.", len(unfinished)))
            elif not last_run:
                lines.append(self.env._(
                    "No scheduled job has ever run here. Check that Odoo's scheduler is on: "
                    "max_cron_threads must not be 0 in the server's configuration file."))
            elif last_run <= limit:
                lines.append(self.env._(
                    "No scheduled job has run for %s. Odoo's scheduler may have stopped.",
                    self._format_age(now - last_run)))
            if self.env['ir.module.module'].search_count(
                [('state', 'in', ('to install', 'to upgrade', 'to remove'))], limit=1,
            ):
                lines.append(self.env._(
                    "An app is waiting to be installed, upgraded or removed. "
                    "Odoo holds back all scheduled jobs until that is done."))
        if failing:
            level = max(level, 'attention', key=SEVERITY.index)
            lines.append(self.env._(
                "Failed on the last run: %s. The server log has the error.", len(failing)))
        if not lines:
            if last_run:
                lines.append(self.env._(
                    "Every scheduled job is on time (%(count)s in total). The last run was %(age)s ago.",
                    count=len(active_jobs), age=self._format_age(now - last_run)))
            else:
                level = 'unknown'
                lines.append(self.env._("No scheduled job has run yet, so there is nothing to judge."))

        # Odoo switches a job off after a week of failures and clears its
        # failure count, so this is the only trace that is left of it.
        switched_off = self.env['ir.cron'].search_count(
            [('active', '=', False), ('lastcall', '!=', False)])
        if switched_off:
            lines.append(self.env._(
                "Switched off after running before: %s. Odoo does that by itself after a week of "
                "failures, but a person or an app may have done it on purpose.",
                switched_off))
        return {
            'job_level': level,
            'job_message': '\n'.join(lines),
            'late_job_ids': late,
            'failing_job_ids': failing,
        }

    @api.model
    def _get_unfinished_jobs(self, jobs):
        """Return the jobs whose last run started and never reported its end.

        Odoo sets this counter when a run starts and resets it when it ends.
        """
        unfinished = self.env['ir.cron']
        for job in jobs:
            last_run = self.env['ir.cron.progress'].search(
                [('cron_id', '=', job.id)], order='id desc', limit=1)
            if last_run.timed_out_counter:
                unfinished += job
        return unfinished

    # ------------------------------------------------------------------
    # Outgoing mail
    # ------------------------------------------------------------------

    @api.model
    def _check_mail(self, now):
        """Count mail by state. Never read a subject, an address or a body here.

        Odoo's own failure text can hold addresses, so it stays out as well.
        """
        mails = self.env['mail.mail']
        limit = now - timedelta(minutes=self._get_limit('mail_stuck_minutes'))
        stuck_domain = [
            ('state', '=', 'outgoing'),
            ('create_date', '<=', limit),
            '|', ('scheduled_date', '=', False), ('scheduled_date', '<=', limit),
        ]
        stuck_count = mails.search_count(stuck_domain)
        failures = dict(mails._read_group(
            [
                ('state', '=', 'exception'),
                ('write_date', '>=', now - timedelta(days=MAIL_FAILURE_DAYS)),
            ],
            ['failure_type'], ['__count']))

        level, lines = 'good', []
        if stuck_count:
            level = 'problem'
            oldest = mails.search(
                stuck_domain + [('scheduled_date', '=', False)], order='create_date', limit=1)
            oldest += mails.search(
                stuck_domain + [('scheduled_date', '!=', False)], order='scheduled_date', limit=1)
            due = min(max(mail.create_date, mail.scheduled_date or mail.create_date) for mail in oldest)
            lines.append(self.env._(
                "Stuck in the queue: %(count)s. The oldest has waited for %(age)s.",
                count=stuck_count, age=self._format_age(now - due)))
        if failures:
            if failures.keys() - RECIPIENT_FAILURES:
                level = 'problem'
            else:
                level = max(level, 'attention', key=SEVERITY.index)
            lines.append(self.env._(
                "Failed in the last %(days)s days: %(count)s",
                count=sum(failures.values()), days=MAIL_FAILURE_DAYS))
            labels = dict(mails._fields['failure_type']._description_selection(self.env))
            for failure_type, count in sorted(failures.items(), key=lambda item: -item[1]):
                label = labels.get(failure_type) or self.env._(
                    "Not sorted by Odoo, often a failed connection to the mail server")
                lines.append(f"- {label}: {count}")
        if not lines:
            lines.append(self.env._(
                "No email is stuck, and none failed in the last %s days.", MAIL_FAILURE_DAYS))
        if not self.env['ir.mail_server'].search_count([], limit=1):
            lines.append(self.env._(
                "No outgoing mail server is set up in Odoo, so it uses the one "
                "in the server's configuration file."))
        return {'mail_level': level, 'mail_message': '\n'.join(lines)}

    # ------------------------------------------------------------------
    # Backups
    # ------------------------------------------------------------------

    @api.model
    def _check_backup(self, now):
        """Judge the backups by what the backup script reported, and only by that."""
        latest, good = self.env['odoonex.backup.report']._get_reports(now)
        max_age = timedelta(hours=self._get_limit('backup_max_age_hours'))
        level, lines = 'good', []

        if not latest:
            level = 'unknown'
            lines.append(self.env._(
                "No backup has reported in for this database, so nobody can tell from here "
                "whether you have one. The readme shows what to add to your backup script."))
            if self.env['odoonex.backup.report'].search_count([], limit=1):
                lines.append(self.env._(
                    "There are reports here with another database's name or a date in the future. "
                    "They don't count."))
        elif latest != good:
            level = 'problem'
            age = self._format_age(now - latest.taken_at)
            if latest.status == 'failed':
                lines.append(self.env._("The last backup failed, %s ago.", age))
            else:
                lines.append(self.env._(
                    "The last backup, %s ago, reported success with an empty database file. "
                    "It doesn't count as a backup.", age))
            if not good:
                lines.append(self.env._("No good backup has reported in yet."))

        if good:
            age = now - good.taken_at
            if age > max_age:
                level = 'problem'
                lines.append(self.env._(
                    "The last good backup is %(age)s old. You expect one at least every %(hours)s hours.",
                    age=self._format_age(age), hours=int(max_age.total_seconds() // 3600)))
            else:
                lines.append(self.env._(
                    "The last good backup is %s old.", self._format_age(age)))
            if good.files_bytes:
                lines.append(self.env._(
                    "It holds the database (%(database)s) and the attachments (%(files)s).",
                    database=self._format_size(good.database_bytes),
                    files=self._format_size(good.files_bytes)))
            elif self.env['ir.attachment']._storage() == 'db':
                lines.append(self.env._(
                    "It holds the database (%s), which includes the attachments.",
                    self._format_size(good.database_bytes)))
            else:
                level = max(level, 'attention', key=SEVERITY.index)
                lines.append(self.env._(
                    "It holds the database (%s) but not the attachments, so a restore "
                    "would lose every uploaded file.", self._format_size(good.database_bytes)))
            lines.append(self.env._(
                "This is what your backup script reported. Only a test restore proves that a backup works."))
        return {
            'backup_level': level,
            'backup_message': '\n'.join(lines),
            'last_good_backup': good.taken_at,
        }
