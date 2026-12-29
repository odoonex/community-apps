"""When the next email is due. Plain dates, so that it is easy to test."""
from calendar import monthrange
from datetime import datetime, time, timedelta, timezone


def next_moment(after, frequency, weekday, month_day, hour, tz):
    """ Return the first due moment later than ``after``. Both are in UTC and
    without a time zone.

    :param str frequency: ``'day'``, ``'workday'``, ``'week'`` or ``'month'``
    :param int weekday: 0 for Monday, only used for ``'week'``
    :param int month_day: 1 to 31, only used for ``'month'``. In a shorter month
        it is the last day.
    :param int hour: 0 to 23, on the clock of ``tz``
    """
    day = after.replace(tzinfo=timezone.utc).astimezone(tz).date()
    while True:
        if (
            frequency == 'day'
            or (frequency == 'workday' and day.weekday() < 5)
            or (frequency == 'week' and day.weekday() == weekday)
            or (frequency == 'month' and day.day == min(month_day, monthrange(day.year, day.month)[1]))
        ):
            moment = datetime.combine(day, time(hour), tzinfo=tz)
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
            if moment > after:
                return moment
        day += timedelta(days=1)
