import io
import json
from datetime import date, datetime, timedelta
from unittest.mock import patch

from openpyxl import load_workbook

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.lists_by_email.models import list_email
from odoo.addons.lists_by_email.models.spreadsheet import make_xlsx
from odoo.addons.mail.tests.common import MockEmail

LOGGER = 'odoo.addons.lists_by_email.models.list_email'
GROUPS = 'base.group_user,base.group_allow_export,base.group_partner_manager'


@tagged('post_install', '-at_install')
class TestListEmail(MockEmail, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.anna = new_test_user(cls.env, 'lists_anna', groups=GROUPS, name="Anna", email='anna@example.com', tz='UTC')
        cls.boris = new_test_user(cls.env, 'lists_boris', groups=GROUPS, name="Boris", email='boris@example.com')
        cls.clerk = new_test_user(cls.env, 'lists_clerk', groups='base.group_user', name="Clerk", email='c@example.com')
        cls.admin = new_test_user(cls.env, 'lists_admin', groups='base.group_system,base.group_allow_export')
        cls.partners = cls.env['res.partner'].create([
            {'name': f"Made-up Shop {letter}", 'ref': 'LISTS', 'city': city}
            for letter, city in (('A', "Zurich"), ('B', "Ghent"), ('C', "Lima"))
        ])
        cls.filter = cls._save_filter(cls.anna, "Made-up shops", "[('ref', '=', 'LISTS')]", sort='["city desc"]')
        cls.template = cls.env['ir.exports'].create({
            'name': "Shops", 'resource': 'res.partner',
            'export_fields': [(0, 0, {'name': 'name'}), (0, 0, {'name': 'city'})],
        })
        cls.list = cls._new_list(cls.anna, recipient_ids=[(6, 0, (cls.anna | cls.boris).ids)])

    @classmethod
    def _save_filter(cls, user, name, domain, model='res.partner', **values):
        Filter = cls.env['ir.filters']
        owner = {'user_ids': [(6, 0, user.ids)]} if 'user_ids' in Filter._fields else {'user_id': user.id}
        return Filter.create({'name': name, 'model_id': model, 'domain': domain, **owner, **values})

    @classmethod
    def _new_list(cls, user, **values):
        return cls.env['list.email'].with_user(user).create({
            'name': "Shops this week", 'filter_id': cls.filter.id, 'export_id': cls.template.id,
            'recipient_ids': [(6, 0, user.ids)], **values,
        }).sudo()

    def _limit(self, model, domain):
        """ Add an access rule for everyone. """
        values = {'name': "Made-up rule", 'model_id': self.env['ir.model']._get_id(model)}
        if 'ir.access' in self.env:
            return self.env['ir.access'].create({**values, 'operation': 'crud', 'domain': domain})
        return self.env['ir.rule'].create({**values, 'domain_force': domain})

    def _run_due(self):
        """ Run the job as if every list were due, and return the new emails. """
        before = self.env['mail.mail'].search([])
        self.env['list.email'].search([('id', '!=', self.list.id)]).active = False
        self.list.next_date = fields.Datetime.now() - timedelta(minutes=1)
        self.env['list.email']._cron_send()
        return self.env['mail.mail'].search([]) - before

    def _mail_of(self, mails, user):
        return mails.filtered(lambda mail: mail.recipient_ids == user.partner_id)

    def _table(self, mail):
        sheet = load_workbook(io.BytesIO(mail.attachment_ids.raw)).active
        return [list(row) for row in sheet.iter_rows(values_only=True)]

    # ------------------------------------------------------------------
    # The file
    # ------------------------------------------------------------------

    def test_one_file_for_each_person(self):
        mails = self._run_due()
        self.assertEqual(mails.recipient_ids, (self.anna | self.boris).partner_id)
        for mail in mails:
            self.assertEqual(mail.subject, "Shops this week")
            self.assertEqual(mail.attachment_ids.name, "Shops this week.xlsx")
            self.assertIn("3 lines", mail.body_html)
            self.assertIn(f'/odoo/list.email/{self.list.id}', mail.body_html)
            self.assertEqual(self._table(mail), [
                ["Name", "City"],
                ["Made-up Shop A", "Zurich"], ["Made-up Shop C", "Lima"], ["Made-up Shop B", "Ghent"],
            ])
        self.assertEqual((self.list.state, self.list.failures), ('ready', 0))
        self.assertGreater(self.list.next_date, fields.Datetime.now())
        self.assertEqual(self.list.log_ids.state, 'done')

    def test_nothing_twice(self):
        self.assertEqual(len(self._run_due()), 2)
        before = self.env['mail.mail'].search_count([])
        self.env['list.email']._cron_send()
        self.assertEqual(self.env['mail.mail'].search_count([]), before)

    def test_each_person_sees_only_their_own_records(self):
        hidden = self.partners[0].id
        self._limit('res.partner', f"[(1, '=', 1)] if user.id != {self.boris.id} else [('id', '!=', {hidden})]")
        mails = self._run_due()
        self.assertEqual(len(self._table(self._mail_of(mails, self.anna))), 4)
        table = self._table(self._mail_of(mails, self.boris))
        self.assertEqual(len(table), 3)
        self.assertNotIn("Made-up Shop A", str(table))

    def test_the_owner_learns_nothing_about_the_others(self):
        """ Not how many records someone else got, and not their file. """
        self._limit('res.partner', f"[(1, '=', 1)] if user.id == {self.boris.id} else [('ref', '!=', 'LISTS')]")
        mails = self._run_due()
        self.assertEqual(mails.recipient_ids, self.boris.partner_id, "Anna sees none of them")
        self.assertEqual(self.list.log_ids.note, "Prepared for: Anna, Boris")
        attachment = mails.attachment_ids
        self.assertTrue(attachment)
        for user in (self.anna, self.clerk):
            with self.subTest(user=user.name):
                self.assertFalse(self.env['ir.attachment'].with_user(user).search([('id', '=', attachment.id)]))
                with self.assertRaises(AccessError):
                    attachment.with_user(user).read(['raw'])
                with self.assertRaises(AccessError):
                    mails.mail_message_id.with_user(user).read(['body'])
                with self.assertRaises(AccessError):
                    mails.with_user(user).read(['body_html'])

    def test_nothing_is_kept_after_sending(self):
        mails = self._run_due()
        attachments = mails.attachment_ids
        with self.mock_mail_gateway(mail_unlink_sent=True):
            mails.send()
        self.assertFalse(mails.exists())
        self.assertFalse(attachments.exists())

    def test_uid_is_the_person_who_gets_it(self):
        self.partners[0].user_id = self.anna
        self.partners[1].user_id = self.boris
        self.filter.domain = "[('ref', '=', 'LISTS'), ('user_id', '=', uid)]"
        mails = self._run_due()
        self.assertEqual(self._table(self._mail_of(mails, self.anna))[1:], [["Made-up Shop A", "Zurich"]])
        self.assertEqual(self._table(self._mail_of(mails, self.boris))[1:], [["Made-up Shop B", "Ghent"]])

    def test_columns_of_the_list_itself(self):
        self.list.export_id = False
        tags = self.env['res.partner.category'].create([{'name': "Red"}, {'name': "Blue"}])
        self.partners[0].category_id = tags
        labels, rows, more, _left_out = self.list._make_table(self.anna)
        self.assertFalse(more)
        self.assertEqual(len(rows), 3, "one line for each record, whatever its tags")
        self.assertIn("Email", labels)
        with patch.object(type(self.list), '_list_columns', lambda *args: {'name': None, 'category_id': None}):
            _labels, rows, _more, _left_out = self.list._make_table(self.anna)
        self.assertEqual({row[0]: set(filter(None, row[1].split(', '))) for row in rows}["Made-up Shop A"], {"Red", "Blue"})
        with patch.object(type(self.list), '_list_columns', lambda *args: {'category_id': None}):
            _labels, rows, _more, _left_out = self.list._make_table(self.anna)
        self.assertEqual(len(rows), 3)

    def _screen(self, domain, **values):
        """ Save the filter again, as if from a screen with these conditions. """
        action = self.env['ir.actions.act_window'].create({
            'name': "Made-up screen", 'res_model': 'res.partner', 'view_mode': 'list,form', 'domain': domain, **values,
        })
        self.filter.action_id = action.id
        return action

    def _names(self, user):
        return [row[0] for row in self.list._make_table(user)[1]]

    def test_the_conditions_of_the_screen_count_too(self):
        """ Odoo leaves them out of a saved filter. Without them, the unpaid
        customer invoices would come with the vendor bills. """
        self._screen("[('city', '=', 'Zurich')]")
        self.assertEqual(self._names(self.anna), ["Made-up Shop A"])
        self.assertEqual(self.list.with_user(self.boris).screen_name, "Made-up screen")
        self._screen("[('user_id', '=', uid)]")
        self.partners[1].user_id = self.boris
        self.assertEqual((self._names(self.anna), self._names(self.boris)), ([], ["Made-up Shop B"]))
        with self.subTest("a filter can't undo them"):
            self._screen("[('city', '=', 'Zurich')]")
            for domain in ("['|', ('ref', '=', 'LISTS'), (1, '=', 1)]", "['|', ('ref', '=', 'LISTS')]", "['|']"):
                self.filter.domain = domain
                try:
                    names = self._names(self.anna)
                except (ValueError, IndexError):  # not a list of conditions at all
                    continue
                self.assertFalse({"Made-up Shop B", "Made-up Shop C"}.intersection(names))
        with self.subTest("a screen that is about something else"):
            self.filter.domain = "[('ref', '=', 'LISTS')]"
            self._screen("[('code', '=', 'CH')]", res_model='res.country')
            self.assertEqual(len(self._names(self.anna)), 3)

    def test_a_screen_that_shows_archived_records(self):
        self.partners[0].active = False
        self._screen('[]')
        self.assertEqual(len(self._names(self.anna)), 2)
        self._screen('[]', context="{'active_test': False, 'search_default_x': 1, 'lang': 'xx_XX', 'made_up': unknown.thing}")
        with self.subTest("a context that can't be read"):
            self.assertEqual(len(self._names(self.anna)), 2)
        self._screen('[]', context="{'active_test': False, 'search_default_x': 1, 'lang': 'xx_XX', 'uid': 1}")
        self.assertEqual(len(self._names(self.anna)), 3)
        self.assertEqual(self.list._read_screen(self.anna)[1], {'active_test': False})

    def test_the_columns_and_titles_of_the_screen(self):
        self.list.export_id = False
        view = self.env['ir.ui.view'].create({
            'name': "Made-up list", 'model': 'res.partner', 'priority': 99, 'arch': """
                <list>
                    <field name="name" string="Seller" column_invisible="context.get('kind') != 'seller'"/>
                    <field name="name" string="Shop" column_invisible="context.get('kind') != 'shop'"/>
                    <field name="ref" column_invisible="True"/>
                    <field name="street" column_invisible="parent.id"/>
                    <field name="phone" optional="hide"/>
                    <field name="city" string="Town" optional="show"/>
                </list>""",
        })
        self._screen('[]', context="{'kind': 'shop'}", view_id=view.id)
        labels, rows, _more, _left_out = self.list._make_table(self.anna)
        self.assertEqual(labels, ["Shop", "Town"])
        self.assertIn(["Made-up Shop A", "Zurich"], rows)
        with self.subTest("a template keeps its own titles"):
            self.list.export_id = self.template
            self.assertEqual(self.list._make_table(self.anna)[0], ["Name", "City"])

    def test_a_screen_inside_another_record(self):
        parent = self.partners[2]
        self.partners[0].parent_id = parent
        action = self._screen("[('parent_id', '=', active_id)]")
        with self.subTest("which record isn't known"), self.assertRaises(ValidationError):
            self._new_list(self.anna)
        inside = self.env['ir.embedded.actions'].create({
            'name': "Shops", 'parent_action_id': action.id, 'action_id': action.id, 'parent_res_model': 'res.partner',
        })
        self.filter.write({'embedded_action_id': inside.id, 'embedded_parent_res_id': parent.id})
        rows = self._new_list(self.anna)._make_table(self.anna)[1]
        self.assertEqual([row[0] for row in rows], ["Made-up Shop A"])
        self.filter.embedded_action_id = self.env['ir.embedded.actions'].create({
            'name': "Code", 'parent_action_id': action.id, 'python_method': 'made_up', 'parent_res_model': 'res.partner',
        })
        with self.subTest("a screen that is opened with code"), self.assertRaises(ValidationError):
            self._new_list(self.anna)

    @mute_logger(LOGGER)
    def test_a_screen_that_changes_later(self):
        action = self._screen('[]')
        action.domain = "[('parent_id', '=', active_id)]"
        self.assertFalse(self._run_due(), "better no file than one with too much")
        self.assertIn("Use a menu that shows the full list", self.list.log_ids.note)

    def test_a_column_that_someone_may_not_read(self):
        self.patch(self.env['res.partner']._fields['city'], 'groups', 'base.group_system')
        self.filter.sort = '[]'
        mails = self._run_due()
        self.assertEqual(len(mails), 2)
        self.assertEqual(self._table(mails[0])[0], ["Name"])
        self.assertIn("rights to export them: City.", mails[0].body_html)
        self.assertEqual(self.list.log_ids.state, 'done')
        self.assertNotIn("City", self.list.log_ids.note)

    @mute_logger(LOGGER)
    def test_no_column_that_someone_may_read(self):
        self.patch(self.env['res.partner']._fields['city'], 'groups', 'base.group_system')
        self.filter.sort = '[]'
        self.template.export_fields.filtered(lambda line: line.name == 'name').unlink()
        self.assertFalse(self._run_due())
        self.assertIn("Boris: Odoo couldn't make this file.", self.list.log_ids.note)

    def test_a_date_that_excel_does_not_know(self):
        content = make_xlsx(["Day", "Moment"], [[date(1, 1, 1), datetime(1899, 1, 1)], [date(1900, 3, 1), datetime(2026, 1, 1, 8)]])
        rows = list(load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True))
        self.assertEqual(rows[1], ('0001-01-01', '1899-01-01 00:00:00'))
        self.assertEqual(rows[2], (datetime(1900, 3, 1), datetime(2026, 1, 1, 8)))

    def test_text_is_never_a_formula(self):
        self.partners[0].name = '=HYPERLINK("http://example.com","x")'
        self.partners[1].name = '{=1+1}'
        mail = self._mail_of(self._run_due(), self.anna)
        sheet = load_workbook(io.BytesIO(mail.attachment_ids.raw)).active
        self.assertEqual({cell.data_type for row in sheet.iter_rows() for cell in row}, {'s'})

    def test_kinds_of_values(self):
        self.template.export_fields = [
            (5,), (0, 0, {'name': 'create_date'}), (0, 0, {'name': 'active'}), (0, 0, {'name': 'color'}),
            (0, 0, {'name': 'partner_latitude'}), (0, 0, {'name': '.id'}), (0, 0, {'name': 'parent_id/name'}),
        ]
        mail = self._mail_of(self._run_due(), self.anna)
        header, first = self._table(mail)[:2]
        self.assertEqual(header[4:], ["ID", f"{self.env['res.partner']._fields['parent_id'].string}/Name"])
        self.assertEqual([type(value).__name__ for value in first[:2]], ['datetime', 'bool'])

    def test_a_long_list_is_cut_and_says_so(self):
        self.patch(list_email, 'MAX_ROWS', 2)
        mail = self._mail_of(self._run_due(), self.anna)
        self.assertEqual(len(self._table(mail)), 3)
        self.assertIn("first 2 lines", mail.body_html)

    def test_nothing_matches(self):
        self.filter.domain = "[('ref', '=', 'NOBODY')]"
        self.assertFalse(self._run_due())
        self.assertEqual(self.list.log_ids.state, 'done')
        self.list.send_empty = True
        mails = self._run_due()
        self.assertEqual(len(mails), 2)
        self.assertFalse(mails.attachment_ids)
        self.assertIn("Nothing matches", mails[0].body_html)

    def test_names_are_only_text(self):
        self.list.name = "<b>../../Shops</b>"
        mail = self._run_due()[0]
        self.assertNotIn("<b>", mail.body_html)
        self.assertNotIn("/", mail.attachment_ids.name)

    # ------------------------------------------------------------------
    # When something goes wrong
    # ------------------------------------------------------------------

    @mute_logger(LOGGER)
    def test_one_problem_does_not_stop_the_others(self):
        self.boris.email = False
        mails = self._run_due()
        self.assertEqual(mails.recipient_ids, self.anna.partner_id)
        self.assertEqual((self.list.state, self.list.failures, self.list.log_ids.state), ('ready', 0, 'failed'))

    def test_someone_who_may_no_longer_export(self):
        group = self.env.ref('base.group_allow_export')
        field = 'groups_id' if 'groups_id' in self.boris._fields else 'group_ids'
        self.boris.write({field: [(3, group.id)]})
        self.assertEqual(self._run_due().recipient_ids, self.anna.partner_id)
        self.assertIn("Boris may no longer export", self.list.log_ids.note)

    @mute_logger(LOGGER)
    def test_it_stops_after_three_failures_and_tells_the_owner(self):
        self.filter.domain = "[('no_such_field', '=', 1)]"
        self.assertFalse(self._run_due())
        self.assertFalse(self._run_due())
        self.assertEqual(self.list.state, 'ready')
        mails = self._run_due()
        self.assertEqual(self.list.state, 'stopped')
        self.assertEqual(mails.recipient_ids, self.anna.partner_id)
        self.assertIn("no longer sent", mails.body_html)
        self.assertFalse(self._run_due(), "a stopped list stays quiet")
        self.filter.domain = "[('ref', '=', 'LISTS')]"
        self.list.with_user(self.anna).action_restart()
        self.assertEqual((self.list.state, self.list.failures), ('ready', 0))
        self.assertEqual(len(self._run_due()), 2)

    def test_it_stops_when_the_filter_is_deleted(self):
        self.filter.unlink()
        self._run_due()
        self.assertEqual(self.list.state, 'stopped')
        self.assertIn("deleted", self.list.log_ids.note)

    def test_it_stops_when_the_owner_leaves(self):
        self.anna.active = False
        self.assertFalse(self._run_due())
        self.assertEqual(self.list.state, 'stopped')

    def test_everyone_who_got_it_left(self):
        """ Odoo leaves archived people out of a field without a word. """
        self.list.recipient_ids = self.boris
        self.boris.active = False
        mails = self._run_due()
        self.assertEqual((self.list.state, self.list.log_ids.state), ('stopped', 'failed'))
        self.assertIn("Nobody is left to send it to", self.list.log_ids.note)
        self.assertEqual(mails.recipient_ids, self.anna.partner_id, "the owner hears about it")
        self.assertIn("Nobody is left to send it to", mails.body_html)
        with self.subTest("it works again with someone else"):
            self.list.with_user(self.anna).recipient_ids = [(4, self.anna.id)]
            self.list.with_user(self.anna).action_restart()
            self.assertEqual(self._run_due().recipient_ids, self.anna.partner_id)

    def test_one_of_them_left(self):
        self.boris.active = False
        self.assertEqual(self._run_due().recipient_ids, self.anna.partner_id)
        self.assertEqual((self.list.state, self.list.log_ids.state), ('ready', 'done'))

    def test_a_run_that_was_cut_off(self):
        self.list.state = 'running'
        self.env['list.email']._cron_send()
        self.assertEqual((self.list.state, self.list.failures), ('ready', 1))
        self.assertIn("Odoo stopped", self.list.log_ids.note)

    def test_history_stays_short(self):
        self.patch(list_email, 'KEEP_HISTORY', 2)
        for _index in range(4):
            self._run_due()
        self.assertEqual(self.env['list.email.log'].search_count([('list_id', '=', self.list.id)]), 2)

    # ------------------------------------------------------------------
    # Schedule
    # ------------------------------------------------------------------

    def test_schedule(self):
        with self.subTest("a change moves the next email, and wakes Odoo up for it"):
            self.list.write({'frequency': 'day', 'hour': '5'})
            self.assertEqual(self.list.next_date.hour, 5)
            triggers = self.env['ir.cron.trigger'].search([('cron_id', '=', self.env.ref('lists_by_email.cron_send').id)])
            self.assertIn(self.list.next_date, triggers.mapped('call_at'))
        with self.subTest("no old email when it comes back from the archive"):
            self.list.active = False
            self.list.next_date = '2020-01-01 08:00:00'
            self.list.active = True
            self.assertGreater(self.list.next_date, fields.Datetime.now())
        for tz in (False, 'Made-up/Zone'):
            with self.subTest(tz=tz):
                self.env.cr.execute('UPDATE res_partner SET tz = %s WHERE id = %s', [tz or None, self.anna.partner_id.id])
                self.env.invalidate_all()
                self.list._plan()
        with self.assertRaises(ValidationError):
            self.list.month_day = 32

    # ------------------------------------------------------------------
    # Who may do what
    # ------------------------------------------------------------------

    def test_rights(self):
        with self.subTest("a recipient reads it, and changes nothing"):
            theirs = self.list.with_user(self.boris)
            self.assertEqual(theirs.name, "Shops this week")
            self.assertFalse(theirs.is_owner)
            self.assertTrue(theirs.is_recipient)
            for change in ({'name': "Mine"}, {'recipient_ids': [(4, self.clerk.id)]}):
                with self.assertRaises(AccessError):
                    theirs.write(change)
            with self.assertRaises(AccessError):
                theirs.unlink()
            with self.assertRaises(AccessError):
                theirs.action_restart()
            self._run_due()
            self.assertFalse(self.env['list.email.log'].with_user(self.boris).search([]))
        with self.subTest("others don't see it"):
            self.assertFalse(self.env['list.email'].with_user(self.clerk).search([]))
            for method in ('action_send_me', 'action_leave'):
                with self.assertRaises(AccessError):
                    getattr(self.list.with_user(self.clerk), method)()
        with self.subTest("nobody sets one up without the right to export"), self.assertRaises(AccessError):
            self._new_list(self.clerk)
        with self.subTest("nobody uses another name"), self.assertRaises(AccessError):
            self._new_list(self.boris, user_id=self.anna.id)
        with self.subTest("nobody hands theirs to someone else"), self.assertRaises(UserError):
            self.list.with_user(self.anna).user_id = self.boris
        with self.subTest("nobody uses another person's filter"), self.assertRaises(UserError):
            self._new_list(self.boris)
        with self.subTest("an administrator can"):
            self.list.with_user(self.admin).name = "Changed"

    def test_who_can_receive(self):
        portal = new_test_user(self.env, 'lists_portal', groups='base.group_portal')
        for user in (self.clerk, self.env['res.users']):
            with self.subTest(user=user.login), self.assertRaises(ValidationError):
                self.list.recipient_ids = user
        self.assertTrue(self.list._may_receive(self.boris))
        self.assertFalse(self.list._may_receive(portal))

    def test_filters_that_cannot_work(self):
        for domain in ("[('a', '=', context.get('b'))]", "[('id', '=', 9**9**9)]", "[__import__('os')]"):
            with self.subTest(domain=domain), self.assertRaises(ValidationError):
                self._new_list(self.anna, filter_id=self._save_filter(self.anna, domain, domain).id)
        other = self._save_filter(self.anna, "Countries", "[]", model='res.country')
        with self.assertRaises(ValidationError):
            self.list.filter_id = other

    # ------------------------------------------------------------------
    # Buttons and screen
    # ------------------------------------------------------------------

    def test_send_me(self):
        before = self.env['mail.mail'].search([])
        self.list.with_user(self.boris).action_send_me()
        mails = self.env['mail.mail'].search([]) - before
        self.assertEqual(mails.recipient_ids, self.boris.partner_id)
        self.assertFalse(mails.author_id)
        with self.assertRaises(AccessError):
            mails.attachment_ids.with_user(self.anna).read(['raw'])
        self.boris.email = False
        with self.assertRaises(UserError):
            self.list.with_user(self.boris).action_send_me()

    def test_leave(self):
        self.list.with_user(self.boris).action_leave()
        self.assertEqual(self.list.recipient_ids, self.anna)
        self.list.with_user(self.anna).action_leave()
        self.assertFalse(self.list.active)

    def test_screen(self):
        with Form(self.env['list.email'].with_user(self.anna)) as form:
            form.filter_id = self.filter
            self.assertEqual(form.name, "Made-up shops")
            self.assertEqual(form.model_name, 'res.partner')
            form.export_id = self.template
            form.frequency = 'month'
            form.month_day = 31
        saved = form.record
        self.assertEqual((saved.user_id, saved.recipient_ids), (self.anna, self.anna))
        self.assertTrue(saved.next_date)
        self.assertEqual(json.loads(self.filter.sort), ["city desc"])
