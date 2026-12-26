{
    'name': 'Server Health Check',
    'summary': 'See on one screen whether scheduled jobs run, mail goes out and backups work',
    'version': '19.0.1.0.0',
    'category': 'Administration',
    'author': 'OdooNex',
    'website': 'https://odoonex.com',
    'license': 'LGPL-3',
    'depends': ['mail'],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_config_parameter.xml',
        'views/odoonex_backup_report_views.xml',
        'views/odoonex_health_check_views.xml',
    ],
    'installable': True,
}
