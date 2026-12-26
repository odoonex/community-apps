import re

from odoo import api, models
from odoo.tools import mute_logger, parse_version

try:
    from odoo.modules.module import Manifest
except ImportError:  # Odoo 18
    Manifest = None
    from odoo.modules.module import get_module_path

from .odoonex_health_audit import CheckSkipped

MAX_VIEW_FINDINGS = 10
# Modules in the names of records that people made or imported themselves.
OWN_MODULES = ('__export__', '__import__', '__custom__', '__cloc_exclude__', 'studio_customization')


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('apps_waiting', 'apps', self.env._("Apps stuck between two states")),
            ('apps_missing', 'apps', self.env._("Installed apps without their code")),
            ('apps_versions', 'apps', self.env._("Apps whose new code was never applied")),
            ('views_broken', 'apps', self.env._("Custom views that don't work")),
            ('views_leftover', 'apps', self.env._("Views left behind by removed apps")),
            ('views_edited', 'apps', self.env._("App views that were changed by hand")),
        ]

    @api.model
    def _has_code(self, module):
        if Manifest:
            return bool(Manifest.for_addon(module, display_warning=False))
        return bool(get_module_path(module, display_warning=False))

    @api.model
    def _update_command(self, modules):
        return self._shell('odoo-bin', '-c', '/etc/odoo.conf', '-d', self.env.cr.dbname,
                           '-u', ','.join(modules), '--stop-after-init')

    @api.model
    def _check_apps_waiting(self):
        apps = self.env['ir.module.module'].search(
            [('state', 'in', ('to install', 'to upgrade', 'to remove'))])
        if not apps:
            return []
        states = dict(apps._fields['state']._description_selection(self.env))
        return [self._finding(
            'apps', 'high',
            self.env._("%s apps are waiting for a change that never happened", len(apps)) if len(apps) > 1
            else self.env._("The app %s is waiting for a change that never happened", apps.name),
            self.env._(
                "An install, update or removal was started and cut off. Until it is finished or cancelled, "
                "Odoo holds back every scheduled job, so no mail goes out and nothing runs at night."),
            self.env._(
                "To finish it, restart Odoo with the command below. To drop it, use the button."),
            columns=[self.env._("App"), self.env._("Technical name"), self.env._("State")],
            rows=[[app.shortdesc, app.name, states[app.state]] for app in apps],
            command=self._update_command(apps.mapped('name')),
            records=apps,
            fix=(
                self.env._("Cancel the Waiting Changes"),
                self.env._(
                    "Odoo puts these apps back to the state they had before. Nothing is installed or removed, "
                    "and the scheduled jobs start again. You can redo the change later from Apps."),
                {}),
        )]

    @api.model
    def _fix_apps_waiting(self, finding, values):
        apps = self.env['ir.module.module'].search(
            [('state', 'in', ('to install', 'to upgrade', 'to remove'))])
        count = len(apps)
        apps.filtered(lambda app: app.state == 'to install').state = 'uninstalled'
        apps.filtered(lambda app: app.state in ('to upgrade', 'to remove')).state = 'installed'
        return self.env._("Waiting changes that were cancelled: %s", count)

    @api.model
    def _check_apps_missing(self):
        apps = self.env['ir.module.module'].search(
            [('state', 'in', ('installed', 'to upgrade', 'to remove'))])
        lost = apps.filtered(lambda app: not self._has_code(app.name))
        if not lost:
            return []
        return [self._finding(
            'apps', 'critical',
            self.env._("%s installed apps have no code on this server", len(lost)) if len(lost) > 1
            else self.env._("The installed app %s has no code on this server", lost.name),
            self.env._(
                "The database says that they are installed, but Odoo can't find their folder. Their screens "
                "fail, their jobs break, and the next update can delete their fields with everything in them."),
            self.env._(
                "Don't update any app until this is solved. Put the folder back and check addons_path in "
                "Odoo's configuration file. If you removed the app on purpose, put it back first and then "
                "uninstall it in Odoo."),
            columns=[
                self.env._("App"), self.env._("Technical name"), self.env._("Author"),
                self.env._("Installed version")],
            rows=[[app.shortdesc, app.name, app.author, app.latest_version] for app in lost],
            records=lost,
        )]

    @api.model
    def _check_apps_versions(self):
        """Compare the version in the code with the one that Odoo last applied.

        Odoo's own names are the wrong way round: ``latest_version`` is what was
        applied, and ``installed_version`` is what is on the disk.
        """
        apps = self.env['ir.module.module'].search([('state', '=', 'installed')])
        newer, older = apps.browse(), apps.browse()
        for app in apps:
            applied, on_disk = app.latest_version, app.installed_version
            if not applied or not on_disk or applied == on_disk or not self._has_code(app.name):
                continue
            if parse_version(on_disk) > parse_version(applied):
                newer += app
            else:
                older += app
        columns = [
            self.env._("App"), self.env._("Technical name"), self.env._("Version in the database"),
            self.env._("Version of the code")]
        findings = []
        if newer:
            findings.append(self._finding(
                'newer', 'high',
                self.env._("%s apps got new code but were never updated", len(newer)) if len(newer) > 1
                else self.env._("The app %s got new code but was never updated", newer.name),
                self.env._(
                    "The new code already runs, but its new fields, views and settings aren't in the database. "
                    "That causes errors that nobody can explain, often on one screen only."),
                self.env._("Make a backup, then stop Odoo and update the apps with the command below."),
                columns=columns,
                rows=[[a.shortdesc, a.name, a.latest_version, a.installed_version] for a in newer],
                command=self._update_command(newer.mapped('name')), records=newer,
            ))
        if older:
            findings.append(self._finding(
                'older', 'high',
                self.env._("%s apps run older code than the database expects", len(older)) if len(older) > 1
                else self.env._("The app %s runs older code than the database expects", older.name),
                self.env._(
                    "Somebody put an old version of the code back, or this server uses the wrong folder. The "
                    "database already has the changes of the newer version."),
                self.env._(
                    "Check which folder comes first in addons_path, and which version was deployed last. Then "
                    "put the newer code back."),
                columns=columns,
                rows=[[a.shortdesc, a.name, a.latest_version, a.installed_version] for a in older],
                records=older,
            ))
        return findings

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------

    @api.model
    def _check_views_broken(self):
        """Test the views that Odoo doesn't test itself.

        Odoo tests an app's own views when it updates the app. Views that people
        made or changed are only tested when they are saved, and break later,
        when the view under them changes.
        """
        ids = [id_ for id_, in self._sql("""
            SELECT v.id
              FROM ir_ui_view v
         LEFT JOIN ir_model_data d ON d.model = 'ir.ui.view' AND d.res_id = v.id
         LEFT JOIN ir_module_module m ON m.name = d.module AND m.state = 'installed'
             WHERE v.active
          GROUP BY v.id
            HAVING bool_and(m.id IS NULL) OR bool_or(v.arch_updated) OR bool_or(d.noupdate)
          ORDER BY bool_and(m.id IS NULL) DESC, v.id DESC
        """)]
        findings, total = [], 0
        views = self.env['ir.ui.view'].with_context(load_all_views=True, lang=None)
        for number, view in enumerate(views.browse(ids)):
            if self._out_of_time():
                if findings:
                    break
                raise CheckSkipped(self.env._(
                    "Too many views to test in one scan. The first %(done)s of %(total)s work.",
                    done=number, total=len(ids)))
            try:
                with self.env.cr.savepoint(), mute_logger('odoo.addons.base.models.ir_ui_view'):
                    view._check_xml()
                continue
            except Exception as error:  # noqa: BLE001 whatever it is, the view doesn't open
                reason = self._get_view_error(error)
            total += 1
            if total > MAX_VIEW_FINDINGS:
                continue
            xml_id = view.xml_id
            own = not xml_id or xml_id.split('.')[0] in OWN_MODULES
            findings.append(self._finding(
                view.id, 'high',
                self.env._("The view %s doesn't work", view.name),
                self.env._(
                    "Whoever opens a screen that uses it gets an error. Updates of the app it belongs to can "
                    "stop on it too."),
                self.env._(
                    "Open the view and correct the part that is named below. Most often, the field or the spot "
                    "that it refers to was renamed or removed."),
                columns=[self.env._("Name"), self.env._("Model"), self.env._("Error")],
                rows=[[xml_id or view.name, view.model, reason]],
                records=self.env['ir.ui.view'].browse(view.id),
                fix=(
                    self.env._("Turn Off This View"),
                    self.env._(
                        "The view is archived, not deleted. The screens it changed go back to how they look "
                        "without it. You can turn it on again on the view itself."),
                    {'view_id': view.id}) if own and view.inherit_id else None,
            ))
        return findings

    @api.model
    def _get_view_error(self, error):
        """Shorten the text. Odoo adds a piece of the view and a stack to it."""
        text = str(error.args[0] if error.args else error)
        lines = [line.strip() for line in text.splitlines()]
        lines = [line for line in lines if line and not line.startswith(('<', 'View error context'))]
        skip = ("Error while validating view", "Error while parsing or validating view")
        lines = [line for line in lines if not line.startswith(skip)]
        return re.sub(r'\s+', ' ', ' '.join(lines[:3]))[:300] or type(error).__name__

    @api.model
    def _fix_views_broken(self, finding, values):
        view = self.env['ir.ui.view'].browse(values.get('view_id')).exists()
        view.active = False
        return self.env._("The view is off")

    @api.model
    def _check_views_leftover(self):
        rows = self._sql("""
            SELECT v.id, v.name, d.module, v.model
              FROM ir_ui_view v
              JOIN ir_model_data d ON d.model = 'ir.ui.view' AND d.res_id = v.id
             WHERE v.active AND d.module <> ALL(%s)
               AND NOT EXISTS (
                    SELECT FROM ir_module_module m
                     WHERE m.name = d.module AND m.state IN ('installed', 'to upgrade', 'to remove'))
          ORDER BY d.module, v.id
        """, [list(OWN_MODULES)])
        rows += [
            (view.id, view.name, '-', view.model)
            for view in self.env['ir.ui.view'].search([('model', '!=', False)])
            if view.model not in self.env and view.id not in {row[0] for row in rows}
        ]
        if not rows:
            return []
        return [self._finding(
            'views', 'medium',
            self.env._("%s views belong to apps that are gone", len(rows)) if len(rows) > 1
            else self.env._("The view %s belongs to an app that is gone", rows[0][1]),
            self.env._(
                "They can still change your screens, and they break as soon as Odoo looks for a field of the "
                "removed app."),
            self.env._("Turn them off with the button. If a screen misses something afterwards, turn that one on again."),
            columns=[self.env._("View"), self.env._("App"), self.env._("Model")],
            rows=[row[1:] for row in rows],
            records=self.env['ir.ui.view'].browse([row[0] for row in rows]),
            fix=(
                self.env._("Turn Off These Views"),
                self.env._(
                    "The views are archived (%s), not deleted. You can turn each one on again on the view itself.",
                    len(rows)),
                {'view_ids': [row[0] for row in rows]}),
        )]

    @api.model
    def _fix_views_leftover(self, finding, values):
        views = self.env['ir.ui.view'].browse(values.get('view_ids', [])).exists()
        views.write({'active': False})
        return self.env._("Views turned off: %s", len(views))

    @api.model
    def _check_views_edited(self):
        rows = self._sql("""
            SELECT v.id, v.name, d.module || '.' || d.name, coalesce(d.noupdate, false), p.name, v.write_date
              FROM ir_ui_view v
              JOIN ir_model_data d ON d.model = 'ir.ui.view' AND d.res_id = v.id
              JOIN ir_module_module m ON m.name = d.module AND m.state = 'installed'
         LEFT JOIN res_users u ON u.id = v.write_uid
         LEFT JOIN res_partner p ON p.id = u.partner_id
             WHERE v.active AND v.arch_updated AND v.arch_fs IS NOT NULL
               -- Odoo 18 writes this one itself.
               AND (d.module, d.name) <> ('base', 'user_groups_view')
          ORDER BY v.write_date DESC
        """)
        if not rows:
            return []
        return [self._finding(
            'views', 'medium',
            self.env._("%s views of installed apps were changed by hand", len(rows)) if len(rows) > 1
            else self.env._("The view %s of an installed app was changed by hand", rows[0][2]),
            self.env._(
                "The next update of the app deletes these changes without a word. For the protected ones it is "
                "the other way round: they keep the change, and miss every improvement and fix of the app."),
            self.env._(
                "Move each change into a view of its own that extends the original, best in a small app of "
                "yours. Then open the original and reset it, so that updates work again."),
            columns=[
                self.env._("View"), self.env._("Changed by"), self.env._("On"),
                self.env._("What the next update does")],
            rows=[[xml_id, user, date,
                   self.env._("Skips it") if protected else self.env._("Deletes the change")]
                  for _id, _name, xml_id, protected, user, date in rows],
            records=self.env['ir.ui.view'].browse([row[0] for row in rows]),
        )]
