{
    'name': 'Lists by Email',
    'summary': "Send a saved list as an Excel file on a schedule, to each person with their own access rights",
    'version': '20.0.1.0.1',
    'category': 'Productivity',
    'author': 'Odoonex',
    'website': 'https://odoonex.com',
    'license': 'LGPL-3',
    'depends': ['mail'],
    'data': [
        'security/ir.access.csv',
        'data/ir_cron.xml',
        'views/mail_templates.xml',
        'views/list_email_views.xml',
    ],
    'application': True,
    'installable': True,
}
