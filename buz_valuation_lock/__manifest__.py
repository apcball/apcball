{
    "name": "Stock Valuation Date Lock",
    "version": "17.0.1.0.0",
    "summary": "Locks closed months: no stock or valuation entry can be created in "
               "them, changed in them or moved into or out of them",
    "category": "Inventory/Inventory",
    "author": "Mogen Co., Ltd.",
    "website": "https://mogen.co.th",
    "license": "LGPL-3",
    "depends": [
        "stock_account",
        "stock_landed_costs",
        "mrp",
        # accounting_date on stock.valuation.layer
        "stock_fifo_by_location",
        "stock_picking_backdate_all",
        "buz_mrp_backdate",
    ],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "views/lock_views.xml",
    ],
    "uninstall_hook": "uninstall_hook",
    "installable": True,
}
