# -*- coding: utf-8 -*-
{
    'name': 'Autofacturación · Bridge Odoo 15 Legacy',
    'version': '18.0.1.0.0',
    'summary': 'Bridge read-only para autofacturar órdenes que quedaron en Odoo 15 post-migración.',
    'description': """
Submódulo de autofacturación que extiende wb_data_autoinvoice para permitir
a los clientes facturar órdenes originadas en Odoo 15 desde el portal web
de Odoo 18.

Arquitectura:
- Odoo 15 se consulta SOLO en modo lectura (JSON-RPC).
- Las facturas resultantes se crean en Odoo 18 como registros huérfanos
  (sin sale.order asociada) marcados con from_odoo15_legacy=True.
- Una tabla puente en Odoo 18 previene doble procesamiento.
- Ningún código corre en Odoo 15.

ALCANCE ACTUAL (v1.0.0):
- B-1: esqueleto del módulo, cliente JSON-RPC, configuración.
- Los endpoints del controller y la tabla puente llegan en B-2+.
""",
    'author': 'Equipo Interno',
    'category': 'Accounting/Localizations/EDI',
    'depends': [
        'wb_data_autoinvoice',
    ],
    'external_dependencies': {
        'python': ['requests'],
    },
    'data': [
        'views/res_config_settings_view.xml',
        'views/account_move_views.xml',
    ],
    'installable': True,
    'auto_install': False,
    'application': False,
    'license': 'LGPL-3',
}
