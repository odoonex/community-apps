from odoo.tests import BaseCase, tagged

from odoo.addons.access_explainer.models.link import parse_link


@tagged('post_install', '-at_install')
class TestLink(BaseCase):

    def test_links(self):
        for text, expected in {
            '': (None, False, False),
            None: (None, False, False),
            '42': (None, False, 42),
            ' 42 ': (None, False, 42),
            'https://example.com/odoo/sales/12': ('path', 'sales', 12),
            'https://example.com/odoo/sales/12?debug=1': ('path', 'sales', 12),
            'https://example.com/odoo/project/1/tasks/12': ('path', 'tasks', 12),
            'https://example.com/odoo/sales/12/res.partner/7': ('model', 'res.partner', 7),
            'https://example.com/odoo/m-crm/7': ('model', 'crm', 7),
            'https://example.com/odoo/action-85/7': ('action', '85', 7),
            'https://example.com/odoo/action-base.action_res_users/7': ('action', 'base.action_res_users', 7),
            'https://example.com/odoo/sales': ('path', 'sales', False),
            'https://example.com/odoo/sales/new': ('path', 'sales', False),
            'https://example.com/web#id=5&model=res.partner&view_type=form': ('model', 'res.partner', 5),
            'https://example.com/web?debug=1#id=5&action=85': ('action', '85', 5),
            'https://example.com/mail/view?model=res.partner&res_id=9': ('model', 'res.partner', 9),
            'https://example.com/shop/12': (None, False, False),
            'https://example.com/odoo': (None, False, False),
            'https://example.com/odoo/12': (None, False, 12),
            'http://[broken': (None, False, False),
            'javascript:alert(1)': (None, False, False),
            'hello world': (None, False, False),
            '9' * 400: (None, False, False),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(parse_link(text), expected)
