{
    'name': 'Valuation at Accounting Date',
    'version': '17.0.1.1.0',
    'category': 'Inventory/Reporting',
    'summary': 'Stock valuation as of a date, counted by the layers accounting date (not the creation date).',
    'author': 'APC Ball',
    'website': 'https://github.com/apcball/apcball',
    'license': 'LGPL-3',
    'depends': ['stock_account', 'stock_fifo_by_location'],
    'data': [
        'security/ir.model.access.csv',
        'views/stock_valuation_layer_views.xml',
        'wizard/valuation_accdate_wizard_views.xml',
    ],
    'installable': True,
    'application': False,
}
