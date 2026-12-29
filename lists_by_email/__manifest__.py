{
    'name': 'Lists by Email',
    'summary': "Send a saved list as an Excel file on a schedule, to each person with their own access rights",
    'version': '19.0.1.0.0',
    'category': 'Productivity',
    'author': 'OdooNex',
    'website': 'https://odoonex.com',
    'license': 'LGPL-3',
    'depends': ['mail'],
    'data': [
        'security/ir.model.access.csv',
        'security/list_email_rules.xml',
        'data/ir_cron.xml',
        'views/mail_templates.xml',
        'views/list_email_views.xml',
    ],
    'application': True,
    'installable': True,
}
