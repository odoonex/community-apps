from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError

from .odoonex_health_audit import CATEGORIES, SEVERITIES, SEVERITY_RANK


class OdoonexHealthFinding(models.Model):
    """One problem, followed from the scan that found it to the one that didn't.

    People can read findings but not write them. Every change goes through the
    buttons, and the chatter shows who pressed them.
    """
    _name = 'odoonex.health.finding'
    _description = 'Health Check Finding'
    _inherit = ['mail.thread']
    _order = 'severity_rank desc, first_seen desc, id desc'
    _rec_name = 'title'
    _mail_post_access = 'read'

    code = fields.Char(string='Check', required=True, readonly=True)
    key = fields.Char(required=True, readonly=True)
    category = fields.Selection(CATEGORIES, string='Area', required=True, readonly=True)
    severity = fields.Selection(SEVERITIES, required=True, readonly=True, tracking=True)
    severity_rank = fields.Integer(compute='_compute_severity_rank', store=True, aggregator=None)
    state = fields.Selection(
        [('open', 'Open'), ('ignored', 'Ignored'), ('resolved', 'Solved')],
        required=True, default='open', readonly=True, tracking=True, index=True)

    title = fields.Char(string='Problem', required=True, readonly=True)
    why = fields.Text(string='Why It Matters', readonly=True)
    advice = fields.Text(string='What to Do', readonly=True)
    evidence = fields.Json(readonly=True)
    evidence_html = fields.Html(
        string='Details', compute='_compute_evidence_html', sanitize=False)
    command = fields.Text(readonly=True)

    first_seen = fields.Datetime(string='Found', required=True, readonly=True)
    last_seen = fields.Datetime(string='Last Seen', required=True, readonly=True)
    resolved_at = fields.Datetime(string='Solved', readonly=True)

    ignore_reason = fields.Text(string='Why Ignored', readonly=True)
    ignored_by = fields.Many2one('res.users', readonly=True)
    ignored_until = fields.Date(string='Look Again On', readonly=True)
    ignored_rank = fields.Integer(readonly=True)

    target_model = fields.Char(readonly=True)
    target_ids = fields.Json(readonly=True)
    fix_label = fields.Char(string='Repair', readonly=True)
    fix_explanation = fields.Text(readonly=True)
    fix_values = fields.Json(readonly=True)

    @api.depends('severity')
    def _compute_severity_rank(self):
        for finding in self:
            finding.severity_rank = SEVERITY_RANK.get(finding.severity, 0)

    @api.depends('evidence')
    def _compute_evidence_html(self):
        for finding in self:
            table = finding.evidence
            if not table:
                finding.evidence_html = False
                continue
            cell = Markup('<td>%s</td>')
            more = Markup()
            if table.get('more'):
                more = Markup('<p class="text-muted">%s</p>') % self.env._(
                    "And %s more.", table['more'])
            finding.evidence_html = Markup(
                '<div class="table-responsive"><table class="table table-sm mb-2">'
                '<thead><tr>%s</tr></thead><tbody>%s</tbody></table>%s</div>'
            ) % (
                Markup().join(Markup('<th>%s</th>') % name for name in table['columns']),
                Markup().join(
                    Markup('<tr>%s</tr>') % Markup().join(cell % value for value in row)
                    for row in table['rows']),
                more,
            )

    # ------------------------------------------------------------------
    # Saving what a scan found
    # ------------------------------------------------------------------

    @api.model
    def _save_results(self, results, now):
        """Update the findings from the results of the checks.

        Return the findings that are new, that got worse, and that are gone.
        """
        findings = self.sudo().with_context(mail_create_nolog=True, mail_notrack=True)
        new, worse, gone = self.browse(), self.browse(), self.browse()
        for result in results:
            if result['status'] not in ('passed', 'found'):
                continue
            known = {finding.key: finding for finding in findings.search([('code', '=', result['code'])])}
            seen = set()
            for values in result['findings']:
                key = values['key']
                seen.add(key)
                finding = known.get(key)
                values = dict(values, last_seen=now)
                if not finding:
                    new += findings.create(dict(
                        values, code=result['code'], category=result['category'], first_seen=now))
                    continue
                rank = SEVERITY_RANK[values['severity']]
                if finding.state == 'resolved':
                    # It came back. That is news again, and earlier excuses don't count.
                    values.update(state='open', first_seen=now, resolved_at=False)
                    new += finding
                elif finding.state == 'ignored':
                    if rank > finding.ignored_rank:
                        values.update(finding._stop_ignoring())
                        worse += finding
                    elif finding.ignored_until and finding.ignored_until <= now.date():
                        values.update(finding._stop_ignoring())
                elif rank > finding.severity_rank:
                    worse += finding
                finding.with_context(mail_notrack='state' not in values).write(values)
            for key, finding in known.items():
                if key not in seen and finding.state != 'resolved':
                    finding.with_context(mail_notrack=False).write(
                        dict(finding._stop_ignoring(), state='resolved', resolved_at=now))
                    gone += finding
        return new, worse, gone

    def _stop_ignoring(self):
        return {
            'state': 'open', 'ignore_reason': False, 'ignored_by': False,
            'ignored_until': False, 'ignored_rank': False,
        }

    # ------------------------------------------------------------------
    # Buttons
    # ------------------------------------------------------------------

    def _check_can_act(self, states):
        self.env['odoonex.health.audit']._check_is_admin()
        self.check_access('read')
        if any(finding.state not in states for finding in self):
            raise UserError(self.env._("This finding has changed in the meantime. Open it again."))

    def action_open_form(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
        }

    def action_open_target(self):
        self.ensure_one()
        self._check_can_act(('open', 'ignored', 'resolved'))
        if not self.target_model or self.target_model not in self.env:
            raise UserError(self.env._("There is nothing to open for this finding."))
        ids = self.target_ids or []
        action = {
            'type': 'ir.actions.act_window',
            'name': self.title,
            'res_model': self.target_model,
            'context': {'active_test': False, 'create': False},
        }
        if len(ids) == 1:
            return dict(action, res_id=ids[0], view_mode='form', views=[(False, 'form')])
        return dict(
            action, domain=[('id', 'in', ids)], view_mode='list,form',
            views=[(False, 'list'), (False, 'form')])

    def action_ignore(self):
        self._check_can_act(('open',))
        return self._open_dialog('odoonex.health.ignore', self.env._("Ignore This Finding"))

    def action_stop_ignoring(self):
        self._check_can_act(('ignored',))
        self.sudo().write(self._stop_ignoring())
        self.env['odoonex.health.scan']._refresh_latest()

    def action_fix(self):
        self.ensure_one()
        self._check_can_act(('open', 'ignored'))
        if not self.fix_label:
            raise UserError(self.env._("This finding has no repair button. Follow the advice instead."))
        return self._open_dialog('odoonex.health.fix', self.fix_label)

    def _open_dialog(self, model, name):
        return {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': model,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_finding_ids': [(6, 0, self.ids)]},
        }

    def _apply_fix(self):
        """Repair this finding, then look again. The caller has asked the person."""
        self.ensure_one()
        self._check_can_act(('open', 'ignored'))
        audit = self.env['odoonex.health.audit'].sudo()
        message = getattr(audit, f'_fix_{self.code}')(self.sudo(), self.fix_values or {})
        self.sudo().message_post(body=self.env._(
            "Repair: %(repair)s. %(result)s", repair=self.fix_label, result=message))
        self.env.flush_all()
        results = audit._run_checks([self.code])
        self._save_results(results, fields.Datetime.now())
        self.env['odoonex.health.scan']._refresh_latest()
        return message

    @api.autovacuum
    def _gc_solved_findings(self):
        limit = fields.Datetime.subtract(
            fields.Datetime.now(), days=max(self.env['odoonex.health.settings']._get().keep_days, 30))
        self.search([('state', '=', 'resolved'), ('resolved_at', '<', limit)]).unlink()


class OdoonexHealthIgnore(models.TransientModel):
    _name = 'odoonex.health.ignore'
    _description = 'Ignore a Health Check Finding'

    finding_ids = fields.Many2many('odoonex.health.finding', string='Findings', required=True)
    reason = fields.Text(required=True, help="The next administrator will read this.")
    until = fields.Date(
        string='Look Again On',
        help="Leave this empty to ignore it for good. If the problem gets worse, it comes back anyway.")

    def action_confirm(self):
        findings = self.finding_ids
        findings._check_can_act(('open',))
        if not (self.reason or '').strip():
            raise UserError(self.env._("Write down why you ignore this."))
        for finding in findings:
            finding.sudo().write({
                'state': 'ignored',
                'ignore_reason': self.reason,
                'ignored_by': self.env.uid,
                'ignored_until': self.until,
                'ignored_rank': finding.severity_rank,
            })
        self.env['odoonex.health.scan']._refresh_latest()
        return {'type': 'ir.actions.client', 'tag': 'soft_reload'}


class OdoonexHealthFix(models.TransientModel):
    _name = 'odoonex.health.fix'
    _description = 'Repair a Health Check Finding'

    finding_ids = fields.Many2many('odoonex.health.finding', required=True, readonly=True)
    title = fields.Char(related='finding_ids.title')
    explanation = fields.Text(related='finding_ids.fix_explanation')

    def action_confirm(self):
        message = self.finding_ids._apply_fix()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'success',
                'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }
