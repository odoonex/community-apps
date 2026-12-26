from datetime import timedelta

from odoo import api, fields, models

KEEP_DAYS = 90


class OdoonexBackupReport(models.Model):
    """One line per backup run, written by the backup script itself.

    The script inserts its line with plain SQL, using the database access it
    already needs for ``pg_dump``. That way there is no public web address and
    no extra key to protect. Inside Odoo the lines are read-only, even for
    administrators, so nobody can mark a backup as good by hand.

    The table and its columns are documented in the readme. Renaming any of
    them breaks the scripts people already use.
    """
    _name = 'odoonex.backup.report'
    _description = 'Backup Report'
    _order = 'taken_at desc, id desc'
    _rec_name = 'taken_at'
    # The lines don't come from Odoo users, so there is no author to record.
    _log_access = False

    database_name = fields.Char(string='Database', required=True)
    taken_at = fields.Datetime(
        string='Backup Taken', required=True,
        help="When the backup started. Anything saved after this moment isn't in it.")
    status = fields.Selection(
        [('ok', 'Worked'), ('failed', 'Failed')], required=True)
    # Floats, because an integer column stops at 2 GB.
    database_bytes = fields.Float(string='Database Size (Bytes)', digits=(20, 0))
    files_bytes = fields.Float(
        string='Files Size (Bytes)', digits=(20, 0),
        help="Size of the attachments copy. Zero means that the backup has no attachments.")

    _sql_constraints = [
        (
            'check_status',
            "CHECK (status IN ('ok', 'failed'))",
            "The status of a backup report is either 'ok' or 'failed'.",
        ),
        (
            'check_sizes',
            "CHECK (database_bytes >= 0 AND files_bytes >= 0)",
            "The sizes in a backup report can't be negative.",
        ),
    ]

    @api.model
    def _get_reports(self, now):
        """Return the newest report and the newest good one for this database.

        A report from another database arrives with a copied or restored
        database, and one from the future comes from a wrong clock. Neither
        says anything about this database, so both are left out.
        """
        domain = [
            ('database_name', '=', self.env.cr.dbname),
            ('taken_at', '<=', now + timedelta(minutes=5)),
        ]
        latest = self.search(domain, limit=1)
        good = self.search(
            domain + [('status', '=', 'ok'), ('database_bytes', '>', 0)], limit=1)
        return latest, good

    @api.autovacuum
    def _gc_old_reports(self):
        """Forget old reports, but never the last good one."""
        now = fields.Datetime.now()
        _latest, good = self._get_reports(now)
        self.search([
            ('taken_at', '<', now - timedelta(days=KEEP_DAYS)),
            ('id', 'not in', good.ids),
        ]).unlink()
