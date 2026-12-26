{
    "name": "Supplier Serial List Intake",
    "version": "20.0.2.0.0",
    "summary": "Check supplier serial declarations against purchase receipts before unloading",
    "category": "Inventory/Inventory",
    "author": "Golok Technology",
    "support": "patelyash.gokul@gmail.com",
    "license": "OPL-1",
    "price": 49.0,
    "currency": "USD",
    "depends": ["stock", "purchase_stock"],
    "external_dependencies": {"python": ["openpyxl"]},
    "data": ["security/ir.access.csv", "views/intake.xml", "views/review.xml"],
    "installable": True,
    "application": False,
}

