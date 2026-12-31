from datetime import datetime
from zoneinfo import ZoneInfo

from odoo.tests import BaseCase, tagged

from odoo.addons.lists_by_email.models.filter_domain import FilterError, read_domain


@tagged('post_install', '-at_install')
class TestFilterDomain(BaseCase):

    def _read(self, text):
        # 21:30 on Sunday 1 March in Chicago, and already Monday in UTC
        return read_domain(text, {'uid': 7, 'allowed_company_ids': [1, 3]}, datetime(2026, 3, 2, 3, 30), ZoneInfo('America/Chicago'))

    def test_understood(self):
        for text, expected in {
            '[]': [],
            '': [],
            "['|', ('a', '=', True), ['b', 'in', [1, -2.5, None]]]": ['|', ('a', '=', True), ['b', 'in', [1, -2.5, None]]],
            "[('a', '=', true), ('b', '=', false)]": [('a', '=', True), ('b', '=', False)],
            "[('user_id', '=', uid)]": [('user_id', '=', 7)],
            "[('d', '=', context_today().strftime('%Y-%m-%d'))]": [('d', '=', '2026-03-01')],
            "[('company_id', 'in', allowed_company_ids + [False])]": [('company_id', 'in', [1, 3, False])],
            "[('d', '=', current_date)]": [('d', '=', '2026-03-01')],
            "[('d', '=', time.strftime('%Y-01-01'))]": [('d', '=', '2026-01-01')],
            "[('d', '>', '-30d')]": [('d', '>', '-30d')],
            "[('d', '<', (context_today() - relativedelta(months=1)).strftime('%Y-%m-%d'))]": [('d', '<', '2026-02-01')],
            "[('d', '<', (context_today() + datetime.timedelta(days=-1)).strftime('%Y-%m-%d'))]": [('d', '<', '2026-02-28')],
            "[('d', '<', (context_today() + relativedelta(weeks=-1, days=1, weekday=0)).strftime('%Y-%m-%d'))]":
                [('d', '<', '2026-02-23')],
            "[('d', '>=', datetime.datetime.combine(context_today(), datetime.time(0,0,0)).to_utc()"
            ".strftime('%Y-%m-%d %H:%M:%S'))]": [('d', '>=', '2026-03-01 06:00:00')],
            "[('d', '>=', datetime.datetime.now())]": [('d', '>=', datetime(2026, 3, 1, 21, 30))],
        }.items():
            with self.subTest(text=text):
                self.assertEqual(self._read(text), expected)

    def test_refused(self):
        for text in (
            'hello', '7', "'text'", '[', "[('a', '=', context.get('b'))]", "[('a', '=', active_id)]",
            "[('a', '=', 9**9**9)]", "[('a', '=', 'x' * 10**9)]", "[x for x in (1, 2)]", "[(lambda: 1)()]",
            "[().__class__.__bases__]", "[uid.__class__]", "[__import__('os').system('true')]",
            "[relativedelta(days=10**9)]", "[context_today() + relativedelta(years=99999)]",
            "[datetime.datetime(0, 1, 1)]", "[datetime.datetime(9999, 12, 31, 23).to_utc()]",
            "[datetime.timedelta(days=99999999999)]", "[relativedelta(day=1.5)]", "[relativedelta(**uid)]",
            "[relativedelta(weekday=9)]", '(' * 5000, '-' * 40000 + '1', "[" + "1," * 30000 + "]", "[b'x']", "[...]",
            "[('a', 'in', allowed_company_ids + 1)]", "[('a', 'in', allowed_company_ids * 9)]", "[('a', '=', 'x' + 'y')]",
            "[('a', '=', context_today().replace(year=1))]", "[f'{uid}']",
        ):
            with self.subTest(text=text[:60]), self.assertRaises(FilterError):
                self._read(text)
