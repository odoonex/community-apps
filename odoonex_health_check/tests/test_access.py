from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, new_test_user, tagged

from .common import HealthCase


@tagged('post_install', '-at_install')
class TestAccess(HealthCase):

    def test_everybody_else_is_kept_out(self):
        scan = self.scans.with_user(self.admin)._scan('manual')
        finding = scan.open_finding_ids[0]
        for groups in ('base.group_user', 'base.group_user,base.group_erp_manager',
                       'base.group_portal', 'base.group_public'):
            user = new_test_user(self.env, login=f'health {groups}', groups=groups)
            with self.subTest(groups):
                for call in (
                    lambda: self.scans.with_user(user).action_open_overview(),
                    lambda: self.scans.with_user(user).action_scan(),
                    lambda: self.scans.with_user(user)._scan('daily'),
                    lambda: scan.with_user(user).read(['score']),
                    lambda: finding.with_user(user).read(['title']),
                    lambda: finding.with_user(user).action_fix(),
                    lambda: finding.with_user(user).action_ignore(),
                    lambda: finding.with_user(user).action_stop_ignoring(),
                    lambda: finding.with_user(user)._apply_fix(),
                    lambda: self.env['odoonex.health.metric'].with_user(user).search([]),
                    lambda: self.env['odoonex.health.settings'].with_user(user).search([]),
                    lambda: self.env['odoonex.health.ignore'].with_user(user).create({'reason': 'x'}),
                    lambda: self.env['odoonex.health.fix'].with_user(user).create({}),
                    lambda: self.env['odoonex.backup.report'].with_user(user).search([]),
                    lambda: self.env.ref(
                        'odoonex_health_check.odoonex_health_overview_action').with_user(user).run(),
                ):
                    with self.assertRaises(AccessError):
                        call()

    def test_nobody_edits_results_by_hand(self):
        scan = self.scans.with_user(self.admin)._scan('manual')
        finding = scan.open_finding_ids[0]
        for call in (
            lambda: scan.write({'score': 100}),
            lambda: scan.unlink(),
            lambda: finding.write({'state': 'resolved'}),
            lambda: finding.unlink(),
            lambda: self.findings.with_user(self.admin).create({'title': 'x'}),
        ):
            with self.assertRaises(AccessError):
                call()

    def test_repair_needs_an_open_finding_with_a_repair(self):
        self.scans.with_user(self.admin)._scan('manual')
        findings = self.findings.with_user(self.admin)
        plain = findings.search([('fix_label', '=', False)], limit=1)
        with self.assertRaisesRegex(UserError, "no repair button"):
            plain.action_fix()
        plain.sudo().state = 'resolved'
        with self.assertRaisesRegex(UserError, "has changed"):
            plain._apply_fix()


@tagged('post_install', '-at_install')
class TestButtons(HttpCase):
    """Press the buttons the way the web client does, record and all."""

    def press(self, model, method, ids, **kwargs):
        return self.make_jsonrpc_request(
            f'/web/dataset/call_button/{model}/{method}',
            {'model': model, 'method': method, 'args': [ids], 'kwargs': kwargs})

    def test_buttons(self):
        user = new_test_user(self.env, login='health admin', groups='base.group_system')
        self.env['ir.config_parameter'].search([('key', '=', 'web.base.url')]).value = 'http://erp.example.com'
        self.authenticate(user.login, user.login)
        action = self.env.ref('odoonex_health_check.odoonex_health_overview_action')
        opened = self.make_jsonrpc_request('/web/action/run', {'action_id': action.id})
        scan = self.press('odoonex.health.scan', 'action_scan', [opened['res_id']])
        self.assertNotEqual(scan['res_id'], opened['res_id'])
        for method in ('action_open_findings', 'action_open_sizes'):
            self.assertTrue(self.press('odoonex.health.scan', method, [scan['res_id']])['res_model'])

        finding = self.env['odoonex.health.finding'].search([('code', '=', 'sec_https')])
        self.assertEqual(self.press(finding._name, 'action_open_form', finding.ids)['res_id'], finding.id)
        dialog = self.press(finding._name, 'action_ignore', finding.ids)
        wizard = self.env[dialog['res_model']].with_user(user).with_context(dialog['context']).create(
            {'reason': 'Only for a test'})
        self.assertEqual(wizard.finding_ids, finding)
        self.env.flush_all()
        self.press(wizard._name, 'action_confirm', wizard.ids)
        self.assertEqual(finding.state, 'ignored')
        self.press(finding._name, 'action_stop_ignoring', finding.ids)
        self.assertEqual(finding.state, 'open')

    def test_repair_button(self):
        user = new_test_user(self.env, login='health admin', groups='base.group_system')
        job = self.env.ref('base.autovacuum_job')
        job.write({'active': False, 'lastcall': '2020-01-01 00:00:00'})
        self.env['odoonex.health.scan'].with_user(user)._scan('manual')
        finding = self.env['odoonex.health.finding'].search([('code', '=', 'jobs_off'), ('key', '=', str(job.id))])
        self.authenticate(user.login, user.login)
        dialog = self.press(finding._name, 'action_fix', finding.ids)
        self.assertFalse(job.active, "the first press only asks")
        wizard = self.env[dialog['res_model']].with_user(user).with_context(dialog['context']).create({})
        self.assertIn("runs again on its schedule", wizard.explanation)
        self.env.flush_all()
        result = self.press(wizard._name, 'action_confirm', wizard.ids)
        self.assertEqual(result['tag'], 'display_notification')
        self.env.invalidate_all()
        self.assertTrue(job.active)
        self.assertEqual(finding.state, 'resolved')
        self.assertIn("Turn On This Job", str(finding.message_ids.mapped('body')))
