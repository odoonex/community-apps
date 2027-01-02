from collections import Counter

from markupsafe import Markup

from odoo import api, fields, models

SHOWN = 10


class AdvancedImportUndo(models.TransientModel):
    """ Shows what undoing an import does, and does it. """
    _name = 'advanced.import.undo'
    _description = 'Undo an Import'

    import_id = fields.Many2one('advanced.import', required=True, readonly=True, ondelete='cascade')
    started = fields.Boolean(readonly=True)
    summary = fields.Html(compute='_compute_plan', sanitize=False)
    changed_count = fields.Integer(compute='_compute_plan')
    undo_count = fields.Integer(compute='_compute_plan')
    include_changed = fields.Boolean("Also delete new records that someone changed after the import")

    @api.depends('import_id')
    def _compute_plan(self):
        for wizard in self:
            history = wizard.import_id
            history._check_undo()
            lines = {line.id: line for line in history.sudo().line_ids}
            deleted, kept = Counter(), []
            restored = changed = linked = 0
            for line_id, (action, reason) in history._undo_plan().items():
                line = lines[line_id]
                if action == 'delete' and line.linked:
                    linked += 1
                elif action == 'delete':
                    deleted[line.res_model] += 1
                elif action == 'restore':
                    restored += 1
                elif action == 'changed':
                    changed += 1
                if action == 'keep' or (action == 'restore' and reason) or action == 'changed':
                    kept.append((line.name, reason))
            wizard.changed_count = changed
            wizard.undo_count = sum(deleted.values()) + linked + restored + changed
            wizard.summary = wizard._summary_html(deleted, linked, restored, kept)

    def _summary_html(self, deleted, linked, restored, kept):
        label = self.env['ir.model'].sudo()._get
        items = [
            self.env._("Deletes %(count)s: %(model)s", count=count, model=label(name).name)
            for name, count in deleted.most_common()
        ]
        if linked:
            items.append(self.env._("Deletes what came with them, like lines: %s", linked))
        if restored:
            items.append(self.env._("Puts the old values back on this many records: %s", restored))
        if not items:
            items.append(self.env._("Nothing can be undone."))
        html = Markup('<ul>%s</ul>') % Markup().join(Markup('<li>%s</li>') % item for item in items)
        if kept:
            html += Markup('<p class="mb-1"><b>%s</b></p>') % self.env._("Stays as it is: %s", len(kept))
            html += Markup('<ul class="text-muted">%s</ul>') % Markup().join(
                Markup('<li>%s: %s</li>') % (name, reason) for name, reason in kept[:SHOWN])
            if len(kept) > SHOWN:
                html += Markup('<p class="text-muted">%s</p>') % self.env._("and %s more", len(kept) - SHOWN)
        return html

    def action_undo(self):
        self.ensure_one()
        history = self.import_id
        if not history._undo(include_changed=self.include_changed):
            self.started = True
            return {
                'type': 'ir.actions.act_window',
                'name': self.env._("Not finished yet"),
                'res_model': self._name,
                'res_id': self.id,
                'views': [(False, 'form')],
                'target': 'new',
            }
        kept = history.sudo().line_ids.filtered(lambda line: line.state == 'kept')
        if kept:
            message = self.env._("Undone. %s records stay as they are, the list says why.", len(kept))
            following = {
                'type': 'ir.actions.act_window',
                'res_model': 'advanced.import',
                'res_id': history.id,
                'views': [(False, 'form')],
                'target': 'current',
            }
        else:
            message = self.env._("The import is undone.")
            following = {'type': 'ir.actions.client', 'tag': 'soft_reload'}
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'message': message, 'type': 'warning' if kept else 'success', 'next': following},
        }
