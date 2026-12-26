from datetime import timedelta
from unittest.mock import patch

from markupsafe import Markup

from odoo.exceptions import UserError
from odoo.sql_db import db_connect
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from ..models.odoonex_health_audit import CheckSkipped
from ..models.odoonex_health_scan import LOCK_KEY
from .common import HealthCase


@tagged('post_install', '-at_install')
class TestScan(HealthCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.scans.search([]).unlink()
        cls.findings.search([]).unlink()
        cls.settings = cls.env['odoonex.health.settings']._get()
        cls.settings.alert_user_ids = cls.admin
        cls.answers = {}

    def scan(self, trigger='manual', **answers):
        """Scan with checks that say exactly this: a severity, a list of them or an exception."""
        audit = type(self.audit)

        def make(code):
            def check(this):
                answer = answers[code]
                if isinstance(answer, Exception):
                    raise answer
                severities = answer if isinstance(answer, list) else [answer] if answer else []
                return [
                    this._finding(number, severity, f'Problem {code}', 'Because', 'Do this',
                                  columns=['A'], rows=[['<b>x</b>']])
                    for number, severity in enumerate(severities)]
            return check

        with patch.multiple(audit, create=True, **{f'_check_{code}': make(code) for code in answers}), \
                patch.object(audit, '_get_checks', lambda this: [(c, 'server', f'Check {c}') for c in answers]):
            return self.scans.with_user(self.admin)._scan(trigger)

    # The score

    def test_score(self):
        for answers, score, rating in (
            ({'one': None}, 100, 'good'),
            ({'one': 'low', 'two': 'medium'}, 95, 'good'),
            ({'one': 'high'}, 79, 'fair'),
            ({'one': 'critical'}, 49, 'critical'),
            ({'one': ['medium'] * 50}, 92, 'good'),
            ({'one': 'high', 'two': 'high', 'three': 'high'}, 73, 'fair'),
            ({f'c{number}': 'high' for number in range(5)}, 59, 'poor'),
            ({f'c{number}': 'critical' for number in range(9)}, 8, 'critical'),
        ):
            with self.subTest(answers=answers):
                self.findings.search([]).unlink()
                scan = self.scan(**answers)
                self.assertEqual((scan.score, scan.rating), (score, rating))

    # Following a finding from scan to scan

    def test_new_worse_solved_and_back(self):
        first = self.scan(one='medium', two='low')
        self.assertEqual(len(first.new_finding_ids), 2)
        one = self.finding('one')
        second = self.scan(one='high', two='low')
        self.assertFalse(second.new_finding_ids)
        self.assertEqual(second.worse_finding_ids, one)
        self.assertEqual(one.first_seen, first.started_at)
        third = self.scan(one=None, two='low')
        self.assertEqual(third.solved_finding_ids, one)
        self.assertEqual(one.state, 'resolved')
        fourth = self.scan(one='medium', two='low')
        self.assertEqual(fourth.new_finding_ids, one)
        self.assertEqual((one.state, one.resolved_at), ('open', False))
        self.assertEqual(self.findings.search_count([]), 2)

    def test_check_that_could_not_run_solves_nothing(self):
        self.scan(one='high')
        with mute_logger('odoo.addons.odoonex_health_check.models.odoonex_health_audit'):
            scan = self.scan(one=ValueError('secret detail'), two='low')
        self.assertEqual(self.finding('one').state, 'open')
        line = scan.line_ids[0]
        self.assertEqual(line.status, 'failed')
        self.assertNotIn('secret detail', line.message)
        self.assertEqual(scan.line_ids[1].status, 'found', "the other checks still run")
        scan = self.scan(one=CheckSkipped("Not here"))
        self.assertEqual(self.finding('one').state, 'open')
        self.assertEqual((scan.line_ids.status, scan.line_ids.message), ('skipped', "Not here"))
        self.assertEqual(scan.not_checked_count, 1)

    def test_slow_query_is_stopped(self):
        module = 'odoo.addons.odoonex_health_check.models.odoonex_health_audit'

        def slow(this):
            return this._sql("SELECT pg_sleep(5)")

        with patch.object(type(self.audit), '_check_slow', slow, create=True), \
                patch.object(type(self.audit), '_get_checks', lambda this: [('slow', 'server', 'Slow')]), \
                patch(f'{module}.QUERY_SECONDS', 0.1), mute_logger('odoo.sql_db'):
            [result] = self.audit._run_checks()
        self.assertEqual(result['status'], 'skipped')
        self.assertIn("Stopped after", result['message'])
        self.env.cr.execute("SELECT current_setting('statement_timeout')")
        self.assertEqual(self.env.cr.fetchone()[0], '0')

    def test_scan_that_takes_too_long_stops(self):
        with patch('odoo.addons.odoonex_health_check.models.odoonex_health_audit.SCAN_SECONDS', -1):
            scan = self.scan(one='high')
        self.assertEqual(scan.line_ids.status, 'skipped')

    def test_two_scans_at_once(self):
        with db_connect(self.env.cr.dbname).cursor() as cr:
            cr.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])
            with self.assertRaisesRegex(UserError, "running right now"):
                self.scan(one=None)
            cr.rollback()

    # Ignoring

    def ignore(self, finding, reason="We know", **values):
        wizard = self.env['odoonex.health.ignore'].with_user(self.admin)
        wizard.create({'finding_ids': [(6, 0, finding.ids)], 'reason': reason, **values}).action_confirm()

    def test_ignore(self):
        scan = self.scan(one='medium', two='low')
        one = self.finding('one')
        with self.assertRaisesRegex(UserError, "Write down why"):
            self.ignore(one, reason='  ')
        self.ignore(one)
        self.assertEqual((one.state, one.ignored_by, one.ignore_reason), ('ignored', self.admin, "We know"))
        self.assertEqual((scan.score, scan.ignored_count), (99, 1), "the open scan follows")
        scan = self.scan(one='medium', two='low')
        self.assertEqual((one.state, scan.score), ('ignored', 99))
        one.with_user(self.admin).action_stop_ignoring()
        self.assertEqual((one.state, one.ignore_reason, scan.score), ('open', False, 95))

    def test_ignored_finding_comes_back(self):
        self.scan(one='medium', two='medium', three='medium')
        self.ignore(self.finding('one'))
        self.ignore(self.finding('two'), until=self.now.date())
        self.ignore(self.finding('three'), until=self.now.date() + timedelta(days=9))
        scan = self.scan(one='high', two='medium', three='medium')
        self.assertEqual(self.finding('one').state, 'open')
        self.assertEqual(scan.worse_finding_ids, self.finding('one'))
        self.assertEqual(self.finding('two').state, 'open')
        self.assertEqual(self.finding('three').state, 'ignored')

    # Alerts

    def activities(self):
        return self.env['mail.activity'].search(
            [('res_model', '=', 'odoonex.health.scan'), ('user_id', '=', self.admin.id)])

    def test_alert_only_when_something_gets_worse(self):
        self.scan('daily', one='high', two='low')._send_alert()
        self.assertIn("Problem one", self.activities().note)
        self.assertNotIn("Problem two", self.activities().note)
        self.activities().unlink()
        self.scan('daily', one='high', two='medium')._send_alert()
        self.assertFalse(self.activities(), "the same problem is no news")
        self.scan('daily', one='critical', two='medium')._send_alert()
        self.scan('daily', one='critical', two='high')._send_alert()
        self.assertEqual(len(self.activities()), 1, "a new alert replaces the unread one")
        self.assertIn("Problem two", self.activities().note)

    def test_alert_only_goes_to_administrators(self):
        user = new_test_user(self.env, login='former boss', groups='base.group_system')
        self.settings.alert_user_ids = user
        user.write({self.group_field: [(3, self.env.ref('base.group_system').id)]})
        self.assertFalse(user.has_group('base.group_system'))
        self.scan('daily', one='critical')._send_alert()
        self.assertFalse(self.env['mail.activity'].search([('user_id', '=', user.id)]))

    def test_daily_job(self):
        job = self.env.ref('odoonex_health_check.odoonex_health_scan_cron')
        self.assertTrue(job.active and self.settings.daily_scan)
        self.settings.daily_scan = False
        self.assertFalse(job.active)
        self.settings.daily_scan = True
        job.ir_actions_server_id.with_user(job.user_id).run()
        self.assertEqual(self.scans._get_latest().trigger, 'daily')

    def test_settings_change_the_limits(self):
        self.settings.job_late_minutes = 15
        self.assertEqual(self.audit._get_limit('job_late_minutes'), 15)
        self.settings.job_late_minutes = 0
        self.settings.invalidate_recordset()
        self.assertEqual(self.settings.job_late_minutes, 60, "zero means the default")

    # The screen

    def test_whole_scan(self):
        """Run the real checks, open every page of the screen and make the report."""
        action = self.scans.with_user(self.admin).action_open_overview()
        scan = self.scans.with_user(self.admin).browse(action['res_id'])
        self.assertEqual(self.scans.with_user(self.admin).action_open_overview()['res_id'], scan.id)
        self.assertGreater(len(scan.line_ids), 45)
        self.assertNotIn('failed', scan.line_ids.mapped('status'))
        self.assertTrue(scan.metric_ids and scan.is_latest)
        for record in (scan, scan.open_finding_ids[:1], scan.metric_ids[:1], self.settings.with_user(self.admin)):
            record.read()
        self.assertIn('<svg', scan.overview_html)
        html, _type = self.env['ir.actions.report'].with_user(self.admin)._render_qweb_html(
            'odoonex_health_check.odoonex_health_scan_document', scan.ids)
        self.assertIn(b'What was checked', html)
        self.assertIn(scan.open_finding_ids[0].title.encode()[:20], html)
        again = scan.action_scan()
        self.assertNotEqual(again['res_id'], scan.id)
        self.assertFalse(scan.browse(again['res_id']).new_finding_ids, "the same server, so no news")
        scan.invalidate_recordset()
        self.assertFalse(scan.is_latest)

    def test_two_scans_of_one_day_do_not_add_up(self):
        metrics = self.scan(one=None).metric_ids + self.scan(one=None).metric_ids
        metrics = metrics.filtered(lambda metric: metric.kind == 'database')
        self.assertEqual(len(metrics), 2)
        [(size,)] = metrics._read_group(
            [('id', 'in', metrics.ids)], [], [f"megabytes:{metrics._fields['megabytes'].aggregator}"])
        self.assertEqual(size, max(metrics.mapped('megabytes')))
        self.assertNotEqual(size, sum(metrics.mapped('megabytes')))

    def test_evidence_is_escaped(self):
        self.scan(one='low')
        self.assertIn(Markup('&lt;b&gt;x&lt;/b&gt;'), self.finding('one').evidence_html)

    def test_old_history_is_deleted(self):
        self.settings.keep_days = 60
        old = self.scan(one='low')
        old.sudo().started_at = self.ago(days=100)
        self.finding('one').write({'state': 'resolved', 'resolved_at': self.ago(days=100)})
        self.scans._gc_old_scans()
        self.assertTrue(old.exists(), "the newest scan stays, whatever its age")
        new = self.scan(two='low')
        self.scans._gc_old_scans()
        self.findings._gc_solved_findings()
        self.assertEqual(self.scans.search([]), new)
        self.assertEqual(self.findings.search([]).mapped('code'), ['two'])
