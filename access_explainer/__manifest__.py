{
    'name': 'Access Explainer',
    'summary': "Find out why someone can't see, edit, create or delete a record, and which group would change it",
    'version': '19.0.1.0.0',
    'category': 'Administration',
    'author': 'Odoonex',
    'website': 'https://odoonex.com',
    'license': 'LGPL-3',
    'depends': ['base_setup'],
    'data': [
        'security/ir.model.access.csv',
        'views/access_explainer_templates.xml',
        'views/access_explainer_views.xml',
    ],
    'installable': True,
}
