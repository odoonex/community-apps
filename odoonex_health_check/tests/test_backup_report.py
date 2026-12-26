from datetime import timedelta

import psycopg2

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged
from odoo.tools import mute_logger


@tagged('post_install', '-at_install')
class TestBackupReport(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.now = fields.Datetime.now()
        cls.reports = cls.env['odoonex.backup.report']
        cls.reports.search([]).unlink()
        cls.health = cls.env['odoonex.health.check']

    def report(self, hours_ago, status='ok', database=5_000_000_000, files=1024, name=None):
        """Insert a report the way a backup script does, with plain SQL."""
        self.env.cr.execute(
            """
            INSERT INTO odoonex_backup_report
                (database_name, taken_at, status, database_bytes, files_bytes)
            VALUES (COALESCE(%s, current_database()), %s, %s, %s, %s)
            """,
            [name, self.now - timedelta(hours=hours_ago), status, database, files])

    def check(self):
        self.env.invalidate_all()
        return self.health._check_backup(self.now)

    def test_no_report_is_never_good(self):
        result = self.check()
        self.assertEqual(result['backup_level'], 'unknown')
        self.assertFalse(result['last_good_backup'])
        self.assertIn("No backup has reported in", result['backup_message'])

    def test_recent_full_backup_is_good(self):
        self.report(3)
        result = self.check()
        self.assertEqual(result['backup_level'], 'good')
        self.assertEqual(result['last_good_backup'], self.now - timedelta(hours=3))
        self.assertIn("4.7 GB", result['backup_message'])
        self.assertIn("Only a test restore proves", result['backup_message'])

    def test_old_backup_is_a_problem(self):
        self.report(27)
        self.assertEqual(self.check()['backup_level'], 'problem')

    def test_maximum_age_is_a_setting(self):
        self.report(27)
        parameter = self.env.ref('odoonex_health_check.param_backup_max_age_hours')
        parameter.value = '170'
        self.assertEqual(self.check()['backup_level'], 'good')
        for wrong in ('-5', '0', 'weekly', '99999999999999', False):
            parameter.value = wrong
            self.assertEqual(self.check()['backup_level'], 'problem', f"with the limit {wrong!r}")
        parameter.unlink()
        self.assertEqual(self.check()['backup_level'], 'problem')

    def test_failure_after_a_good_backup_is_a_problem(self):
        self.report(20)
        self.report(1, status='failed', database=0, files=0)
        result = self.check()
        self.assertEqual(result['backup_level'], 'problem')
        self.assertEqual(result['last_good_backup'], self.now - timedelta(hours=20))
        self.assertIn("The last backup failed", result['backup_message'])

    def test_good_backup_after_a_failure_is_good(self):
        self.report(20, status='failed', database=None, files=None)
        self.report(1)
        self.assertEqual(self.check()['backup_level'], 'good')

    def test_success_without_a_size_is_not_a_backup(self):
        for size in (0, None):
            self.report(1, database=size)
            result = self.check()
            self.assertEqual(result['backup_level'], 'problem')
            self.assertFalse(result['last_good_backup'])

    def test_missing_attachments_need_attention(self):
        self.env['ir.config_parameter'].search([('key', '=', 'ir_attachment.location')]).unlink()
        self.report(1, files=None)
        result = self.check()
        self.assertEqual(result['backup_level'], 'attention')
        self.assertIn("not the attachments", result['backup_message'])

    def test_attachments_inside_the_database(self):
        self.env['ir.config_parameter'].create({'key': 'ir_attachment.location', 'value': 'db'})
        self.report(1, files=0)
        self.assertEqual(self.check()['backup_level'], 'good')

    def test_reports_that_say_nothing_about_this_database(self):
        self.report(1, name='another_database')
        self.report(-48)
        result = self.check()
        self.assertEqual(result['backup_level'], 'unknown')
        self.assertIn("They don't count", result['backup_message'])

    def test_wrong_values_are_refused_by_the_database(self):
        for values in ({'status': 'OK'}, {'status': None}, {'database': -1}, {'files': -1}):
            with (
                self.subTest(values), mute_logger('odoo.sql_db'),
                self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint(),
            ):
                self.report(1, **values)

    def test_nobody_can_write_a_report_in_odoo(self):
        self.report(1)
        admin = self.env.ref('base.user_admin')
        reports = self.reports.with_user(admin)
        report = reports.search([])
        self.assertEqual(len(report), 1)
        with self.assertRaises(AccessError):
            reports.create({'database_name': 'x', 'taken_at': self.now, 'status': 'ok'})
        with self.assertRaises(AccessError):
            report.write({'status': 'ok'})
        with self.assertRaises(AccessError):
            report.unlink()

    def test_cleanup_keeps_the_last_good_report(self):
        self.report(24 * 200)
        self.report(24 * 100)
        self.report(24 * 95, status='failed')
        self.report(1, status='failed')
        self.reports._gc_old_reports()
        self.assertEqual(
            self.reports.search([]).mapped('taken_at'),
            [self.now - timedelta(hours=1), self.now - timedelta(days=100)])
