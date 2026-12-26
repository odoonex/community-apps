import os
import shutil
import time

from odoo import api, models
from odoo.tools import config

from .odoonex_health_audit import CheckSkipped

LIMITS = {
    'orphan_bytes': 100 * 1024 ** 2,
    'dangling_bytes': 20 * 1024 ** 2,
    'dangling_count': 200,
    'database_bytes': 500 * 1024 ** 2,
    'disk_share': 0.10,
    'disk_bytes': 5 * 1024 ** 3,
}


class OdoonexHealthAudit(models.AbstractModel):
    _inherit = 'odoonex.health.audit'

    @api.model
    def _get_checks(self):
        return super()._get_checks() + [
            ('files_disk', 'files', self.env._("Free disk space")),
            ('files_missing', 'files', self.env._("Attachments whose file is gone")),
            ('files_orphan', 'files', self.env._("Files that no attachment uses")),
            ('files_dangling', 'files', self.env._("Attachments of deleted records")),
            ('files_in_database', 'files', self.env._("Attachments stored inside the database")),
        ]

    @api.model
    def _get_filestore(self):
        """Return the folder with the attachments, or skip when there is none."""
        attachments = self.env['ir.attachment'].sudo()
        folder = attachments._filestore()
        if not self._sql("SELECT 1 FROM ir_attachment WHERE store_fname IS NOT NULL LIMIT 1"):
            raise CheckSkipped(self.env._("This database keeps no attachments in files."))
        if attachments._storage() not in ('file', 'db') or self._sql(
            "SELECT 1 FROM ir_attachment WHERE store_fname LIKE '%%://%%' LIMIT 1"
        ):
            raise CheckSkipped(self.env._(
                "Another app keeps the attachments somewhere else, and this app contacts no outside service."))
        return folder

    @api.model
    def _iterate_filestore(self, folder):
        """Yield each part of the attachments: its names on disk, then its names in the database.

        Odoo spreads the files over 256 folders, named after the first two
        characters of each file. One at a time keeps the memory use small.
        """
        names = {}
        for number in range(256):
            if self._out_of_time():
                raise CheckSkipped(self.env._(
                    "Too many files to look at in one scan. Checked %s of 256 folders without a result.", number))
            prefix = f'{number:02x}'
            if number % 16 == 0:
                # Compare with "=" only. What comes before what differs per
                # database, and many ignore the slash when they sort.
                names = {f'{number + step:02x}': set() for step in range(16)}
                for name, in self._sql(
                    "SELECT DISTINCT store_fname FROM ir_attachment WHERE left(store_fname, 1) = %s", [prefix[0]]
                ):
                    if name[:2] in names:
                        names[name[:2]].add(name)
            files = {}
            try:
                with os.scandir(os.path.join(folder, prefix)) as entries:
                    for entry in entries:
                        files[f'{prefix}/{entry.name}'] = entry
            except (FileNotFoundError, NotADirectoryError):
                pass
            yield files, names.pop(prefix)

    @api.model
    def _check_files_disk(self):
        folder = config['data_dir']
        usage = shutil.disk_usage(folder)
        share = usage.free / usage.total if usage.total else 1
        if share >= LIMITS['disk_share'] and usage.free >= LIMITS['disk_bytes']:
            return []
        # A small share of a very large disk is still a lot of room.
        if usage.free >= 20 * LIMITS['disk_bytes']:
            return []
        critical = share < LIMITS['disk_share'] / 2 or usage.free < LIMITS['disk_bytes'] / 5
        return [self._finding(
            'data_dir', 'critical' if critical else 'high',
            self.env._("Only %(free)s of disk space is left (%(share)s%%)",
                       free=self._format_size(usage.free), share=f'{share * 100:.0f}'),
            self.env._(
                "When the disk is full, people can't upload files or log in. If the database is on the same "
                "disk, it stops completely."),
            self.env._(
                "Look for old backups and large log files first. Sizes and Growth shows what grows in Odoo."),
            columns=[self.env._("Folder"), self.env._("Free"), self.env._("Total")],
            rows=[[folder, self._format_size(usage.free), self._format_size(usage.total)]],
            command=self._shell('du', '-xh', '--max-depth=2', folder) + ' | sort -h | tail -20',
        )]

    @api.model
    def _check_files_missing(self):
        folder = self._get_filestore()
        missing = []
        for files, names in self._iterate_filestore(folder):
            missing += names - files.keys()
        if not missing:
            return []
        rows = self._sql("""
            SELECT id, name, coalesce(res_model, '-'), res_id, create_date,
                   coalesce(url LIKE '/web/assets/%%', false)
              FROM ir_attachment
             WHERE store_fname = ANY(%s)
          ORDER BY id DESC
        """, [missing])
        findings = []
        assets = [row for row in rows if row[5]]
        others = [row for row in rows if not row[5]]
        attachments = self.env['ir.attachment']
        if others:
            findings.append(self._finding(
                'documents', 'high',
                self.env._("%s attachments have lost their file", len(others)) if len(others) > 1
                else self.env._("An attachment has lost its file: %s", others[0][1]),
                self.env._(
                    "Odoo still lists them, but whoever opens one gets an empty or broken file. Nobody "
                    "notices until they need it. This often follows a restore or a move without the "
                    "attachments folder."),
                self.env._(
                    "Look for the files in an older backup of the attachments folder, and copy them back "
                    "with the same names. The names are in the field Stored Filename of each attachment."),
                columns=[self.env._("Name"), self.env._("Document type"), self.env._("Added")],
                rows=[[row[1], row[2], row[4]] for row in others],
                command=folder,
                records=attachments.browse([row[0] for row in others]),
            ))
        if assets:
            findings.append(self._finding(
                'assets', 'high',
                self.env._("Files that Odoo's pages need are missing"),
                self.env._(
                    "These are the styles and scripts that Odoo builds for its own pages. Without them, "
                    "people see a white page or a page without colors."),
                self.env._("Let Odoo build them again with the button."),
                columns=[self.env._("Name"), self.env._("Built")],
                rows=[[row[1], row[4]] for row in assets],
                records=attachments.browse([row[0] for row in assets]),
                fix=(
                    self.env._("Build Them Again"),
                    self.env._(
                        "This removes the broken entries (%s). Odoo builds new files the next time somebody opens a "
                        "page, so the first page takes a few seconds longer. No document is touched.",
                        len(assets)),
                    {}),
            ))
        return findings

    @api.model
    def _fix_files_missing(self, finding, values):
        """Remove the entries of generated page files. Odoo makes them again by itself."""
        folder = self._get_filestore()
        assets = self.env['ir.attachment'].search([
            ('id', 'in', finding.target_ids or []), ('url', '=like', '/web/assets/%'),
            ('store_fname', '!=', False),
        ]).filtered(lambda asset: not os.path.exists(os.path.join(folder, asset.store_fname)))
        count = len(assets)
        assets.unlink()
        return self.env._("Broken entries removed: %s. Odoo builds the files again", count)

    @api.model
    def _check_files_orphan(self):
        folder = self._get_filestore()
        # Odoo writes a file before it saves the attachment, so new ones don't count.
        yesterday = time.time() - 24 * 3600
        count = size = 0
        examples = []
        for files, names in self._iterate_filestore(folder):
            unused = files.keys() - names
            if unused:
                # People move or delete what this check lists. So ask once more,
                # for these files only: is there really no attachment?
                unused -= {name for name, in self._sql(
                    "SELECT store_fname FROM ir_attachment WHERE store_fname = ANY(%s)", [list(unused)])}
            for name in unused:
                try:
                    stat = files[name].stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.st_mtime > yesterday or os.path.exists(os.path.join(folder, 'checklist', name)):
                    continue
                count += 1
                size += stat.st_size
                examples.append((stat.st_size, name))
                if len(examples) > 1000:
                    examples = sorted(examples, reverse=True)[:20]
        if size < LIMITS['orphan_bytes']:
            return []
        compare = 'comm -13 <(%s | sort) <(cd %s && find ?? -type f | sort)' % (
            self._shell('psql', '-Atc', 'SELECT DISTINCT store_fname FROM ir_attachment '
                        'WHERE store_fname IS NOT NULL', self.env.cr.dbname),
            self._shell(folder))
        return [self._finding(
            'files', 'low',
            self.env._("%(count)s files use %(size)s, and no attachment points to them",
                       count=f'{count:,}', size=self._format_size(size)),
            self.env._(
                "They take up disk space and make every backup bigger. They usually stay behind after a "
                "restore, or when a job was cut off."),
            self.env._(
                "The command below lists them all. Move them to another folder instead of deleting them, "
                "wait for a month, and then remove them. If you ever restored an older database next to "
                "newer files, some may be documents that the database forgot."),
            columns=[self.env._("Largest files"), self.env._("Size")],
            rows=[[name, self._format_size(bytes_)] for bytes_, name in sorted(examples, reverse=True)[:10]],
            command=compare,
        )]

    @api.model
    def _check_files_dangling(self):
        rows = []
        for model, count, size in self._sql("""
            SELECT res_model, count(*), sum(coalesce(file_size, 0))
              FROM ir_attachment
             WHERE res_model IS NOT NULL AND res_id > 0 AND type = 'binary'
          GROUP BY res_model
        """):
            if model not in self.env:
                rows.append((model, count, int(size), True))
                continue
            records = self.env[model]
            if not records._auto or records._abstract or records._transient:
                continue
            [(count, size)] = self._sql(f"""
                SELECT count(*), coalesce(sum(a.file_size), 0)
                  FROM ir_attachment a
                 WHERE a.res_model = %s AND a.res_id > 0 AND a.type = 'binary'
                   AND NOT EXISTS (SELECT FROM "{records._table}" r WHERE r.id = a.res_id)
            """, [model])
            if count:
                rows.append((model, count, int(size), False))
        total = sum(row[2] for row in rows)
        number = sum(row[1] for row in rows)
        if total < LIMITS['dangling_bytes'] and number < LIMITS['dangling_count']:
            return []
        rows.sort(key=lambda row: -row[2])
        return [self._finding(
            'attachments', 'low',
            self.env._("%(count)s attachments belong to records that no longer exist (%(size)s)",
                       count=f'{number:,}', size=self._format_size(total)),
            self.env._(
                "Nobody can reach them from a document any more. They still take up space, and they may hold "
                "personal data that you meant to delete."),
            self.env._(
                "They stay behind when records are deleted with SQL or an app is removed. Check a few under "
                "Settings > Technical > Attachments, by document type, before you delete any."),
            columns=[
                self.env._("Document type"), self.env._("Attachments"), self.env._("Size"),
                self.env._("Its app is gone")],
            rows=[[model, count, self._format_size(size), gone] for model, count, size, gone in rows],
        )]

    @api.model
    def _check_files_in_database(self):
        [(count, size)] = self._sql("""
            SELECT count(*), coalesce(sum(octet_length(db_datas)), 0) FROM ir_attachment WHERE db_datas IS NOT NULL
        """)
        if size < LIMITS['database_bytes']:
            return []
        on_purpose = self.env['ir.attachment']._storage() == 'db'
        return [self._finding(
            'db', 'medium',
            self.env._("%(size)s of attachments are stored inside the database",
                       size=self._format_size(size)),
            self.env._(
                "Files don't belong in database tables. Each backup and restore has to move them through "
                "PostgreSQL, which takes much longer than copying files."),
            self.env._(
                "The system parameter ir_attachment.location is set to db. Remove it, then run the command "
                "below in Odoo's shell at a quiet time. It moves the files out.") if on_purpose
            else self.env._(
                "New attachments already go to files, but the old ones never moved. Run the command below in "
                "Odoo's shell at a quiet time. It moves them out."),
            columns=[self.env._("Attachments"), self.env._("Size")],
            rows=[[count, self._format_size(size)]],
            command="env['ir.attachment'].force_storage(); env.cr.commit()",
        )]
