# -*- coding: utf-8 -*-
from odoo import fields, models

class AccountMove(models.Model):
    _inherit = 'account.move'

    legacy_order_reference = fields.Char(
        string='Referencia Orden Legacy (Odoo 15)',
        readonly=True,
        copy=False,
        help="Si esta factura proviene del bridge de autofacturación, aquí se guarda el número de orden original de Odoo 15."
    )
    
    is_legacy_autoinvoice = fields.Boolean(
        string='Es Autofactura Legacy',
        default=False,
        readonly=True,
        copy=False,
        help="Indica si este movimiento fue generado como espejo de una orden migrada."
    )