from types import SimpleNamespace
from unittest.mock import patch

from odoo.tests import new_test_user, tagged

from .common import HealthCase

MODULE = 'odoo.addons.odoonex_health_check.models.audit_server'
GIGABYTE = 1024 ** 3


@tagged('post_install', '-at_install')
class TestAuditServer(HealthCase):

    def hardware(self, processors=4, memory=16, people=10):
        audit = type(self.audit)
        return patch.multiple(
            audit, _get_processors=lambda self: processors, _get_memory=lambda self: memory * GIGABYTE,
            _get_recent_users=lambda self: people)

    def test_reads_this_computer(self):
        self.assertGreaterEqual(self.audit._get_processors(), 1)
        self.assertGreater(self.audit._get_memory(), 100 * 1024 ** 2)

    def test_recent_people(self):
        before = self.audit._get_recent_users()
        user = new_test_user(self.env, login='recent', groups='base.group_user')
        self.env['res.users.log'].with_user(user).sudo().create({})
        self.assertEqual(self.audit._get_recent_users(), before + 1)

    def test_workers(self):
        for workers, people, key, severity in (
            (0, 3, None, None), (0, 10, 'none', 'medium'), (0, 60, 'none', 'high'),
            (9, 60, None, None), (20, 60, 'many', 'medium'),
        ):
            with self.subTest(workers=workers, people=people), \
                    self.hardware(people=people), self.config(workers=workers):
                found = self.check('srv_workers')
                self.assertEqual(
                    [(k, f['severity']) for k, f in found.items()], [(key, severity)] if key else [])

    def test_memory(self):
        with self.config(workers=0):
            self.assertSkipped('srv_memory', "no")
        limits = {'max_cron_threads': 2, 'limit_memory_soft': 2 * GIGABYTE, 'limit_memory_hard': 3 * GIGABYTE}
        with self.hardware(memory=16):
            with self.config(workers=4, **limits):
                self.assertFalse(self.check('srv_memory'))
            with self.config(workers=8, **limits):
                self.assertEqual(self.check('srv_memory')['total']['severity'], 'medium')
            with self.config(workers=30, **limits):
                self.assertEqual(self.check('srv_memory')['total']['severity'], 'high')
            with self.config(workers=4, **dict(limits, limit_memory_hard=GIGABYTE)):
                self.assertIn('order', self.check('srv_memory'))

    def test_time_limits(self):
        with self.config(workers=2, limit_time_cpu=600, limit_time_real=120):
            self.assertEqual(self.check('srv_time_limits')['order']['command'], 'limit_time_real = 1200')
        with self.config(workers=2, limit_time_cpu=60, limit_time_real=120):
            self.assertFalse(self.check('srv_time_limits'))

    def test_scheduler(self):
        jobs = self.env['ir.cron'].with_context(active_test=False).search([])
        jobs.lastcall = False
        with self.config(max_cron_threads=2):
            self.assertFalse(self.check('srv_scheduler'))
        with self.config(max_cron_threads=0):
            self.assertIn('off', self.check('srv_scheduler'))
            self.make_job('Runs on another server', due_minutes=-30, lastcall=self.ago(minutes=20))
            self.assertFalse(self.check('srv_scheduler'))

    def test_web_server_in_front(self):
        self.assertSkipped('srv_proxy', "Only a scan that you start yourself")
        for headers, proxy_mode, key in (
            ({'X-Forwarded-For': '203.0.113.7'}, False, 'off'), ({'X-Forwarded-For': '203.0.113.7'}, True, None),
            ({}, True, 'direct'), ({}, False, None),
        ):
            request = SimpleNamespace(httprequest=SimpleNamespace(headers=headers))
            with self.subTest(headers=headers, proxy_mode=proxy_mode), \
                    patch(f'{MODULE}.request', request), self.config(proxy_mode=proxy_mode):
                found = self.audit._check_srv_proxy()
                self.assertEqual([finding['key'] for finding in found], [key] if key else [])
                self.assertNotIn('203.0.113.7', str(found))

    def test_pdf(self):
        reports = type(self.env['ir.actions.report'])
        name = 'get_wkhtmltopdf_state' if hasattr(reports, 'get_wkhtmltopdf_state') else 'get_pdf_engine_state'
        for state, severity in (
            ('ok', None), ('install', 'high'), ('broken', 'high'), ('upgrade', 'medium'), ('workers', 'medium'),
        ):
            with patch.object(reports, name, return_value=state):
                found = self.check('srv_pdf')
            self.assertEqual([f['severity'] for f in found.values()], [severity] if severity else [])
