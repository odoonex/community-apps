from datetime import timedelta

from odoo.tests import tagged

from .common import SECRET, HealthCase


@tagged('post_install', '-at_install')
class TestAuditOperations(HealthCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Start from an empty server: one job on time and no mail.
        cls.env['ir.cron.trigger'].search([]).unlink()
        cls.env['ir.cron.progress'].search([]).unlink()
        cls.env['ir.cron'].with_context(active_test=False).search([]).write(
            {'active': False, 'lastcall': False, 'failure_count': 0})
        cls.essential = cls.env.ref('base.autovacuum_job') | cls.env.ref('mail.ir_cron_mail_scheduler_action')
        cls.essential.write({'active': True, 'nextcall': cls.now + timedelta(hours=5)})
        cls.env['mail.mail'].search([]).unlink()
        cls.job = cls.make_job('On time', due_minutes=-30, lastcall=cls.ago(minutes=5))

    def make_mail(self, state, minutes_ago, failure_type=False, scheduled_date=False):
        mail = self.env['mail.mail'].create({
            'subject': SECRET,
            'body_html': SECRET,
            'email_to': f'{SECRET}@example.com',
            'state': state,
            'failure_type': failure_type,
            'failure_reason': SECRET,
            'scheduled_date': scheduled_date,
        })
        self.env.flush_all()
        date = self.ago(minutes=minutes_ago)
        self.env.cr.execute(
            "UPDATE mail_mail SET create_date = %s, write_date = %s WHERE id = %s",
            [date, date, mail.id])
        self.env.invalidate_all()
        return mail

    def progress(self, job, minutes_ago=5, **values):
        progress = self.env['ir.cron.progress'].create({'cron_id': job.id, **values})
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE ir_cron_progress SET create_date = %s WHERE id = %s",
            [self.ago(minutes=minutes_ago), progress.id])
        self.env.invalidate_all()
        return progress

    # Late jobs

    def test_jobs_on_time(self):
        self.make_job('A little late', due_minutes=59)
        self.assertFalse(self.check('jobs_late'))

    def test_late_job(self):
        late = self.make_job('Late', due_minutes=61)
        finding = self.check('jobs_late')['jobs']
        self.assertEqual(finding['severity'], 'high')
        self.assertEqual(finding['title'], "The scheduled job Late is late")
        self.assertEqual(finding['target_ids'], late.ids)

    def test_late_trigger(self):
        """Odoo can also ask for a run outside of a job's own schedule."""
        self.env['ir.cron.trigger'].create({'cron_id': self.job.id, 'call_at': self.ago(hours=2)})
        self.assertEqual(self.check('jobs_late')['jobs']['target_ids'], self.job.ids)

    def test_stopped_scheduler(self):
        self.job.write({'nextcall': self.ago(hours=4), 'lastcall': self.ago(hours=5)})
        finding = self.check('jobs_late')['jobs']
        self.assertEqual(finding['severity'], 'critical')
        self.assertEqual(finding['title'], "No scheduled job has run for 5 hours")

    def test_scheduler_that_never_ran(self):
        self.job.write({'nextcall': self.ago(hours=4), 'lastcall': False})
        self.assertEqual(self.check('jobs_late')['jobs']['title'], "No scheduled job has ever run here")

    def test_job_that_started_and_did_not_finish(self):
        self.progress(self.make_job('Long', due_minutes=90), timed_out_counter=1)
        finding = self.check('jobs_late')['jobs']
        self.assertEqual(finding['severity'], 'medium')
        self.assertIn("Started, not finished", self.rows(finding)[0])

    def test_job_with_a_backlog_is_not_broken(self):
        """A job that stops partway keeps its old due time, but it is working."""
        job = self.make_job('Import', due_minutes=300, lastcall=self.ago(hours=6))
        self.progress(job, done=100, remaining=1500)
        finding = self.check('jobs_late')['jobs']
        self.assertEqual(finding['severity'], 'medium')
        self.assertEqual(finding['title'], "The scheduled job Import is working through a backlog")
        self.assertIn("Working, 1,500 records open", self.rows(finding)[0])

    def test_backlog_is_the_only_work_going_on(self):
        self.job.write({'nextcall': self.ago(hours=4), 'lastcall': self.ago(hours=5)})
        self.progress(self.job, done=100, remaining=1500)
        self.assertEqual(self.check('jobs_late')['jobs']['severity'], 'medium')

    def test_old_backlog_is_no_excuse(self):
        job = self.make_job('Import', due_minutes=300)
        self.progress(job, minutes_ago=200, done=100, remaining=1500)
        self.assertEqual(self.check('jobs_late')['jobs']['severity'], 'high')
        self.make_job('Other', due_minutes=90)
        self.progress(job, done=100, remaining=1500)
        self.assertEqual(self.check('jobs_late')['jobs']['title'], "2 scheduled jobs are late")

    # Failing jobs, and jobs that went off

    def test_failing_job(self):
        self.job.write({'failure_count': 1, 'first_failure_date': self.ago(hours=2)})
        self.assertEqual(self.check('jobs_failing')[str(self.job.id)]['severity'], 'medium')
        self.job.failure_count = 3
        self.assertEqual(self.check('jobs_failing')[str(self.job.id)]['severity'], 'high')

    def test_job_that_odoo_switched_off_after_failing(self):
        """Odoo clears the failures of the job then. The earlier finding remembers them."""
        self.job.write({'failure_count': 4, 'first_failure_date': self.ago(days=6)})
        self.save('jobs_failing', 'jobs_off')
        self.assertFalse(self.finding('jobs_off'))
        self.job.write({'active': False, 'failure_count': 0, 'first_failure_date': False})
        self.save('jobs_failing', 'jobs_off')
        self.assertEqual(self.finding('jobs_failing').state, 'resolved')
        finding = self.finding('jobs_off', self.job.id)
        self.assertEqual(finding.severity, 'high')
        finding.with_user(self.admin)._apply_fix()
        self.assertTrue(self.job.active)
        self.assertEqual(finding.state, 'resolved')

    def test_job_that_is_off_for_another_reason(self):
        self.make_job('Never ran', due_minutes=9000, active=False)
        self.assertFalse(self.check('jobs_off'))
        self.make_job('Ran once', due_minutes=9000, active=False, lastcall=self.ago(days=6))
        finding = self.check('jobs_off')['others']
        self.assertEqual(finding['severity'], 'low')
        self.assertFalse(finding['fix_label'])

    def test_job_that_odoo_needs(self):
        job = self.env.ref('base.autovacuum_job')
        job.active = False
        finding = self.check('jobs_off')[str(job.id)]
        self.assertEqual(finding['severity'], 'high')
        self.assertIn("daily cleanup", finding['why'])

    def test_no_incoming_server_needs_no_job(self):
        job = self.env.ref('mail.ir_cron_mail_gateway_action')
        self.assertFalse(job.active)
        self.assertFalse(self.check('jobs_off'))

    # Mail

    def test_no_mail_trouble(self):
        self.make_mail('sent', 500)
        self.make_mail('cancel', 500, failure_type='mail_bl')
        self.make_mail('outgoing', 119)
        self.make_mail('outgoing', 500, scheduled_date=self.now + timedelta(hours=1))
        self.make_mail('exception', 60 * 24 * 8, failure_type='mail_smtp')
        self.assertFalse(self.check('mail_stuck') or self.check('mail_failed'))

    def test_stuck_mail(self):
        self.make_mail('outgoing', 180)
        self.make_mail('outgoing', 600, scheduled_date=self.ago(minutes=130))
        finding = self.check('mail_stuck')['queue']
        self.assertEqual(finding['title'], "2 emails are stuck in the queue")
        self.assertIn("The oldest has waited for 3 hours", finding['why'])

    def test_send_stuck_mail_now(self):
        self.make_mail('outgoing', 180)
        self.save('mail_stuck')
        self.finding('mail_stuck').with_user(self.admin)._apply_fix()
        job = self.env.ref('mail.ir_cron_mail_scheduler_action')
        self.assertTrue(self.env['ir.cron.trigger'].search([('cron_id', '=', job.id)]))

    def test_wrong_addresses(self):
        self.make_mail('exception', 60, failure_type='mail_email_invalid')
        self.make_mail('exception', 60, failure_type='mail_email_invalid')
        finding = self.check('mail_failed')['mails']
        self.assertEqual(finding['severity'], 'medium')
        self.assertEqual(self.rows(finding), [["Invalid email address", '2']])
        self.assertFalse(finding['fix_label'])

    def test_retry_failed_mail(self):
        """Odoo leaves the reason empty when it can't reach the server, which must not look harmless."""
        wrong = self.make_mail('exception', 60, failure_type='mail_email_invalid')
        failed = self.make_mail('exception', 60)
        old = self.make_mail('exception', 60 * 24 * 30)
        self.save('mail_failed')
        finding = self.finding('mail_failed')
        self.assertEqual(finding.severity, 'high')
        self.assertIn("go back into the queue: 1.", finding.fix_explanation)
        finding.with_user(self.admin)._apply_fix()
        self.assertEqual((wrong.state, failed.state, old.state), ('exception', 'outgoing', 'exception'))
        self.assertEqual((finding.state, finding.severity), ('open', 'medium'))

    def test_nothing_from_the_mail_is_shown(self):
        self.make_mail('outgoing', 180)
        self.make_mail('exception', 60, failure_type='mail_smtp')
        self.env['ir.mail_server'].create({
            'name': 'Provider', 'smtp_host': 'smtp.example.com', 'smtp_user': SECRET, 'smtp_pass': SECRET,
            'smtp_encryption': 'none'})
        found = [self.check(code) for code in ('mail_stuck', 'mail_failed', 'mail_server', 'sec_mail_encryption')]
        self.assertTrue(found[0] and found[1] and found[3])
        self.assertNotIn(SECRET, str(found))

    def test_no_mail_server(self):
        self.env['ir.mail_server'].search([]).unlink()
        with self.config(smtp_server='localhost'):
            self.assertIn('none', self.check('mail_server'))
        with self.config(smtp_server='smtp.example.com'):
            self.assertFalse(self.check('mail_server'))

    def test_quiet_mailbox(self):
        self.assertSkipped('mail_incoming', "doesn't fetch mail")
        server = self.env['fetchmail.server'].create({
            'name': 'Sales mailbox', 'server_type': 'imap', 'server': 'imap.example.com', 'state': 'done',
            'user': SECRET, 'password': SECRET, 'date': self.ago(hours=2)})
        self.assertFalse(self.check('mail_incoming'))
        server.date = self.ago(days=3)
        found = self.check('mail_incoming')
        self.assertEqual(self.rows(found['servers']), [["Sales mailbox", "3 days"]])
        self.assertNotIn(SECRET, str(found))

    def test_neutralized_copy(self):
        self.make_mail('outgoing', 180)
        self.set_parameter('database.is_neutralized', 'True')
        for code in ('jobs_late', 'jobs_failing', 'jobs_off', 'mail_stuck', 'mail_failed', 'mail_server', 'backups'):
            self.assertSkipped(code, "neutralized")
