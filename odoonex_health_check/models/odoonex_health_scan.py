import logging
import time
from datetime import timedelta

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_datetime

from .odoonex_health_audit import CATEGORIES, SEVERITIES, SEVERITY_RANK

_logger = logging.getLogger(__name__)

# The share of the score that is left after one finding. Every solved finding
# raises the score this way, also on a server with many problems.
KEEPS = {'critical': 0.75, 'high': 0.90, 'medium': 0.96, 'low': 0.99}
# Only the worst findings of each check count, so that a long list of the same
# thing doesn't hide everything else.
COUNTED = 2
# With an open finding of this kind, the score can't be higher than this.
CEILINGS = {'critical': 49, 'high': 79}
# The same colors as Odoo's own badges, for programs that don't pass them on to a drawing.
COLORS = {'success': '#28a745', 'warning': '#e99d00', 'danger': '#dc3545', 'secondary': '#6c757d'}
RATINGS = [
    ('good', 'Good'),
    ('fair', 'Fair'),
    ('poor', 'Poor'),
    ('critical', 'Critical'),
]
# Any number does, as long as every scan uses the same one.
LOCK_KEY = 7_204_418_861


class OdoonexHealthScan(models.Model):
    _name = 'odoonex.health.scan'
    _description = 'Health Check Scan'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'started_at desc, id desc'
    _rec_name = 'started_at'
    _mail_post_access = 'read'

    started_at = fields.Datetime(string='Scanned', required=True, readonly=True)
    seconds = fields.Float(string='Took (Seconds)', digits=(10, 1), readonly=True, aggregator=None)
    trigger = fields.Selection(
        [('manual', 'By Hand'), ('daily', 'Daily')], string='Started', required=True, readonly=True)
    user_id = fields.Many2one('res.users', string='Started By', readonly=True)

    score = fields.Integer(readonly=True, aggregator='avg')
    rating = fields.Selection(RATINGS, readonly=True)
    critical_count = fields.Integer(string='Critical', readonly=True, aggregator=None)
    high_count = fields.Integer(string='High', readonly=True, aggregator=None)
    medium_count = fields.Integer(string='Medium', readonly=True, aggregator=None)
    low_count = fields.Integer(string='Low', readonly=True, aggregator=None)
    ignored_count = fields.Integer(string='Ignored', readonly=True, aggregator=None)

    new_finding_ids = fields.Many2many(
        'odoonex.health.finding', 'odoonex_health_scan_new_rel', string='New', readonly=True)
    worse_finding_ids = fields.Many2many(
        'odoonex.health.finding', 'odoonex_health_scan_worse_rel', string='Worse', readonly=True)
    solved_finding_ids = fields.Many2many(
        'odoonex.health.finding', 'odoonex_health_scan_solved_rel', string='Solved', readonly=True)
    line_ids = fields.One2many('odoonex.health.scan.line', 'scan_id', string='Checks', readonly=True)
    metric_ids = fields.One2many('odoonex.health.metric', 'scan_id', string='Sizes', readonly=True)

    is_latest = fields.Boolean(compute='_compute_is_latest')
    open_finding_ids = fields.Many2many(
        'odoonex.health.finding', string='Open Findings', compute='_compute_open_finding_ids')
    overview_html = fields.Html(compute='_compute_overview_html', sanitize=False)
    not_checked_count = fields.Integer(string='Not Checked', compute='_compute_not_checked_count')

    # ------------------------------------------------------------------
    # The screen
    # ------------------------------------------------------------------

    @api.model
    def _get_latest(self):
        return self.search([], limit=1)

    def _compute_is_latest(self):
        latest = self._get_latest()
        for scan in self:
            scan.is_latest = scan == latest

    def _compute_open_finding_ids(self):
        findings = self.env['odoonex.health.finding'].search([('state', '=', 'open')])
        for scan in self:
            scan.open_finding_ids = findings if scan.is_latest else False

    @api.depends('line_ids.status')
    def _compute_not_checked_count(self):
        for scan in self:
            scan.not_checked_count = len(
                scan.line_ids.filtered(lambda line: line.status in ('skipped', 'failed')))

    @api.depends('started_at')
    @api.depends_context('lang', 'tz')
    def _compute_display_name(self):
        for scan in self:
            scan.display_name = self.env._(
                "Health Check, %s", format_datetime(self.env, scan.started_at, dt_format='short'))

    @api.depends('score', 'rating', 'ignored_count', 'line_ids.status')
    @api.depends_context('lang', 'tz')
    def _compute_overview_html(self):
        for scan in self:
            scan.overview_html = scan._render_overview()

    def _render_overview(self):
        """Draw the score, the counts and the last scores. Plain HTML and SVG."""
        self.ensure_one()
        color = {
            'good': 'success', 'fair': 'warning', 'poor': 'danger', 'critical': 'danger',
        }.get(self.rating, 'secondary')
        ring = Markup(
            '<svg viewBox="0 0 120 120" width="132" height="132" role="img" aria-label="%(label)s">'
            '<g class="text-body-secondary" color="#6c757d" opacity="0.2">'
            '<circle cx="60" cy="60" r="50" fill="none" stroke="currentColor" stroke-width="10"/></g>'
            '<g class="text-%(color)s" color="%(hex)s">'
            '<circle cx="60" cy="60" r="50" fill="none" stroke="currentColor" stroke-width="10" '
            'stroke-linecap="round" stroke-dasharray="%(filled)s 400" transform="rotate(-90 60 60)"/></g>'
            '<text x="60" y="66" text-anchor="middle" font-size="34" font-weight="600" '
            'fill="currentColor">%(score)s</text>'
            '<text x="60" y="84" text-anchor="middle" font-size="11" fill="currentColor">%(of)s</text>'
            '</svg>'
        ) % {
            'label': self.env._("Score %s of 100", self.score),
            'color': color,
            'hex': COLORS[color],
            'filled': round(314.16 * self.score / 100, 1),
            'score': self.score,
            'of': self.env._("of 100"),
        }
        ratings = dict(self._fields['rating']._description_selection(self.env))
        labels = dict(self.env['odoonex.health.finding']._fields['severity']._description_selection(self.env))
        counts = Markup().join(
            Markup(
                '<div class="me-4"><div class="fs-2 fw-bold %(css)s">%(count)s</div>'
                '<div class="text-muted">%(label)s</div></div>'
            ) % {
                'css': css if self[f'{severity}_count'] else 'text-muted',
                'count': self[f'{severity}_count'],
                'label': labels[severity],
            }
            for severity, css in (
                ('critical', 'text-danger'), ('high', 'text-danger'),
                ('medium', 'text-warning'), ('low', 'text-body'))
        )
        return Markup(
            '<div class="d-flex flex-wrap align-items-center gap-4">'
            '<div>%(ring)s</div>'
            '<div><div class="fs-3 fw-bold text-%(color)s mb-2">%(rating)s</div>'
            '<div class="d-flex flex-wrap">%(counts)s</div></div>'
            '%(trend)s</div><div class="text-muted mt-3 mb-2">%(facts)s</div>'
        ) % {
            'ring': ring, 'color': color, 'rating': ratings.get(self.rating, ''), 'counts': counts,
            'trend': self._render_trend(),
            'facts': self.env._(
                "Last scan %(time)s. %(ignored)s findings are ignored, and %(skipped)s of %(total)s checks "
                "were not possible here.",
                time=format_datetime(self.env, self.started_at, dt_format='short'), ignored=self.ignored_count,
                skipped=self.not_checked_count, total=len(self.line_ids)),
        }

    def _render_trend(self):
        scans = self.search([('started_at', '<=', self.started_at)], limit=30)[::-1]
        if len(scans) < 2:
            return Markup(
                '<div class="ms-auto text-muted">%s</div>'
            ) % self.env._("The trend starts with the second scan.")
        step = 260 / (len(scans) - 1)
        points = [(10 + step * index, 74 - 0.62 * scan.score) for index, scan in enumerate(scans)]
        return Markup(
            '<div class="ms-auto"><div class="text-muted mb-1">%(title)s</div>'
            '<svg viewBox="0 0 280 84" width="280" height="84" role="img" aria-label="%(title)s">'
            '<g class="text-body-secondary" color="#6c757d" opacity="0.3">'
            '<path d="M10 12H270M10 43H270M10 74H270" stroke="currentColor" stroke-width="1" fill="none"/></g>'
            '<g class="text-primary" color="#71639e">'
            '<polyline points="%(points)s" fill="none" stroke="currentColor" stroke-width="2.5" '
            'stroke-linejoin="round" stroke-linecap="round"/>'
            '<circle cx="%(x)s" cy="%(y)s" r="4" fill="currentColor"/></g></svg></div>'
        ) % {
            'title': self.env._("Score over the last %s scans", len(scans)),
            'points': ' '.join(f'{x:.1f},{y:.1f}' for x, y in points),
            'x': f'{points[-1][0]:.1f}',
            'y': f'{points[-1][1]:.1f}',
        }

    def _open(self):
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Health Check"),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'main',
        }

    @api.model
    def action_open_overview(self):
        """Open the newest scan. The very first time, make one."""
        self.env['odoonex.health.audit']._check_is_admin()
        return (self._get_latest() or self._scan('manual'))._open()

    # Not an @api.model method: the button on the screen passes its record along.
    def action_scan(self):
        self.env['odoonex.health.audit']._check_is_admin()
        return self._scan('manual')._open()

    def action_open_findings(self):
        self.ensure_one()
        return dict(
            self.env['ir.actions.act_window']._for_xml_id(
                'odoonex_health_check.odoonex_health_finding_action'))

    def action_open_sizes(self):
        self.ensure_one()
        return dict(
            self.env['ir.actions.act_window']._for_xml_id(
                'odoonex_health_check.odoonex_health_metric_action'),
            domain=[('scan_id', '=', self.id)], context={})

    def _get_report_findings(self):
        """The report always tells what is open now, like the screen."""
        findings = self.env['odoonex.health.finding'].search([('state', '!=', 'resolved')])
        return {
            state: findings.filtered(lambda finding, state=state: finding.state == state)
            for state in ('open', 'ignored')
        }

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------

    @api.model
    def _scan(self, trigger):
        """Run every check and save the result as a new scan."""
        self.env['odoonex.health.audit']._check_is_admin()
        scans = self.sudo()
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [LOCK_KEY])
        if not self.env.cr.fetchone()[0]:
            raise UserError(self.env._("A scan is running right now. Try again in a minute."))
        now = fields.Datetime.now()
        started = time.monotonic()
        scan = scans.with_context(mail_create_nolog=True, mail_create_nosubscribe=True).create({
            'started_at': now, 'trigger': trigger, 'user_id': self.env.uid,
        })
        audit = self.env['odoonex.health.audit'].sudo()
        self.env['odoonex.health.metric'].sudo()._collect(scan)
        results = audit._run_checks()
        new, worse, gone = self.env['odoonex.health.finding']._save_results(results, now)
        scan.write({
            'seconds': time.monotonic() - started,
            'new_finding_ids': [(6, 0, new.ids)],
            'worse_finding_ids': [(6, 0, worse.ids)],
            'solved_finding_ids': [(6, 0, gone.ids)],
            'line_ids': [(0, 0, {
                'code': result['code'],
                'category': result['category'],
                'name': result['name'],
                'status': result['status'],
                'message': result['message'],
                'finding_count': len(result['findings']),
            }) for result in results],
        })
        scan._update_score()
        return scan.with_env(self.env)

    def _update_score(self):
        """Work the score out from what is open now. The readme explains the sum."""
        self.ensure_one()
        findings = self.env['odoonex.health.finding'].sudo().search([('state', '!=', 'resolved')])
        still_open = findings.filtered(lambda finding: finding.state == 'open')
        score = 100.0
        for same_check in still_open.grouped('code').values():
            for finding in same_check.sorted('severity_rank', reverse=True)[:COUNTED]:
                score *= KEEPS[finding.severity]
        score = round(score)
        counts = {
            f'{severity}_count': len(still_open.filtered(lambda f, s=severity: f.severity == s))
            for severity, _label in SEVERITIES
        }
        for severity, ceiling in CEILINGS.items():
            if counts[f'{severity}_count']:
                score = min(score, ceiling)
        rating = 'good' if score >= 90 else 'fair' if score >= 70 else 'poor' if score >= 50 else 'critical'
        self.sudo().write(dict(
            counts, score=score, rating=rating, ignored_count=len(findings - still_open)))

    @api.model
    def _refresh_latest(self):
        """Bring the newest scan up to date after a repair or an ignored finding."""
        latest = self.sudo()._get_latest()
        if latest:
            latest._update_score()

    # ------------------------------------------------------------------
    # Every day
    # ------------------------------------------------------------------

    @api.model
    def _cron_daily_scan(self):
        scan = self._scan('daily')
        scan._send_alert()

    def _send_alert(self):
        """Give the chosen administrators one activity when something got worse."""
        self.ensure_one()
        settings = self.env['odoonex.health.settings']._get()
        minimum = SEVERITY_RANK[settings.alert_severity]
        findings = (self.new_finding_ids | self.worse_finding_ids).filtered(
            lambda finding: finding.severity_rank >= minimum).sorted('severity_rank', reverse=True)
        # Somebody may have lost these rights since they were chosen.
        users = settings.alert_user_ids.filtered(
            lambda user: user.active and user.has_group('base.group_system'))
        if not findings or not users:
            return
        labels = dict(findings._fields['severity']._description_selection(self.env))
        note = Markup('<ul>%s</ul>') % Markup().join(
            Markup('<li><b>%s:</b> %s</li>') % (labels[finding.severity], finding.title)
            for finding in findings[:10])
        if len(findings) > 10:
            note += Markup('<p>%s</p>') % self.env._("And %s more.", len(findings) - 10)
        for user in users:
            # An older alert that nobody has opened yet would only repeat itself.
            self.env['mail.activity'].sudo().search([
                ('res_model', '=', self._name), ('user_id', '=', user.id), ('automated', '=', True),
            ]).unlink()
            self.sudo().activity_schedule(
                'mail.mail_activity_data_todo',
                user_id=user.id,
                summary=self.env._("Health check: %s new or worse", len(findings)),
                note=note,
            )

    @api.autovacuum
    def _gc_old_scans(self):
        keep_days = max(self.env['odoonex.health.settings']._get().keep_days, 30)
        old = self.search([('started_at', '<', fields.Datetime.now() - timedelta(days=keep_days))])
        (old - self._get_latest()).unlink()


class OdoonexHealthScanLine(models.Model):
    """What one check said in one scan, also when it found nothing."""
    _name = 'odoonex.health.scan.line'
    _description = 'Health Check Scan Line'
    _order = 'id'
    _rec_name = 'name'

    scan_id = fields.Many2one(
        'odoonex.health.scan', required=True, readonly=True, index=True, ondelete='cascade')
    code = fields.Char(required=True, readonly=True)
    category = fields.Selection(CATEGORIES, string='Area', required=True, readonly=True)
    name = fields.Char(string='Check', required=True, readonly=True)
    status = fields.Selection(
        [('passed', 'Nothing Found'), ('found', 'Found Something'),
         ('skipped', 'Not Checked'), ('failed', 'Broke')],
        string='Result', required=True, readonly=True)
    finding_count = fields.Integer(string='Findings', readonly=True, aggregator=None)
    message = fields.Char(string='Reason', readonly=True)


class OdoonexHealthMetric(models.Model):
    """The size of one thing at the time of one scan.

    Sizes never add up: two scans of one day measure the same thing twice, and
    the whole database already holds its tables. So groups show the largest.
    """
    _name = 'odoonex.health.metric'
    _description = 'Health Check Size'
    _order = 'taken_at desc, bytes desc, id'

    scan_id = fields.Many2one(
        'odoonex.health.scan', required=True, readonly=True, index=True, ondelete='cascade')
    taken_at = fields.Datetime(string='Scanned', required=True, readonly=True, index=True)
    kind = fields.Selection(
        [('database', 'Whole Database'), ('table', 'Database Table'),
         ('attachments', 'Attachments of a Document Type')],
        required=True, readonly=True)
    name = fields.Char(required=True, readonly=True)
    description = fields.Char(string='What It Holds', readonly=True)
    bytes = fields.Float(string='Size (Bytes)', digits=(20, 0), readonly=True, aggregator='max')
    size = fields.Char(compute='_compute_size')
    megabytes = fields.Float(string='Size (MB)', digits=(20, 1), readonly=True, aggregator='max')
    row_count = fields.Float(string='Rows (About)', digits=(20, 0), readonly=True, aggregator='max')
    dead_count = fields.Float(string='Dead Rows (About)', digits=(20, 0), readonly=True, aggregator='max')
    growth_bytes = fields.Float(string='Growth (Bytes)', digits=(20, 0), readonly=True, aggregator='max')
    growth = fields.Char(compute='_compute_size')
    growth_days = fields.Integer(string='Over Days', readonly=True, aggregator=None)

    @api.depends('bytes', 'growth_bytes')
    def _compute_size(self):
        audit = self.env['odoonex.health.audit']
        for metric in self:
            metric.size = audit._format_size(metric.bytes)
            metric.growth = audit._format_size(metric.growth_bytes) if metric.growth_days else False

    @api.model
    def _get_baseline(self, scan):
        """Return the scan to compare with: about a week old, or the oldest there is.

        Less than a day apart, the difference says nothing about growth.
        """
        week = self.env['odoonex.health.scan'].search(
            [('started_at', '<=', scan.started_at - timedelta(days=6, hours=12))], limit=1)
        return week or self.env['odoonex.health.scan'].search(
            [('started_at', '<=', scan.started_at - timedelta(hours=20))], limit=1, order='started_at, id')

    @api.model
    def _collect(self, scan):
        """Save the sizes. All of them come from the catalog, except the attachments."""
        cr = self.env.cr
        cr.execute("SELECT current_database(), pg_database_size(current_database())")
        name, size = cr.fetchone()
        rows = [('database', name, size, None, None)]
        cr.execute("""
            SELECT 'table', c.relname, pg_total_relation_size(c.oid),
                   greatest(c.reltuples, s.n_live_tup, 0), s.n_dead_tup
              FROM pg_class c
              JOIN pg_stat_user_tables s ON s.relid = c.oid
             WHERE c.relkind = 'r' AND s.schemaname = current_schema()
               AND pg_total_relation_size(c.oid) >= 1024 * 1024
          ORDER BY 3 DESC
             LIMIT 300
        """)
        rows += cr.fetchall()
        cr.execute("""
            SELECT 'attachments', coalesce(res_model, '-'), sum(coalesce(file_size, 0)), count(*), NULL
              FROM ir_attachment
             WHERE type = 'binary'
          GROUP BY 2
          ORDER BY 3 DESC
             LIMIT 50
        """)
        rows += cr.fetchall()

        baseline = self._get_baseline(scan)
        before = {(metric.kind, metric.name): metric.bytes for metric in baseline.metric_ids}
        days = max((scan.started_at - baseline.started_at).days, 1) if baseline else 0
        models_by_table = {
            model._table: model._description for model in self.env.values() if model._auto and not model._abstract
        }
        self.create([{
            'scan_id': scan.id,
            'taken_at': scan.started_at,
            'kind': kind,
            'name': name,
            'description': (
                models_by_table.get(name) if kind == 'table'
                else self.env[name]._description if kind == 'attachments' and name in self.env
                else False),
            'bytes': size,
            'megabytes': float(size or 0) / 1024 ** 2,
            'row_count': count,
            'dead_count': dead,
            # Something that wasn't there before grew by its whole size, but
            # small tables aren't saved, so a new name may just have got bigger.
            'growth_bytes': float(size or 0) - before.get((kind, name), 0) if baseline else 0,
            'growth_days': days,
        } for kind, name, size, count, dead in rows])
