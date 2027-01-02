import base64
import csv
import io
from datetime import timedelta

from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

OPTIONS = {
    'quoting': '"', 'separator': ',', 'encoding': 'utf-8', 'has_headers': True,
    'date_format': '%Y-%m-%d', 'datetime_format': '', 'float_thousand_separator': ',',
    'float_decimal_separator': '.', 'limit': 2000, 'skip': 0, 'sheets': [], 'sheet': '',
    'import_skip_records': [], 'import_set_empty_fields': [], 'fallback_values': {},
    'name_create_enabled_fields': {}, 'advanced': True, 'keep_matches': False, 'tracking_disable': True,
}
LINES = ['name', 'phone', 'child_ids/name', 'child_ids/type', 'child_ids/phone']


class ImportCase(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True, no_reset_password=True))
        cls.Partner = cls.env['res.partner']

    def wizard(self, rows, model='res.partner', name='contacts.csv', env=None):
        if isinstance(rows, bytes):
            content = rows
        else:
            stream = io.StringIO()
            csv.writer(stream).writerows(rows)
            content = stream.getvalue().encode()
        env = env or self.env
        return env['base_import.import'].create({
            'res_model': model,
            'file': env['advanced.import']._attachment_raw(content),
            'file_name': name,
            'file_type': 'text/csv' if name.endswith('.csv') else
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })

    def call(self, wizard, fields, dryrun=False, settings=None, **options):
        options = dict(OPTIONS, **options)
        if settings is not False:
            options['advanced_import'] = settings or {}
        with mute_logger('odoo.sql_db'):
            return wizard.execute_import(fields, [str(field or '') for field in fields], options, dryrun=dryrun)

    def check(self, rows, fields, settings=None, **options):
        """ Like the screen: every batch, until the end. """
        return self.check_wizard(self.wizard(rows, **options.pop('wizard', {})), fields, settings, **options)

    def check_wizard(self, wizard, fields, settings=None, **options):
        problems, skip, found = [], options.pop('skip', 0), None
        while True:
            found = self.call(wizard, fields, True, settings, skip=skip, **options)['advanced']
            problems += found['problems']
            if not found['next']:
                return problems, found
            skip = found['next']

    def run_import(self, rows, fields, settings=None, **options):
        wizard = self.wizard(rows, **options.pop('wizard', {}))
        return self.run_wizard(wizard, fields, settings, **options)

    def run_wizard(self, wizard, fields, settings=None, **options):
        skip, ids = options.pop('skip', 0), []
        while True:
            result = self.call(wizard, fields, False, settings, skip=skip, **options)
            ids += result['ids']
            if result['advanced']['failed'] or not result['advanced']['next']:
                return wizard.advanced_import_id, ids, result['advanced']
            skip = result['advanced']['next']

    def later(self, records, created=False):
        """ Somebody works on these records after the import, or makes them then. """
        self.env.flush_all()
        for column in ('create_date', 'write_date') if created else ('write_date',):
            self.env.cr.execute(
                'UPDATE "%s" SET "%s" = "%s" + %%s WHERE id = ANY(%%s)' % (records._table, column, column),
                [timedelta(days=1), records.ids])
        records.invalidate_recordset()


@tagged('post_install', '-at_install')
class TestCheck(ImportCase):

    def test_row_numbers(self):
        """ The number is the one that Excel shows: header, blank rows and batches count. """
        rows = [['Name', 'Country'], ['A', 'Belgium'], [], ['B', 'Belgium'], ['C', 'Belgiumm'], ['D', 'Nowhere']]
        problems, _found = self.check(rows, ['name', 'country_id'], limit=2)
        self.assertEqual([(p['from'], p['letter'], p['value']) for p in problems], [
            (5, 'B', 'Belgiumm'), (6, 'B', 'Nowhere')])
        self.assertIn('Belgium', problems[0]['hint'])
        self.assertFalse(problems[1]['hint'])
        self.assertFalse(self.Partner.search([('name', 'in', ['A', 'B', 'C', 'D'])]))

    def test_every_wrong_date_and_number(self):
        rows = [['Name', 'Limit', 'Seen']] + [
            ['P1', '1,200.50', '2026-01-31'], ['P2', 'abc', '2026-02-31'], ['P3', '$ 15', 'soon'], ['P4', 'n/a', '']]
        model = self.env['res.currency.rate']
        problems, _found = self.check(
            [['Date', 'Rate', 'Currency']] + [
                ['2020-01-31', '1.5', 'USD'], ['2020-02-31', 'abc', 'USD'], ['soon', '2', 'USD'], ['2020-03-01', 'x', 'USD']],
            ['name', 'company_rate', 'currency_id'], wizard={'model': model._name})
        self.assertEqual(
            [(p['from'], p['field'], p['value']) for p in problems],
            [(3, 'company_rate', 'abc'), (3, 'name', '2020-02-31'), (4, 'name', 'soon'), (5, 'company_rate', 'x')])
        self.assertTrue(rows)

    def test_more_than_ten(self):
        """ Odoo stops after ten records that can't be saved. The check doesn't. """
        rows = [['ID', 'Name', 'Type']] + [
            ['adv_%d' % i, '' if i % 2 else 'N%d' % i, 'contact'] for i in range(60)]
        problems, found = self.check(rows, ['id', 'name', 'type'])
        self.assertEqual([p['from'] for p in problems], [i + 2 for i in range(60) if i % 2])
        self.assertTrue(found['complete'])

    def test_error_of_the_batch_isnt_on_the_first_row(self):
        code = self.env['res.country'].search([], limit=1).code
        rows = [['Name', 'Code'], ['New Land', 'QX'], ['Same Code', code]]
        problems, _found = self.check(rows, ['name', 'code'], wizard={'model': 'res.country'})
        self.assertEqual([p['from'] for p in problems], [3])

    def test_reference_to_an_earlier_batch(self):
        rows = [['ID', 'Name', 'Parent']] + [
            ['adv_h%d' % i, 'H%d' % i, 'adv_h0' if i == 5 else ''] for i in range(6)]
        fields = ['id', 'name', 'parent_id/id']
        problems, _found = self.check(rows, fields, limit=2)
        self.assertFalse(problems)
        _history, ids, found = self.run_import(rows, fields, limit=2)
        self.assertFalse(found['failed'])
        self.assertEqual(self.Partner.browse(ids[5]).parent_id.id, ids[0])

    def test_reference_to_a_later_row(self):
        rows = [['ID', 'Name', 'Parent'], ['adv_k', 'Kid', 'adv_p'], ['adv_p', 'Parent', '']]
        problems, _found = self.check(rows, ['id', 'name', 'parent_id/id'])
        self.assertEqual([p['from'] for p in problems], [2])
        self.assertIn('3', problems[0]['hint'])

    def test_spaces_and_capitals(self):
        rows = [['Name', 'Country'], ['A', 'Belgium '], ['B', 'belgium'], ['C', ' BELGIUM']]
        _history, ids, found = self.run_import(rows, ['name', 'country_id'])
        self.assertFalse(found['problems'])
        self.assertEqual(self.Partner.browse(ids).country_id, self.env.ref('base.be'))

    def test_no_guessing(self):
        """ A country is also found by its code, so "Nowhere" looks like NO, Norway. """
        rows = [['Name', 'Country'], ['A', 'Nowhere'], ['B', 'Bel%'], ['C', 'Belgium_']]
        problems, _found = self.check(rows, ['name', 'country_id'])
        self.assertEqual([p['from'] for p in problems], [2, 3, 4])

    def test_same_name_twice_is_a_warning(self):
        self.Partner.create([{'name': 'Twin', 'is_company': True}, {'name': 'Twin', 'is_company': True}])
        rows = [['Name', 'Parent'], ['Kid', 'Twin']]
        problems, _found = self.check(rows, ['name', 'parent_id'])
        self.assertEqual([p['level'] for p in problems], ['warning'])
        _history, ids, found = self.run_import(rows, ['name', 'parent_id'])
        self.assertFalse(found['failed'])
        self.assertEqual(len(ids), 1)

    def test_ambiguous_dates(self):
        rows = [['Date', 'Rate', 'Currency'], ['03/04/2020', '1.5', 'USD'], ['05/06/2020', '1.6', 'USD']]
        fields, options = ['name', 'company_rate', 'currency_id'], {'wizard': {'model': 'res.currency.rate'}}
        _problems, found = self.check(rows, fields, date_format='%m/%d/%Y', **options)
        self.assertEqual(len(found['notices']), 1)
        self.assertIn('4 March 2020', found['notices'][0])
        options = {'wizard': {'model': 'res.currency.rate'}}
        _problems, found = self.check(rows + [['12/31/2020', '1', 'USD']], fields, date_format='%m/%d/%Y', **options)
        self.assertFalse(found['notices'])

    def test_empty_cells_work_like_odoo_with_a_notice(self):
        rows = [['ID', 'Name', 'Phone'], ['adv_e', 'E', '+32 1']]
        fields = ['id', 'name', 'phone']
        _history, ids, _found = self.run_import(rows, fields)
        rows[1][2] = ''
        _problems, found = self.check(rows, fields)
        self.assertEqual(len(found['notices']), 1)
        self.run_import(rows, fields)
        self.assertFalse(self.Partner.browse(ids).phone)

    def test_a_check_saves_nothing(self):
        before = self.env['advanced.import'].search_count([])
        self.check([['Name'], ['Nobody']], ['name'])
        self.assertFalse(self.Partner.search([('name', '=', 'Nobody')]))
        self.assertEqual(self.env['advanced.import'].search_count([]), before)

    def test_problem_in_a_real_import(self):
        """ The batches before it stay, and the history knows them. """
        rows = [['Name', 'Country']] + [['R%d' % i, 'Nowhere' if i == 4 else 'Belgium'] for i in range(6)]
        history, ids, found = self.run_import(rows, ['name', 'country_id'], limit=2)
        self.assertTrue(found['failed'])
        self.assertEqual(len(ids), 4)
        self.assertEqual(history.created_count, 4)
        self.assertTrue(history.stopped)
        self.assertEqual(self.Partner.search_count([('name', 'in', ['R4', 'R5'])]), 0)

    def test_failed_import_leaves_no_history(self):
        history, _ids, found = self.run_import([['Name', 'Country'], ['A', 'Nowhere']], ['name', 'country_id'])
        self.assertTrue(found['failed'])
        self.assertFalse(history)


@tagged('post_install', '-at_install')
class TestWholeRecords(ImportCase):
    """ A record with lines is imported as a whole or left out as a whole. """

    def rows(self):
        return [
            ['Name', 'Phone', 'Line', 'Type', 'Line Phone'],
            ['Inv 1', '1', 'L11', 'contact', '11'],
            ['', '', 'L12', 'contact', '12'],
            ['Inv 2', '2', 'L21', 'contact', '21'],
            ['', '', 'L22', 'wrong', '22'],
            ['', '', 'L23', 'contact', '23'],
            ['Inv 3', '3', 'L31', 'contact', '31'],
        ]

    def left_out(self, wizard, problems):
        """ What the screen sends for the bad rows. """
        texts = {row: [] for problem in problems for row in problem['rows']}
        for problem in problems:
            texts[problem['from']].append(problem['message'])
        return sorted([row, ' '.join(text)] for row, text in texts.items())

    def read_rows(self, content):
        import openpyxl  # noqa: PLC0415
        sheet = openpyxl.load_workbook(io.BytesIO(base64.b64decode(content))).active
        return [[cell or '' for cell in row] for row in sheet.iter_rows(values_only=True)]

    def round_trip(self, rows, limit=2000, bad=(4, 5, 6), fix=None):
        """ Leave out the bad records, import the rest, fix the file and import it. """
        wizard = self.wizard(rows)
        problems, _found = self.check_wizard(wizard, LINES, limit=limit)
        self.assertEqual(sorted({row for p in problems for row in p['rows']}), list(bad))
        left_out = self.left_out(wizard, problems)
        settings = {'exclude': [row for row, _text in left_out]}
        self.assertEqual(self.check_wizard(wizard, LINES, settings, limit=limit)[0], [])
        _history, ids, found = self.run_wizard(wizard, LINES, settings, limit=limit)
        self.assertFalse(found['failed'])

        content = wizard.advanced_problem_rows(dict(OPTIONS), left_out)
        exported = self.read_rows(content)
        self.assertEqual([row[:5] for row in exported[1:]], [[*rows[number - 1]] for number in bad])
        for row in exported[1:]:
            fix(row)
        # the file goes back in as it came out, with the column for the problem
        second = self.wizard(exported, name='bad rows.csv')
        fields = [*LINES, False]
        self.assertEqual(self.check_wizard(second, fields, limit=limit)[0], [])
        _history, more, found = self.run_wizard(second, fields, limit=limit)
        self.assertFalse(found['failed'])
        return self.Partner.browse(ids + more), exported, problems

    def assertTree(self, partners, tree):
        self.assertEqual({p.name: sorted(p.child_ids.mapped('name')) for p in partners}, tree)
        self.assertEqual(self.Partner.search_count([('name', '=like', 'Inv _'), ('parent_id', '=', False)]), len(tree))

    def test_bad_line(self):
        def fix(row):
            row[3] = 'contact'
        for limit in (2000, 1, 2, 3):
            with self.subTest(limit=limit), self.env.cr.savepoint() as savepoint:
                partners, exported, problems = self.round_trip(self.rows(), limit=limit, fix=fix)
                self.assertTree(partners, {
                    'Inv 1': ['L11', 'L12'], 'Inv 2': ['L21', 'L22', 'L23'], 'Inv 3': ['L31']})
                # the row with the problem is the line, and the text is beside it
                self.assertEqual([p['from'] for p in problems], [5])
                self.assertEqual([bool(row[5]) for row in exported[1:]], [False, True, False])
                savepoint.rollback()

    def test_bad_parent(self):
        rows = self.rows()
        rows[4][3] = 'contact'
        fields_rows = [[*row, country] for row, country in zip(
            rows, ['Country', 'Belgium', '', 'Nowhere', '', '', 'Belgium'])]
        fields = [*LINES, 'country_id']
        wizard = self.wizard(fields_rows)
        problems, _found = self.check_wizard(wizard, fields, limit=2)
        self.assertEqual([(p['from'], p['rows']) for p in problems], [(4, [4, 5, 6])])

    def test_bad_date_or_number_in_a_line(self):
        """ These are found before Odoo puts the record together. """
        if 'account.move' not in self.env:
            self.skipTest("needs Invoicing")
        fields = ['partner_id', 'move_type', 'invoice_line_ids/name', 'invoice_line_ids/price_unit']
        partner = self.Partner.create({'name': 'Invoice Customer'})
        rows = [
            ['Customer', 'Type', 'Line', 'Price'],
            [partner.name, 'out_invoice', 'L1', '10'], ['', '', 'L2', 'ten'], ['', '', 'L3', '30'],
            [partner.name, 'out_invoice', 'M1', '5'],
        ]
        problems, _found = self.check(rows, fields, wizard={'model': 'account.move'})
        self.assertEqual([(p['from'], p['rows']) for p in problems], [(3, [2, 3, 4])])

    def test_same_external_id_is_one_record(self):
        rows = [['ID', 'Name', 'Country'], ['adv_s', 'S', 'Belgium'], ['adv_t', 'T', 'Belgium'], ['adv_s', 'S', 'Nowhere']]
        problems, _found = self.check(rows, ['id', 'name', 'country_id'])
        self.assertEqual([p['rows'] for p in problems], [[2, 4]])

    def test_record_bigger_than_a_batch(self):
        rows = [self.rows()[0], ['Inv 1', '1', 'L0', 'contact', '']] + [
            ['', '', 'L%d' % i, 'contact', ''] for i in range(1, 9)] + [['Inv 2', '', 'M', 'contact', '']]
        _history, ids, found = self.run_import(rows, LINES, limit=3)
        self.assertFalse(found['failed'])
        self.assertEqual([len(p.child_ids) for p in self.Partner.browse(ids)], [9, 1])

    def test_child_of_a_record_that_is_left_out(self):
        rows = [['ID', 'Name', 'Country', 'Parent'], ['adv_a', 'A', 'Nowhere', ''], ['adv_b', 'B', 'Belgium', 'adv_a']]
        fields = ['id', 'name', 'country_id', 'parent_id/id']
        problems, _found = self.check(rows, fields, {'exclude': [2]})
        self.assertEqual([p['from'] for p in problems], [3])
        self.assertIn('left out', problems[0]['hint'])

    def test_excel_with_blank_rows_and_dates(self):
        import openpyxl  # noqa: PLC0415
        import datetime  # noqa: PLC0415
        book = openpyxl.Workbook()
        sheet = book.active
        for row in (['Date', 'Rate', 'Currency'], [datetime.date(2020, 1, 5), 1.5, 'USD'], [], [],
                    [datetime.date(2020, 1, 6), 'x', 'USD']):
            sheet.append(row)
        sheet.append([])
        stream = io.BytesIO()
        book.save(stream)
        wizard = self.wizard(stream.getvalue(), 'res.currency.rate', 'rates.xlsx')
        problems, _found = self.check_wizard(wizard, ['name', 'company_rate', 'currency_id'])
        number = next(i for i, row in enumerate(sheet.iter_rows(values_only=True), 1) if row[1] == 'x')
        self.assertEqual([p['from'] for p in problems], [number])
        exported = self.read_rows(wizard.advanced_problem_rows(dict(OPTIONS), [[number, 'Bad']]))
        self.assertEqual(str(exported[1][0])[:10], '2020-01-06')
        self.assertEqual(exported[1][1:], ['x', 'USD', 'Bad'])

    def test_problem_column_isnt_mapped(self):
        wizard = self.wizard([['Name', 'Problem (not imported)'], ['A', 'x']])
        matches = wizard.parse_preview(dict(OPTIONS))['matches']
        self.assertEqual({int(key) for key in matches}, {0})

    def test_keep_problem_rows(self):
        wizard = self.wizard([['Name', 'Country'], ['A', 'Nowhere'], ['B', 'Belgium']])
        history, _ids, _found = self.run_wizard(wizard, ['name', 'country_id'], {'exclude': [2]})
        wizard.advanced_keep_problem_rows(dict(OPTIONS), [[2, 'Not known']])
        self.assertTrue(history.left_out_file)
        self.assertEqual(history.left_out_name, 'contacts - rows left out.xlsx')


@tagged('post_install', '-at_install')
class TestMatch(ImportCase):

    def setUp(self):
        super().setUp()
        self.old = self.Partner.create({'name': 'Old', 'email': 'One@Example.com', 'phone': '1'})
        self.rows = [['Name', 'Email', 'Phone'], ['New Name', 'one@example.com ', '2'], ['Two', 'two@example.com', '3']]
        self.fields = ['name', 'email', 'phone']

    def test_update(self):
        history, ids, _found = self.run_import(
            self.rows, self.fields, {'match_field': 'email', 'match_action': 'update'})
        self.assertEqual(ids[0], self.old.id)
        self.assertEqual((self.old.name, self.old.phone), ('New Name', '2'))
        self.assertEqual((history.created_count, history.updated_count), (1, 1))

    def test_skip_across_batches(self):
        settings = {'match_field': 'email', 'match_action': 'skip'}
        rows = self.rows + [['Three', 'three@example.com', ''], ['Four', 'four@example.com', '']]
        history, ids, _found = self.run_import(rows, self.fields, settings, limit=1)
        self.assertEqual(self.Partner.browse(ids).mapped('name'), ['Two', 'Three', 'Four'])
        self.assertEqual((self.old.name, history.skipped_count), ('Old', 1))
        again, ids, _found = self.run_import(rows, self.fields, settings)
        self.assertFalse(ids)
        self.assertEqual(again.skipped_count, 4)

    def test_same_key_twice(self):
        settings = {'match_field': 'email', 'match_action': 'update'}
        problems, _found = self.check(self.rows + [['Two again', 'TWO@example.com', '']], self.fields, settings)
        self.assertEqual([p['from'] for p in problems], [4])
        self.old.copy({'email': 'one@example.com'})
        problems, _found = self.check(self.rows, self.fields, settings)
        self.assertEqual([p['from'] for p in problems], [2])

    def test_lines_stay_with_their_record(self):
        rows = [['Name', 'Email', 'Line'], ['Old', 'one@example.com', 'L1'], ['', '', 'L2'], ['N', 'n@example.com', 'L3'], ['', '', 'L4']]
        fields = ['name', 'email', 'child_ids/name']
        _history, ids, _found = self.run_import(rows, fields, {'match_field': 'email', 'match_action': 'skip'})
        self.assertEqual(self.Partner.browse(ids).child_ids.mapped('name'), ['L3', 'L4'])
        self.assertFalse(self.old.child_ids)
        self.run_import(rows, fields, {'match_field': 'email', 'match_action': 'update'})
        self.assertEqual(sorted(self.old.child_ids.mapped('name')), ['L1', 'L2'])

    def test_match_fields(self):
        names = self.env['base_import.import'].advanced_match_fields('res.partner')
        self.assertIn('email', names)
        self.assertNotIn('country_id', names)


@tagged('post_install', '-at_install')
class TestUndo(ImportCase):

    def undo(self, history, **values):
        wizard = self.env['advanced.import.undo'].create({'import_id': history.id, **values})
        self.assertTrue(wizard.summary)
        return wizard.action_undo()

    def test_undo_new_records(self):
        rows = [['ID', 'Name', 'Line']] + [['adv_u%d' % i, 'U%d' % i, 'Line %d' % i] for i in range(5)]
        history, ids, _found = self.run_import(rows, ['id', 'name', 'child_ids/name'], limit=2)
        self.assertEqual(history.created_count, 5)
        self.undo(history)
        self.assertEqual([(line.state, line.reason) for line in history.line_ids], [('undone', False)] * 10)
        self.assertFalse(self.Partner.browse(ids).exists())
        self.assertFalse(self.Partner.search([('name', '=like', 'Line _')]))
        self.assertFalse(self.env['ir.model.data'].search([('name', '=like', 'adv_u_')]))
        self.assertEqual(history.state, 'undone')
        with self.assertRaises(UserError):
            history.action_undo()

    def test_undo_changes(self):
        tags = self.env['res.partner.category'].create([{'name': 'AdvTagA'}, {'name': 'AdvTagB'}])
        image = base64.b64encode(base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='))
        partner = self.Partner.create({
            'name': 'Before', 'phone': '1', 'country_id': self.env.ref('base.fr').id, 'category_id': tags[0].ids,
            'comment': '<p>Hello</p>', 'active': True,
        })
        self.env['ir.model.data'].create({
            'module': '__import__', 'name': 'adv_c', 'model': 'res.partner', 'res_id': partner.id})
        rows = [['ID', 'Name', 'Phone', 'Country', 'Tags', 'Notes'], ['adv_c', 'After', '', 'Belgium', 'AdvTagB', 'Bye']]
        history, _ids, _found = self.run_import(
            rows, ['id', 'name', 'phone', 'country_id', 'category_id', 'comment'])
        self.assertEqual((partner.name, partner.phone, partner.category_id), ('After', False, tags[1]))
        self.assertEqual(history.updated_count, 1)
        self.undo(history)
        self.assertEqual(
            (partner.name, partner.phone, partner.country_id, partner.category_id),
            ('Before', '1', self.env.ref('base.fr'), tags[0]))
        self.assertIn('Hello', partner.comment)
        self.assertEqual(history.state, 'undone')
        self.assertTrue(image)

    def test_undo_keeps_later_changes(self):
        rows = [['ID', 'Name', 'Phone'], ['adv_d', 'D', '1']]
        fields = ['id', 'name', 'phone']
        _history, ids, _found = self.run_import(rows, fields)
        rows[1][1:] = ['D2', '2']
        history, _ids, _found = self.run_import(rows, fields)
        partner = self.Partner.browse(ids)
        partner.phone = '3'
        self.undo(history)
        self.assertEqual((partner.name, partner.phone), ('D', '3'))
        self.assertEqual(history.state, 'part')
        self.assertIn('Phone', history.line_ids.reason)

    def test_same_record_twice_in_a_file(self):
        rows = [['ID', 'Name'], ['adv_w', 'W0']]
        _history, ids, _found = self.run_import(rows, ['id', 'name'])
        history, _ids, _found = self.run_import([*rows, ['adv_w', 'W1'], ['adv_w', 'W2']], ['id', 'name'])
        partner = self.Partner.browse(ids)
        self.assertEqual(partner.name, 'W2')
        self.undo(history)
        self.assertEqual(partner.name, 'W0')
        self.assertEqual(history.state, 'undone')

    def test_record_in_use_stays(self):
        history, ids, _found = self.run_import([['Name'], ['Used'], ['Free']], ['name'])
        self.env.flush_all()
        other = self.Partner.create({'name': 'Kid', 'parent_id': ids[0]})
        self.later(other, created=True)
        self.undo(history)
        self.assertEqual(self.Partner.browse(ids).exists().mapped('name'), ['Used'])
        self.assertEqual(history.state, 'part')
        self.assertIn('used by', history.line_ids.filtered(lambda line: line.state == 'kept').reason)

    def test_changed_record_stays_unless_asked(self):
        history, ids, _found = self.run_import([['Name'], ['C1'], ['C2']], ['name'])
        partners = self.Partner.browse(ids)
        self.later(partners[0])
        wizard = self.env['advanced.import.undo'].create({'import_id': history.id})
        self.assertEqual(wizard.changed_count, 1)
        wizard.action_undo()
        self.assertEqual(partners.exists(), partners[0])
        self.assertEqual(history.state, 'part')
        self.undo(history, include_changed=True)
        self.assertFalse(partners.exists())
        self.assertEqual(history.state, 'undone')

    def test_record_and_lines_stay_together(self):
        rows = [['Name', 'Line'], ['F1', 'F1 a'], ['', 'F1 b'], ['F2', 'F2 a'], ['F3', 'F3 a']]
        history, ids, _found = self.run_import(rows, ['name', 'child_ids/name'])
        one, two, three = self.Partner.browse(ids)
        self.later(one)     # the record itself changed
        other = self.Partner.create({'name': 'Kid', 'parent_id': two.child_ids.id})
        self.later(other, created=True)     # a line is used elsewhere
        self.undo(history)
        self.assertEqual(sorted(one.child_ids.mapped('name')), ['F1 a', 'F1 b'])
        self.assertEqual(two.exists().child_ids.mapped('name'), ['F2 a'])
        self.assertFalse(three.exists())
        self.assertFalse(self.Partner.search([('name', '=', 'F3 a')]))
        self.undo(history, include_changed=True)
        self.assertFalse(self.Partner.search([('name', '=like', 'F1%')]))
        self.assertTrue(two.exists())

    def test_tag_used_later(self):
        rows = [['Name', 'Tags'], ['T1', 'AdvLater']]
        history, ids, _found = self.run_import(
            rows, ['name', 'category_id'], name_create_enabled_fields={'category_id': True})
        tag = self.env['res.partner.category'].search([('name', '=', 'AdvLater')])
        other = self.Partner.create({'name': 'Other', 'category_id': tag.ids})
        self.later(other, created=True)
        self.undo(history)
        self.assertFalse(self.Partner.browse(ids).exists())
        self.assertEqual(other.category_id, tag)

    def test_values_made_on_the_way(self):
        rows = [['Name', 'Tags'], ['T1', 'AdvNewTag'], ['T2', 'AdvNewTag']]
        history, ids, _found = self.run_import(
            rows, ['name', 'category_id'], name_create_enabled_fields={'category_id': True})
        tag = self.env['res.partner.category'].search([('name', '=', 'AdvNewTag')])
        self.assertEqual(len(tag), 1)
        self.assertEqual(history.line_ids.filtered('linked').mapped('res_id'), tag.ids)
        self.undo(history)
        self.assertFalse(tag.exists())
        self.assertFalse(self.Partner.browse(ids).exists())

    def test_user_takes_its_contact_along(self):
        rows = [['Name', 'Login'], ['Adv User', 'adv_user_login']]
        history, ids, _found = self.run_import(rows, ['name', 'login'], wizard={'model': 'res.users'})
        partner = self.env['res.users'].browse(ids).partner_id
        self.assertEqual(history.line_ids.filtered('linked').mapped('res_id'), partner.ids)

    def test_lines_of_an_updated_record(self):
        parent = self.Partner.create({'name': 'Parent', 'child_ids': [(0, 0, {'name': 'Kid', 'phone': '1'})]})
        kid = parent.child_ids
        data = self.env['ir.model.data']
        data.create([
            {'module': '__import__', 'name': 'adv_lp', 'model': 'res.partner', 'res_id': parent.id},
            {'module': '__import__', 'name': 'adv_lk', 'model': 'res.partner', 'res_id': kid.id},
        ])
        rows = [['ID', 'Line ID', 'Line', 'Phone'], ['adv_lp', 'adv_lk', 'Kid', '2'], ['', 'adv_ln', 'Kid Two', '3']]
        history, _ids, found = self.run_import(rows, ['id', 'child_ids/id', 'child_ids/name', 'child_ids/phone'])
        self.assertFalse(found['failed'], found['problems'])
        self.assertEqual((kid.phone, len(parent.child_ids)), ('2', 2))
        self.undo(history)
        self.assertEqual((kid.phone, parent.child_ids), ('1', kid))
        self.assertEqual(history.state, 'undone')

    def test_translations(self):
        self.env['res.lang']._activate_lang('fr_FR')
        tag = self.env['res.partner.category'].create({'name': 'Gold'})
        tag.with_context(lang='fr_FR').name = 'Or'
        self.env['ir.model.data'].create({
            'module': '__import__', 'name': 'adv_tr', 'model': tag._name, 'res_id': tag.id})
        history, _ids, _found = self.run_import(
            [['ID', 'Name'], ['adv_tr', 'Silver']], ['id', 'name'], wizard={'model': tag._name})
        self.assertEqual(tag.name, 'Silver')
        self.undo(history)
        self.assertEqual((tag.name, tag.with_context(lang='fr_FR').name), ('Gold', 'Or'))

    def test_pictures(self):
        def png(color):
            from PIL import Image  # noqa: PLC0415
            stream = io.BytesIO()
            Image.new('RGB', (4, 4), color).save(stream, 'PNG')
            return base64.b64encode(stream.getvalue()).decode()
        rows = [['ID', 'Name', 'Image'], ['adv_i', 'I', png('red')]]
        fields = ['id', 'name', 'image_1920']
        _history, ids, _found = self.run_import(rows, fields)
        partner = self.Partner.browse(ids)
        before = self.env['res.partner']._fields['image_1920']
        from odoo.addons.advanced_import.models.values import read_value  # noqa: PLC0415
        red = read_value(partner, before.name)[0]
        rows[1][2] = png('blue')
        history, _ids, _found = self.run_import(rows, fields)
        self.assertNotEqual(read_value(partner, before.name)[0], red)
        self.undo(history)
        self.assertEqual(read_value(partner, before.name)[0], red)
        # files of their own, sent after the rows
        history, _ids, _found = self.run_import([['ID', 'Name'], ['adv_i', 'I2']], ['id', 'name'])
        self.Partner.with_context(import_file=True, advanced_import_history_id=history.id).load(
            ['.id', 'image_1920'], [[str(partner.id), png('green')]])
        self.assertNotEqual(read_value(partner, before.name)[0], red)
        self.undo(history)
        self.assertEqual(read_value(partner, before.name)[0], red)

    def test_without_the_screen(self):
        """ Other code that calls Odoo's import gets Odoo's own answer, and a history too. """
        wizard = self.wizard([['Name', 'Country'], ['N1', 'Belgium'], ['N2', 'Nowhere']])
        result = self.call(wizard, ['name', 'country_id'], settings=False)
        self.assertNotIn('advanced', result)
        self.assertEqual(result['messages'][0]['rows'], {'from': 1, 'to': 1})
        self.assertFalse(wizard.advanced_import_id)
        wizard = self.wizard([['Name'], ['N3']])
        result = self.call(wizard, ['name'], settings=False)
        self.assertEqual(wizard.advanced_import_id.created_count, 1)
        self.undo(wizard.advanced_import_id)
        self.assertFalse(self.Partner.browse(result['ids']).exists())

    def test_who_can_undo(self):
        groups = 'base.group_user,base.group_partner_manager'
        one = new_test_user(self.env, 'adv_one', groups=groups)
        two = new_test_user(self.env, 'adv_two', groups=groups)
        wizard = self.wizard([['Name'], ['Mine']], env=self.env(user=one))
        self.call(wizard, ['name'])
        history = wizard.advanced_import_id
        self.assertEqual(history.sudo().user_id, one)
        self.assertFalse(self.env['advanced.import'].with_user(two).search([('id', '=', history.id)]))
        with self.assertRaises(AccessError):
            history.with_user(two).sudo()._check_undo()
        with self.assertRaises(AccessError):
            history.with_user(one).write({'name': 'x'})
        undo = self.env['advanced.import.undo'].with_user(one).create({'import_id': history.id})
        undo.action_undo()
        self.assertFalse(self.Partner.search([('name', '=', 'Mine')]))

    def test_needs_the_right_to_delete(self):
        one = new_test_user(self.env, 'adv_three', groups='base.group_user,base.group_partner_manager')
        wizard = self.wizard([['Name'], ['Locked']], env=self.env(user=one))
        ids = self.call(wizard, ['name'])['ids']
        manager = self.env.ref('base.group_partner_manager')
        name = 'group_ids' if 'group_ids' in one._fields else 'groups_id'
        one.write({name: [(3, manager.id)]})
        history = wizard.advanced_import_id
        self.env['advanced.import.undo'].with_user(one).create({'import_id': history.id}).action_undo()
        self.assertTrue(self.Partner.browse(ids).exists())
        self.assertEqual(history.sudo().state, 'part')

    def test_old_values_go_away(self):
        _history, ids, _found = self.run_import([['ID', 'Name'], ['adv_g', 'G']], ['id', 'name'])
        history, _ids, _found = self.run_import([['ID', 'Name'], ['adv_g', 'G2']], ['id', 'name'])
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE advanced_import SET create_date = create_date - interval '100 days' WHERE id = %s", [history.id])
        history.invalidate_recordset()
        self.env['advanced.import']._gc_old_values()
        self.assertEqual((history.state, len(history.line_ids)), ('expired', 0))
        self.assertEqual(self.Partner.browse(ids).name, 'G2')
