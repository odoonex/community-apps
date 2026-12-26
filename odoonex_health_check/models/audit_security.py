from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields, models
from odoo.tools import config
from odoo.tools.config import crypt_context

from .odoonex_health_audit import CheckSkipped

LIMITS = {
    'administrators': 3,
    'quiet_days': 90,
    'key_days': 365,
}
# Accounts that Odoo creates with a password everybody knows.
KNOWN_PASSWORDS = {'admin': 'admin', 'demo': 'demo', 'portal': 'portal'}
# Attachments of these types are often documents. Pictures are often public on purpose.
DOCUMENT_TYPES = (
    'application/pdf', 'application/zip', 'text/csv', 'application/vnd.%', 'application/msword',
)
LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('sec_known_passwords', 'security', self.env._("Accounts with a password everybody knows")),
            ('sec_database_manager', 'security', self.env._("Database manager open to visitors")),
            ('sec_developer_mode', 'security', self.env._("Development settings on a live server")),
            ('sec_https', 'security', self.env._("Encrypted web address")),
            ('sec_administrators', 'security', self.env._("Number of administrators")),
            ('sec_two_factor', 'security', self.env._("Administrators without a second login step")),
            ('sec_api_keys', 'security', self.env._("API keys that never expire")),
            ('sec_quiet_users', 'security', self.env._("Accounts that nobody uses")),
            ('sec_sign_up', 'security', self.env._("Open sign-up")),
            ('sec_visitor_rights', 'security', self.env._("What visitors without a login may change")),
            ('sec_public_documents', 'security', self.env._("Documents that anybody can open")),
            ('sec_database_role', 'security', self.env._("Rights of Odoo's database user")),
            ('sec_mail_encryption', 'security', self.env._("Mail passwords sent without encryption")),
        ]

    @api.model
    def _users_with(self, group):
        """Active people with this right, also through another group."""
        return self.env['res.users'].search([('active', '=', True), ('share', '=', False)]).filtered(
            lambda user: user.id != SUPERUSER_ID and user.has_group(group))

    # ------------------------------------------------------------------
    # The server
    # ------------------------------------------------------------------

    @api.model
    def _check_sec_known_passwords(self):
        rows = []
        context = self.env['res.users']._crypt_context()
        # The stored form of a password never leaves this method.
        for user_id, login, hashed in self._sql(
            "SELECT id, login, password FROM res_users WHERE active AND login = ANY(%s) AND password IS NOT NULL",
            [list(KNOWN_PASSWORDS)],
        ):
            try:
                known = context.verify(KNOWN_PASSWORDS[login], hashed)
            except ValueError:  # Not a form that Odoo knows, so nobody can log in with it either.
                known = False
            if known:
                rows.append((user_id, login))
        if not rows:
            return []
        users = self.env['res.users'].browse([row[0] for row in rows])
        administrator = any(user.has_group('base.group_system') for user in users)
        return [self._finding(
            'users', 'critical' if administrator else 'high',
            self.env._("Anybody can log in as %s", ', '.join(row[1] for row in rows)),
            self.env._(
                "The password of this account is the same as its login. Odoo sets it that way in a new "
                "database, and it is the first thing that attackers try."),
            self.env._(
                "Change the password now, on the user's page. If you don't use the account, archive it. Then "
                "look at the list of recent logins for this user."),
            columns=[self.env._("Login"), self.env._("Name"), self.env._("Administrator")],
            rows=[[user.login, user.name, user.has_group('base.group_system')] for user in users],
            records=users,
        )]

    @api.model
    def _check_sec_database_manager(self):
        findings = []
        stored = config['admin_passwd'] or ''
        try:
            factory = not stored or crypt_context.verify('admin', stored)
        except ValueError:
            factory = False
        if config['list_db']:
            findings.append(self._finding(
                'open', 'critical' if factory else 'medium',
                self.env._("Anybody can delete or download your database") if factory
                else self.env._("The page to delete and download databases is open to visitors"),
                self.env._(
                    "The page /web/database/manager is open, and its master password is still the one that "
                    "comes with Odoo. With it, anybody can take a full copy of your data or delete it.")
                if factory else self.env._(
                    "The page /web/database/manager shows the names of your databases, and one password is all "
                    "that protects them. Your users never need this page."),
                self.env._(
                    "Put the line below in Odoo's configuration file and restart Odoo. Set a long, random "
                    "admin_passwd there too.") if factory
                else self.env._(
                    "Put the line below in Odoo's configuration file and restart Odoo. You can still manage "
                    "databases on the server itself."),
                command='list_db = False',
            ))
        elif stored and not factory and crypt_context.identify(stored) == 'plaintext':
            findings.append(self._finding(
                'readable', 'low',
                self.env._("The master password can be read in the configuration file"),
                self.env._(
                    "Whoever sees this file, also in a backup or a code repository, knows the password that "
                    "deletes and downloads databases."),
                self.env._(
                    "Make a new one with the command below, and put its result in the file as admin_passwd."),
                command="python3 -c \"import getpass; from passlib.hash import pbkdf2_sha512; "
                        "print(pbkdf2_sha512.hash(getpass.getpass()))\"",
            ))
        return findings

    @api.model
    def _check_sec_developer_mode(self):
        findings = []
        if config['dev_mode']:
            modes = config['dev_mode']
            modes = modes if isinstance(modes, str) else ', '.join(modes)
            findings.append(self._finding(
                'dev', 'high',
                self.env._("Odoo runs with its development options on"),
                self.env._(
                    "They are made for programmers. They restart Odoo when a file changes, read views from the "
                    "disk instead of the database, and make every page slower."),
                self.env._("Take the --dev option out of the command or service that starts Odoo, then restart it."),
                columns=[self.env._("Options")], rows=[[modes]],
            ))
        handlers = config['log_handler'] or []
        handlers = [handlers] if isinstance(handlers, str) else handlers
        loud = [handler for handler in handlers if handler.upper().endswith(':DEBUG')]
        level = str(config['log_level'] or '')
        if level.startswith('debug') or loud:
            findings.append(self._finding(
                'log', 'medium',
                self.env._("Odoo writes everything it does into its log"),
                self.env._(
                    "At this level the log holds queries and requests with real data from your customers. It "
                    "also grows fast and slows Odoo down."),
                self.env._(
                    "Set log_level = info in Odoo's configuration file, take out the debug lines of "
                    "log_handler, and restart Odoo."),
                columns=[self.env._("Setting")],
                rows=[[f'log_level = {level}']] + [[f'log_handler = {handler}'] for handler in loud],
            ))
        return findings

    @api.model
    def _check_sec_https(self):
        address = self._get_parameter('web.base.url')
        host = address.partition('://')[2].partition('/')[0].rpartition(':')
        host = host[0] or host[2]
        if not address.startswith('http://') or host in LOCAL_HOSTS:
            return []
        return [self._finding(
            'base_url', 'high',
            self.env._("Odoo's web address isn't encrypted"),
            self.env._(
                "Links in emails to customers start with http://. Whoever opens one sends passwords and "
                "documents over the network in readable form."),
            self.env._(
                "If the site already works with https://, correct the system parameter web.base.url and set "
                "proxy_mode = True in Odoo's configuration file. Otherwise, set up a certificate first."),
            columns=[self.env._("System parameter"), self.env._("Value")],
            rows=[['web.base.url', address]],
        )]

    @api.model
    def _check_sec_database_role(self):
        [(role, superuser, create_role)] = self._sql(
            "SELECT rolname, rolsuper, rolcreaterole FROM pg_roles WHERE rolname = current_user")
        if not superuser:
            return []
        return [self._finding(
            'superuser', 'medium',
            self.env._("Odoo's database user can do anything on the database server"),
            self.env._(
                "Odoo only needs to own its databases. As a superuser, a hole in one app is enough to read "
                "every other database and to run programs on the server. The official PostgreSQL container "
                "sets it up this way."),
            self.env._(
                "First make sure that another superuser exists, usually postgres. Then log in as that one and "
                "run the command below."),
            columns=[self.env._("Database user"), self.env._("Superuser")], rows=[[role, True]],
            command='ALTER ROLE "%s" NOSUPERUSER CREATEDB;' % role,
        )]

    @api.model
    def _check_sec_mail_encryption(self):
        servers = self.env['ir.mail_server'].search([('smtp_encryption', '=', 'none')]).filtered(
            lambda server: server.smtp_host and server.smtp_host not in LOCAL_HOSTS and server.smtp_user)
        if not servers:
            return []
        return [self._finding(
            'servers', 'high',
            self.env._("Odoo sends its mail password without encryption"),
            self.env._(
                "Anybody on the way between Odoo and the mail server can read the password and every email."),
            self.env._(
                "Open the mail server and set Connection Encryption to TLS or SSL. Ask your mail provider "
                "which one, and which port. Then change the password."),
            columns=[self.env._("Mail server"), self.env._("Host"), self.env._("Port")],
            rows=[[server.name, server.smtp_host, str(server.smtp_port)] for server in servers],
            records=servers,
        )]

    # ------------------------------------------------------------------
    # People
    # ------------------------------------------------------------------

    @api.model
    def _describe_users(self, users):
        now = fields.Datetime.now()
        return [
            [user.name, user.login, now - user.login_date if user.login_date else self.env._("Never")]
            for user in users
        ]

    @api.model
    def _check_sec_administrators(self):
        users = self._users_with('base.group_system')
        if len(users) <= LIMITS['administrators']:
            return []
        return [self._finding(
            'users', 'medium',
            self.env._("%s people are administrators", len(users)),
            self.env._(
                "Each of them can read everything, change every right and install apps. One stolen password "
                "among them is enough to lose control of the whole database."),
            self.env._(
                "Keep two or three. Most people only need the administrator right of one app, like Sales or "
                "Accounting, and not the one called Settings."),
            columns=[self.env._("Name"), self.env._("Login"), self.env._("Last login")],
            rows=self._describe_users(users), records=users,
        )]

    @api.model
    def _check_sec_two_factor(self):
        users = self._users_with('base.group_system')
        if 'totp_enabled' not in users._fields:
            raise CheckSkipped(self.env._("The app for two-factor authentication isn't installed."))
        if self._get_parameter('auth_totp.policy') in ('employee_required', 'all_required'):
            return []
        without = users.filtered(lambda user: not user.totp_enabled)
        if 'auth_passkey_key_ids' in users._fields:
            without = without.filtered(lambda user: not user.auth_passkey_key_ids)
        if not without:
            return []
        return [self._finding(
            'users', 'high',
            self.env._("%s administrators log in with only a password", len(without)) if len(without) > 1
            else self.env._("The administrator %s logs in with only a password", without.name),
            self.env._(
                "Passwords get reused, guessed and stolen. With a second step, a stolen one isn't enough."),
            self.env._(
                "Each person turns it on under My Preferences > Security. To ask it of everybody, turn on "
                "Enforce two-factor authentication in the general settings."),
            columns=[self.env._("Name"), self.env._("Login"), self.env._("Last login")],
            rows=self._describe_users(without), records=without,
        )]

    @api.model
    def _check_sec_api_keys(self):
        now = fields.Datetime.now()
        rows = self._sql("""
            SELECT k.user_id, k.name, k.create_date
              FROM res_users_apikeys k JOIN res_users u ON u.id = k.user_id AND u.active
             WHERE k.create_date < %s
               AND (k.expiration_date IS NULL OR k.expiration_date > %s)
          ORDER BY k.create_date
        """, [now - timedelta(days=LIMITS['key_days']), now + timedelta(days=LIMITS['key_days'])])
        if not rows:
            return []
        users = self.env['res.users'].browse(list(dict.fromkeys(row[0] for row in rows)))
        administrators = users.filtered(lambda user: user.has_group('base.group_system'))
        names = {user.id: user.name for user in users}
        return [self._finding(
            'keys', 'high' if administrators else 'medium',
            self.env._("%s API keys are more than a year old and don't expire soon", len(rows)) if len(rows) > 1
            else self.env._("An API key is more than a year old and doesn't expire soon"),
            self.env._(
                "An API key opens Odoo without a password and without a second login step, with all the rights "
                "of its owner. Odoo doesn't record when a key was last used, so forgotten ones stay open."),
            self.env._(
                "Ask each owner which program uses the key. Give that program a new key with an end date, "
                "then delete the old one on the user's page."),
            columns=[self.env._("Owner"), self.env._("Description"), self.env._("Created"),
                     self.env._("Administrator")],
            rows=[[names[user_id], name, created, user_id in administrators.ids]
                  for user_id, name, created in rows],
            records=users,
        )]

    @api.model
    def _check_sec_quiet_users(self):
        limit = fields.Datetime.now() - timedelta(days=LIMITS['quiet_days'])
        users = self.env['res.users'].search(
            [('active', '=', True), ('share', '=', False), ('create_date', '<', limit)],
        ).filtered(lambda user: user.id != SUPERUSER_ID and (not user.login_date or user.login_date < limit))
        if not users:
            return []
        administrators = users.filtered(lambda user: user.has_group('base.group_system'))
        return [self._finding(
            'users', 'high' if administrators else 'medium',
            self.env._("%(count)s employee accounts were not used for %(days)s days",
                       count=len(users), days=LIMITS['quiet_days']) if len(users) > 1
            else self.env._("The account of %(name)s was not used for %(days)s days",
                            name=users.name, days=LIMITS['quiet_days']),
            self.env._(
                "Accounts of people who left are an open door that nobody watches. On paid plans you may also "
                "pay for them."),
            self.env._(
                "Archive the accounts of people who left. Their records stay. Some accounts belong to a program "
                "that connects to Odoo and never logs in like a person, so ask before you archive those."),
            columns=[self.env._("Name"), self.env._("Login"), self.env._("Last login")],
            rows=self._describe_users(users), records=users,
        )]

    @api.model
    def _check_sec_sign_up(self):
        if 'signup_token' not in self.env['res.partner']._fields and 'signup_type' not in self.env['res.partner']._fields:
            raise CheckSkipped(self.env._("The app for signing up isn't installed."))
        rows = self._get_open_sign_up()
        if not rows:
            return []
        if 'website_sale' in self.env.registry._init_modules:
            raise CheckSkipped(self.env._(
                "Anybody can make an account, but customers of your online shop may need that."))
        return [self._finding(
            'b2c', 'medium',
            self.env._("Anybody can make an account in your Odoo"),
            self.env._(
                "Strangers and robots can sign up as portal users. They see little, but they can post and "
                "upload where portal users may, and each account is one more way in."),
            self.env._(
                "If your customers need this, ignore the finding. Otherwise use the button. People you invite "
                "can still sign up."),
            columns=[self.env._("Where"), self.env._("Customer Account")],
            rows=[[name, self.env._("Free sign up")] for name in rows],
            fix=(
                self.env._("Allow Only Invited People"),
                self.env._(
                    "The setting Customer Account changes from Free sign up to On invitation. Existing accounts "
                    "stay as they are. You can change it back in the settings."),
                {}),
        )]

    @api.model
    def _get_websites(self):
        """With the app Website, each website has its own setting for signing up."""
        if 'website' in self.env and 'auth_signup_uninvited' in self.env['website']._fields:
            return self.env['website'].sudo().search([])
        return []

    @api.model
    def _get_open_sign_up(self):
        """Return the names of the places where anybody can make an account."""
        general = self._get_parameter('auth_signup.invitation_scope') or 'b2b'
        websites = self._get_websites()
        if websites:
            return [site.name for site in websites if (site.auth_signup_uninvited or general) == 'b2c']
        return [self.env._("The whole database")] if general == 'b2c' else []

    @api.model
    def _fix_sec_sign_up(self, finding, values):
        if self._get_parameter('auth_signup.invitation_scope') == 'b2c':
            self._set_parameter('auth_signup.invitation_scope', 'b2b')
        for site in self._get_websites():
            if site.auth_signup_uninvited == 'b2c':
                site.auth_signup_uninvited = 'b2b'
        return self.env._("Only invited people can sign up now")

    # ------------------------------------------------------------------
    # Visitors
    # ------------------------------------------------------------------

    @api.model
    def _get_visitor_rights(self):
        """Return ``(record id, name, model, module)`` of rights to change data without a login."""
        if 'ir.access' in self.env:
            public = self.env.ref('base.group_public')
            groups = (public.all_implied_ids | public).ids
            records = self.env['ir.access'].search([
                ('group_id', 'in', groups), ('for_write', '=', True)]) | self.env['ir.access'].search([
                    ('group_id', 'in', groups), ('for_create', '=', True)]) | self.env['ir.access'].search([
                        ('group_id', 'in', groups), ('for_unlink', '=', True)])
        else:
            public = self.env.ref('base.group_public')
            implied = 'all_implied_ids' if 'all_implied_ids' in public._fields else 'trans_implied_ids'
            groups = (public[implied] | public).ids
            records = self.env['ir.model.access'].search([
                '|', ('group_id', '=', False), ('group_id', 'in', groups),
                '|', '|', ('perm_write', '=', True), ('perm_create', '=', True), ('perm_unlink', '=', True)])
        return records.filtered(
            lambda right: right.model_id.model in self.env
            and not self.env[right.model_id.model]._transient)

    @api.model
    def _check_sec_visitor_rights(self):
        findings = []
        public = self.env.ref('base.public_user', raise_if_not_found=False)
        if public and public.sudo().has_group('base.group_user'):
            findings.append(self._finding(
                'public_user', 'critical',
                self.env._("Visitors without a login have the rights of an employee"),
                self.env._("The account that Odoo uses for unknown visitors is in the group for employees."),
                self.env._("Open the user Public user and set its type back to Public."),
                records=public))
        rights = self._get_visitor_rights()
        names = rights.get_external_id()
        # Odoo's own apps allow a few of these on purpose, and check them in their code.
        official = {
            name for name, in self._sql(
                "SELECT name FROM ir_module_module WHERE state = 'installed' AND author ILIKE 'odoo s%%'")}
        rights = rights.filtered(lambda right: names[right.id].split('.')[0] not in official)
        if rights:
            findings.append(self._finding(
                'rights', 'high',
                self.env._("Visitors without a login may change records in %s places", len(rights))
                if len(rights) > 1
                else self.env._("Visitors without a login may change %s", rights.model_id.name),
                self.env._(
                    "These access rights have no group or belong to the group of unknown visitors. If one page "
                    "or address lets them through, a stranger can add, change or delete these records."),
                self.env._(
                    "This is usually a forgotten group in a custom app. Ask who made it, and add the group that "
                    "should have the right, in the app's own security file."),
                columns=[self.env._("Access right"), self.env._("Model"), self.env._("App")],
                rows=[[right.name, right.model_id.model, names[right.id].split('.')[0]] for right in rights],
                records=rights,
            ))
        return findings

    @api.model
    def _check_sec_public_documents(self):
        """Attachments that are marked public, belong to a record, and look like documents."""
        rows = self._sql("""
            SELECT id, name, res_model, create_date
              FROM ir_attachment
             WHERE public AND type = 'binary' AND res_field IS NULL AND res_id > 0
               AND res_model IS NOT NULL AND url IS NULL
               AND mimetype LIKE ANY(%s)
               AND res_model !~ '^(website|blog|slide|product|event|knowledge|mail\\.template|ir\\.ui\\.view|res\\.company)'
          ORDER BY id DESC
             LIMIT 1000
        """, [list(DOCUMENT_TYPES)])
        if not rows:
            return []
        return [self._finding(
            'attachments', 'medium',
            self.env._("%s documents can be opened without a login", len(rows)) if len(rows) > 1
            else self.env._("The document %s can be opened without a login", rows[0][1]),
            self.env._(
                "They are marked as public. Their addresses are numbered one after the other, so a stranger can "
                "try the numbers and read them."),
            self.env._(
                "Open the list, and take off the mark Is public document where it isn't meant. If new ones "
                "keep coming, look for the app or integration that sets it."),
            columns=[self.env._("Name"), self.env._("Document type"), self.env._("Added")],
            rows=[row[1:] for row in rows],
            records=self.env['ir.attachment'].browse([row[0] for row in rows]),
        )]
