from datetime import datetime
from zoneinfo import ZoneInfo

from odoo.tests import BaseCase, tagged

from odoo.addons.lists_by_email.models.next_moment import next_moment


@tagged('post_install', '-at_install')
class TestNextMoment(BaseCase):

    def _next(self, after, frequency, tz='UTC', weekday=0, month_day=1, hour=8):
        after = datetime.fromisoformat(after)
        moment = next_moment(after, frequency, weekday, month_day, hour, ZoneInfo(tz))
        self.assertGreater(moment, after)
        return moment.isoformat(' ', 'minutes')

    def test_day(self):
        self.assertEqual(self._next('2026-03-02 07:59', 'day'), '2026-03-02 08:00')
        self.assertEqual(self._next('2026-03-02 08:00', 'day'), '2026-03-03 08:00')

    def test_workday(self):
        self.assertEqual(self._next('2026-03-06 09:00', 'workday'), '2026-03-09 08:00')  # Friday to Monday

    def test_week(self):
        self.assertEqual(self._next('2026-03-02 09:00', 'week'), '2026-03-09 08:00')
        self.assertEqual(self._next('2026-03-02 09:00', 'week', weekday=6), '2026-03-08 08:00')

    def test_month(self):
        self.assertEqual(self._next('2026-01-31 09:00', 'month', month_day=31), '2026-02-28 08:00')
        self.assertEqual(self._next('2026-02-28 09:00', 'month', month_day=31), '2026-03-31 08:00')
        self.assertEqual(self._next('2028-02-01 09:00', 'month', month_day=30), '2028-02-29 08:00')
        self.assertEqual(self._next('2026-12-02 09:00', 'month'), '2027-01-01 08:00')

    def test_the_clock_of_the_owner(self):
        # 8:00 in Chicago is 14:00 in winter, and 13:00 in summer
        self.assertEqual(self._next('2026-03-07 13:00', 'day', 'America/Chicago'), '2026-03-07 14:00')
        self.assertEqual(self._next('2026-03-07 14:00', 'day', 'America/Chicago'), '2026-03-08 13:00')
        # still Sunday there, although Monday in UTC
        self.assertEqual(self._next('2026-03-02 03:00', 'week', 'America/Chicago', weekday=6, hour=22), '2026-03-02 04:00')
        # already Monday there
        self.assertEqual(self._next('2026-03-01 18:00', 'week', 'Pacific/Auckland'), '2026-03-01 19:00')

    def test_an_hour_that_is_skipped_or_comes_twice(self):
        self.assertEqual(self._next('2026-03-08 07:00', 'day', 'America/Chicago', hour=2), '2026-03-08 08:00')
        first = self._next('2026-11-01 05:00', 'day', 'America/Chicago', hour=1)
        self.assertEqual(first, '2026-11-01 06:00')
        self.assertEqual(self._next(first, 'day', 'America/Chicago', hour=1), '2026-11-02 07:00')
