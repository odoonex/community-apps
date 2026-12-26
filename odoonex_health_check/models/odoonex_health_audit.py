import logging
import shlex
import time
from datetime import timedelta

import psycopg2
from babel.dates import format_timedelta

from odoo import api, models
from odoo.exceptions import AccessError
from odoo.tools import str2bool
from odoo.tools.misc import babel_locale_parse, get_lang

_logger = logging.getLogger(__name__)

CATEGORIES = [
    ('database', 'Database'),
    ('files', 'Files'),
    ('apps', 'Apps and Views'),
    ('operations', 'Jobs, Mail and Backups'),
    ('security', 'Security'),
    ('server', 'Server Setup'),
]
SEVERITIES = [
    ('low', 'Low'),
    ('medium', 'Medium'),
    ('high', 'High'),
    ('critical', 'Critical'),
]
SEVERITY_RANK = {severity: rank for rank, (severity, _label) in enumerate(SEVERITIES)}

# A scan runs inside a web request or a scheduled job. Both have a time limit
# (two minutes unless somebody changed it), so a scan stops well before that.
SCAN_SECONDS = 60
QUERY_SECONDS = 5
# Rows that a finding keeps as evidence. The title always has the full count.
MAX_ROWS = 25

DEFAULT_LIMITS = {
    'job_late_minutes': 60,
    'mail_stuck_minutes': 120,
    'backup_max_age_hours': 26,
}


class CheckSkipped(Exception):
    """A check can't be made here, for the reason given.

    The findings that the check made earlier stay as they are, because nobody
    knows whether they still hold.
    """


class OdoonexHealthAudit(models.AbstractModel):
    """The checks, and what they share.

    A check is a method that only reads. It returns a list of findings, made
    with ``_finding``, or raises ``CheckSkipped``. To add a check from another
    app, inherit this model and add a line to ``_get_checks``.
    """
    _name = 'odoonex.health.audit'
    _description = 'Health Check Engine'

    @api.model
    def _get_checks(self):
        """Return ``(code, category, name)``. The method is ``_check_<code>``."""
        return []

    @api.model
    def _check_is_admin(self):
        if not self.env.is_system():
            raise AccessError(self.env._("Only administrators can use the server health check."))

    # ------------------------------------------------------------------
    # Running
    # ------------------------------------------------------------------

    @api.model
    def _run_checks(self, codes=None):
        """Run the checks one by one and return what each of them said.

        Each check gets its own savepoint and time limit, so that one that
        breaks or takes too long can't spoil the others.
        """
        results = []
        deadline = time.monotonic() + SCAN_SECONDS
        # PostgreSQL shows its statistics as they were at the first look in a transaction.
        self._sql("SELECT pg_stat_clear_snapshot()")
        [(old_timeout,)] = self._sql("SELECT current_setting('statement_timeout')")
        for code, category, name in self._get_checks():
            if codes is not None and code not in codes:
                continue
            result = {'code': code, 'category': category, 'name': name, 'findings': [], 'message': False}
            started = time.monotonic()
            if started > deadline:
                result.update(status='skipped', message=self.env._(
                    "The scan ran out of time before this check."))
                results.append(result)
                continue
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        "SELECT set_config('statement_timeout', %s, true)", [f'{QUERY_SECONDS}s'])
                    # The check may use Python for a while, for example to look at files.
                    audit = self.with_context(health_check_deadline=min(started + 15, deadline))
                    result['findings'] = getattr(audit, f'_check_{code}')()
                result['status'] = 'found' if result['findings'] else 'passed'
            except CheckSkipped as reason:
                result.update(status='skipped', message=str(reason))
            except psycopg2.errors.QueryCanceled:
                result.update(status='skipped', message=self.env._(
                    "Stopped after %s seconds, to keep the database free for your users.", QUERY_SECONDS))
            except psycopg2.errors.InsufficientPrivilege:
                result.update(status='skipped', message=self.env._(
                    "Odoo's database user isn't allowed to read this."))
            except Exception as error:  # noqa: BLE001 one broken check must not hide the others
                _logger.warning("Health check %s could not run", code, exc_info=True)
                result.update(status='failed', message=self.env._(
                    "This check broke (%s). The server log has the details.", type(error).__name__))
            result['seconds'] = time.monotonic() - started
            results.append(result)
        self.env.cr.execute("SELECT set_config('statement_timeout', %s, true)", [old_timeout])
        return results

    @api.model
    def _out_of_time(self):
        return time.monotonic() > self.env.context.get('health_check_deadline', float('inf'))

    @api.model
    def _finding(self, key, severity, title, why, advice, columns=None, rows=None,
                 command=None, records=None, fix=None):
        """Describe one problem.

        :param key: what tells this finding from others of the same check. It
            has to stay the same from scan to scan.
        :param columns, rows: the evidence, as a small table
        :param command: a command or setting to copy
        :param records: the Odoo records it is about
        :param fix: ``(label, explanation, values)`` when ``_fix_<code>`` can repair it
        """
        rows = [[self._cell(value) for value in row] for row in rows or []]
        label, explanation, values = fix or (False, False, False)
        return {
            'key': str(key),
            'severity': severity,
            'title': title,
            'why': why,
            'advice': advice,
            'evidence': {
                'columns': list(columns or []),
                'rows': rows[:MAX_ROWS],
                'more': max(len(rows) - MAX_ROWS, 0),
            } if rows else False,
            'command': command or False,
            'target_model': records._name if records else False,
            'target_ids': records.ids[:1000] if records else False,
            'fix_label': label,
            'fix_explanation': explanation,
            'fix_values': values,
        }

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------

    @api.model
    def _sql(self, query, params=None):
        self.env.cr.execute(query, params)
        return self.env.cr.fetchall()

    @api.model
    def _get_parameter(self, key):
        # Odoo 20 has other methods for this than 18 and 19. A search works on all.
        return self.env['ir.config_parameter'].sudo().search([('key', '=', key)], limit=1).value or ''

    @api.model
    def _set_parameter(self, key, value):
        parameter = self.env['ir.config_parameter'].sudo().search([('key', '=', key)], limit=1)
        if parameter:
            parameter.value = value
        else:
            parameter.create({'key': key, 'value': value})

    @api.model
    def _get_limit(self, name):
        """Read one of our limits, and use its default if it isn't a positive number."""
        try:
            value = int(self._get_parameter(f'odoonex_health_check.{name}') or 0)
        except ValueError:
            value = 0
        return value if 0 < value < 1_000_000 else DEFAULT_LIMITS[name]

    @api.model
    def _is_neutralized(self):
        return str2bool(self._get_parameter('database.is_neutralized'), False)

    @api.model
    def _skip_when_neutralized(self):
        if self._is_neutralized():
            raise CheckSkipped(self.env._(
                "This is a neutralized copy of a database, so its jobs and mail are off on purpose."))

    # ------------------------------------------------------------------
    # Wording
    # ------------------------------------------------------------------

    @api.model
    def _cell(self, value):
        if value is None or value is False:
            return ''
        if value is True:
            return self.env._("Yes")
        if isinstance(value, timedelta):
            return self._format_age(value)
        if hasattr(value, 'strftime'):
            return value.strftime('%Y-%m-%d')
        if isinstance(value, int):
            return f'{value:,}'
        return str(value)

    @api.model
    def _format_age(self, delta):
        locale = babel_locale_parse(get_lang(self.env).code)
        return format_timedelta(delta, threshold=1.5, locale=locale)

    @api.model
    def _format_size(self, size):
        units = ['bytes', 'KB', 'MB', 'GB', 'TB']
        size = float(size or 0)
        while abs(size) >= 1024 and len(units) > 1:
            size /= 1024
            units.pop(0)
        return f'{size:.0f} {units[0]}' if units[0] == 'bytes' else f'{size:.1f} {units[0]}'

    @api.model
    def _shell(self, *words):
        return ' '.join(shlex.quote(word) for word in words)
