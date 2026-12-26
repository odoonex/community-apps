from unittest.mock import patch

from odoo.tests import new_test_user, tagged

from .common import HealthCase


@tagged('post_install', '-at_install')
class TestAuditSecurity(HealthCase):

    def test_known_password(self):
        # On a real database, these logins can belong to anybody or to nobody.
        for user in self.env['res.users'].with_context(active_test=False).search(
                [('login', 'in', ('admin', 'demo', 'portal'))]):
            user.login = f'health check {user.id}'
        self.admin.write({'login': 'admin', 'password': 'something else 1!'})
        self.assertFalse(self.check('sec_known_passwords'))
        self.admin.password = 'admin'
        finding = self.check('sec_known_passwords')['users']
        self.assertEqual(finding['severity'], 'critical')
        self.assertEqual(finding['title'], "Anybody can log in as admin")
        self.assertNotIn('pbkdf2', str(finding))
        self.admin.active = False
        self.assertFalse(self.check('sec_known_passwords'))

    def test_database_manager(self):
        for list_db, password, key, severity in (
            (True, 'admin', 'open', 'critical'),
            (True, 'a long one', 'open', 'medium'),
            (False, 'a long one', 'readable', 'low'),
            (False, '$pbkdf2-sha512$600000$aaaa$bbbb', None, None),
        ):
            with self.subTest(list_db=list_db, password=password), \
                    self.config(list_db=list_db, admin_passwd=password):
                found = self.check('sec_database_manager')
                self.assertEqual(list(found), [key] if key else [])
                if key:
                    self.assertEqual(found[key]['severity'], severity)
                    self.assertNotIn('a long one', str(found))

    def test_developer_mode(self):
        with self.config(dev_mode=[], log_level='info', log_handler=[':INFO']):
            self.assertFalse(self.check('sec_developer_mode'))
        with self.config(dev_mode=['reload', 'xml'], log_level='debug_sql', log_handler=['odoo.sql_db:DEBUG']):
            found = self.check('sec_developer_mode')
            self.assertEqual(self.rows(found['dev']), [['reload, xml']])
            self.assertEqual(len(self.rows(found['log'])), 2)

    def test_web_address(self):
        for address, expected in (
            ('https://erp.example.com', False), ('http://localhost:8069', False),
            ('http://127.0.0.1', False), ('http://erp.example.com', True), ('http://erp.example.com:8069', True),
        ):
            self.set_parameter('web.base.url', address)
            self.assertEqual(bool(self.check('sec_https')), expected, address)

    def test_many_administrators(self):
        self.env['res.users'].search([('id', '!=', self.admin.id)]).filtered(
            lambda user: user.has_group('base.group_system')).write({'active': False})
        self.assertFalse(self.check('sec_administrators'))
        for number in range(3):
            new_test_user(self.env, login=f'boss {number}', groups='base.group_system')
        finding = self.check('sec_administrators')['users']
        self.assertEqual(finding['title'], "4 people are administrators")
        self.assertIn('boss 1', str(self.rows(finding)))

    def test_two_factor(self):
        if 'totp_enabled' not in self.admin._fields:
            self.skipTest("auth_totp isn't installed")
        self.set_parameter('auth_totp.policy', '')
        user = new_test_user(self.env, login='boss', groups='base.group_system')
        self.assertIn('boss', str(self.rows(self.check('sec_two_factor')['users'])))
        user.sudo().totp_secret = 'JBSWY3DPEHPK3PXP'
        self.assertNotIn('boss', str(self.rows(self.check('sec_two_factor')['users'])))
        self.set_parameter('auth_totp.policy', 'employee_required')
        self.assertFalse(self.check('sec_two_factor'))

    def test_old_api_keys(self):
        self.env['res.users.apikeys'].search([]).unlink()
        user = new_test_user(self.env, login='integration', groups='base.group_user')
        self.env.flush_all()

        def add_key(name, created, expires):
            self.env.cr.execute("""
                INSERT INTO res_users_apikeys (name, user_id, scope, expiration_date, index, key, create_date)
                VALUES (%s, %s, 'rpc', %s, 'abcdefgh', 'the-hash-of-the-key', %s)
            """, [name, user.id, expires, created])

        add_key('New', self.ago(days=10), None)
        add_key('Ends soon', self.ago(days=500), self.ago(days=-10))
        self.assertFalse(self.check('sec_api_keys'))
        add_key('Old', self.ago(days=500), None)
        finding = self.check('sec_api_keys')['keys']
        self.assertEqual([row[1] for row in self.rows(finding)], ['Old'])
        self.assertEqual(finding['severity'], 'medium')
        self.assertNotIn('the-hash-of-the-key', str(finding))
        self.assertNotIn('abcdefgh', str(finding))
        user.active = False
        self.assertFalse(self.check('sec_api_keys'))

    def test_quiet_accounts(self):
        users = self.env['res.users']
        gone = new_test_user(self.env, login='left last year', groups='base.group_user')
        here = new_test_user(self.env, login='still here', groups='base.group_user')
        new = new_test_user(self.env, login='invited today', groups='base.group_user')
        customer = new_test_user(self.env, login='customer', groups='base.group_portal')
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE res_users SET create_date = %s WHERE id = ANY(%s)",
            [self.ago(days=800), (gone | here | customer).ids])
        self.env.cr.execute(
            "INSERT INTO res_users_log (create_uid, create_date) VALUES (%s, %s), (%s, %s)",
            [gone.id, self.ago(days=200), here.id, self.ago(days=2)])
        logins = [row[1] for row in self.rows(self.check('sec_quiet_users')['users'])]
        self.assertIn('left last year', logins)
        for user in (here, new, customer):
            self.assertNotIn(user.login, logins)
        self.assertFalse(users.search([('id', 'in', gone.ids), ('active', '=', False)]))

    def test_open_sign_up(self):
        if 'signup_type' not in self.env['res.partner']._fields:
            self.assertSkipped('sec_sign_up', "isn't installed")
            return
        users = self.env['res.users']
        self.set_parameter('auth_signup.invitation_scope', 'b2c')
        websites = self.audit._get_websites()
        if websites:  # Then each website has its own setting, and this one doesn't count.
            websites.auth_signup_uninvited = 'b2b'
            self.assertFalse(self.check('sec_sign_up'))
            websites[-1].auth_signup_uninvited = 'b2c'
        with patch.object(self.env.registry, '_init_modules', self.env.registry._init_modules | {'website_sale'}):
            self.assertSkipped('sec_sign_up', "online shop")
        with patch.object(self.env.registry, '_init_modules', self.env.registry._init_modules - {'website_sale'}):
            self.save('sec_sign_up')
            finding = self.finding('sec_sign_up')
            self.assertEqual(finding.state, 'open')
            finding.with_user(self.admin)._apply_fix()
        self.assertEqual(users._get_signup_invitation_scope(), 'b2b')
        self.assertEqual(finding.state, 'resolved')

    def make_visitor_right(self):
        model = self.env.ref('base.model_res_partner_category')
        public = self.env.ref('base.group_public')
        if 'ir.access' in self.env:
            return self.env['ir.access'].create({
                'name': 'forgotten group', 'model_id': model.id, 'group_id': public.id, 'operation': 'crud'})
        return self.env['ir.model.access'].create({
            'name': 'forgotten group', 'model_id': model.id, 'group_id': False, 'perm_write': True})

    def test_visitor_rights(self):
        self.assertFalse(self.check('sec_visitor_rights'))
        right = self.make_visitor_right()
        finding = self.check('sec_visitor_rights')['rights']
        self.assertEqual(finding['target_ids'], right.ids)
        self.assertEqual(finding['severity'], 'high')

    def test_visitor_with_employee_rights(self):
        self.env.flush_all()
        group = self.env.ref('base.group_user')
        self.env.cr.execute(
            "INSERT INTO res_groups_users_rel (gid, uid) VALUES (%s, %s)",
            [group.id, self.env.ref('base.public_user').id])
        self.clear_cache()
        self.assertEqual(self.check('sec_visitor_rights')['public_user']['severity'], 'critical')

    def test_public_documents(self):
        attachments = self.env['ir.attachment']
        partner = self.env['res.partner'].create({'name': 'Customer'})
        values = {'raw': b'%PDF-1.4', 'mimetype': 'application/pdf', 'res_model': 'res.partner', 'res_id': partner.id}
        attachments.create({**values, 'name': 'private.pdf'})
        attachments.create({**values, 'name': 'logo.png', 'mimetype': 'image/png', 'public': True})
        self.assertFalse(self.check('sec_public_documents'))
        contract = attachments.create({**values, 'name': 'contract.pdf', 'public': True})
        finding = self.check('sec_public_documents')['attachments']
        self.assertEqual(finding['target_ids'], contract.ids)

    def test_mail_encryption(self):
        server = self.env['ir.mail_server'].create({
            'name': 'Provider', 'smtp_host': 'smtp.example.com', 'smtp_encryption': 'none', 'smtp_user': 'me'})
        self.assertIn('servers', self.check('sec_mail_encryption'))
        server.smtp_host = 'localhost'
        self.assertFalse(self.check('sec_mail_encryption'))
        server.write({'smtp_host': 'smtp.example.com', 'smtp_encryption': 'starttls'})
        self.assertFalse(self.check('sec_mail_encryption'))

    def test_database_role(self):
        self.env.cr.execute("SELECT rolsuper::int FROM pg_roles WHERE rolname = current_user")
        superuser = bool(self.env.cr.fetchone()[0])
        self.assertEqual(bool(self.check('sec_database_role')), superuser)
