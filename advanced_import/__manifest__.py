{
    'name': 'Advanced Import',
    'summary': "Check a whole file first, see every problem with its row, and undo an import",
    'version': '19.0.1.0.0',
    'category': 'Productivity',
    'author': 'Odoonex',
    'website': 'https://odoonex.com',
    'license': 'LGPL-3',
    'depends': ['base_import'],
    'data': [
        'security/ir.model.access.csv',
        'security/advanced_import_rules.xml',
        'wizard/advanced_import_undo_views.xml',
        'views/advanced_import_views.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'advanced_import/static/src/**/*',
        ],
    },
    'application': True,
    'installable': True,
}
