import logging

from odoo import api, models
from odoo.exceptions import AccessError

from .access_rules import OPERATIONS

_logger = logging.getLogger(__name__)

MAX_DEPTH = 5
MAX_SUGGESTIONS = 5
MAX_COMPANIES = 20
ADMINISTRATORS = ('base.group_system', 'base.group_erp_manager')
USER_TYPES = ('base.group_user', 'base.group_portal', 'base.group_public')


class AccessExplainerEngine(models.AbstractModel):
    """ Works out why a user can or cannot do something.

    The yes or no always comes from Odoo's own check, run as that user. The
    rules are then read one by one to find the reason. When the two disagree,
    the answer stays Odoo's and the reason is reported as unknown.
    """
    _name = 'access.explainer.engine'
    _inherit = ['access.explainer.rules']
    _description = 'Access Explainer Engine'

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    @api.model
    def _check_administrator(self):
        if not (self.env.su or self.env.user.has_group('base.group_system')):
            raise AccessError(self.env._("Only administrators can look up someone else's access."))

    @api.model
    def _explain(self, user, model_name, operation, record_id=False):
        """ Return a dictionary that says whether ``user`` may perform
        ``operation`` on the model or the record, and why. """
        self._check_administrator()
        assert operation in OPERATIONS
        user = user.sudo()
        # as the user, with every company they belong to switched on
        env = self._user_env(user, user.company_ids)
        model = env[model_name]
        label = self.env['ir.model']._get(model_name).name or model_name
        result = {
            'user': user.name,
            'model': label,
            'model_name': model_name,
            'record': False,
            'operation': operation,
            'verdict': None,
            'reasons': [],
            'suggestions': [],
            'notes': [],
            'matrix': {},
            'hidden_fields': [],
        }
        record = model.browse()
        if record_id:
            record = model.browse(record_id)
            result['record'] = self._record_label(model_name, record_id, label)
            if not record.sudo().exists():
                result['problem'] = self.env._(
                    "%(record)s does not exist. It may have been deleted, or the number is wrong.",
                    record=result['record'])
                return result

        for name in OPERATIONS:
            result['matrix'][name] = self._odoo_says(record, name)[0]
        verdict, error = self._odoo_says(record, operation)
        result['verdict'] = verdict
        if user._is_superuser():
            result['reasons'].append({
                'text': self.env._("This is Odoo's own system user, and no access rule applies to it."),
                'rules': [],
            })
            return result
        if verdict is None:
            result['problem'] = self.env._(
                "Odoo's own check stops with an error for this user, so they get an error message too: %(error)s",
                error=error)
            return result

        groups = frozenset(user._get_group_ids())
        found = self._decide(record, operation, groups)
        if found['ok'] != verdict:
            result['reasons'].append(self._unknown_reason(model, verdict))
        elif verdict:
            result['reasons'] = self._reasons_yes(found, user, groups)
        else:
            result['reasons'] = self._reasons_no(found, record, user, groups)
            result['suggestions'] = self._suggest(record, operation, groups)
        result['notes'] = self._notes(result, record, user, groups)
        if verdict and operation == 'read':
            result['hidden_fields'] = self._hidden_fields(record, groups)
        return result

    # ------------------------------------------------------------------
    # Odoo's own answer
    # ------------------------------------------------------------------

    def _user_env(self, user, companies):
        # nothing of the administrator's context may change the answer
        context = {'allowed_company_ids': companies.ids, 'lang': self.env.lang}
        return self.env(user=user.id, su=False, context=context)

    def _odoo_says(self, record, operation):
        """ Return ``(verdict, error)``. The verdict is None on an error. """
        try:
            with self.env.cr.savepoint(flush=False):
                return record.has_access(operation), False
        except Exception as error:  # noqa: BLE001  a rule can hold any mistake
            _logger.info("Access Explainer: the access check failed", exc_info=True)
            return None, str(error)

    # ------------------------------------------------------------------
    # The same answer again, rule by rule
    # ------------------------------------------------------------------

    def _decide(self, record, operation, groups, needs_grant=True, depth=0):
        """ Apply the rules of ``record`` (or of its model, when empty) for
        someone in ``groups``, and tell which rules let them through and which
        ones stop them.

        :param needs_grant: False to look at the record rules only
        """
        granted, narrowed, limits = [], [], []
        for rule in self._rules(record._name, operation):
            if rule.group_ids and not (rule.group_ids & groups):
                continue
            {'grant': granted, 'narrow': narrowed, 'limit': limits}[rule.kind].append(rule)

        def passes(rule):
            return self._rule_passes(rule, record, operation, groups, depth)

        good_grants = [rule for rule in granted if passes(rule)] if needs_grant else []
        good_narrow = [rule for rule in narrowed if passes(rule)]
        bad_limits = [rule for rule in limits if not passes(rule)]
        linked = []
        if depth < MAX_DEPTH:
            for field_name, parent, parent_needs_grant in self._parents(record):
                found = self._decide(parent, operation, groups, parent_needs_grant, depth + 1)
                linked.append({'field': field_name, 'record': parent, 'found': found})
        opened = bool(good_grants) or not needs_grant
        return {
            'ok': (
                opened
                and (not narrowed or bool(good_narrow))
                and not bad_limits
                and all(link['found']['ok'] for link in linked)
            ),
            'opened': opened,
            'granted': granted,
            'good_grants': good_grants,
            'narrowed': narrowed,
            'good_narrow': good_narrow,
            'limits': limits,
            'bad_limits': bad_limits,
            'linked': linked,
        }

    # ------------------------------------------------------------------
    # Reasons
    # ------------------------------------------------------------------

    def _reasons_yes(self, found, user, groups):
        reasons = [{
            'text': self.env._("These access rights allow it:"),
            'rules': [self._rule_line(rule, user, groups) for rule in found['good_grants']],
        }]
        if found['good_narrow']:
            reasons.append({
                'text': self.env._("The record is within reach of these rules:"),
                'rules': [self._rule_line(rule, user, groups) for rule in found['good_narrow']],
            })
        if found['limits']:
            reasons.append({
                'text': self.env._("These rules apply to everyone, and none of them stops this user:"),
                'rules': [self._rule_line(rule, user, groups) for rule in found['limits']],
            })
        return reasons

    def _reasons_no(self, found, record, user, groups, depth=0):
        reasons = []
        if not found['opened']:
            if not found['granted']:
                text = self.env._("None of this user's groups gives this right.")
                rules = []
            else:
                text = self.env._("This user's groups give this right for some records only, and not for this one:")
                rules = found['granted']
            reasons.append({
                'text': text,
                'rules': [self._rule_line(rule, user, groups) for rule in rules],
            })
        elif found['narrowed'] and not found['good_narrow']:
            reasons.append({
                'text': self.env._("This user's groups reach some records only, and not this one:"),
                'rules': [self._rule_line(rule, user, groups) for rule in found['narrowed']],
            })
        if found['bad_limits']:
            reasons.append({
                'text': self.env._("A rule for everyone stops it:"),
                'rules': [self._rule_line(rule, user, groups) for rule in found['bad_limits']],
            })
            company = self._company_reason(record, user, found['bad_limits'])
            if company:
                reasons.append({'text': company, 'rules': []})
        for link in found['linked']:
            if link['found']['ok']:
                continue
            parent = link['record']
            label = self.env['ir.model']._get(parent._name).name or parent._name
            reasons.append({
                'text': self.env._(
                    "Each of these records is also a %(model)s, and the user is stopped there:", model=label),
                'rules': [],
            })
            if depth < MAX_DEPTH:
                reasons += self._reasons_no(link['found'], parent, user, groups, depth + 1)
        return reasons

    def _unknown_reason(self, model, verdict):
        apps = self._apps_with_own_check(model)
        if apps:
            text = self.env._(
                "The access rules alone say otherwise. This kind of record has its own check in the code of: %(apps)s.",
                apps=apps)
        else:
            text = self.env._(
                "The access rules alone say otherwise, so something else decides here, and this app can't tell what.")
        return {'text': text, 'rules': []}

    def _apps_with_own_check(self, model):
        names = self._modules_with_own_check(model)
        modules = self.env['ir.module.module'].sudo().search([('name', 'in', names)])
        return ', '.join(modules.mapped('shortdesc'))

    def _company_reason(self, record, user, rules):
        if not record or 'company_id' not in record or record._fields['company_id'].type != 'many2one':
            return False
        if not any('compan' in rule.domain for rule in rules):
            return False
        company = record.sudo().company_id
        if not company or company in user.company_ids:
            return False
        return self.env._(
            "The record belongs to the company %(company)s, and this user has no access to that company.",
            company=company.name)

    def _rule_line(self, rule, user, groups):
        return {
            'name': rule.name,
            'domain': rule.domain,
            'href': f'/odoo/{rule.model}/{rule.id}',
            'through': self._through(rule, user, groups),
        }

    def _through(self, rule, user, groups):
        """ Say which of the user's groups bring this rule. """
        if not rule.group_ids:
            return self.env._("applies to everyone")
        Groups = self.env['res.groups'].sudo()
        held = Groups.browse(sorted(groups))
        lines = []
        for group in Groups.browse(sorted(rule.group_ids & groups)):
            above = held.filtered(lambda other: other != group and group.id in self._closure(other))
            # only the outermost ones: the user was given those
            top = above.filtered(
                lambda other: not any(other != more and other.id in self._closure(more) for more in above))
            if top:
                lines.append(self.env._(
                    "%(group)s, which comes with %(others)s",
                    group=group.full_name, others=', '.join(top[:3].mapped('full_name'))))
            else:
                lines.append(group.full_name)
        return '; '.join(lines)

    # ------------------------------------------------------------------
    # What would change it
    # ------------------------------------------------------------------

    def _suggest(self, record, operation, groups):
        """ Return the smallest groups that would turn the no into a yes. Each
        one is tried on paper, with everything that it brings along. """
        Groups = self.env['res.groups'].sudo()
        candidates = set()
        for model_name in self._related_models(record):
            for rule in self._rules(model_name, operation):
                if rule.kind != 'limit':
                    candidates |= rule.group_ids - groups
        types = {self.env.ref(xmlid).id for xmlid in USER_TYPES}
        working = {}
        for group in Groups.browse(sorted(candidates)):
            brings = self._closure(group)
            # nobody can be a portal user and an employee at the same time
            if (brings & types) - groups:
                continue
            if self._decide(record, operation, groups | brings)['ok']:
                working[group] = brings
        smallest = [
            group for group, brings in working.items()
            if not any(other != group and other.id in brings and group.id not in working[other] for other in working)
        ]
        # Groups that hand over the settings or other people's access come last.
        # Before those, groups of an app that the user already works in.
        administrators = {self.env.ref(xmlid).id for xmlid in ADMINISTRATORS}
        chiefs = {group for group in smallest if working[group] & administrators}
        app = 'privilege_id' if 'privilege_id' in Groups._fields else 'category_id'
        held_apps = Groups.browse(sorted(groups))[app]
        smallest.sort(key=lambda group: (group in chiefs, group[app] not in held_apps, len(working[group]), group.id))
        return [{
            'id': group.id,
            'name': group.full_name,
            'more': len(working[group] - groups) - 1,
            'administrator': group in chiefs,
            'href': f'/odoo/res.groups/{group.id}',
        } for group in smallest[:MAX_SUGGESTIONS]]

    def _related_models(self, record, depth=0):
        names = {record._name}
        if depth < MAX_DEPTH:
            for _field_name, parent, _needs_grant in self._parents(record):
                names |= self._related_models(parent, depth + 1)
        return names

    # ------------------------------------------------------------------
    # Things next to the rules
    # ------------------------------------------------------------------

    def _notes(self, result, record, user, groups):
        notes = []
        if not user.active:
            notes.append(self.env._("This user is archived, so they can't sign in at all."))
        if not result['verdict']:
            apps = self._apps_with_own_check(record)
            if apps and result['suggestions']:
                notes.append(self.env._(
                    "This kind of record also has its own check in the code of: %(apps)s. A group may not be enough.",
                    apps=apps))
            return notes
        if record and len(user.company_ids) > 1:
            works, fails = self.env['res.company'], self.env['res.company']
            for company in user.company_ids[:MAX_COMPANIES]:
                alone = record.with_env(self._user_env(user, company))
                if self._odoo_says(alone, result['operation'])[0]:
                    works |= company
                else:
                    fails |= company
            if works and fails:
                notes.append(self.env._(
                    "This works only while the right company is switched on at the top of the screen: %(companies)s.",
                    companies=', '.join(works.sudo().mapped('name'))))
        if result['operation'] != 'read':
            return notes
        if record and record._active_name and not record.sudo()[record._active_name]:
            notes.append(self.env._(
                "The record is archived, so lists and searches leave it out unless someone filters on archived records."))
        if not user._is_internal():
            notes.append(self.env._(
                "This isn't an employee account: it only gets the pages on your website, not Odoo's own screens."))
        elif not self._has_menu(record):
            notes.append(self.env._(
                "No menu that this user sees opens a list of these records. They can only get there through another "
                "screen or a link."))
        return notes

    def _has_menu(self, record):
        actions = self.env['ir.actions.act_window'].sudo().search([('res_model', '=', record._name)])
        if not actions:
            return False
        menus = self.env['ir.ui.menu'].sudo().search([
            ('action', 'in', [f'ir.actions.act_window,{action.id}' for action in actions]),
        ])
        return bool(set(menus.ids) & set(record.env['ir.ui.menu']._visible_menu_ids()))

    def _hidden_fields(self, record, groups):
        """ Return the fields that this user doesn't see on the record, or on
        records of this kind when it is empty. """
        hidden = []
        for name, field in record._fields.items():
            # '.' is for fields that Odoo keeps for itself: nobody sees those
            if field.groups == '.' or self._sees_field(record, field):
                continue
            hidden.append({
                'name': name,
                'label': field._description_string(self.env) or name,
                'why': self._why_hidden(field, groups),
            })
        return sorted(hidden, key=lambda line: line['label'].lower())

    def _why_hidden(self, field, groups):
        wanted = unwanted = self.env['res.groups'].sudo()
        for xmlid in (field.groups or '').split(','):
            xmlid = xmlid.strip()
            group = xmlid and self.env.ref(xmlid.lstrip('!'), raise_if_not_found=False)
            if group and xmlid.startswith('!'):
                unwanted |= group.sudo()
            elif group:
                wanted |= group.sudo()
        stopped = unwanted.filtered(lambda group: group.id in groups)
        if stopped:
            return self.env._("not for: %(groups)s", groups=', '.join(stopped.mapped('full_name')))
        if wanted and not groups.intersection(wanted.ids):
            return self.env._("only for: %(groups)s", groups=', '.join(wanted.mapped('full_name')))
        return self.env._("decided in an app's code")

    def _record_label(self, model_name, record_id, label):
        """ Name the record only when the administrator may read it. """
        record = self.env[model_name].with_user(self.env.user).browse(record_id)
        try:
            with self.env.cr.savepoint(flush=False):
                if record.exists() and record.has_access('read') and record.display_name:
                    return f'{label} "{record.display_name}" ({record_id})'
        except Exception:  # noqa: BLE001  a name is never worth an error
            _logger.info("Access Explainer: no name for the record", exc_info=True)
        return f'{label} {record_id}'
