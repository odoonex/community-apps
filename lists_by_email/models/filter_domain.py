"""Work out the conditions of a saved filter for one person, today.

A browser saves conditions as text, like
``[('date', '<', context_today().strftime('%Y-%m-%d')), ('user_id', '=', uid)]``.
Odoo's server can't work out all of that itself, and anyone can save any text.
So only what is listed here is understood, and nothing is ever run as code.
"""
import ast
from datetime import date, datetime, time, timedelta, timezone

from dateutil.relativedelta import relativedelta

MAX_LENGTH = 50_000
CONSTANTS = {'true': True, 'false': False, 'none': None}
DELTA_ARGUMENTS = {
    'years', 'months', 'weeks', 'days', 'hours', 'minutes', 'seconds',
    'year', 'month', 'day', 'hour', 'minute', 'second', 'weekday',
}


class FilterError(ValueError):
    """The conditions hold something that isn't understood."""


class _Reader:

    def __init__(self, names, now, tz):
        self.names = names
        self.tz = tz
        self.now = now.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None, microsecond=0)

    def read(self, node):
        method = getattr(self, f'read_{type(node).__name__}', None)
        if method is None:
            self.refuse(node)
        return method(node)

    def refuse(self, node):
        raise FilterError(ast.unparse(node)[:100])

    def read_Constant(self, node):
        if node.value is not None and not isinstance(node.value, (bool, int, float, str)):
            self.refuse(node)
        return node.value

    def read_List(self, node):
        return [self.read(item) for item in node.elts]

    def read_Tuple(self, node):
        return tuple(self.read(item) for item in node.elts)

    def read_Name(self, node):
        if node.id in CONSTANTS:
            return CONSTANTS[node.id]
        if node.id == 'current_date':
            return self.now.strftime('%Y-%m-%d')
        if node.id not in self.names:
            self.refuse(node)
        return self.names[node.id]

    def read_UnaryOp(self, node):
        value = self.read(node.operand)
        if isinstance(node.op, ast.USub) and type(value) in (int, float, timedelta, relativedelta):
            return -value
        self.refuse(node)

    def read_BinOp(self, node):
        left, right = self.read(node.left), self.read(node.right)
        moments, spans = (date, datetime), (timedelta, relativedelta)
        plus, minus = isinstance(node.op, ast.Add), isinstance(node.op, ast.Sub)
        if (plus or minus) and isinstance(left, moments) and isinstance(right, spans):
            return left + right if plus else left - right
        if plus and isinstance(left, spans) and isinstance(right, moments):
            return right + left
        if plus and isinstance(left, list) and isinstance(right, list):
            # like "allowed_company_ids + [False]", in Odoo's own list of lots
            return left + right
        self.refuse(node)

    def read_Call(self, node):
        name = ast.unparse(node.func)
        args = [self.read(arg) for arg in node.args]
        kwargs = {kwarg.arg: self.read(kwarg.value) for kwarg in node.keywords}
        if None in kwargs:
            self.refuse(node)
        if name in ('context_today', 'datetime.date.today', 'datetime.datetime.now', 'now') and not args and not kwargs:
            return self.now if name.endswith('now') else self.now.date()
        whole = all(type(value) is int for value in [*args, *kwargs.values()])
        if name == 'relativedelta' and not args and whole and set(kwargs) <= DELTA_ARGUMENTS:
            return relativedelta(**kwargs)
        if name in ('datetime.timedelta', 'timedelta') and whole:
            return timedelta(*args, **kwargs)
        if name in ('datetime.datetime', 'datetime.date', 'datetime.time') and whole:
            return {'datetime': datetime, 'date': date, 'time': time}[name.split('.')[1]](*args, **kwargs)
        if name == 'datetime.datetime.combine' and len(args) == 2 and not kwargs \
                and isinstance(args[0], date) and isinstance(args[1], time):
            return datetime.combine(args[0], args[1])
        if name == 'time.strftime' and len(args) == 1 and isinstance(args[0], str):
            return self.now.strftime(args[0])
        if isinstance(node.func, ast.Attribute) and not kwargs:
            value = self.read(node.func.value)
            if node.func.attr == 'strftime' and isinstance(value, (date, time)) \
                    and len(args) == 1 and isinstance(args[0], str):
                return value.strftime(args[0])
            if node.func.attr == 'to_utc' and isinstance(value, datetime) and not args:
                return value.replace(tzinfo=self.tz).astimezone(timezone.utc).replace(tzinfo=None)
            if node.func.attr == 'date' and isinstance(value, datetime) and not args:
                return value.date()
        self.refuse(node)


def read_domain(text, names, now, tz):
    """ Return the conditions in ``text`` as a list.

    :param dict names: what words like ``uid`` stand for
    :param datetime now: the present time, in UTC and without a time zone
    :param tzinfo tz: the time zone of the person
    :raise FilterError: when something isn't understood
    """
    text = (text or '[]').strip()
    if len(text) > MAX_LENGTH:
        raise FilterError(text[:100])
    try:
        domain = _Reader(names, now, tz).read(ast.parse(text, mode='eval').body)
    except FilterError:
        raise
    except (SyntaxError, ValueError, TypeError, ArithmeticError, LookupError, RecursionError, MemoryError) as error:
        raise FilterError(text[:100]) from error
    if not isinstance(domain, (list, tuple)):
        raise FilterError(text[:100])
    return list(domain)
