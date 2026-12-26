from odoo import release
from odoo.modules.migration import load_script
from odoo.tests import tagged
from odoo.tools import file_path

from .common import HealthCase


@tagged('post_install', '-at_install')
class TestUpgrade(HealthCase):

    def migrate(self, stage, name):
        path = file_path(f'odoonex_health_check/migrations/0.0.0/{stage}-{name}.py')
        load_script(path, f'health_check_{stage}').migrate(self.env.cr, f'{release.series}.1.0.0')

    def column(self):
        self.env.cr.execute("""
            SELECT is_nullable, column_default FROM information_schema.columns
             WHERE table_schema = current_schema() AND table_name = 'ir_ui_view' AND column_name = 'visibility'
        """)
        return self.env.cr.fetchone()

    def add_view(self):
        """Add a view the way Odoo does before it has loaded Website: without its fields."""
        self.env.cr.execute("""
            INSERT INTO ir_ui_view (name, key, type, mode, priority)
                 VALUES ('health check', 'odoonex_health_check.test', 'qweb', 'primary', 16)
            RETURNING id
        """)
        return self.env.cr.fetchone()[0]

    def test_new_views_when_website_makes_visibility_mandatory(self):
        """This is what an update of this app meets on Odoo 20 with Website."""
        if not self.column():
            self.env.cr.execute("ALTER TABLE ir_ui_view ADD COLUMN visibility varchar")
        self.env.cr.execute("UPDATE ir_ui_view SET visibility = 'public' WHERE visibility IS NULL")
        self.env.cr.execute("ALTER TABLE ir_ui_view ALTER COLUMN visibility SET NOT NULL")
        self.migrate('pre', 'website_views')
        self.env.cr.execute("SELECT visibility FROM ir_ui_view WHERE id = %s", [self.add_view()])
        self.assertEqual(self.env.cr.fetchone()[0], 'public')
        self.migrate('post', 'website_views')
        self.assertEqual(self.column(), ('NO', None), "the update leaves the column as it was")

    def test_nothing_happens_when_visibility_is_optional(self):
        if not self.column():
            self.env.cr.execute("ALTER TABLE ir_ui_view ADD COLUMN visibility varchar")
        self.env.cr.execute("ALTER TABLE ir_ui_view ALTER COLUMN visibility DROP NOT NULL")
        self.migrate('pre', 'website_views')
        self.assertEqual(self.column(), ('YES', None))
        self.migrate('post', 'website_views')
        self.assertEqual(self.column(), ('YES', None))

    def test_nothing_happens_without_website(self):
        self.env.cr.execute("ALTER TABLE ir_ui_view DROP COLUMN IF EXISTS visibility")
        self.migrate('pre', 'website_views')
        self.migrate('post', 'website_views')
        self.assertIsNone(self.column())
