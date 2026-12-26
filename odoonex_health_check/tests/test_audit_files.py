import os
import time
from collections import namedtuple
from unittest.mock import patch

from odoo.tests import tagged

from .common import HealthCase

Usage = namedtuple('Usage', 'total used free')


@tagged('post_install', '-at_install')
class TestAuditFiles(HealthCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].search([('key', '=', 'ir_attachment.location')]).unlink()
        cls.attachments = cls.env['ir.attachment']
        cls.folder = cls.attachments._filestore()

    def make(self, content, **values):
        return self.attachments.create({'name': 'letter.txt', 'raw': content, **values})

    def path(self, attachment):
        return os.path.join(self.folder, attachment.store_fname)

    def test_lost_file(self):
        kept = self.make(b'health check: this one stays')
        lost = self.make(b'health check: this one goes', name='contract.txt')
        os.unlink(self.path(lost))
        finding = self.check('files_missing')['documents']
        self.assertIn(lost.id, finding['target_ids'])
        self.assertNotIn(kept.id, finding['target_ids'])
        self.assertIn('contract.txt', str(self.rows(finding)))

    def test_lost_page_files_can_be_built_again(self):
        asset = self.make(b'health check: some style', name='web.css', url='/web/assets/1/abc/web.css')
        fine = self.make(b'health check: other style', name='ok.css', url='/web/assets/1/abc/ok.css')
        letter = self.make(b'health check: a letter that is lost too')
        for attachment in (asset, letter):
            os.unlink(self.path(attachment))
        self.save('files_missing')
        finding = self.finding('files_missing', 'assets')
        self.assertIn(asset.id, finding.target_ids)
        finding.with_user(self.admin)._apply_fix()
        self.assertFalse(asset.exists())
        self.assertTrue(fine.exists() and letter.exists())
        self.assertEqual(finding.state, 'resolved')

    def test_files_are_found_whatever_way_the_database_sorts(self):
        """Many databases ignore the slash when they sort: "ab/c" can come after "ab0"."""
        kept = self.make(b'x' * 5000 + b'health check: this one stays')
        lost = self.make(b'health check: this one goes', name='contract.txt')
        os.utime(self.path(kept), (time.time() - 3 * 86400,) * 2)
        os.unlink(self.path(lost))
        self.env.flush_all()
        self.env.cr.execute("""
            SELECT quote_ident(collname) FROM pg_collation
             WHERE collname IN ('C', 'en_US.utf8', 'en-US-x-icu', 'und-x-icu')
               AND collencoding IN (-1, pg_char_to_encoding('UTF8'))
        """)
        for collation in [None] + [name for name, in self.env.cr.fetchall()]:
            with self.subTest(collation=collation):
                if collation:  # Changes the column for this test only: it is taken back at the end.
                    self.env.cr.execute(
                        f'ALTER TABLE ir_attachment ALTER COLUMN store_fname TYPE varchar COLLATE {collation}')
                compared, on_disk = set(), set()
                for files, names in self.audit._iterate_filestore(self.folder):
                    compared |= names
                    on_disk |= files.keys()
                self.assertIn(kept.store_fname, compared & on_disk)
                self.assertIn(lost.store_fname, compared - on_disk)
                self.env.cr.execute(
                    "SELECT count(DISTINCT store_fname) FROM ir_attachment WHERE store_fname IS NOT NULL")
                self.assertEqual(len(compared), self.env.cr.fetchone()[0])
                self.assertIn(lost.id, self.check('files_missing')['documents']['target_ids'])
                with self.limits('audit_files', orphan_bytes=0):
                    unused = self.check('files_orphan').get('files')
                self.assertNotIn(kept.store_fname, str(unused))

    def test_a_file_in_use_is_never_listed_as_unused(self):
        """Not even when the comparison goes wrong."""
        used = self.make(b'x' * 5000)
        os.utime(self.path(used), (time.time() - 3 * 86400,) * 2)
        files = {used.store_fname: next(
            entry for entry in os.scandir(os.path.dirname(self.path(used)))
            if entry.path == self.path(used))}
        with self.limits('audit_files', orphan_bytes=0), \
                patch.object(type(self.audit), '_iterate_filestore', lambda *args: iter([(files, set())])):
            unused = self.check('files_orphan').get('files')
        self.assertNotIn(used.store_fname, str(unused))

    def test_unused_files(self):
        def write(name, size, days):
            path = os.path.join(self.folder, 'ab', name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as file:
                file.write(b'x' * size)
            os.utime(path, (time.time() - days * 86400,) * 2)
            self.addCleanup(os.unlink, path)

        with self.limits('audit_files', orphan_bytes=1000):
            write('ab-health-check-old', 5000, 3)
            write('ab-health-check-new', 5000, 0)
            finding = self.check('files_orphan')['files']
        self.assertIn('ab/ab-health-check-old', str(self.rows(finding)))
        self.assertNotIn('ab-health-check-new', str(self.rows(finding)))
        self.assertIn(self.folder, finding['command'])
        self.assertFalse(finding['fix_label'], "the app never deletes files")

    def test_attachments_of_deleted_records(self):
        partner = self.env['res.partner'].create({'name': 'Gone soon'})
        self.make(b'kept', res_model='res.partner', res_id=partner.id)
        with self.limits('audit_files', dangling_count=1):
            before = self.check('files_dangling')
            self.make(b'lost', res_model='res.partner', res_id=2_000_000_000)
            self.env.flush_all()
            self.env.cr.execute(
                "UPDATE ir_attachment SET res_model = 'removed.app.model', res_id = 5 WHERE id = %s",
                [self.make(b'left').id])
            rows = {row[0]: row for row in self.rows(self.check('files_dangling')['attachments'])}
        count = {row[0]: int(row[1]) for row in self.rows(before['attachments'])} if before else {}
        self.assertEqual(int(rows['res.partner'][1]), count.get('res.partner', 0) + 1)
        self.assertEqual(rows['removed.app.model'][3], "Yes")

    def test_attachments_in_the_database(self):
        self.assertFalse(self.check('files_in_database'))
        self.set_parameter('ir_attachment.location', 'db')
        self.make(b'x' * 5000)
        with self.limits('audit_files', database_bytes=4000):
            finding = self.check('files_in_database')['db']
        self.assertIn("is set to db", finding['advice'])

    def test_disk(self):
        gigabyte = 1024 ** 3
        for total, free, severity in (
            (100, 50, None), (100, 8, 'high'), (100, 2, 'critical'), (4000, 200, None), (20, 4, 'high'),
        ):
            usage = Usage(total * gigabyte, (total - free) * gigabyte, free * gigabyte)
            with patch('shutil.disk_usage', return_value=usage):
                found = self.check('files_disk')
            self.assertEqual([f['severity'] for f in found.values()], [severity] if severity else [], usage)

    def test_files_kept_elsewhere(self):
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE ir_attachment SET store_fname = 's3://bucket/x' WHERE id = %s", [self.make(b'x').id])
        self.assertSkipped('files_missing', "somewhere else")

    def test_too_many_files(self):
        with patch.object(type(self.audit), '_out_of_time', return_value=True):
            self.assertSkipped('files_missing', "Too many files")
