from datetime import timedelta

from odoo import api, fields, models
from odoo.tools import config

from .odoonex_health_audit import CheckSkipped

MAIL_FAILURE_DAYS = 7
# Failures that are about one recipient. Any other one may stop all mail. Odoo
# leaves the failure type empty when it can't reach the mail server.
RECIPIENT_FAILURES = {
    'mail_email_invalid', 'mail_email_missing', 'mail_bl', 'mail_optout', 'mail_dup',
}


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('jobs_late', 'operations', self.env._("Scheduled jobs that are late")),
            ('jobs_failing', 'operations', self.env._("Scheduled jobs that fail")),
            ('jobs_off', 'operations', self.env._("Scheduled jobs that went off")),
            ('mail_stuck', 'operations', self.env._("Emails stuck in the queue")),
            ('mail_failed', 'operations', self.env._("Emails that failed")),
            ('mail_server', 'operations', self.env._("Outgoing mail server")),
            ('mail_incoming', 'operations', self.env._("Incoming mail")),
            ('backups', 'operations', self.env._("Backups")),
        ]

    # ------------------------------------------------------------------
    # Scheduled jobs
    # ------------------------------------------------------------------

    @api.model
    def _get_essential_jobs(self):
        """Jobs that Odoo itself depends on, and what stops without them."""
        jobs = {
            'base.autovacuum_job': self.env._(
                "This is Odoo's daily cleanup. Without it, old sessions, temporary records and files that "
                "nobody uses pile up, and the database keeps growing."),
            'mail.ir_cron_mail_scheduler_action': self.env._(
                "This job sends the emails that wait in the queue. Without it they never leave."),
            'mail.ir_cron_mail_gateway_action': self.env._(
                "This job fetches incoming mail. Without it, answers from customers don't reach Odoo."),
        }
        found = {}
        for xml_id, consequence in jobs.items():
            job = self.env.ref(xml_id, raise_if_not_found=False)
            if job:
                found[job.id] = consequence
        return found

    @api.model
    def _check_jobs_late(self):
        self._skip_when_neutralized()
        now = fields.Datetime.now()
        limit = now - timedelta(minutes=self._get_limit('job_late_minutes'))
        active = self.env['ir.cron'].search([('active', '=', True)])
        triggered = self.env['ir.cron.trigger'].search([('call_at', '<=', limit)]).cron_id
        late = active.filtered(
            lambda job: job.nextcall <= limit or job in triggered).sorted('nextcall')
        if not late:
            return []
        unfinished, backlog, last_sign = self._get_job_progress(late, limit)
        last_run = max((job.lastcall for job in active if job.lastcall), default=None)
        if last_sign:
            last_run = max(last_run or last_sign, last_sign)
        stopped = not unfinished and (not last_run or last_run <= limit)
        if stopped:
            title = self.env._(
                "No scheduled job has run for %s", self._format_age(now - last_run)) if last_run \
                else self.env._("No scheduled job has ever run here")
            advice = self.env._(
                "Odoo's scheduler has stopped or was never on. Check that max_cron_threads isn't 0 in Odoo's "
                "configuration file, that Odoo runs all the time, and that no app waits to be installed or "
                "updated.")
        elif len(backlog) == len(late):
            title = self.env._("%s scheduled jobs are working through a backlog", len(late)) if len(late) > 1 \
                else self.env._("The scheduled job %s is working through a backlog", late.cron_name)
            advice = self.env._(
                "Nothing is broken. Scan again in an hour. If the number of open records doesn't go down, the "
                "job gets more work than it can do.")
        else:
            title = self.env._("%s scheduled jobs are late", len(late)) if len(late) > 1 \
                else self.env._("The scheduled job %s is late", late.cron_name)
            advice = self.env._(
                "If a job started and didn't finish, it either still runs or was cut off by a time limit or a "
                "restart. If one long job holds up the others, raise max_cron_threads in Odoo's configuration "
                "file, or move it to the night.")

        def describe(job):
            if job in backlog:
                return self.env._("Working, %s records open", f'{backlog[job]:,}')
            return self.env._("Started, not finished") if job in unfinished else self.env._("Waiting")

        harmless = all(job in unfinished or job in backlog for job in late)
        return [self._finding(
            'jobs', 'critical' if stopped else 'medium' if harmless else 'high', title,
            self.env._(
                "Scheduled jobs send mail, fetch rates, renew subscriptions and clean up. Nobody gets an "
                "error when they don't run. Things just stop happening."),
            advice,
            columns=[
                self.env._("Job"), self.env._("Late by"), self.env._("Last finished"), self.env._("Now")],
            rows=[[job.cron_name, now - job.nextcall if job.nextcall <= now else self.env._("Extra run"),
                   now - job.lastcall if job.lastcall else self.env._("Never"), describe(job)]
                  for job in late],
            records=late,
        )]

    @api.model
    def _get_job_progress(self, jobs, limit):
        """Tell the jobs that are busy from the ones that nobody started.

        Return the jobs whose last run began and never reported its end, a
        dictionary with the open records of the jobs that work through a
        backlog, and the last time that any of them gave a sign of life.

        Odoo sets a counter when a run starts and clears it at the end. A job
        that stops partway to let others run keeps its old due time, so it looks
        late although it is working. It writes down how much is left.
        """
        unfinished, backlog, last_sign = self.env['ir.cron'], {}, None
        for job in jobs:
            last_run = self.env['ir.cron.progress'].search(
                [('cron_id', '=', job.id)], order='id desc', limit=1)
            if not last_run:
                continue
            if last_run.timed_out_counter:
                unfinished += job
            elif last_run.remaining > 0 and last_run.done > 0 and last_run.create_date > limit:
                backlog[job] = last_run.remaining
            last_sign = max(last_sign or last_run.create_date, last_run.create_date)
        return unfinished, backlog, last_sign

    @api.model
    def _check_jobs_failing(self):
        self._skip_when_neutralized()
        now = fields.Datetime.now()
        findings = []
        essential = self._get_essential_jobs()
        for job in self.env['ir.cron'].search([('active', '=', True), ('failure_count', '>', 0)]):
            since = now - (job.first_failure_date or job.lastcall or now)
            findings.append(self._finding(
                job.id, 'high' if job.failure_count >= 3 or job.id in essential else 'medium',
                self.env._("The scheduled job %s fails", job.cron_name),
                essential.get(job.id) or self.env._(
                    "It has not done its work since then. After a week of failures Odoo switches the job off "
                    "for good, and shows that nowhere."),
                self.env._(
                    "Search Odoo's server log for the name of the job. The error is right below it. When it is "
                    "solved, open the job and choose Run Manually."),
                columns=[
                    self.env._("Failures in a row"), self.env._("Failing for"), self.env._("Next try")],
                rows=[[job.failure_count, since, fields.Datetime.to_string(job.nextcall)]],
                records=job,
            ))
        return findings

    @api.model
    def _check_jobs_off(self):
        """Find jobs that are off and shouldn't be.

        Odoo clears the failures of a job when it switches it off, so the job
        itself doesn't tell. The findings of earlier scans do.
        """
        self._skip_when_neutralized()
        jobs = self.env['ir.cron'].search([('active', '=', False), ('lastcall', '!=', False)])
        essential = self._get_essential_jobs()
        jobs |= self.env['ir.cron'].with_context(active_test=False).search(
            [('id', 'in', list(essential)), ('active', '=', False)])
        failed_before = {
            int(finding.key) for finding in self.env['odoonex.health.finding'].search(
                [('code', '=', 'jobs_failing')])
        }
        # Odoo itself puts this job off and on, depending on whether there are incoming servers.
        gateway = self.env.ref('mail.ir_cron_mail_gateway_action', raise_if_not_found=False)
        servers = self.env['fetchmail.server'].search_count(
            [('state', '=', 'done'), ('server_type', '!=', 'local')], limit=1)
        if gateway and not servers:
            jobs -= gateway
        findings, others = [], self.env['ir.cron']
        for job in jobs:
            if job.id not in essential and job.id not in failed_before:
                others += job
                continue
            findings.append(self._finding(
                job.id, 'high',
                self.env._("The scheduled job %s is off", job.cron_name),
                essential.get(job.id) or self.env._(
                    "It failed in an earlier scan, so Odoo most likely switched it off after a week of "
                    "failures. It doesn't tell anybody when it does that."),
                self.env._(
                    "Find the error in Odoo's server log first, or it goes off again. Then turn the job on."),
                columns=[self.env._("Last attempt")], rows=[[job.lastcall]], records=job,
                fix=self._get_turn_on_fix(job),
            ))
        if others:
            findings.append(self._finding(
                'others', 'low',
                self.env._("%s jobs ran before and are off now", len(others)) if len(others) > 1
                else self.env._("The job %s ran before and is off now", others.cron_name),
                self.env._(
                    "Odoo switches a job off after a week of failures, without telling anybody. A person or an "
                    "app may also have done it on purpose. Odoo doesn't record which of the two it was."),
                self.env._(
                    "Go through the list once. Turn on what you need, and ignore this finding with a note for "
                    "the rest."),
                columns=[self.env._("Job"), self.env._("Last attempt")],
                rows=[[job.cron_name, job.lastcall] for job in others], records=others,
            ))
        return findings

    @api.model
    def _get_turn_on_fix(self, job):
        return (
            self.env._("Turn On This Job"),
            self.env._(
                "%s runs again on its schedule. Its next run starts within a few minutes, because it is overdue, "
                "and does whatever the job normally does.", job.cron_name),
            {'job_id': job.id},
        )

    @api.model
    def _fix_jobs_off(self, finding, values):
        job = self.env['ir.cron'].browse(values.get('job_id')).exists()
        job.write({'active': True, 'failure_count': 0, 'first_failure_date': False})
        return self.env._("The job is on")

    # ------------------------------------------------------------------
    # Mail. Never read a subject, an address or a body here. Odoo's own failure
    # text can hold addresses, so it stays out as well.
    # ------------------------------------------------------------------

    @api.model
    def _check_mail_stuck(self):
        self._skip_when_neutralized()
        now = fields.Datetime.now()
        limit = now - timedelta(minutes=self._get_limit('mail_stuck_minutes'))
        mails = self.env['mail.mail'].search([
            ('state', '=', 'outgoing'), ('create_date', '<=', limit),
            '|', ('scheduled_date', '=', False), ('scheduled_date', '<=', limit),
        ])
        if not mails:
            return []
        oldest = min(max(mail.create_date, mail.scheduled_date or mail.create_date) for mail in mails)
        return [self._finding(
            'queue', 'high',
            self.env._("%s emails are stuck in the queue", len(mails)) if len(mails) > 1
            else self.env._("An email is stuck in the queue"),
            self.env._(
                "The people who sent them think that they are on their way. The oldest has waited for %s.",
                self._format_age(now - oldest)),
            self.env._(
                "Check whether the scheduled jobs run, because one of them empties this queue. If they do, "
                "start the job now with the button."),
            columns=[self.env._("Waiting"), self.env._("Oldest")],
            rows=[[len(mails), now - oldest]], records=mails,
            fix=(
                self.env._("Send Them Now"),
                self.env._(
                    "Odoo's mail job starts within a minute and really sends these emails (%s) to the people they "
                    "are addressed to. Old ones may no longer make sense, so look at the list first.", len(mails)),
                {}),
        )]

    @api.model
    def _fix_mail_stuck(self, finding, values):
        self.env.ref('mail.ir_cron_mail_scheduler_action')._trigger()
        return self.env._("The mail job starts within a minute. Scan again after that")

    @api.model
    def _get_failed_mail_domain(self):
        return [
            ('state', '=', 'exception'),
            ('write_date', '>=', fields.Datetime.now() - timedelta(days=MAIL_FAILURE_DAYS)),
        ]

    @api.model
    def _check_mail_failed(self):
        self._skip_when_neutralized()
        mails = self.env['mail.mail'].search(self._get_failed_mail_domain())
        if not mails:
            return []
        labels = dict(mails._fields['failure_type']._description_selection(self.env))
        by_type = mails.grouped('failure_type')
        retry = mails.filtered(lambda mail: mail.failure_type not in RECIPIENT_FAILURES)
        return [self._finding(
            'mails', 'high' if retry else 'medium',
            self.env._("%(count)s emails failed in the last %(days)s days",
                       count=len(mails), days=MAIL_FAILURE_DAYS) if len(mails) > 1
            else self.env._("An email failed in the last %s days", MAIL_FAILURE_DAYS),
            self.env._(
                "The people who sent them may not know. Failures of the mail server usually hit every email, "
                "also invoices and password links.") if retry
            else self.env._("The people who sent them may not know that these addresses don't work."),
            self.env._(
                "Open Settings > Technical > Outgoing Mail Servers and test the connection. When it works, "
                "send them again with the button.") if retry
            else self.env._("Open the list and correct the addresses on the contacts."),
            columns=[self.env._("Reason"), self.env._("Emails")],
            rows=sorted((
                [labels.get(kind) or self.env._("No reason given, often a failed connection"), len(some)]
                for kind, some in by_type.items()), key=lambda row: -row[1]),
            records=mails,
            fix=(
                self.env._("Send Them Again"),
                self.env._(
                    "Emails that go back into the queue: %s. Odoo's mail job really sends them within a minute. "
                    "Emails with a wrong address are left out. Fix the mail server first, or they fail again.",
                    len(retry)),
                {}) if retry else None,
        )]

    @api.model
    def _fix_mail_failed(self, finding, values):
        mails = self.env['mail.mail'].search(
            self._get_failed_mail_domain()).filtered(
                lambda mail: mail.failure_type not in RECIPIENT_FAILURES)
        count = len(mails)
        mails.mark_outgoing()
        self.env.ref('mail.ir_cron_mail_scheduler_action')._trigger()
        return self.env._("Emails in the queue again: %s", count)

    @api.model
    def _check_mail_server(self):
        self._skip_when_neutralized()
        if self.env['ir.mail_server'].search_count([], limit=1):
            return []
        if (config['smtp_server'] or 'localhost') not in ('localhost', '127.0.0.1', '::1'):
            return []
        return [self._finding(
            'none', 'medium',
            self.env._("Odoo has no outgoing mail server"),
            self.env._(
                "It tries to hand every email to a mail program on its own server. Most servers have none, so "
                "nothing arrives. If there is one, its mail often ends up as spam."),
            self.env._(
                "Open Settings > Technical > Outgoing Mail Servers, add the server of your mail provider and "
                "test it. If this server really has its own mail program, ignore this finding."),
        )]

    @api.model
    def _check_mail_incoming(self):
        self._skip_when_neutralized()
        now = fields.Datetime.now()
        servers = self.env['fetchmail.server'].search(
            [('state', '=', 'done'), ('server_type', '!=', 'local')])
        if not servers:
            raise CheckSkipped(self.env._("Odoo doesn't fetch mail from a mailbox here."))
        quiet = servers.filtered(lambda server: not server.date or server.date < now - timedelta(days=1))
        if not quiet:
            return []
        return [self._finding(
            'servers', 'high',
            self.env._("%s mailboxes were not read for more than a day", len(quiet)) if len(quiet) > 1
            else self.env._("The mailbox %s was not read for more than a day", quiet.name),
            self.env._(
                "Answers from customers and new requests by mail stay in the mailbox, and nobody in Odoo sees "
                "them."),
            self.env._(
                "Open the mailbox under Settings > Technical > Incoming Mail Servers and test it. A changed or "
                "expired password is the usual reason."),
            columns=[self.env._("Mailbox"), self.env._("Last read")],
            rows=[[server.name, now - server.date if server.date else self.env._("Never")] for server in quiet],
            records=quiet,
        )]

    # ------------------------------------------------------------------
    # Backups
    # ------------------------------------------------------------------

    @api.model
    def _check_backups(self):
        """Judge the backups by what the backup script reported, and only by that."""
        self._skip_when_neutralized()
        now = fields.Datetime.now()
        reports = self.env['odoonex.backup.report']
        latest, good = reports._get_reports(now)
        hours = self._get_limit('backup_max_age_hours')
        restore = self.env._("Only a test restore proves that a backup works. Do one a few times a year.")
        if not latest:
            strange = reports.search_count([], limit=1)
            return [self._finding(
                'unknown', 'medium',
                self.env._("Nobody knows whether this database has a backup"),
                self.env._(
                    "Odoo can't see backups that are made outside of it, and no backup script has reported "
                    "here. If the backups stopped a month ago, you would find out on the day you need one."),
                self.env._(
                    "There are reports here with another database's name or a date in the future, and they "
                    "don't count. Check the script.") if strange
                else self.env._(
                    "Let your backup script report each run. It is one line of SQL, and the app's readme has "
                    "an example script. If something else watches your backups, ignore this finding."),
            )]
        rows = [
            [self.env._("Last report"), now - latest.taken_at, self.env._("Worked") if latest.status == 'ok'
             else self.env._("Failed"), self._format_size(latest.database_bytes),
             self._format_size(latest.files_bytes)]]
        if good and good != latest:
            rows.append([self.env._("Last good one"), now - good.taken_at, self.env._("Worked"),
                         self._format_size(good.database_bytes), self._format_size(good.files_bytes)])
        columns = [self.env._("Backup"), self.env._("Age"), self.env._("Result"),
                   self.env._("Database"), self.env._("Attachments")]
        lose = self.env._("If the server broke now, you would lose everything since the last good backup.")
        findings = []
        if latest != good:
            findings.append(self._finding(
                'failed', 'critical' if not good or now - good.taken_at > timedelta(hours=hours) else 'high',
                self.env._("The last backup failed") if latest.status == 'failed'
                else self.env._("The last backup reported success with an empty file"),
                lose if good else self.env._("No good backup has ever reported here."),
                self.env._("Look at the output of the backup script on the server. A full disk and a changed "
                           "database password are the usual reasons."),
                columns=columns, rows=rows))
        elif now - good.taken_at > timedelta(hours=hours):
            findings.append(self._finding(
                'old', 'critical',
                self.env._("The last good backup is %s old", self._format_age(now - good.taken_at)),
                f"{lose} " + self.env._("You expect one at least every %s hours.", hours),
                self.env._("Check that the backup script still runs. If you make backups less often on purpose, "
                           "change the limit in the settings of this app."),
                columns=columns, rows=rows))
        if good and not good.files_bytes and self.env['ir.attachment']._storage() != 'db':
            findings.append(self._finding(
                'attachments', 'high',
                self.env._("Your backups don't hold the attachments"),
                self.env._("A restore would bring back the records, but lose every uploaded file and scanned "
                           "document."),
                self.env._("Add Odoo's attachments folder to the backup script. The example script in the "
                           "app's readme does that.") + f" {restore}",
                columns=columns, rows=rows, command=self.env['ir.attachment']._filestore()))
        return findings
