from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Take away the value that "pre-website_views" made the database fill in."""
    if column_exists(cr, 'ir_ui_view', 'visibility'):
        cr.execute("ALTER TABLE ir_ui_view ALTER COLUMN visibility DROP DEFAULT")
