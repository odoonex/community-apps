from odoo.tools.sql import column_exists


def migrate(cr, version):
    """Let this app add screens and reports while Website is installed.

    Odoo updates this app before it loads Website. But from Odoo 20 on, Website
    makes the database refuse every view without a visibility, and at this
    point Odoo doesn't know that field yet. So the database fills in the value
    that Website gives by default. The script "post-website_views" takes that
    away again in the same transaction.
    """
    if not column_exists(cr, 'ir_ui_view', 'visibility'):
        return
    cr.execute("""
        SELECT attnotnull FROM pg_attribute
         WHERE attrelid = 'ir_ui_view'::regclass AND attname = 'visibility'
    """)
    if cr.fetchone()[0]:
        cr.execute("ALTER TABLE ir_ui_view ALTER COLUMN visibility SET DEFAULT 'public'")
