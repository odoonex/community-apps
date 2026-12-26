from datetime import date, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.sql_db import db_connect
from odoo.tests import tagged

from .common import SECRET, HealthCase

MODULE = 'odoo.addons.odoonex_health_check.models.audit_database'


@tagged('post_install', '-at_install')
class TestAuditDatabase(HealthCase):

    def sql(self, query, params=None):
        self.env.cr.execute(query, params)

    def answer(self, *answers):
        """Let the database answer something that can't be set up inside a test."""
        return patch.object(type(self.audit), '_sql', side_effect=list(answers))

    def test_every_query_works_on_this_postgresql(self):
        results = self.audit._run_checks()
        self.assertGreater(len(results), 45)
        self.assertFalse([result for result in results if result['status'] == 'failed'])

    def test_growth(self):
        self.scans.search([]).unlink()
        metrics = self.env['odoonex.health.metric']
        old = self.scans.create({'started_at': self.ago(days=7), 'trigger': 'daily'})
        now = self.scans.create({'started_at': self.now, 'trigger': 'daily'})
        megabyte = 1024 ** 2

        def add(scan, table, size, before=0):
            metrics.create({
                'scan_id': scan.id, 'taken_at': scan.started_at, 'kind': 'table', 'name': table,
                'bytes': size * megabyte, 'growth_bytes': (size - before) * megabyte, 'growth_days': 7})

        add(old, 'mail_message', 200)
        add(now, 'mail_message', 500, 200)
        add(now, 'res_partner', 5000, 4800)  # A lot, but only four percent
        add(now, 'ir_attachment', 90, 10)  # Nine times as large, but still small
        found = self.check('db_growth')
        self.assertEqual(list(found), ['mail_message'])
        self.assertEqual(found['mail_message']['title'], "The table mail_message grew by 300.0 MB in 7 days")
        self.assertIn("history under your documents", found['mail_message']['advice'])
        old.unlink()
        self.assertSkipped('db_growth', "no older scan")

    def test_sizes_are_compared_with_last_week(self):
        self.scans.search([]).unlink()
        metrics = self.env['odoonex.health.metric']
        for days in (30, 8, 2):
            scan = self.scans.create({'started_at': self.ago(days=days), 'trigger': 'daily'})
            metrics.create({
                'scan_id': scan.id, 'taken_at': scan.started_at, 'kind': 'database',
                'name': self.env.cr.dbname, 'bytes': days * 1000})
        scan = self.scans.create({'started_at': self.now, 'trigger': 'daily'})
        metrics._collect(scan)
        metric = scan.metric_ids.filtered(lambda metric: metric.kind == 'database')
        self.assertEqual(metric.growth_days, 8)
        self.assertEqual(metric.growth_bytes, metric.bytes - 8000)
        tables = scan.metric_ids.filtered(lambda metric: metric.kind == 'table')
        self.assertIn('ir_model_data', tables.mapped('name'))

    def test_technical_tables(self):
        self.assertFalse(self.check('db_log_tables'))
        with self.limits('audit_database', log_bytes=0):
            found = self.check('db_log_tables')
        self.assertIn('ir_logging', found)
        self.assertEqual(found['ir_logging']['command'], 'TRUNCATE ir_logging;')

    def test_cleanup_that_is_off(self):
        self.sql("ALTER TABLE res_partner_category SET (autovacuum_enabled = false)")
        finding = self.check('db_dead_rows')['off']
        self.assertEqual(self.rows(finding), [['res_partner_category']])
        self.sql(finding['command'])
        self.assertNotIn('off', self.check('db_dead_rows'))

    def test_dead_rows_and_their_repair(self):
        rows = [('res_partner_category', 50_000, 10, self.ago(days=40)), ('res_country', 20_000, 250, None)]
        with patch.object(type(self.audit), '_get_dead_tables', return_value=rows):
            self.save('db_dead_rows')
            finding = self.finding('db_dead_rows', 'tables')
            self.assertEqual(finding.title, "2 tables are full of dead rows")
            message = self.audit._fix_db_dead_rows(finding, {})
        self.assertEqual(message, "Cleaned up: res_partner_category, res_country")
        with db_connect(self.env.cr.dbname).cursor() as cr:
            cr.execute("SELECT current_setting('statement_timeout')")
            self.assertEqual(cr.fetchone()[0], '0', "the limit must not stay on a shared connection")

    def test_empty_space(self):
        self.sql("CREATE TABLE health_bloat (id serial PRIMARY KEY, name text)")
        self.sql("INSERT INTO health_bloat (name) SELECT repeat('x', 200) FROM generate_series(1, 20000)")
        self.sql("ANALYZE health_bloat")
        with self.limits('audit_database', wasted_bytes=1024 ** 2):
            found = self.check('db_bloat')
            names = [row[0] for row in self.rows(found['tables'])] if found else []
            self.assertNotIn('health_bloat', names)
            self.sql("DELETE FROM health_bloat WHERE id % 10 > 0")
            self.sql("ANALYZE health_bloat")
            finding = self.check('db_bloat')['tables']
        self.assertIn('health_bloat', [row[0] for row in self.rows(finding)])
        self.assertIn('VACUUM (FULL, ANALYZE) "health_bloat";', finding['command'])

    def test_double_index(self):
        self.sql("CREATE INDEX health_one ON res_partner (city)")
        self.sql("CREATE INDEX health_partial ON res_partner (city) WHERE active")
        with self.limits('audit_database', duplicate_bytes=0):
            before = self.check('db_bad_indexes')
            self.assertNotIn('health_partial', str(before.get('double')))
            self.sql("CREATE INDEX health_two ON res_partner (city)")
            self.assertIn('health_two', str(self.rows(self.check('db_bad_indexes')['double'])))

    def test_broken_index(self):
        with self.answer([('health_index', 'res_partner', 8192)], [], [(self.now,)]):
            [finding] = self.audit._check_db_bad_indexes()
        self.assertEqual(finding['command'], 'DROP INDEX CONCURRENTLY health_index;')

    def test_unused_index(self):
        with self.answer([], [], [(self.ago(days=60),)], [('partner_x', 'res_partner', 50 * 1024 ** 2)]):
            [finding] = self.audit._check_db_bad_indexes()
        self.assertEqual(
            finding['title'], "Large indexes that were never used in 2 months: 1, together 50.0 MB")

    def test_table_without_an_index(self):
        with self.answer([('sale_x', 5000, 80_000, 90_000, 'partner_id, team_id')]):
            [finding] = self.audit._check_db_missing_indexes()
        self.assertEqual(finding['command'], 'CREATE INDEX CONCURRENTLY ON "sale_x" ("partner_id");')

    def test_stuck_transaction(self):
        """A real second session holds a lock and does nothing."""
        with db_connect(self.env.cr.dbname).cursor() as cr:
            cr.execute("SELECT pg_backend_pid(), %s", [SECRET])
            pid = cr.fetchone()[0]
            cr.execute("LOCK TABLE res_partner_category IN SHARE ROW EXCLUSIVE MODE")
            with self.limits('audit_database', transaction_minutes=0):
                finding = self.check('db_blocked')['open']
            cr.rollback()
        row = next(row for row in self.rows(finding) if row[0] == str(pid))
        self.assertIn('res_partner_category', row[5])
        self.assertIn(f'pg_terminate_backend({pid})', finding['command'])
        self.assertNotIn(SECRET, str(finding))

    def test_waiting_sessions_make_it_critical(self):
        row = (77, 'idle in transaction', 'odoo', timedelta(hours=2), 3, 'res_partner')
        with self.answer([row]):
            [finding] = self.audit._check_db_blocked()
        self.assertEqual(
            (finding['severity'], finding['title']), ('critical', "3 database sessions wait behind a stuck one"))

    def test_connections(self):
        for used, severity in ((50, None), (80, 'high'), (96, 'critical')):
            with self.answer([(used, 103, 3)], [('live', used, 10)]):
                found = self.audit._check_db_connections()
            self.assertEqual([finding['severity'] for finding in found], [severity] if severity else [])

    def test_record_numbers(self):
        self.assertFalse(self.check('db_number_limits'))
        self.sql("CREATE TABLE health_numbers (id serial PRIMARY KEY)")
        self.sql("SELECT setval('health_numbers_id_seq', 1900000000)")
        finding = self.check('db_number_limits')['ids health_numbers']
        self.assertEqual(finding['severity'], 'critical')
        self.assertEqual(finding['title'], "88% of the record numbers of health_numbers are used up")
        with self.limits('audit_database', wraparound=0):
            self.assertIn('transactions', self.check('db_number_limits'))

    def test_abandoned_slot(self):
        self.assertFalse(self.check('db_replication'))
        with self.answer([('old_copy', 'physical', 5 * 1024 ** 3)]):
            [finding] = self.audit._check_db_replication()
        self.assertEqual(finding['severity'], 'critical')
        self.assertIn('old_copy', finding['command'])

    def test_memory(self):
        gigabyte = 1024 ** 3
        with self.answer([(128 * 1024 ** 2, 20 * gigabyte, 10, 90)]):
            [finding] = self.audit._check_db_memory()
        self.assertEqual(self.rows(finding), [['128.0 MB', '20.0 GB', '90.0%']])
        with self.answer([(4 * gigabyte, 20 * gigabyte, 10, 90)]):
            self.assertFalse(self.audit._check_db_memory())

    def test_version(self):
        today = fields.Date.today()
        for end, severity in (
            (today - timedelta(days=10), 'high'), (today + timedelta(days=100), 'medium'),
            (today + timedelta(days=300), None),
        ):
            with patch.dict(f'{MODULE}.POSTGRESQL_END', {16: end}), self.answer([(16, '16.4')]):
                found = self.audit._check_db_version()
            self.assertEqual([finding['severity'] for finding in found], [severity] if severity else [])
        with self.answer([(9, '9.6.24')]):
            self.assertEqual(self.audit._check_db_version()[0]['severity'], 'high')
        with self.answer([(99, '99.1')]):
            self.assertFalse(self.audit._check_db_version())
        self.assertEqual(date.min, date(1, 1, 1))

    def test_first_table_of_a_query(self):
        for query, table in (
            ('SELECT "a"."id" FROM "sale_order" AS "a" WHERE x = $1', 'sale_order'),
            ('INSERT INTO "bus_bus" ("a") VALUES ($1)', 'bus_bus'),
            ('UPDATE "res_users" SET x = $1', 'res_users'),
            ('SELECT count(*) FROM (SELECT 1 FROM res_partner) x', 'res_partner'),
            ('SELECT $1', False),
        ):
            self.assertEqual(self.audit._get_first_table(query), table)
