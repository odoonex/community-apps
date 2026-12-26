from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import TransactionCase
from odoo.tools import config

SECRET = 'do-not-show-this'


class HealthCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.now = fields.Datetime.now()
        cls.audit = cls.env['odoonex.health.audit']
        cls.scans = cls.env['odoonex.health.scan']
        cls.findings = cls.env['odoonex.health.finding']
        cls.admin = cls.env.ref('base.user_admin')
        cls.group_field = 'group_ids' if 'group_ids' in cls.env['res.users']._fields else 'groups_id'

    @classmethod
    def ago(cls, **delta):
        return cls.now - timedelta(**delta)

    def check(self, code):
        """Run one check the way a scan does, and return its findings by key."""
        self.env.flush_all()
        self.env.invalidate_all()
        [result] = self.audit._run_checks([code])
        self.assertIn(result['status'], ('passed', 'found'), result['message'])
        for finding in result['findings']:
            for name in ('title', 'why', 'advice'):
                self.assertTrue(finding[name], f"{code} has no {name}")
        return {finding['key']: finding for finding in result['findings']}

    def clear_cache(self):
        self.env.flush_all()
        self.env.invalidate_all()
        if hasattr(self.env.transaction, 'invalidate_ormcache'):  # Odoo 20
            self.env.transaction.invalidate_ormcache()
        else:
            self.env.registry.clear_all_caches()

    def assertSkipped(self, code, reason):
        [result] = self.audit._run_checks([code])
        self.assertEqual(result['status'], 'skipped')
        self.assertIn(reason, result['message'])

    def rows(self, finding):
        return finding['evidence']['rows']

    def save(self, *codes):
        """Run these checks and save what they find, like a scan."""
        self.env.flush_all()
        self.env.invalidate_all()
        return self.findings._save_results(self.audit._run_checks(codes), fields.Datetime.now())

    def finding(self, code, key=None):
        domain = [('code', '=', code)] + ([('key', '=', str(key))] if key else [])
        return self.findings.search(domain)

    @contextmanager
    def limits(self, module, **values):
        with patch.dict(f'odoo.addons.odoonex_health_check.models.{module}.LIMITS', values):
            yield

    @contextmanager
    def config(self, **values):
        with patch.dict(config.options, values):
            yield

    def set_parameter(self, key, value):
        self.audit._set_parameter(key, value)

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
