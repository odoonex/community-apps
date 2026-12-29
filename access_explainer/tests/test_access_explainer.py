from lxml import html

from odoo.exceptions import AccessError
from odoo.tests import Form, TransactionCase, new_test_user, tagged

from odoo.addons.access_explainer.models.access_rules import OPERATIONS


@tagged('post_install', '-at_install')
class TestAccessExplainer(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, 'explainer_admin', groups='base.group_system')
        cls.clerk = new_test_user(cls.env, 'explainer_clerk', groups='base.group_user')
        cls.portal = new_test_user(cls.env, 'explainer_portal', groups='base.group_portal')
        cls.partner = cls.env['res.partner'].create({'name': "Made-up Bakery"})
        cls.engine = cls.env['access.explainer.engine'].with_user(cls.admin)

    # rules are kept in other models on Odoo 20, so the tests make them here

    def _group(self, name, implied=None):
        return self.env['res.groups'].create({'name': name, 'implied_ids': [(6, 0, implied.ids if implied else [])]})

    def _give(self, user, group):
        user.write({'groups_id' if 'groups_id' in user._fields else 'group_ids': [(4, group.id)]})

    def _model_id(self, name):
        return self.env['ir.model']._get_id(name)

    def _allow(self, model, group, domain=False):
        """ Give ``group`` every right on ``model``, on the records in ``domain``. """
        if 'ir.access' in self.env:
            self.env['ir.access'].create({
                'name': f"Allow {group.name}", 'model_id': self._model_id(model), 'group_id': group.id,
                'operation': 'crud', 'domain': domain,
            })
            return
        self.env['ir.model.access'].create({
            'name': f"Allow {group.name}", 'model_id': self._model_id(model), 'group_id': group.id,
            'perm_read': True, 'perm_write': True, 'perm_create': True, 'perm_unlink': True,
        })
        if domain:
            self.env['ir.rule'].create({
                'name': f"Allow {group.name}", 'model_id': self._model_id(model), 'groups': [(4, group.id)],
                'domain_force': domain,
            })

    def _limit(self, model, name, domain):
        """ Add a rule for everyone. """
        if 'ir.access' in self.env:
            return self.env['ir.access'].create({
                'name': name, 'model_id': self._model_id(model), 'operation': 'crud', 'domain': domain,
            })
        return self.env['ir.rule'].create({
            'name': name, 'model_id': self._model_id(model), 'domain_force': domain,
        })

    def _explain(self, user, model, operation, record=None):
        return self.engine._explain(user, model, operation, record.id if record else False)

    def _texts(self, result):
        return ' '.join(reason['text'] for reason in result['reasons'])

    def _rule_names(self, result):
        return [rule['name'] for reason in result['reasons'] for rule in reason['rules']]

    # ------------------------------------------------------------------
    # Answers
    # ------------------------------------------------------------------

    def test_yes_with_the_rule_that_allows_it(self):
        group = self._group("Bakery staff")
        self._allow('ir.config_parameter', group)
        self._give(self.clerk, group)
        result = self._explain(self.clerk, 'ir.config_parameter', 'read')
        self.assertIs(result['verdict'], True)
        self.assertEqual(self._rule_names(result), ["Allow Bakery staff"])
        self.assertFalse(result['suggestions'])

    def test_no_group_and_what_would_help(self):
        small = self._group("Small group")
        large = self._group("Large group", implied=small)
        self._allow('ir.config_parameter', small)
        self._allow('ir.config_parameter', large)
        result = self._explain(self.clerk, 'ir.config_parameter', 'write')
        self.assertIs(result['verdict'], False)
        self.assertIn("None of this user's groups", self._texts(result))
        names = [line['name'] for line in result['suggestions']]
        self.assertEqual(names[0], "Small group")
        self.assertNotIn("Large group", names, "it only helps because it brings the small one")

    def test_suggestions_are_true(self):
        group = self._group("Key holders")
        self._allow('ir.config_parameter', group)
        result = self._explain(self.clerk, 'ir.config_parameter', 'read')
        self.assertTrue(result['suggestions'])
        for line in result['suggestions']:
            with self.subTest(group=line['name']):
                user = new_test_user(self.env, f"tries_{line['id']}", groups='base.group_user')
                self._give(user, self.env['res.groups'].browse(line['id']))
                self.assertTrue(self.env['ir.config_parameter'].with_user(user).has_access('read'))

    def test_group_that_reaches_some_records_only(self):
        other = self.env['res.partner'].create({'name': "Made-up Florist"})
        model = 'res.partner.industry'
        mine, theirs = self.env[model].create([{'name': "Mine"}, {'name': "Theirs"}])
        group, everything = self._group("Mine only"), self._group("Everything")
        self._allow(model, group, "[('name', '=', 'Mine')]")
        self._allow(model, everything, "[(1, '=', 1)]")
        self._give(self.clerk, group)
        self.assertIs(self._explain(self.clerk, model, 'unlink', mine)['verdict'], True)
        result = self._explain(self.clerk, model, 'unlink', theirs)
        self.assertIs(result['verdict'], False)
        self.assertIn("not", self._texts(result))
        self.assertEqual(self._rule_names(result), ["Allow Mine only"])
        self.assertIn("Everything", [line['name'] for line in result['suggestions']])
        self.assertTrue(other)

    def test_rule_for_everyone(self):
        self._limit('res.partner', "No bakeries", "[('name', 'not ilike', 'bakery')]")
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertIs(result['verdict'], False)
        self.assertEqual(self._rule_names(result), ["No bakeries"])
        self.assertFalse(result['suggestions'], "no group gets around a rule for everyone")

    def test_rule_of_the_record_it_extends(self):
        # a user is also a contact, and the contact's rules count
        self._limit('res.partner', "No clerks", f"[('id', '!=', {self.portal.partner_id.id})]")
        result = self._explain(self.clerk, 'res.users', 'read', self.portal)
        self.assertIs(result['verdict'], False)
        self.assertIn("No clerks", self._rule_names(result))
        self.assertIn("is also a", self._texts(result))

    def test_other_company(self):
        company = self.env['res.company'].create({'name': "Made-up Holding"})
        self.partner.company_id = company
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertIs(result['verdict'], False)
        self.assertIn("Made-up Holding", self._texts(result))
        self.clerk.company_ids += company
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertIs(result['verdict'], True)
        self.assertIn("Made-up Holding", ' '.join(result['notes']))

    def test_the_administrators_context_changes_nothing(self):
        company = self.env['res.company'].create({'name': "Made-up Holding"})
        self.partner.company_id = company
        engine = self.engine.with_context(allowed_company_ids=[company.id], active_test=False)
        self.assertIs(engine._explain(self.clerk, 'res.partner', 'read', self.partner.id)['verdict'], False)

    def test_system_user(self):
        result = self._explain(self.env.ref('base.user_root'), 'ir.config_parameter', 'unlink')
        self.assertIs(result['verdict'], True)
        self.assertIn("system user", self._texts(result))

    def test_portal_user_is_not_told_to_become_an_employee(self):
        result = self._explain(self.portal, 'res.partner', 'create')
        self.assertIs(result['verdict'], False)
        employee = self.env.ref('base.group_user')
        for line in result['suggestions']:
            self.assertNotIn(employee.id, self.engine._closure(self.env['res.groups'].browse(line['id'])))

    def test_portal_user_who_can(self):
        result = self._explain(self.portal, 'res.partner', 'read', self.portal.partner_id)
        self.assertIs(result['verdict'], True)
        self.assertIn("isn't an employee account", ' '.join(result['notes']))

    def test_number_that_is_far_too_large(self):
        result = self.engine._explain(self.clerk, 'res.partner', 'read', 10 ** 18 - 1)
        self.assertIn("does not exist", result['problem'])

    def test_missing_record(self):
        number = self.partner.id
        self.partner.unlink()
        result = self.engine._explain(self.clerk, 'res.partner', 'read', number)
        self.assertIsNone(result['verdict'])
        self.assertIn("does not exist", result['problem'])

    def test_broken_rule(self):
        rule = self._limit('res.partner', "Broken", "[('id', '!=', 0)]")
        field = 'domain' if 'domain' in rule._fields else 'domain_force'
        rule.flush_recordset()
        self.env.cr.execute(f"UPDATE {rule._table} SET {field} = '[(nonsense)]' WHERE id = %s", [rule.id])
        rule.invalidate_recordset()
        if hasattr(rule, '_clear_caches'):  # Odoo 20
            rule._clear_caches()
        else:
            self.env.registry.clear_all_caches()
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertIsNone(result['verdict'])
        self.assertIn("nonsense", result['problem'])
        self.assertTrue(self.partner.exists(), "the database connection still works")

    def test_notes(self):
        self.partner.active = False
        self.clerk.active = False
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        notes = ' '.join(result['notes'])
        self.assertIn("record is archived", notes)
        self.assertIn("user is archived", notes)

    def _check_hidden_fields(self, user, record):
        """ Odoo refuses to read every hidden field, and gives all others that
        are kept in the database. The rest is worked out while reading, which
        can also stop at another record that the user may not see. """
        record = record.with_user(user).with_context(allowed_company_ids=user.company_ids.ids)
        hidden = {line['name'] for line in self._explain(user, record._name, 'read', record)['hidden_fields']}
        refused = set()
        for name, field in record._fields.items():
            if field.groups == '.':
                continue
            try:
                with self.env.cr.savepoint():
                    if name not in record.read([name])[0]:
                        refused.add(name)
            except AccessError:
                refused.add(name)
        self.assertLessEqual(hidden, refused)
        kept = {name for name, field in record._fields.items() if field.store and field.column_type}
        self.assertEqual(hidden & kept, refused & kept)
        return hidden

    def test_hidden_fields(self):
        self.patch(self.env['res.partner']._fields['comment'], 'groups', 'base.group_system')
        self.assertIn('comment', self._check_hidden_fields(self.clerk, self.partner))
        self.assertNotIn('comment', self._check_hidden_fields(self.admin, self.partner))
        self._check_hidden_fields(self.clerk, self.portal)
        self._check_hidden_fields(self.clerk, self.env.company)

    def test_hidden_fields_of_the_users_own_record(self):
        # Odoo shows people more of their own user than of someone else's
        own = self._check_hidden_fields(self.clerk, self.clerk)
        self.assertLessEqual(own, self._check_hidden_fields(self.clerk, self.admin))

    def test_why_a_field_is_hidden(self):
        field = self.env['res.partner']._fields['comment']
        self.patch(type(self.engine), '_sees_field', lambda engine, record, field: field.name != 'comment')
        system, employee = self.env.ref('base.group_system'), self.env.ref('base.group_user')
        for groups, why in {
            None: "decided in an app's code",
            'base.group_user': "decided in an app's code",
            'base.group_system': f"only for: {system.full_name}",
            '!base.group_user': f"not for: {employee.full_name}",
        }.items():
            with self.subTest(groups=groups):
                self.patch(field, 'groups', groups)
                lines = self._explain(self.clerk, 'res.partner', 'read', self.partner)['hidden_fields']
                self.assertEqual([(line['name'], line['why']) for line in lines], [('comment', why)])

    def test_unknown_reason(self):
        """ When code decides, Odoo's answer stands and the reason says so. """
        def decide(*args, **kwargs):
            return {'ok': False}
        self.patch(type(self.engine), '_decide', decide)
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertIs(result['verdict'], True)
        self.assertIn("say otherwise", self._texts(result))

    def test_agrees_with_odoo(self):
        """ Reading the rules one by one gives Odoo's own answer. """
        names = ['res.partner', 'res.users', 'res.company', 'res.groups', 'res.currency', 'res.country',
                 'ir.config_parameter', 'ir.ui.menu', 'ir.model', 'res.lang']
        checked = 0
        for user in (self.admin, self.clerk, self.portal, self.env.ref('base.public_user')):
            env = self.engine._user_env(user, user.company_ids)
            groups = frozenset(user._get_group_ids())
            for name in names:
                sample = self.env[name].with_context(active_test=False).search([], limit=5)
                for record in [env[name], *(env[name].browse(id_) for id_ in sample.ids)]:
                    for operation in OPERATIONS:
                        with self.subTest(user=user.login, record=record, operation=operation):
                            found = self.engine._decide(record, operation, groups)
                            self.assertEqual(found['ok'], record.has_access(operation))
                            checked += 1
        self.assertGreater(checked, 500)

    # ------------------------------------------------------------------
    # Security
    # ------------------------------------------------------------------

    def test_administrators_only(self):
        manager = new_test_user(self.env, 'explainer_manager', groups='base.group_user,base.group_erp_manager')
        for user in (self.clerk, self.portal, manager):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.env['access.explainer.engine'].with_user(user)._explain(self.admin, 'res.partner', 'read')
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.env['access.explainer'].with_user(user).create({'user_id': user.id})
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.env['access.explainer'].with_user(user).new({
                    'user_id': self.admin.id, 'model_id': self._model_id('res.partner'),
                }).answer

    def test_no_name_that_the_administrator_may_not_see(self):
        self._limit('res.partner', "Secret", f"[('id', '!=', {self.partner.id})]")
        result = self._explain(self.clerk, 'res.partner', 'read', self.partner)
        self.assertNotIn("Bakery", str(result))

    def test_nothing_changes(self):
        before = self.env['res.groups'].search([]).mapped(lambda group: (group.id, group.write_date))
        self._explain(self.clerk, 'ir.config_parameter', 'unlink')
        self.assertEqual(self.env['res.groups'].search([]).mapped(lambda group: (group.id, group.write_date)), before)
        self.assertFalse(self.env['ir.config_parameter'].with_user(self.clerk).has_access('unlink'))

    # ------------------------------------------------------------------
    # Screen
    # ------------------------------------------------------------------

    def test_screen(self):
        self.partner.name = "<script>alert(1)</script>"
        with Form(self.env['access.explainer'].with_user(self.admin)) as form:
            form.user_id = self.clerk
            self.assertFalse(form.answer)
            form.link = f'https://example.com/odoo/res.partner/{self.partner.id}'
            self.assertEqual(form.model_id.model, 'res.partner')
            self.assertEqual(form.record_number, self.partner.id)
            self.assertIn("Yes", form.answer)
            self.assertNotIn("<script>", form.answer)
            form.operation = 'unlink'
            self.assertIn("can't", html.fromstring(form.answer).text_content())

    def test_screen_compares(self):
        group = self._group("Key holders")
        self._allow('ir.config_parameter', group)
        friend = new_test_user(self.env, 'explainer_friend', groups='base.group_user')
        self._give(friend, group)
        wizard = self.env['access.explainer'].with_user(self.admin).create({
            'user_id': self.clerk.id, 'other_user_id': friend.id,
            'model_id': self._model_id('ir.config_parameter'), 'operation': 'read',
        })
        text = ' '.join(html.fromstring(wizard.answer).text_content().split())
        self.assertIn("Allow Key holders (Key holders)", text)
        self.assertIn(f"The difference: {friend.name} is in Key holders, and {self.clerk.name} isn't.", text)

    def test_screen_link_to_an_action(self):
        action = self.env['ir.actions.act_window'].create({
            'name': "Bakeries", 'res_model': 'res.partner', 'path': 'made-up-bakeries',
        })
        for link in ('made-up-bakeries/5', f'action-{action.id}/5', 'action-base.action_partner_form/5'):
            with self.subTest(link=link):
                wizard = self.env['access.explainer'].with_user(self.admin).new({
                    'link': f'https://example.com/odoo/{link}',
                })
                self.assertFalse(wizard._onchange_link())
                self.assertEqual((wizard.model_id.model, wizard.record_number), ('res.partner', 5))
        wizard = self.env['access.explainer'].with_user(self.admin).new({'link': 'https://example.com/shop/5'})
        self.assertIn('warning', wizard._onchange_link())

    def test_screen_link_to_an_app_that_opens_with_code(self):
        """ Some addresses, like /odoo/crm on Odoo 18, belong to an action
        that runs code. It is not run: the known ones are listed. """
        checked = 0
        for path, app, model in (
            ('crm', 'crm', 'crm.lead'),
            ('to-do', 'project_todo', 'project.task'),
            ('physical-inventory', 'stock', 'stock.quant'),
            ('replenishment', 'stock', 'stock.warehouse.orderpoint'),
        ):
            if model not in self.env or not self.env['ir.module.module']._get(app).state == 'installed':
                continue
            with self.subTest(path=path):
                wizard = self.env['access.explainer'].with_user(self.admin).new({
                    'link': f'https://example.com/odoo/{path}/5',
                })
                self.assertFalse(wizard._onchange_link())
                self.assertEqual((wizard.model_id.model, wizard.record_number), (model, 5))
                checked += 1
        if not checked:
            self.skipTest("none of these apps is installed")

    def test_screen_never_runs_the_action_of_a_link(self):
        action = self.env['ir.actions.server'].create({
            'name': "Bakeries", 'model_id': self._model_id('res.partner'), 'state': 'code',
            'code': "raise UserError('it ran')", 'path': 'made-up-code',
        })
        for link in ('made-up-code/5', f'action-{action.id}/5'):
            with self.subTest(link=link):
                wizard = self.env['access.explainer'].with_user(self.admin).new({
                    'link': f'https://example.com/odoo/{link}',
                })
                self.assertIn('warning', wizard._onchange_link())

    def test_suggestions_warn_about_administrators(self):
        """ Nobody should make someone an administrator by accident. """
        safe = self._group("Key holders")
        chief = self._group("Chiefs", implied=self.env.ref('base.group_system'))
        self._allow('ir.config_parameter', safe)
        self._allow('res.partner.industry', chief)
        lines = self._explain(self.clerk, 'ir.config_parameter', 'read')['suggestions']
        self.assertEqual((lines[0]['name'], lines[0]['administrator']), ("Key holders", False))
        system = self.env.ref('base.group_system').id
        self.assertIn((system, True), [(line['id'], line['administrator']) for line in lines])
        order = [line['administrator'] for line in lines]
        self.assertEqual(order, sorted(order), "the safe ones come first")
        wizard = self.env['access.explainer'].with_user(self.admin).new({
            'user_id': self.clerk.id, 'model_id': self._model_id('ir.config_parameter'),
        })
        self.assertEqual(wizard.answer.count("makes them an administrator"), order.count(True))
