from unittest.mock import patch

from odoo.tests import tagged

from .common import HealthCase


@tagged('post_install', '-at_install')
class TestAuditApps(HealthCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.apps = cls.env['ir.module.module']
        cls.views = cls.env['ir.ui.view']
        cls.app = cls.apps.search([('name', '=', 'odoonex_health_check')])
        cls.parent_view = cls.env.ref('base.view_partner_category_form')

    def make_view(self, name='Our change', arch='<field name="name" position="after"><field name="color"/></field>'):
        return self.views.create({
            'name': name, 'model': 'res.partner.category', 'inherit_id': self.parent_view.id, 'arch': arch})

    def test_waiting_app(self):
        self.assertFalse(self.check('apps_waiting'))
        other = self.apps.search([('state', '=', 'uninstalled')], limit=1)
        self.app.state = 'to upgrade'
        other.state = 'to install'
        self.save('apps_waiting')
        finding = self.finding('apps_waiting')
        self.assertIn('odoonex_health_check', finding.command)
        finding.with_user(self.admin)._apply_fix()
        self.assertEqual((self.app.state, other.state), ('installed', 'uninstalled'))
        self.assertEqual(finding.state, 'resolved')

    def test_app_without_code(self):
        self.assertFalse(self.check('apps_missing'))
        self.apps.create({'name': 'our_lost_app', 'shortdesc': 'Lost', 'state': 'installed'})
        finding = self.check('apps_missing')['apps']
        self.assertEqual(finding['severity'], 'critical')
        self.assertEqual(finding['title'], "The installed app our_lost_app has no code on this server")

    def test_app_that_was_not_updated(self):
        self.assertFalse(self.check('apps_versions'))
        series = self.app.latest_version.rpartition('.')[0]
        self.app.latest_version = self.app.latest_version[:5] + '0.0.1'
        self.assertEqual(list(self.check('apps_versions')), ['newer'])
        self.app.latest_version = series.rpartition('.')[0] + '.99.0'
        self.assertEqual(list(self.check('apps_versions')), ['older'])

    def test_broken_view(self):
        view = self.make_view()
        self.assertNotIn(str(view.id), self.check('views_broken'))
        # This is what happens when an update renames the field under it.
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE ir_ui_view SET arch_db = replace(arch_db::text, 'color', 'colour_field')::jsonb WHERE id = %s",
            [view.id])
        self.env.invalidate_all()
        self.clear_cache()
        self.save('views_broken')
        finding = self.finding('views_broken', view.id)
        self.assertEqual(finding.title, "The view Our change doesn't work")
        self.assertIn('colour_field', str(finding.evidence))
        finding.with_user(self.admin)._apply_fix()
        self.assertFalse(view.active)
        self.assertEqual(finding.state, 'resolved')

    def test_too_many_views(self):
        self.make_view()
        with patch.object(type(self.audit), '_out_of_time', return_value=True):
            self.assertSkipped('views_broken', "Too many views")

    def name_view(self, view, module, **values):
        self.env['ir.model.data'].create({
            'module': module, 'name': 'our_view', 'model': 'ir.ui.view', 'res_id': view.id, **values})

    def test_view_of_a_removed_app(self):
        self.assertFalse(self.check('views_leftover'))
        view = self.make_view()
        self.name_view(view, 'our_removed_app')
        self.name_view(self.make_view('Exported'), '__export__')
        self.save('views_leftover')
        finding = self.finding('views_leftover')
        self.assertEqual(finding.target_ids, view.ids)
        finding.with_user(self.admin)._apply_fix()
        self.assertFalse(view.active)
        self.assertTrue(view.exists())

    def test_view_that_was_edited_by_hand(self):
        self.assertFalse(self.check('views_edited'))
        self.parent_view.arch = self.parent_view.arch.replace('<form', '<form class="ours"')
        finding = self.check('views_edited')['views']
        self.assertEqual(finding['target_ids'], self.parent_view.ids)
        self.assertEqual(self.rows(finding)[0][3], "Deletes the change")
