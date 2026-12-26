from datetime import date

import psycopg2

from odoo import api, fields, models
from odoo.tools import config

from .odoonex_health_audit import CheckSkipped

# What counts as worth mentioning. The tests make these smaller.
LIMITS = {
    'slow_ms': 500,
    'slow_calls': 20,
    'growth_bytes': 100 * 1024 ** 2,
    'growth_share': 0.25,
    'log_bytes': 200 * 1024 ** 2,
    'dead_rows': 10_000,
    'dead_share': 0.3,
    'wasted_bytes': 100 * 1024 ** 2,
    'duplicate_bytes': 10 * 1024 ** 2,
    'unused_bytes': 20 * 1024 ** 2,
    'statistics_days': 30,
    'scans': 1000,
    'scanned_rows': 10_000,
    'transaction_minutes': 10,
    'wraparound': 500_000_000,
    'slot_bytes': 1024 ** 3,
    'memory_database_bytes': 1024 ** 3,
}
# The month in which the PostgreSQL project stops fixing each version.
POSTGRESQL_END = {
    11: date(2023, 11, 1), 12: date(2024, 11, 1), 13: date(2025, 11, 1), 14: date(2026, 11, 1),
    15: date(2027, 11, 1), 16: date(2028, 11, 1), 17: date(2029, 11, 1), 18: date(2030, 11, 1),
}


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('db_slow_queries', 'database', self.env._("Slow queries")),
            ('db_growth', 'database', self.env._("Fast-growing tables")),
            ('db_log_tables', 'database', self.env._("Technical tables that never shrink")),
            ('db_dead_rows', 'database', self.env._("Dead rows and automatic cleanup")),
            ('db_bloat', 'database', self.env._("Empty space inside tables")),
            ('db_missing_indexes', 'database', self.env._("Tables read from start to end")),
            ('db_bad_indexes', 'database', self.env._("Broken, double and unused indexes")),
            ('db_blocked', 'database', self.env._("Stuck and blocking transactions")),
            ('db_connections', 'database', self.env._("Database connections")),
            ('db_number_limits', 'database', self.env._("Record and transaction numbers running out")),
            ('db_replication', 'database', self.env._("Abandoned replication slots")),
            ('db_memory', 'database', self.env._("PostgreSQL memory settings")),
            ('db_version', 'database', self.env._("PostgreSQL version")),
        ]

    @api.model
    def _database_is_local(self):
        host = config['db_host']
        return not host or host in ('localhost', '127.0.0.1', '::1') or host.startswith('/')

    # ------------------------------------------------------------------
    # Speed
    # ------------------------------------------------------------------

    @api.model
    def _check_db_slow_queries(self):
        extension = self._sql("""
            SELECT quote_ident(n.nspname)
              FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
             WHERE e.extname = 'pg_stat_statements'
        """)
        source = extension and f'{extension[0][0]}.pg_stat_statements'
        try:
            with self.env.cr.savepoint(flush=False):
                if source:
                    self._sql(f'SELECT 1 FROM {source} LIMIT 1')
        except psycopg2.errors.ObjectNotInPrerequisiteState:
            source = False
        if not source:
            return [self._finding(
                'off', 'low', self.env._("Nobody records which database queries are slow"),
                self.env._(
                    "When Odoo feels slow, the first question is which query takes the time. PostgreSQL "
                    "can keep that list by itself, but the part that does it is switched off here."),
                self.env._(
                    "Add the line below to postgresql.conf, restart PostgreSQL, then run the second line in "
                    "this database as the PostgreSQL superuser. From then on this check lists the slowest "
                    "queries. The recording itself costs very little."),
                command="shared_preload_libraries = 'pg_stat_statements'\n"
                        "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;",
            )]
        columns = {name for name, in self._sql(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0", [source])}
        total, mean = (
            ('total_exec_time', 'mean_exec_time') if 'total_exec_time' in columns
            else ('total_time', 'mean_time'))
        # PostgreSQL has replaced the values in these texts with $1, $2 and so
        # on. That isn't true for other commands, so those stay out.
        rows = self._sql(f"""
            WITH mine AS (
                SELECT queryid, query, calls, {total} AS total, {mean} AS mean, rows
                  FROM {source}
                 WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
            )
            SELECT queryid, query, calls, mean, rows, total / (SELECT nullif(sum(total), 0) FROM mine)
              FROM mine
             WHERE query ~* '^\\s*(select|with|insert|update|delete)\\M'
               AND mean >= %s AND calls >= %s
          ORDER BY total DESC
             LIMIT 5
        """, [LIMITS['slow_ms'], LIMITS['slow_calls']])
        findings = []
        for queryid, query, calls, average, row_count, share in rows:
            query = ' '.join(query.split())
            table = self._get_first_table(query)
            seconds = f'{average / 1000:.1f}'
            findings.append(self._finding(
                queryid, 'high' if average >= 5000 or (share or 0) >= 0.2 else 'medium',
                self.env._("A query on %(table)s takes %(seconds)s seconds each time",
                           table=table, seconds=seconds) if table
                else self.env._("A query takes %s seconds each time", seconds),
                self.env._(
                    "Somebody waits for this query every time it runs, and it uses %(share)s%% of all the "
                    "time that this database spends on queries.", share=f'{(share or 0) * 100:.0f}'),
                self.env._(
                    "Look for the screen, report or scheduled job that asks for it. Usual causes are a custom "
                    "filter, a computed field that isn't stored, or a missing index on the columns after "
                    "WHERE. Run it with EXPLAIN on a copy of the database to see where the time goes."),
                columns=[self.env._("Runs"), self.env._("Average"), self.env._("Rows per run")],
                rows=[[calls, self.env._("%s seconds", seconds), f'{row_count / max(calls, 1):,.0f}']],
                command=query if len(query) <= 1500 else query[:1500] + ' ...',
            ))
        return findings

    @api.model
    def _get_first_table(self, query):
        words = query.replace('"', ' ').replace('(', ' ').replace(')', ' ').split()
        for before, word in zip(words, words[1:]):
            if before.lower() in ('from', 'into', 'update') and word.isidentifier() and word.lower() != 'select':
                return word
        return False

    @api.model
    def _check_db_missing_indexes(self):
        """Large tables that are read as a whole again and again.

        Reading a whole table is normal for some questions. It only counts here
        when the table also has a link to another one without an index.
        """
        rows = self._sql("""
            SELECT s.relname, s.seq_scan, s.seq_tup_read / s.seq_scan, s.n_live_tup,
                   string_agg(DISTINCT a.attname, ', ' ORDER BY a.attname)
              FROM pg_stat_user_tables s
              JOIN pg_constraint c ON c.conrelid = s.relid AND c.contype = 'f' AND cardinality(c.conkey) = 1
              JOIN pg_attribute a ON a.attrelid = s.relid AND a.attnum = c.conkey[1]
             WHERE s.seq_scan >= %s
               AND s.seq_tup_read / s.seq_scan >= %s
               AND a.attname NOT IN ('create_uid', 'write_uid')
               AND NOT EXISTS (
                    SELECT FROM pg_index i WHERE i.indrelid = s.relid AND i.indkey[0] = a.attnum)
          GROUP BY s.relid, s.relname, s.seq_scan, s.seq_tup_read, s.n_live_tup
          ORDER BY s.seq_tup_read DESC
             LIMIT 20
        """, [LIMITS['scans'], LIMITS['scanned_rows']])
        if not rows:
            return []
        return [self._finding(
            'tables', 'medium',
            self.env._("%s large tables are often read from start to end", len(rows)) if len(rows) > 1
            else self.env._("The table %s is often read from start to end", rows[0][0]),
            self.env._(
                "Without a fitting index, PostgreSQL reads every row to find a few. That is quick while a "
                "table is small, and gets slower with every record you add."),
            self.env._(
                "Compare the columns below with your slowest queries. If one of them is used to filter or "
                "group, give it an index: set index=True on the field in your own app, or use the command "
                "below with the names filled in. Don't add all of them, since every index slows down saving."),
            columns=[
                self.env._("Table"), self.env._("Full reads"), self.env._("Rows each time"),
                self.env._("Rows now"), self.env._("Links without an index")],
            rows=rows,
            command='CREATE INDEX CONCURRENTLY ON "%s" ("%s");' % (rows[0][0], rows[0][4].split(', ')[0]),
        )]

    @api.model
    def _check_db_bad_indexes(self):
        findings = []
        invalid = self._sql("""
            SELECT i.indexrelid::regclass::text, i.indrelid::regclass::text, pg_relation_size(i.indexrelid)
              FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
             WHERE NOT i.indisvalid AND c.relnamespace = current_schema()::regnamespace
               -- One that is being built right now is also invalid.
               AND NOT EXISTS (SELECT FROM pg_stat_progress_create_index p WHERE p.index_relid = i.indexrelid)
        """)
        if invalid:
            findings.append(self._finding(
                'invalid', 'medium',
                self.env._("%s indexes are broken and never used", len(invalid)) if len(invalid) > 1
                else self.env._("The index %s is broken and never used", invalid[0][0]),
                self.env._(
                    "Building an index was cut off. PostgreSQL keeps updating it with every change, but "
                    "doesn't use it to find anything, so it only costs time. If it was meant to prevent "
                    "double values, it doesn't do that reliably either."),
                self.env._(
                    "Remove it with the command below. Then update the app that owns the table, so that Odoo "
                    "builds the index again if it still needs one."),
                columns=[self.env._("Index"), self.env._("Table"), self.env._("Size")],
                rows=[[index, table, self._format_size(size)] for index, table, size in invalid],
                command='\n'.join(f'DROP INDEX CONCURRENTLY {row[0]};' for row in invalid[:10]),
            ))
        double = self._sql("""
            SELECT (array_agg(i.indexrelid::regclass::text ORDER BY i.indisunique DESC, i.indexrelid))[1],
                   (array_agg(i.indexrelid::regclass::text ORDER BY i.indisunique DESC, i.indexrelid))[2],
                   i.indrelid::regclass::text, min(pg_relation_size(i.indexrelid))
              FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
             WHERE i.indisvalid AND c.relnamespace = current_schema()::regnamespace
          GROUP BY i.indrelid, c.relam, i.indkey::text, i.indclass::text, i.indcollation::text, i.indoption::text,
                   coalesce(pg_get_expr(i.indexprs, i.indrelid), ''),
                   coalesce(pg_get_expr(i.indpred, i.indrelid), '')
            HAVING count(*) > 1 AND min(pg_relation_size(i.indexrelid)) >= %s
          ORDER BY 4 DESC
        """, [LIMITS['duplicate_bytes']])
        if double:
            wasted = sum(row[3] for row in double)
            findings.append(self._finding(
                'double', 'low',
                self.env._("Double indexes waste %s", self._format_size(wasted)),
                self.env._(
                    "Two indexes on the same columns do the same work twice whenever a record is saved. "
                    "The second one never makes anything faster."),
                self.env._(
                    "Find out who made the second one, often a custom app or a manual command, and remove it "
                    "there first. Otherwise it comes back with the next update."),
                columns=[
                    self.env._("Keep"), self.env._("Double"), self.env._("Table"), self.env._("Size")],
                rows=[[*row[:3], self._format_size(row[3])] for row in double],
            ))
        [(since,)] = self._sql("""
            SELECT coalesce(stats_reset, pg_postmaster_start_time()) AT TIME ZONE 'UTC'
              FROM pg_stat_database WHERE datname = current_database()
        """)
        age = fields.Datetime.now() - since
        if age.days >= LIMITS['statistics_days']:
            unused = self._sql("""
                SELECT s.indexrelname, s.relname, pg_relation_size(s.indexrelid)
                  FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid = s.indexrelid
                 WHERE s.idx_scan = 0 AND NOT i.indisunique AND i.indisvalid
                   AND s.schemaname = current_schema()
                   AND pg_relation_size(s.indexrelid) >= %s
              ORDER BY 3 DESC
            """, [LIMITS['unused_bytes']])
            if unused:
                findings.append(self._finding(
                    'unused', 'low',
                    self.env._("Large indexes that were never used in %(age)s: %(count)s, together %(size)s",
                               count=len(unused), age=self._format_age(age),
                               size=self._format_size(sum(row[2] for row in unused))),
                    self.env._(
                        "Every index makes saving a bit slower and backups a bit bigger. These ones gave "
                        "nothing back in that time."),
                    self.env._(
                        "Leave the ones from Odoo's own apps, because Odoo makes them again. For your own "
                        "apps, take index=True off the field and update the app. Wait for a year-end first "
                        "if you have reports that run once a year."),
                    columns=[self.env._("Index"), self.env._("Table"), self.env._("Size")],
                    rows=[[*row[:2], self._format_size(row[2])] for row in unused],
                ))
        return findings

    # ------------------------------------------------------------------
    # Size
    # ------------------------------------------------------------------

    @api.model
    def _get_growth_hint(self, table):
        hints = {
            'mail_message': self.env._(
                "This is the history under your documents. Look for a job or an integration that writes a "
                "note on every run, or a field that is tracked and changes all the time."),
            'mail_tracking_value': self.env._(
                "This is the list of old and new values in the history. Look for a tracked field that a job "
                "or an integration changes all the time."),
            'mail_mail': self.env._(
                "These are outgoing emails. Look for templates that don't delete the email after sending."),
            'ir_attachment': self.env._(
                "Attachments are described here, and may also be stored here. Look at which document type "
                "grows under Sizes and Growth."),
            'mail_notification': self.env._(
                "One line for each person who is told about each message. Look for channels or documents "
                "with very many followers."),
        }
        return hints.get(table) or self.env._(
            "Open Sizes and Growth to see it over time. If the records come from an integration or a job, "
            "check that it doesn't add the same ones again and again.")

    @api.model
    def _check_db_growth(self):
        metrics = self.env['odoonex.health.metric'].sudo()
        latest = metrics.search([('kind', '=', 'table')], limit=1).scan_id
        if not latest or not metrics._get_baseline(latest):
            raise CheckSkipped(self.env._(
                "There is no older scan to compare with yet. This check starts one day after the first scan."))
        findings = []
        grown = latest.metric_ids.filtered(
            lambda metric: metric.kind == 'table' and metric.growth_bytes >= LIMITS['growth_bytes']
            and metric.growth_bytes >= LIMITS['growth_share'] * (metric.bytes - metric.growth_bytes))
        for metric in grown.sorted('growth_bytes', reverse=True)[:5]:
            days = metric.growth_days
            findings.append(self._finding(
                metric.name, 'medium',
                self.env._("The table %(table)s grew by %(growth)s in %(days)s days",
                           table=metric.name, growth=metric.growth, days=days) if days > 1
                else self.env._("The table %(table)s grew by %(growth)s in a day",
                                table=metric.name, growth=metric.growth),
                self.env._(
                    "At this speed it adds about %s in a year. Backups, restores and upgrades take longer "
                    "with it, and it fills the disk.", self._format_size(metric.growth_bytes / days * 365)),
                self._get_growth_hint(metric.name),
                columns=[self.env._("Size now"), self.env._("Before"), self.env._("Rows now, about")],
                rows=[[metric.size, self._format_size(metric.bytes - metric.growth_bytes),
                       int(metric.row_count)]],
            ))
        return findings

    @api.model
    def _check_db_log_tables(self):
        """Technical tables that Odoo fills and that people forget."""
        tables = {
            'ir_logging': (
                self.env._("Odoo writes its server log into the database"),
                self.env._(
                    "The log goes into this table because log_db is set in Odoo's configuration file. "
                    "Nothing ever deletes the old lines."),
                self.env._(
                    "Take log_db out of the configuration file and let Odoo log to a file. Then empty the "
                    "table with the command below. It only holds log lines."),
                'TRUNCATE ir_logging;'),
            'ir_profile': (
                self.env._("Old performance recordings fill the database"),
                self.env._(
                    "Somebody used Odoo's profiler. Its recordings are large and hold details of every "
                    "query, and nobody needs them once they have been looked at."),
                self.env._(
                    "With developer mode on, open Settings > Technical > Profiling and delete the "
                    "recordings. Also check that profiling is off there."),
                None),
            'bus_bus': (
                self.env._("Old live messages are not cleaned up"),
                self.env._(
                    "This table passes live messages to open browsers, and Odoo empties it every day. When "
                    "it is large, that cleanup isn't running."),
                self.env._(
                    "Check that the scheduled job for Odoo's daily cleanup (Auto-vacuum) is on and works. "
                    "This list says so too when it isn't."),
                None),
            'ir_cron_progress': (
                self.env._("The notes of scheduled jobs are not cleaned up"),
                self.env._("Odoo adds a line for every run of a job and deletes old ones every day. "
                           "When this is large, that cleanup isn't running."),
                self.env._("Check that the scheduled job for Odoo's daily cleanup (Auto-vacuum) is on and works."),
                None),
        }
        rows = self._sql("""
            SELECT c.relname, pg_total_relation_size(c.oid)
              FROM pg_class c
             WHERE c.relname = ANY(%s) AND c.relkind = 'r' AND c.relnamespace = current_schema()::regnamespace
               AND pg_total_relation_size(c.oid) >= %s
        """, [list(tables), LIMITS['log_bytes']])
        findings = []
        for table, size in rows:
            title, why, advice, command = tables[table]
            findings.append(self._finding(
                table, 'medium', f'{title}: {self._format_size(size)}', why, advice,
                columns=[self.env._("Table"), self.env._("Size")],
                rows=[[table, self._format_size(size)]], command=command))
        return findings

    @api.model
    def _get_dead_tables(self):
        return self._sql("""
            SELECT relname, n_dead_tup, n_live_tup,
                   (greatest(last_vacuum, last_autovacuum) AT TIME ZONE 'UTC') AS cleaned
              FROM pg_stat_user_tables
             WHERE schemaname = current_schema()
               AND n_dead_tup >= %s AND n_dead_tup >= %s * greatest(n_live_tup, 1)
          ORDER BY n_dead_tup DESC
             LIMIT 50
        """, [LIMITS['dead_rows'], LIMITS['dead_share']])

    @api.model
    def _check_db_dead_rows(self):
        findings = []
        off = self._sql("SELECT 1 WHERE current_setting('autovacuum') = 'off' OR current_setting('track_counts') = 'off'")
        tables_off = [name for name, in self._sql("""
            SELECT relname FROM pg_class
             WHERE relkind = 'r' AND relnamespace = current_schema()::regnamespace
               AND reloptions && ARRAY['autovacuum_enabled=false', 'autovacuum_enabled=off', 'autovacuum_enabled=0']
          ORDER BY relname
        """)]
        if off or tables_off:
            findings.append(self._finding(
                'off', 'high',
                self.env._("PostgreSQL's automatic cleanup is switched off") if off
                else self.env._("Automatic cleanup is switched off for %s tables", len(tables_off)),
                self.env._(
                    "PostgreSQL keeps old versions of changed rows until this cleanup removes them. Without "
                    "it, tables grow and slow down, and after a few years the database refuses to save "
                    "anything."),
                self.env._(
                    "Somebody probably switched it off for a big import. Set autovacuum = on and "
                    "track_counts = on in postgresql.conf and reload PostgreSQL.") if off
                else self.env._("Somebody probably switched it off for a big import. Use the commands below."),
                columns=None if off else [self.env._("Table")],
                rows=None if off else [[name] for name in tables_off],
                command=None if off else '\n'.join(
                    f'ALTER TABLE "{name}" RESET (autovacuum_enabled);' for name in tables_off[:20]),
            ))
        tables = self._get_dead_tables()
        if tables:
            now = fields.Datetime.now()
            findings.append(self._finding(
                'tables', 'medium',
                self.env._("%s tables are full of dead rows", len(tables)) if len(tables) > 1
                else self.env._("The table %s is full of dead rows", tables[0][0]),
                self.env._(
                    "Each change leaves the old version of a row behind. PostgreSQL reads past all of them, "
                    "so lists and searches on these tables get slower."),
                self.env._(
                    "Clean them up now with the button. If they are back in a few days, look for a stuck "
                    "transaction or an unused replication slot, because both stop the automatic cleanup."),
                columns=[
                    self.env._("Table"), self.env._("Dead rows"), self.env._("Living rows"),
                    self.env._("Last cleanup")],
                rows=[[name, dead, live, now - cleaned if cleaned else self.env._("Never")]
                      for name, dead, live, cleaned in tables],
                fix=(
                    self.env._("Clean Up These Tables"),
                    self.env._(
                        "PostgreSQL removes the dead rows and refreshes its statistics (VACUUM ANALYZE). People "
                        "can keep working, though the disk is busier for a moment. No record is changed or "
                        "deleted. It stops by itself after a minute and a half, and you can run it again."),
                    {}),
            ))
        return findings

    @api.model
    def _fix_db_dead_rows(self, finding, values):
        """Run VACUUM on its own connection, because it can't be part of a transaction."""
        import time  # noqa: PLC0415

        from odoo.sql_db import db_connect  # noqa: PLC0415

        names = [row[0] for row in self._get_dead_tables()]
        deadline = time.monotonic() + 90
        done, stopped = [], []
        with db_connect(self.env.cr.dbname).cursor() as cr:
            cr.rollback()
            cr._cnx.autocommit = True
            try:
                for name in names:
                    left = int(deadline - time.monotonic())
                    if left <= 0:
                        stopped.append(name)
                        continue
                    cr.execute("SET lock_timeout = '3s'")
                    cr.execute("SET statement_timeout = %s", [f'{left}s'])
                    try:
                        cr.execute('VACUUM (ANALYZE) "%s"' % name.replace('"', '""'), log_exceptions=False)
                        done.append(name)
                    except (psycopg2.errors.QueryCanceled, psycopg2.errors.LockNotAvailable):
                        stopped.append(name)
            finally:
                cr.execute("RESET lock_timeout")
                cr.execute("RESET statement_timeout")
                cr._cnx.autocommit = False
        if stopped:
            return self.env._(
                "Cleaned up: %(done)s. Ran out of time for: %(stopped)s",
                done=', '.join(done) or '-', stopped=', '.join(stopped))
        return self.env._("Cleaned up: %s", ', '.join(done) or '-')

    @api.model
    def _check_db_bloat(self):
        """Compare the size of each table with what its rows should need.

        This is an estimate from PostgreSQL's own statistics: the average width
        of each column, plus the overhead of a row. Only big differences count.
        """
        rows = self._sql("""
            WITH widths AS (
                SELECT s.tablename, sum((1 - s.null_frac) * s.avg_width) AS width, count(*) AS columns
                  FROM pg_stats s
                 WHERE s.schemaname = current_schema()
              GROUP BY s.tablename
            ), sizes AS (
                SELECT c.oid, c.relname, c.relpages::bigint * current_setting('block_size')::bigint AS size,
                       ceil(c.reltuples * (28 + (w.columns + 7) / 8 + w.width + 4)
                            / (current_setting('block_size')::int - 24))
                       * current_setting('block_size')::bigint AS needed
                  FROM pg_class c JOIN widths w ON w.tablename = c.relname
                 WHERE c.relkind = 'r' AND c.relnamespace = current_schema()::regnamespace AND c.reltuples >= 0
            )
            SELECT relname, size, size - needed FROM sizes
             WHERE size - needed >= %s AND size >= 2 * needed
          ORDER BY 3 DESC
             LIMIT 20
        """, [LIMITS['wasted_bytes']])
        if not rows:
            return []
        wasted = sum(row[2] for row in rows)
        return [self._finding(
            'tables', 'medium',
            self.env._("About %s inside your tables is empty", self._format_size(wasted)),
            self.env._(
                "After many changes or a big deletion, a table keeps its old size. PostgreSQL has to read "
                "the empty parts too. This is an estimate, so take it as a hint and not as an exact number."),
            self.env._(
                "Only a full rewrite gives the space back. Do it when nobody works, because the table is "
                "locked while it runs, and make sure that the disk has room for a copy of the table. "
                "Tables that will fill up again anyway can stay as they are."),
            columns=[self.env._("Table"), self.env._("Size"), self.env._("Empty, about")],
            rows=[[name, self._format_size(size), self._format_size(empty)] for name, size, empty in rows],
            command='\n'.join(f'VACUUM (FULL, ANALYZE) "{row[0]}";' for row in rows[:10]),
        )]

    # ------------------------------------------------------------------
    # Right now
    # ------------------------------------------------------------------

    @api.model
    def _check_db_blocked(self):
        """Transactions that have been open for long, and who waits for them.

        The text of a running query can hold real data, so it is never shown.
        """
        rows = self._sql("""
            WITH waiting AS (
                SELECT unnest(pg_blocking_pids(pid)) AS pid
                  FROM pg_stat_activity
                 WHERE datname = current_database() AND wait_event_type = 'Lock'
            )
            SELECT a.pid, a.state, a.application_name, clock_timestamp() - a.xact_start,
                   (SELECT count(*) FROM waiting w WHERE w.pid = a.pid),
                   (SELECT string_agg(DISTINCT c.relname, ', ')
                      FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
                     WHERE l.pid = a.pid AND l.granted AND c.relkind = 'r'
                       AND l.mode IN ('RowExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock',
                                      'AccessExclusiveLock')
                       AND l.database = a.datid)
              FROM pg_stat_activity a
             WHERE a.datname = current_database() AND a.pid <> pg_backend_pid()
               AND a.backend_type = 'client backend' AND a.xact_start IS NOT NULL
               AND (a.state LIKE 'idle in transaction%%' OR a.state = 'active')
               AND a.xact_start < clock_timestamp() - make_interval(mins => %s)
          ORDER BY a.xact_start
        """, [LIMITS['transaction_minutes']])
        if not rows:
            return []
        waiting = sum(row[4] for row in rows)
        # An active one may simply be a long job. An idle one was forgotten.
        idle = any(row[1] != 'active' for row in rows)
        states = {'active': self.env._("Working")}
        return [self._finding(
            'open', 'critical' if waiting else 'high' if idle else 'medium',
            self.env._("%s database sessions wait behind a stuck one", waiting) if waiting
            else self.env._("%(count)s transactions have been open for a long time, the oldest for %(age)s",
                            count=len(rows), age=self._format_age(rows[0][3])),
            self.env._(
                "An open transaction can hold records that others need, so their screens hang. It also "
                "stops PostgreSQL's cleanup in the whole database."),
            self.env._(
                "Find out what it is: a scheduled job, a script, or a forgotten database tool. If it is "
                "stuck, end it with the command below. PostgreSQL then undoes its unsaved changes."),
            columns=[
                self.env._("Process"), self.env._("State"), self.env._("Program"), self.env._("Open for"),
                self.env._("Others waiting"), self.env._("Tables it changes")],
            rows=[[str(pid), states.get(state) or self.env._("Idle, not finished"), program, age, count, tables]
                  for pid, state, program, age, count, tables in rows],
            command='\n'.join(f'SELECT pg_terminate_backend({row[0]});' for row in rows[:5]),
        )]

    @api.model
    def _check_db_connections(self):
        [(used, maximum, reserved)] = self._sql("""
            SELECT (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'),
                   current_setting('max_connections')::int,
                   current_setting('superuser_reserved_connections')::int
        """)
        free = maximum - reserved
        if used < 0.8 * free:
            return []
        rows = self._sql("""
            SELECT coalesce(datname, '-'), count(*), count(*) FILTER (WHERE state = 'idle')
              FROM pg_stat_activity WHERE backend_type = 'client backend'
          GROUP BY 1 ORDER BY 2 DESC LIMIT 20
        """)
        return [self._finding(
            'used', 'critical' if used >= 0.95 * free else 'high',
            self.env._("%(used)s of %(free)s database connections are in use", used=used, free=free),
            self.env._(
                "When none is left, Odoo can't open a page or run a job, and people see an error."),
            self.env._(
                "See below which database holds them. Lower db_maxconn in the configuration of the Odoo "
                "server that takes too many, or raise max_connections in postgresql.conf."),
            columns=[self.env._("Database"), self.env._("Connections"), self.env._("Of them idle")],
            rows=rows,
        )]

    # ------------------------------------------------------------------
    # Slow dangers
    # ------------------------------------------------------------------

    @api.model
    def _check_db_number_limits(self):
        findings = []
        # Odoo numbers its records with a type that ends at about 2.1 billion.
        rows = self._sql("""
            SELECT t.relname, p.last_value
              FROM pg_class s
              JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass
                              AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
              JOIN pg_class t ON t.oid = d.refobjid
              JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
              JOIN pg_sequences p ON p.schemaname = current_schema() AND p.sequencename = s.relname
             WHERE s.relkind = 'S' AND s.relnamespace = current_schema()::regnamespace
               AND a.atttypid = 'int4'::regtype AND p.last_value >= 1073741824
          ORDER BY p.last_value DESC
        """)
        for table, last in rows:
            share = last / 2147483647
            findings.append(self._finding(
                f'ids {table}', 'critical' if share >= 0.8 else 'high',
                self.env._("%(share)s%% of the record numbers of %(table)s are used up",
                           share=f'{share * 100:.0f}', table=table),
                self.env._(
                    "Each new record gets the next number, and the numbers end at 2,147,483,647. After that, "
                    "nothing can be added to this table. Deleting records doesn't give numbers back."),
                self.env._(
                    "Look for a job that deletes and creates the same records again and again, and change "
                    "it. If more than half is used, plan with an Odoo developer how to renumber the table."),
                columns=[self.env._("Table"), self.env._("Last number")], rows=[[table, last]],
            ))
        [(age,)] = self._sql("SELECT age(datfrozenxid) FROM pg_database WHERE datname = current_database()")
        if age >= LIMITS['wraparound']:
            findings.append(self._finding(
                'transactions', 'critical' if age >= 1_200_000_000 else 'high',
                self.env._("PostgreSQL is falling behind on a cleanup it can't skip"),
                self.env._(
                    "The oldest rows are %(age)s million transactions old. At about 2,000 million PostgreSQL "
                    "stops saving anything, to protect your data.", age=age // 1_000_000),
                self.env._(
                    "Look for what holds the cleanup back: a very old transaction, an unused replication "
                    "slot, or automatic cleanup that is off. Then run the command below at a quiet time."),
                command='VACUUM (FREEZE, VERBOSE);',
            ))
        return findings

    @api.model
    def _check_db_replication(self):
        rows = self._sql("""
            SELECT slot_name, slot_type,
                   CASE WHEN pg_is_in_recovery() THEN 0
                        ELSE pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn) END
              FROM pg_replication_slots
             WHERE NOT active AND restart_lsn IS NOT NULL
        """)
        if not rows:
            return []
        kept = max(int(row[2] or 0) for row in rows)
        return [self._finding(
            'slots', 'critical' if kept >= LIMITS['slot_bytes'] else 'medium',
            self.env._("PostgreSQL keeps %s of old changes for a copy that isn't reading them",
                       self._format_size(kept)),
            self.env._(
                "A replication slot promises to keep every change until a second server or tool has read it. "
                "Nobody is connected to this one, so the changes pile up until the disk is full and "
                "PostgreSQL stops."),
            self.env._(
                "If the second server or tool still exists, get it running again. If it is gone, remove the "
                "slot with the command below."),
            columns=[self.env._("Slot"), self.env._("Kind"), self.env._("Kept")],
            rows=[[name, kind, self._format_size(size)] for name, kind, size in rows],
            command='\n'.join("SELECT pg_drop_replication_slot('%s');" % row[0] for row in rows[:5]),
        )]

    @api.model
    def _check_db_memory(self):
        [(buffers, size, read, hit)] = self._sql("""
            SELECT pg_size_bytes(current_setting('shared_buffers')), pg_database_size(current_database()),
                   blks_read, blks_hit
              FROM pg_stat_database WHERE datname = current_database()
        """)
        if buffers > 128 * 1024 ** 2 or size < LIMITS['memory_database_bytes']:
            return []
        from_memory = hit / (hit + read) * 100 if hit + read else 100
        return [self._finding(
            'shared_buffers', 'medium',
            self.env._("PostgreSQL still has its factory memory setting"),
            self.env._(
                "It may keep only %(buffers)s of a %(size)s database in its own memory. The factory setting "
                "is meant to start on any computer, not to be fast.",
                buffers=self._format_size(buffers), size=self._format_size(size)),
            self.env._(
                "Set shared_buffers in postgresql.conf to about a quarter of the memory of the server that "
                "PostgreSQL runs on, and restart PostgreSQL. If Odoo runs on the same server, leave enough "
                "for its workers."),
            columns=[
                self.env._("Setting now"), self.env._("Database size"), self.env._("Found in memory")],
            rows=[[self._format_size(buffers), self._format_size(size), f'{from_memory:.1f}%']],
            command='shared_buffers = 4GB',
        )]

    @api.model
    def _check_db_version(self):
        [(number, version)] = self._sql(
            "SELECT current_setting('server_version_num')::int / 10000, current_setting('server_version')")
        end = POSTGRESQL_END.get(number) or (date.min if number < min(POSTGRESQL_END) else date.max)
        today = fields.Date.today()
        if end == date.max or (end - today).days > 180:
            return []
        over = end <= today
        return [self._finding(
            'end', 'high' if over else 'medium',
            self.env._("PostgreSQL %s no longer gets security fixes", number) if over
            else self.env._("PostgreSQL %(version)s stops getting security fixes in %(month)s",
                            version=number, month=end.strftime('%Y-%m')),
            self.env._("Holes that are found from then on stay open in the program that holds all your data."),
            self.env._(
                "Plan a move to a newer version that your Odoo version supports. Make a backup, test it on a "
                "copy, and expect Odoo to be down while the database moves."),
            columns=[self.env._("Installed"), self.env._("Fixes end")],
            rows=[[version, end.strftime('%Y-%m') if end != date.min else self.env._("Long ago")]],
        )]
