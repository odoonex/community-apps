from datetime import timedelta

import psycopg2

from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tools import mute_logger

from .common import HealthCase


@tagged('post_install', '-at_install')
class TestBackupReport(HealthCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reports = cls.env['odoonex.backup.report']
        cls.reports.search([]).unlink()
        cls.env['ir.config_parameter'].search([('key', '=', 'ir_attachment.location')]).unlink()

    def report(self, hours_ago, status='ok', database=5_000_000_000, files=1024, name=None):
        """Insert a report the way a backup script does, with plain SQL."""
        self.env.cr.execute(
            """
            INSERT INTO odoonex_backup_report
                (database_name, taken_at, status, database_bytes, files_bytes)
            VALUES (COALESCE(%s, current_database()), %s, %s, %s, %s)
            """,
            [name, self.now - timedelta(hours=hours_ago), status, database, files])

    def level(self):
        """Return the severity of each finding, by its key."""
        return {key: finding['severity'] for key, finding in self.check('backups').items()}

    def test_no_report_is_never_good(self):
        finding = self.check('backups')['unknown']
        self.assertEqual(finding['title'], "Nobody knows whether this database has a backup")

    def test_recent_full_backup_is_good(self):
        self.report(3)
        self.assertFalse(self.check('backups'))

    def test_old_backup_is_a_problem(self):
        self.report(27)
        self.assertEqual(self.level(), {'old': 'critical'})

    def test_maximum_age_is_a_setting(self):
        self.report(27)
        parameter = self.env.ref('odoonex_health_check.param_backup_max_age_hours')
        parameter.value = '170'
        self.assertFalse(self.check('backups'))
        for wrong in ('-5', '0', 'weekly', '99999999999999'):
            parameter.value = wrong
            self.assertEqual(self.level(), {'old': 'critical'}, f"with the limit {wrong!r}")
        parameter.unlink()
        self.assertEqual(self.level(), {'old': 'critical'})

    def test_failure_after_a_good_backup(self):
        self.report(20)
        self.report(1, status='failed', database=0, files=0)
        self.assertEqual(self.level(), {'failed': 'high'})
        self.assertEqual(len(self.rows(self.check('backups')['failed'])), 2)

    def test_only_failures(self):
        self.report(1, status='failed', database=0, files=0)
        self.assertEqual(self.level(), {'failed': 'critical'})

    def test_good_backup_after_a_failure_is_good(self):
        self.report(20, status='failed', database=None, files=None)
        self.report(1)
        self.assertFalse(self.check('backups'))

    def test_success_without_a_size_is_not_a_backup(self):
        for size in (0, None):
            self.report(1, database=size)
            finding = self.check('backups')['failed']
            self.assertEqual(finding['severity'], 'critical')
            self.assertIn("empty file", finding['title'])

    def test_missing_attachments(self):
        self.report(1, files=None)
        self.assertEqual(self.level(), {'attachments': 'high'})

    def test_attachments_inside_the_database(self):
        self.set_parameter('ir_attachment.location', 'db')
        self.report(1, files=0)
        self.assertFalse(self.check('backups'))

    def test_reports_that_say_nothing_about_this_database(self):
        self.report(1, name='another_database')
        self.report(-48)
        self.assertIn("don't count", self.check('backups')['unknown']['advice'])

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
