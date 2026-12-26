import os
from datetime import timedelta

import psutil

from odoo import api, fields, models
from odoo.http import request
from odoo.tools import config

from .odoonex_health_audit import CheckSkipped

GIGABYTE = 1024 ** 3


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('srv_proxy', 'server', self.env._("Web server in front of Odoo")),
            ('srv_workers', 'server', self.env._("Number of worker processes")),
            ('srv_memory', 'server', self.env._("Memory limits")),
            ('srv_scheduler', 'server', self.env._("Scheduler threads")),
            ('srv_time_limits', 'server', self.env._("Time limits")),
            ('srv_pdf', 'server', self.env._("PDF printing")),
        ]

    @api.model
    def _get_processors(self):
        """Count the processors that this server may use, also inside a container."""
        try:
            count = len(os.sched_getaffinity(0))
        except AttributeError:  # Not on Windows and macOS
            count = os.cpu_count() or 1
        try:
            with open('/sys/fs/cgroup/cpu.max') as file:
                quota, period = file.read().split()
            if quota != 'max':
                count = min(count, max(round(int(quota) / int(period)), 1))
        except (OSError, ValueError):
            pass
        return count

    @api.model
    def _get_memory(self):
        """Return the memory in bytes that this server may use, also inside a container."""
        total = psutil.virtual_memory().total
        try:
            with open('/sys/fs/cgroup/memory.max') as file:
                limit = file.read().strip()
            if limit != 'max':
                total = min(total, int(limit))
        except (OSError, ValueError):
            pass
        return total

    @api.model
    def _get_recent_users(self):
        limit = fields.Datetime.now() - timedelta(days=30)
        return len(self.env['res.users'].search([('share', '=', False)]).filtered(
            lambda user: user.login_date and user.login_date >= limit))

    @api.model
    def _check_srv_proxy(self):
        """Look at the request that started this scan. A nightly scan has none."""
        if not request:
            raise CheckSkipped(self.env._(
                "Only a scan that you start yourself can see this, because it looks at your own visit."))
        headers = request.httprequest.headers
        through = headers.get('X-Forwarded-For') or headers.get('X-Forwarded-Proto')
        if through and not config['proxy_mode']:
            return [self._finding(
                'off', 'high',
                self.env._("Odoo doesn't know that it is behind a web server"),
                self.env._(
                    "Every visitor seems to come from the same address. The protection against password "
                    "guessing then blocks everybody at once, and links can start with http:// instead of "
                    "https://."),
                self.env._("Put the line below in Odoo's configuration file and restart Odoo."),
                command='proxy_mode = True')]
        if config['proxy_mode'] and not through:
            return [self._finding(
                'direct', 'medium',
                self.env._("People can reach Odoo without the web server in front of it"),
                self.env._(
                    "Odoo is set to believe what a web server in front of it says about each visitor. Your visit "
                    "didn't come through one, so a visitor can pretend to have any address, and the connection "
                    "may not be encrypted."),
                self.env._(
                    "If everybody uses this address, turn proxy_mode off. If there is a web server, let Odoo "
                    "listen only to it, with the line below in Odoo's configuration file."),
                command='http_interface = 127.0.0.1')]
        return []

    @api.model
    def _check_srv_workers(self):
        if os.name != 'posix':
            raise CheckSkipped(self.env._("Odoo can't use worker processes on this system."))
        workers, processors = config['workers'], self._get_processors()
        columns = [
            self.env._("Workers now"), self.env._("Processors"), self.env._("Employees active this month")]
        people = self._get_recent_users()
        rows = [[str(workers), processors, people]]
        if not workers and people >= 5:
            suggested = max(2, min(processors * 2 + 1, people // 6 + 1))
            return [self._finding(
                'none', 'high' if people >= 20 else 'medium',
                self.env._("%s people share a single Odoo process", people),
                self.env._(
                    "Without workers, one large report or import makes everybody wait, and a second processor "
                    "doesn't help. The memory and time limits of requests don't work in this mode either."),
                self.env._(
                    "Set the number below in Odoo's configuration file and restart Odoo. Live chat and "
                    "notifications then need their own port, so also check that your web server sends "
                    "/websocket to port %s.", config['gevent_port']),
                columns=columns, rows=rows, command=f'workers = {suggested}')]
        if workers > processors * 2 + 1:
            return [self._finding(
                'many', 'medium',
                self.env._("Odoo has more workers than this server can run"),
                self.env._(
                    "%(workers)s workers share %(processors)s processors. When they are all busy, they slow each "
                    "other down, and each one takes memory.", workers=workers, processors=processors),
                self.env._(
                    "A common rule is twice the number of processors plus one. Lower the number in Odoo's "
                    "configuration file and restart Odoo."),
                columns=columns, rows=rows, command=f'workers = {processors * 2 + 1}')]
        return []

    @api.model
    def _check_srv_memory(self):
        workers = config['workers']
        if not workers:
            raise CheckSkipped(self.env._("These limits only work with worker processes, and there are none."))
        findings = []
        soft, hard, memory = config['limit_memory_soft'], config['limit_memory_hard'], self._get_memory()
        cron = config['max_cron_threads']
        processes = workers + cron
        if soft and processes * soft > memory:
            share = 0.8 * memory / processes
            findings.append(self._finding(
                'total', 'high' if processes * soft > 1.5 * memory else 'medium',
                self.env._("Odoo may use more memory than the server has"),
                self.env._(
                    "%(processes)s processes may each grow to %(limit)s, but the server has %(memory)s. On a busy "
                    "day the system then ends a process to save itself. Often that is PostgreSQL, and everybody "
                    "is thrown out.",
                    processes=processes, limit=self._format_size(soft), memory=self._format_size(memory)),
                self.env._(
                    "Lower limit_memory_soft or the number of workers in Odoo's configuration file, or add "
                    "memory. If PostgreSQL runs on the same server, leave a quarter of the memory for it."),
                columns=[
                    self.env._("Workers"), self.env._("Scheduler"), self.env._("Limit each"),
                    self.env._("Together"), self.env._("Server has")],
                rows=[[workers, cron, self._format_size(soft), self._format_size(processes * soft),
                       self._format_size(memory)]],
                command=f'limit_memory_soft = {int(share)}\nlimit_memory_hard = {int(share * 1.25)}',
            ))
        if soft and hard and soft >= hard:
            findings.append(self._finding(
                'order', 'high',
                self.env._("Odoo's memory limits are the wrong way round"),
                self.env._(
                    "At the soft limit, a worker finishes its work and starts fresh. At the hard limit it is cut "
                    "off in the middle. The hard limit comes first here, so people lose their work."),
                self.env._("Set limit_memory_hard about a quarter higher than limit_memory_soft."),
                columns=[self.env._("Soft limit"), self.env._("Hard limit")],
                rows=[[self._format_size(soft), self._format_size(hard)]],
                command=f'limit_memory_hard = {int(soft * 1.25)}',
            ))
        return findings

    @api.model
    def _check_srv_scheduler(self):
        self._skip_when_neutralized()
        if config['max_cron_threads']:
            return []
        limit = fields.Datetime.now() - timedelta(hours=2)
        if self.env['ir.cron'].search_count([('lastcall', '>=', limit)], limit=1):
            return []  # Another Odoo server runs the jobs.
        return [self._finding(
            'off', 'critical',
            self.env._("The scheduler is off, and no other server does its work"),
            self.env._(
                "This server is set to run no scheduled jobs, and none has run in the last two hours. Emails wait "
                "and nothing happens at night."),
            self.env._("Put the line below in Odoo's configuration file and restart Odoo."),
            command='max_cron_threads = 2')]

    @api.model
    def _check_srv_time_limits(self):
        if not config['workers']:
            raise CheckSkipped(self.env._("These limits only work with worker processes, and there are none."))
        real, cpu = config['limit_time_real'], config['limit_time_cpu']
        if not real or not cpu or real >= cpu:
            return []
        return [self._finding(
            'order', 'medium',
            self.env._("Odoo cuts off slow requests too early"),
            self.env._(
                "The limit for the total time is shorter than the one for computing time. Waiting for the database "
                "counts in the first one, so large reports and imports stop before they can finish."),
            self.env._(
                "Set limit_time_real to about twice limit_time_cpu in Odoo's configuration file, and restart "
                "Odoo."),
            columns=['limit_time_cpu', 'limit_time_real'], rows=[[cpu, real]],
            command=f'limit_time_real = {cpu * 2}')]

    @api.model
    def _check_srv_pdf(self):
        reports = self.env['ir.actions.report']
        if hasattr(reports, 'get_wkhtmltopdf_state'):
            engine, state = 'wkhtmltopdf', reports.get_wkhtmltopdf_state()
        else:
            engine = reports._get_pdf_engine()
            state = reports.get_pdf_engine_state(engine)
        if state == 'ok':
            return []
        titles = {
            'install': self.env._("Odoo can't make PDF files"),
            'broken': self.env._("The program that makes PDF files doesn't work"),
            'upgrade': self.env._("The program that makes PDF files is too old"),
            'workers': self.env._("PDF files can block Odoo"),
        }
        return [self._finding(
            'engine', 'high' if state in ('install', 'broken') else 'medium',
            titles.get(state) or titles['broken'],
            self.env._(
                "Quotations and invoices go out as PDF files. Without a working program, printing and sending "
                "them fails, or they come out without header and footer.") if state != 'workers'
            else self.env._(
                "To make a PDF, Odoo asks itself for the pictures and styles. With fewer than two workers there is "
                "nobody free to answer, and both sides wait."),
            self.env._(
                "Install wkhtmltopdf 0.12.6 with patched Qt from its project page on this server, and restart Odoo. "
                "The version in most Linux distributions lacks headers and footers.") if state != 'workers'
            else self.env._("Set workers to at least 2 in Odoo's configuration file, and restart Odoo."),
            columns=[self.env._("Program"), self.env._("State")], rows=[[engine, state]],
        )]
