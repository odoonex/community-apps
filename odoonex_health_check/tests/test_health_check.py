from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

SECRET = 'do-not-show-this'


@tagged('post_install', '-at_install')
class TestHealthCheck(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.now = fields.Datetime.now()
        cls.health = cls.env['odoonex.health.check']
        cls.admin = cls.env.ref('base.user_admin')
        # Start from an empty server: one job on time, no mail, no backup.
        cls.env['ir.cron.trigger'].search([]).unlink()
        cls.env['ir.cron.progress'].search([]).unlink()
        cls.env['ir.cron'].with_context(active_test=False).search([]).write(
            {'active': False, 'lastcall': False, 'failure_count': 0})
        cls.env['mail.mail'].search([]).unlink()
        cls.env['odoonex.backup.report'].search([]).unlink()
        cls.job = cls.make_job('On time', due_minutes=-30, lastcall=cls.ago(minutes=5))

    @classmethod
    def ago(cls, **delta):
        return cls.now - timedelta(**delta)

    @classmethod
    def make_job(cls, name, due_minutes, **values):
        """Create a job that was due this many minutes ago (negative: due later)."""
        return cls.env['ir.cron'].create({
            'name': name,
            'model_id': cls.env.ref('base.model_res_partner').id,
            'state': 'code',
            'code': 'pass',
            'interval_number': 1,
            'interval_type': 'hours',
            'nextcall': cls.ago(minutes=due_minutes),
            **values,
        })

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

    def jobs(self):
        return self.health._check_jobs(self.now)

    def mails(self):
        return self.health._check_mail(self.now)

    # Scheduled jobs

    def test_jobs_on_time(self):
        result = self.jobs()
        self.assertEqual(result['job_level'], 'good')
        self.assertFalse(result['late_job_ids'] or result['failing_job_ids'])

    def test_jobs_unknown_before_the_first_run(self):
        self.job.lastcall = False
        self.assertEqual(self.jobs()['job_level'], 'unknown')

    def test_late_job(self):
        self.make_job('A little late', due_minutes=59)
        self.assertEqual(self.jobs()['job_level'], 'good')
        late = self.make_job('Late', due_minutes=61)
        result = self.jobs()
        self.assertEqual(result['job_level'], 'problem')
        self.assertEqual(result['late_job_ids'], late)
        self.assertNotIn("may have stopped", result['job_message'])

    def test_stopped_scheduler(self):
        self.job.write({'nextcall': self.ago(hours=4), 'lastcall': self.ago(hours=5)})
        result = self.jobs()
        self.assertEqual(result['job_level'], 'problem')
        self.assertIn("No scheduled job has run for 5 hours", result['job_message'])

    def test_scheduler_that_never_ran(self):
        self.job.write({'nextcall': self.ago(hours=4), 'lastcall': False})
        self.assertIn("No scheduled job has ever run here", self.jobs()['job_message'])

    def test_late_trigger(self):
        """Odoo can also ask for a run outside of a job's own schedule."""
        self.env['ir.cron.trigger'].create({'cron_id': self.job.id, 'call_at': self.ago(hours=2)})
        self.assertEqual(self.jobs()['late_job_ids'], self.job)

    def test_job_that_started_and_did_not_finish(self):
        late = self.make_job('Long', due_minutes=90)
        progress = self.env['ir.cron.progress'].create({'cron_id': late.id, 'timed_out_counter': 1})
        result = self.jobs()
        self.assertEqual(result['job_level'], 'attention')
        self.assertIn("Started but not finished: 1 of", result['job_message'])
        progress.timed_out_counter = 0
        self.assertEqual(self.jobs()['job_level'], 'problem')

    def test_failing_job(self):
        self.job.write({'failure_count': 2, 'first_failure_date': self.ago(hours=2)})
        result = self.jobs()
        self.assertEqual(result['job_level'], 'attention')
        self.assertEqual(result['failing_job_ids'], self.job)

    def test_job_that_was_switched_off(self):
        self.make_job('Off', due_minutes=9000, active=False)
        self.assertNotIn("Switched off", self.jobs()['job_message'])
        self.make_job('Off', due_minutes=9000, active=False, lastcall=self.ago(days=6))
        result = self.jobs()
        self.assertEqual(result['job_level'], 'good')
        self.assertIn("Switched off after running before: 1.", result['job_message'])

    # Outgoing mail

    def test_no_mail_trouble(self):
        self.make_mail('sent', 500)
        self.make_mail('cancel', 500, failure_type='mail_bl')
        self.make_mail('outgoing', 119)
        self.make_mail('outgoing', 500, scheduled_date=self.now + timedelta(hours=1))
        self.make_mail('exception', 60 * 24 * 8, failure_type='mail_smtp')
        self.assertEqual(self.mails()['mail_level'], 'good')

    def test_stuck_mail(self):
        self.make_mail('outgoing', 180)
        self.make_mail('outgoing', 600, scheduled_date=self.ago(minutes=130))
        result = self.mails()
        self.assertEqual(result['mail_level'], 'problem')
        self.assertIn("Stuck in the queue: 2. The oldest has waited for 3 hours", result['mail_message'])

    def test_failed_mail(self):
        self.make_mail('exception', 60, failure_type='mail_email_invalid')
        self.make_mail('exception', 60, failure_type='mail_email_invalid')
        result = self.mails()
        self.assertEqual(result['mail_level'], 'attention')
        self.assertIn("Failed in the last 7 days: 2", result['mail_message'])
        self.assertIn("Invalid email address: 2", result['mail_message'])

    def test_mail_server_out_of_reach(self):
        """Odoo leaves the failure type empty then, which must not look harmless."""
        self.make_mail('exception', 60, failure_type='mail_email_invalid')
        self.make_mail('exception', 60)
        result = self.mails()
        self.assertEqual(result['mail_level'], 'problem')
        self.assertIn("often a failed connection to the mail server: 1", result['mail_message'])

    # The screen, as the people who use it

    def open_as(self, user):
        action = self.health.with_user(user).action_open()
        return self.health.with_user(user).browse(action['res_id'])

    def test_worst_part_decides_the_overall_level(self):
        check = self.open_as(self.admin)
        self.assertEqual(
            (check.job_level, check.mail_level, check.backup_level, check.overall_level),
            ('good', 'good', 'unknown', 'unknown'))
        self.make_mail('outgoing', 180)
        self.assertEqual(self.open_as(self.admin).overall_level, 'problem')

    def test_screen_shows_nothing_from_the_mail(self):
        self.make_mail('outgoing', 180)
        self.make_mail('exception', 60, failure_type='mail_smtp')
        self.env['ir.mail_server'].create({
            'name': SECRET, 'smtp_host': SECRET, 'smtp_user': SECRET, 'smtp_pass': SECRET})
        check = self.open_as(self.admin)
        values = check.read()[0]
        self.assertIn("Stuck in the queue: 1.", values['mail_message'])
        self.assertNotIn(SECRET, str(values))

    def test_everybody_else_is_kept_out(self):
        check = self.open_as(self.admin)
        for groups in ('base.group_user', 'base.group_user,base.group_erp_manager',
                       'base.group_portal', 'base.group_public'):
            user = new_test_user(self.env, login=f'health {groups}', groups=groups)
            health = self.health.with_user(user)
            with self.subTest(groups):
                with self.assertRaisesRegex(AccessError, "Only administrators"):
                    health._check_is_admin()
                with self.assertRaises(AccessError):
                    health.action_open()
                with self.assertRaises(AccessError):
                    health.create({})
                with self.assertRaises(AccessError):
                    health.new({}).job_message  # noqa: B018
                with self.assertRaises(AccessError):
                    check.with_user(user).read(['mail_message'])
                with self.assertRaises(AccessError):
                    self.env['odoonex.backup.report'].with_user(user).search([])
                with self.assertRaises(AccessError):
                    self.env.ref('odoonex_health_check.odoonex_health_check_action').with_user(user).run()

    def test_menu_opens_the_screen(self):
        menu = self.env.ref('odoonex_health_check.odoonex_health_check_menu')
        action = menu.with_user(self.admin).action.run()
        self.assertEqual(action['res_model'], 'odoonex.health.check')
        view = self.health.with_user(self.admin).get_view(view_type='form')
        self.assertIn('backup_message', view['arch'])

    def test_neutralized_copy_says_so(self):
        self.assertFalse(self.open_as(self.admin).neutralized)
        self.env['ir.config_parameter'].create({'key': 'database.is_neutralized', 'value': 'True'})
        self.assertTrue(self.open_as(self.admin).neutralized)


@tagged('post_install', '-at_install')
class TestHealthScreen(HttpCase):

    def test_check_again_button(self):
        """Press the button the way the web client does, record and all."""
        user = new_test_user(self.env, login='health admin', groups='base.group_system')
        check = self.env['odoonex.health.check'].with_user(user).create({})
        self.authenticate(user.login, user.login)
        action = self.make_jsonrpc_request(
            '/web/dataset/call_button/odoonex.health.check/action_open',
            {'model': check._name, 'method': 'action_open', 'args': [check.ids], 'kwargs': {}})
        self.assertEqual(action['res_model'], check._name)
        self.assertNotEqual(action['res_id'], check.id)
