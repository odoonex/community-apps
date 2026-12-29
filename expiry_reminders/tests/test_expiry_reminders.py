from datetime import date, datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import Form, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.expiry_reminders.models.expiry_document import ACTIVITY_TYPE, MANAGER_GROUP, ExpiryDocument
from odoo.addons.mail.tests.common import MockEmail

LOGGER = 'odoo.addons.expiry_reminders.models.expiry_document'
TODAY = date(2031, 3, 10)
NOON = datetime(2031, 3, 10, 12)


@tagged('post_install', '-at_install')
class TestExpiryReminders(MockEmail, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['expiry.document'].search([]).active = False
        cls.anna = cls._user('anna')
        cls.boris = cls._user('boris')
        cls.boss = cls._user('boss', f'base.group_user,{MANAGER_GROUP}')
        cls.supplier = cls.env['res.partner'].create({'name': "Made-up Supplier", 'is_company': True})
        cls.kind = cls.env['expiry.kind'].create({'name': "Made-up kind", 'first_days': 30, 'last_days': 7})
        cls.document = cls._new(cls.anna, 40)

    @classmethod
    def _user(cls, name, groups='base.group_user', **values):
        return new_test_user(
            cls.env, f'expiry_{name}', groups=groups, name=name.title(),
            **{'email': f'{name}@example.com', 'tz': 'UTC', 'notification_type': 'email', **values})

    @classmethod
    def _new(cls, user, days, **values):
        """ Add a document that is valid for so many days more. """
        return cls.env['expiry.document'].with_user(user).create({
            'name': "Liability insurance", 'kind_id': cls.kind.id, 'partner_id': cls.supplier.id,
            'expiry_date': TODAY + timedelta(days=days), 'user_id': user.id, **values,
        }).sudo()

    def _run(self, days=0, hour=12):
        """ Run the job some days later, and return the new messages. """
        sent = [('model', '=', 'expiry.document'), ('message_type', '=', 'user_notification')]
        before = self.env['mail.message'].search(sent)
        with patch.object(fields.Datetime, 'now', lambda *args: NOON.replace(hour=hour) + timedelta(days=days)):
            self.env['expiry.document']._cron_remind()
        return self.env['mail.message'].search(sent, order='id') - before

    def _activities(self, document=None):
        return (document or self.document).activity_search([ACTIVITY_TYPE])

    # ------------------------------------------------------------------
    # Reminders
    # ------------------------------------------------------------------

    def test_three_reminders(self):
        """ One on each of the three days, and nothing on the days between. """
        sent = {day: self._run(day).mapped('subject') for day in range(45)}
        self.assertEqual({day: subjects for day, subjects in sent.items() if subjects}, {
            10: ["Liability insurance expires in 30 days"],
            33: ["Liability insurance expires in 7 days"],
            40: ["Liability insurance expires today"],
        })
        self.assertEqual(len(self._activities()), 1)
        self.assertEqual(self.document.reminded_on, TODAY + timedelta(days=40))

    def test_what_a_reminder_says(self):
        self.document.number = 'P-123'
        message = self._run(10)
        self.assertEqual(message.partner_ids, self.anna.partner_id)
        self.assertEqual((message.model, message.res_id), ('expiry.document', self.document.id))
        for text in ("Liability insurance", "Made-up Supplier", "04/19/2031", "P-123", "04/12/2031"):
            self.assertIn(text, message.body)
        mail = self.env['mail.mail'].search([('mail_message_id', '=', message.id)])
        self.assertEqual(mail.recipient_ids, self.anna.partner_id)
        self.assertIn(f'res_id={self.document.id}', mail.body_html)
        self.assertNotIn("System", mail.body_html)
        self.assertNotIn("next reminder", self._run(40).body)

    def test_activity(self):
        self._run(10)
        activity = self._activities()
        self.assertEqual(activity.user_id, self.anna)
        self.assertEqual(activity.date_deadline, self.document.expiry_date)
        # done without a new date: it comes back with the next reminder
        activity.with_user(self.anna).action_feedback(feedback="I called them")
        self.assertFalse(self._activities())
        self._run(33)
        self.assertEqual(self._activities().user_id, self.anna)

    def test_no_second_reminder(self):
        self.document.last_days = 0
        self.assertEqual([day for day in range(45) if self._run(day)], [10, 40])

    def test_only_on_the_last_day(self):
        self.document.write({'first_days': 0, 'last_days': 0})
        self.assertEqual([day for day in range(45) if self._run(day)], [40])

    def test_late_start(self):
        """ When the job didn't run for a while, only the last reminder counts. """
        self.assertEqual(self._run(36).mapped('subject'), ["Liability insurance expires in 4 days"])
        self.assertFalse(self._run(37))

    def test_already_expired(self):
        self.document.active = False
        self._new(self.anna, -3)
        self.assertEqual(self._run().mapped('subject'), ["Liability insurance expired on 03/07/2031"])
        self.assertFalse(self._run(1))

    def test_tomorrow(self):
        self.document.last_days = 1
        self.assertEqual(self._run(39).subject, "Liability insurance expires tomorrow")

    def test_time_zones(self):
        """ The day changes, and the morning comes, where the person is. """
        self.anna.tz = 'Pacific/Auckland'
        self.assertFalse(self._run(9, hour=11))  # midnight has passed, but it is night
        self.assertTrue(self._run(9, hour=20))
        self.document.step_done = 0
        self.anna.tz = 'America/Chicago'
        self.assertFalse(self._run(10, hour=11))
        self.assertTrue(self._run(10, hour=13))

    def test_unknown_time_zone(self):
        self.env.cr.execute("UPDATE res_partner SET tz = 'Mars/Base' WHERE id = %s", [self.anna.partner_id.id])
        self.env.invalidate_all()
        self.assertTrue(self._run(10))

    def test_language(self):
        self.env['res.lang']._activate_lang('fr_FR')
        self.anna.lang = 'fr_FR'
        self.assertIn("19/04/2031", self._run(10).body)

    def test_inbox(self):
        self.anna.notification_type = 'inbox'
        message = self._run(10)
        self.assertEqual(message.notification_ids.notification_type, 'inbox')
        self.assertFalse(self.env['mail.mail'].search([('mail_message_id', '=', message.id)]))

    def test_one_failure_does_not_stop_the_others(self):
        other = self._new(self.boris, 40, name="Other")
        original = ExpiryDocument._remind

        def remind(document, step, today):
            if document == self.document:
                raise ValueError("made up")
            return original(document, step, today)

        with patch.object(ExpiryDocument, '_remind', remind), mute_logger(LOGGER):
            self.assertEqual(self._run(10).mapped('subject'), ["Other expires in 30 days"])
        self.assertEqual((self.document.step_done, other.step_done), (0, 1))
        self.assertEqual(self._run(11).partner_ids, self.anna.partner_id)

    # ------------------------------------------------------------------
    # Who
    # ------------------------------------------------------------------

    def test_responsible_left(self):
        self._run(10)
        self.anna.active = False
        messages = self._run(33)
        self.assertIn(self.boss.partner_id, messages.partner_ids)
        self.assertNotIn(self.anna.partner_id, messages.partner_ids)
        self.assertIn("instead of Anna", messages[0].body)
        self.assertIn(self.boss, self._activities().user_id)
        self.assertNotIn(self.anna, self._activities().user_id)

    def test_nobody_left(self):
        self.anna.active = False
        with patch.object(ExpiryDocument, '_people_to_remind', lambda document: document.env['res.users']):
            with self.assertLogs(LOGGER, 'WARNING'):
                self.assertFalse(self._run(10))
        self.assertEqual(self._run(11).partner_ids & self.boss.partner_id, self.boss.partner_id)

    def test_activity_given_to_a_colleague(self):
        self._run(10)
        self._activities().user_id = self.boris
        self.assertEqual(self._run(33).partner_ids, (self.anna | self.boris).partner_id)
        self.assertEqual(self._activities().user_id, self.boris)

    def test_new_responsible(self):
        self._run(10)
        self.document.with_user(self.anna).user_id = self.boris
        self.assertEqual(self._activities().user_id, self.boris)
        self.assertEqual(self._run(33).partner_ids, self.boris.partner_id)

    # ------------------------------------------------------------------
    # Renewing
    # ------------------------------------------------------------------

    def _renew(self, days, document=None, user=None, **values):
        wizard = self.env['expiry.renew'].with_user(user or self.anna).create({
            'document_id': (document or self.document).id, 'expiry_date': TODAY + timedelta(days=days), **values})
        with patch.object(fields.Datetime, 'now', lambda *args: NOON):
            wizard.action_save()

    def _file(self):
        return self.env['ir.attachment'].search([
            ('res_model', '=', 'expiry.document'), ('res_id', '=', self.document.id), ('res_field', '=', 'file')])

    def test_renew(self):
        self.document.with_user(self.anna).write({'file': 'b2xk', 'file_name': 'old.txt'})
        self._run(40)
        self._renew(405, file='bmV3', file_name='new.txt')
        self.assertEqual(self.document.expiry_date, TODAY + timedelta(days=405))
        self.assertEqual((self.document.step_done, self.document.file_name), (0, 'new.txt'))
        self.assertFalse(self._activities())
        self.assertEqual(bytes(self._file().raw), b'new')
        kept = self.document.message_ids.attachment_ids
        self.assertEqual((kept.name, bytes(kept.raw)), ('old.txt', b'old'))
        self.assertEqual([day for day in range(370, 410) if self._run(day)], [375, 398, 405])

    def test_renew_without_a_file(self):
        self.document.write({'file': 'b2xk', 'file_name': 'old.txt'})
        self._renew(405)
        self.assertFalse(self._file())
        self.assertFalse(self.document.file_name)
        self.assertEqual(self.document.message_ids.attachment_ids.name, 'old.txt')

    def test_renew_to_an_earlier_day(self):
        for days in (40, 39):
            with self.assertRaises(ValidationError):
                self._renew(days)

    def test_short_extension(self):
        """ Twenty more days is not a renewal: the activity stays, with the new day. """
        self.document.expiry_date = TODAY + timedelta(days=5)
        self._run()
        self._renew(20)
        self.assertEqual(self._activities().date_deadline, TODAY + timedelta(days=20))
        self.assertEqual([day for day in range(25) if self._run(day)], [13, 20])

    def test_archive(self):
        self._run(10)
        self.document.active = False
        self.assertFalse(self._activities())
        self.assertFalse(self._run(33))
        self.document.active = True
        self.assertTrue(self._run(34))

    # ------------------------------------------------------------------
    # Days and status
    # ------------------------------------------------------------------

    def test_days_come_from_the_kind(self):
        other = self.env['expiry.kind'].create({'name': "Slow", 'first_days': 90, 'last_days': 45})
        self.document.first_days = 20
        self.assertEqual(self.document.remind_date, TODAY + timedelta(days=20))
        self.kind.first_days = 25
        self.assertEqual(self.document.first_days, 20)
        self.document.kind_id = other
        self.assertEqual((self.document.first_days, self.document.last_days), (90, 45))

    def test_wrong_days(self):
        for first, last in ((5, 6), (-1, -1), (5, -1), (99999, 1)):
            for record in (self.document, self.kind):
                with self.assertRaises(ValidationError), self.cr.savepoint():
                    record.write({'first_days': first, 'last_days': last})

    def test_status(self):
        today = fields.Date.context_today(self.document)
        for days, state in ((31, 'valid'), (30, 'soon'), (0, 'soon'), (-1, 'expired')):
            self.document.expiry_date = today + timedelta(days=days)
            self.assertEqual((self.document.state, self.document.days_left), (state, days))

    def test_form(self):
        with Form(self.env['expiry.document'].with_user(self.anna)) as form:
            form.name = "Fire permit"
            form.expiry_date = TODAY
            form.kind_id = self.kind
            self.assertEqual((form.first_days, form.remind_date), (30, TODAY - timedelta(days=30)))
        self.assertEqual(form.record.user_id, self.anna)

    # ------------------------------------------------------------------
    # Access
    # ------------------------------------------------------------------

    def _sees(self, user, document=None):
        return bool(self.env['expiry.document'].with_user(user).search([('id', '=', (document or self.document).id)]))

    def test_who_sees_it(self):
        self.assertTrue(self._sees(self.anna))
        self.assertTrue(self._sees(self.boss))
        self.assertFalse(self._sees(self.boris))
        with self.assertRaises(AccessError), mute_logger('odoo.addons.base.models.ir_rule', 'odoo.addons.base.models.ir_access'):
            self.document.with_user(self.boris).read(['name'])

    def test_followers_only_read(self):
        self.document.message_subscribe(partner_ids=self.boris.partner_id.ids)
        document = self.document.with_user(self.boris)
        self.assertEqual(document.name, "Liability insurance")
        document.message_post(body="I have the new one here")
        with self.assertRaises(AccessError), self.cr.savepoint():
            document.name = "Changed"
        with self.assertRaises(AccessError), self.cr.savepoint():
            self._renew(405, user=self.boris)

    def test_add_for_a_colleague(self):
        document = self._new(self.anna, 40, user_id=self.boris.id)
        self.assertTrue(self._sees(self.anna, document))
        self.assertTrue(self._sees(self.boris, document))
        document.with_user(self.boris).name = "Corrected"
        self.assertEqual(self._run(10).partner_ids, (self.anna | self.boris).partner_id)

    def test_hand_over_twice(self):
        """ Whoever gives a document away still sees it. """
        self.document.with_user(self.anna).user_id = self.boris
        self.document.message_unsubscribe(partner_ids=self.boris.partner_id.ids)
        self.document.with_user(self.boris).user_id = self.boss
        self.assertTrue(self._sees(self.boris))

    def test_companies(self):
        other = self.env['res.company'].create({'name': "Made-up Branch"})
        self.boss.company_ids += other
        document = self._new(self.boss, 40, company_id=other.id)
        Document = self.env['expiry.document'].with_user(self.boss)
        main = self.env.company
        self.assertFalse(Document.with_context(allowed_company_ids=main.ids).search([('id', '=', document.id)]))
        self.assertTrue(Document.with_context(allowed_company_ids=other.ids).search([('id', '=', document.id)]))
        self.assertIn(self.boss.partner_id, self._run(10).partner_ids)

    def test_renew_window_hides_other_documents(self):
        renew = self.env['expiry.renew'].with_user(self.boris).create({
            'document_id': self.document.id, 'expiry_date': TODAY + timedelta(days=405)})
        with self.assertRaises(AccessError):
            renew.read(['old_date'])
        with self.assertRaises(AccessError):
            renew.action_save()

    def test_kinds_are_for_administrators(self):
        with self.assertRaises(AccessError):
            self.kind.with_user(self.anna).name = "Mine"
        self.kind.with_user(self.boss).name = "Ours"

    # ------------------------------------------------------------------
    # Contacts
    # ------------------------------------------------------------------

    def test_contact_counts_what_its_reader_sees(self):
        person = self.env['res.partner'].create({'name': "Made-up Person", 'parent_id': self.supplier.id})
        self._new(self.boris, 10, partner_id=person.id)
        for user, company, child in ((self.anna, 1, 0), (self.boris, 1, 1), (self.boss, 2, 1)):
            partners = (self.supplier | person).with_user(user)
            self.assertEqual(partners.mapped('expiry_document_count'), [company, child])
        action = self.supplier.with_user(self.boss).action_expiry_documents()
        self.assertEqual(self.env['expiry.document'].with_user(self.boss).search_count(action['domain']), 2)

    def test_views(self):
        for view in ('list', 'form', 'kanban', 'calendar', 'search'):
            self.env['expiry.document'].with_user(self.anna).get_view(view_type=view)
        view = self.env.ref('base.view_partner_form')
        self.assertIn('expiry_document_count', self.env['res.partner'].with_user(self.anna).get_view(view.id)['arch'])

    def test_job(self):
        with patch.object(fields.Datetime, 'now', lambda *args: NOON + timedelta(days=10)):
            self.env.ref('expiry_reminders.cron_remind').ir_actions_server_id.run()
        self.assertEqual(self.document.step_done, 1)
