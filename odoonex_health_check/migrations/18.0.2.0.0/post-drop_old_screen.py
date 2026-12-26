def migrate(cr, version):
    """Version 1 kept nothing in the table of its screen, and that model is gone."""
    cr.execute("DROP TABLE IF EXISTS odoonex_health_check")
