# -*- coding: utf-8 -*-
import logging
import re
from datetime import date
from odoo import http, _
from odoo.http import request
from odoo.exceptions import UserError

# Importamos tu controlador base para heredarlo
from odoo.addons.wb_data_autoinvoice.controllers.main import Autoinvoice

_logger = logging.getLogger(__name__)

class AutoinvoiceLegacy(Autoinvoice):

    @http.route('/wb_data_autoinvoice/order', type='json', auth='public', website=True, csrf=False)
    def autoinvoice_order(self, number_order=False, amount_total=0):
        # Intentamos el flujo normal de Odoo 18
        res = super().autoinvoice_order(number_order=number_order, amount_total=amount_total)
        
        # Si el flujo normal no encuentra la orden, evaluamos el Bridge Legacy
        if res.get('error') == 'No se encontró la orden de venta.':
            ICP = request.env['ir.config_parameter'].sudo()
            if ICP.get_param('wb_data_autoinvoice_legacy.bridge_enabled') != 'True':
                return res # Bridge apagado, devolvemos el error normal

            regex = ICP.get_param('wb_data_autoinvoice_legacy.order_regex', r'^SO\d{1,7}$')
            min_id = int(ICP.get_param('wb_data_autoinvoice_legacy.order_min_id', 377))

            # Verificar nomenclatura
            _logger.info(f'\n\n Regex: {regex} / Orden: {number_order} \n\n')
            if re.match(regex, number_order):
                _logger.info(f'\n\n regex TRUE \n\n')
                num_part = re.sub(r'\D', '', number_order)
                if num_part and int(num_part) >= min_id:
                    # -----------------------------------------------------------------
                    # VALIDACIÓN DE REFACTURACIÓN PREVIA EN ODOO 18
                    # -----------------------------------------------------------------
                    already_invoiced = request.env['account.move'].sudo().search([
                        ('legacy_order_reference', '=', number_order),
                        ('is_legacy_autoinvoice', '=', True),
                        ('move_type', '=', 'out_invoice'),
                        ('amount_total', '=', amount_total),
                        ('state', 'not in', ('cancel',)) # Si no está cancelada, ya existe
                    ], limit=1)
                    
                    if already_invoiced:
                        return {'error': _('Esta orden ya fue facturada previamente. Si requiere ayuda, contacte a soporte.')}
                    # -----------------------------------------------------------------
                    
                    return self._process_legacy_order(number_order, amount_total)
        
        return res

    def _process_legacy_order(self, number_order, amount_total):
        """Lógica de validación consultando Odoo 15 vía JSON-RPC"""
        client = request.env['wb.autoinvoice.legacy.odoo15.client'].sudo()
        if not client.is_configured():
            return {'error': _('El puente con el sistema anterior no está configurado.')}

        # Extraer orden
        legacy_order = client.find_order_by_name(number_order)
        if not legacy_order:
            return {'error': _('No se encontró la orden ni en el sistema actual ni en el histórico.')}

        # Validaciones financieras e históricas
        tolerance = float(request.env['ir.config_parameter'].sudo().get_param('wb_data_autoinvoice.autoinvoice_tolerance', default='0.0'))
        if abs(float(legacy_order['amount_total']) - float(amount_total)) > tolerance:
            return {'error': _('El monto no coincide con la orden histórica.')}

        # -----------------------------------------------------------------
        # LÓGICA UNIFICADA DE FACTURACIÓN LEGACY
        #
        # Caso A → invoice_status == 'to invoice':
        #   La orden no ha sido facturada globalmente. Se crea solo la
        #   Factura nominativa huérfana en Odoo 18 (sin NC).
        #
        # Caso B → invoice_status != 'to invoice':
        #   La orden fue facturada (posiblemente de forma global / XAXX).
        #   Se busca la Factura Global timbrada en Odoo 15:
        #     B1 - Existe con UUID → Flujo completo: Factura + NC referenciada.
        #     B2 - No existe o sin UUID → Factura huérfana (sin NC).
        #
        # En ningún caso se bloquea el proceso por ausencia de Factura Global.
        # -----------------------------------------------------------------
        global_uuid = None   # None = sin NC; valor = con NC referenciada
        usage      = 'G03'
        pm_code    = '01'

        if legacy_order.get('invoice_status') != 'to invoice':
            # Caso B: buscar Factura Global a público general en Odoo 15
            inv_ids = legacy_order.get('invoice_ids', [])
            if inv_ids:
                global_invs = client.search_read(
                    model='account.move',
                    domain=[
                        ('id', 'in', inv_ids),
                        ('move_type', '=', 'out_invoice'),
                        ('state', '=', 'posted'),
                        ('partner_id.vat', '=', 'XAXX010101000'),
                    ],
                    fields=['l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_usage', 'l10n_mx_edi_payment_method_id']
                )
                if global_invs and global_invs[0].get('l10n_mx_edi_cfdi_uuid'):
                    # B1: Existe Factura Global timbrada → flujo completo con NC
                    global_uuid = global_invs[0]['l10n_mx_edi_cfdi_uuid']
                    usage       = global_invs[0].get('l10n_mx_edi_usage') or 'G03'

                    pm_legacy_id = global_invs[0].get('l10n_mx_edi_payment_method_id')
                    if pm_legacy_id:
                        pm_legacy_data = client.read('l10n_mx_edi.payment.method', [pm_legacy_id[0]], ['code'])
                        if pm_legacy_data:
                            pm_code = pm_legacy_data[0]['code']
                # else → B2: sin Factura Global timbrada, global_uuid queda None → huérfana
            # else → sin invoice_ids en absoluto → huérfana

        # -----------------------------------------------------------------
        # LECTURA LIGERA: Solo datos de línea, SKU y Pedimento
        # -----------------------------------------------------------------
        line_ids = legacy_order.get('order_line', [])
        legacy_lines = client.read('sale.order.line', line_ids, [
            'product_id', 'name', 'product_uom_qty', 'price_unit', 'l10n_mx_edi_customs_number'
        ])

        product_ids = [l['product_id'][0] for l in legacy_lines if l.get('product_id')]
        products_o15 = client.read('product.product', product_ids, ['default_code'])
        code_map = {p['id']: p['default_code'] for p in products_o15}

        for l in legacy_lines:
            l['default_code'] = code_map.get(l['product_id'][0]) if l.get('product_id') else False

        # Guardamos en sesión.
        # global_uuid == None  →  flujo huérfano (solo Factura, sin NC)
        # global_uuid == str   →  flujo completo  (Factura + NC referenciada)
        request.session['legacy_order_data'] = {
            'order_name':           number_order,
            'lines':                legacy_lines,
            'global_uuid':          global_uuid,
            'usage':                usage,
            'payment_method_code':  pm_code,
        }

        template = request.env['ir.ui.view']._render_template('wb_data_autoinvoice.address', {
            'country_id': request.env.ref('base.mx'),
        })
        return {'order_id': number_order, 'template': template}
    

    @http.route('/wb_data_autoinvoice/select_address', type='json', auth='public', website=True, csrf=False)
    def autoinvoice_select_address(self, order_id, partner_id):
        legacy_data = request.session.get('legacy_order_data')
        
        # Si NO es legacy, flujo normal
        if not legacy_data or legacy_data['order_name'] != str(order_id):
            return super().autoinvoice_select_address(order_id, partner_id)

        # ES LEGACY: Creamos Factura y NC directo desde el diccionario JSON, sin Sale Order
        try:
            with request.env.cr.savepoint(flush=True):
                # 1. Definimos la compañía actual para evitar cruce de datos
                current_company = request.website.company_id
                invoice_lines = []

                for l in legacy_data['lines']:
                    code = l.get('default_code')
                    if not code: 
                        raise UserError(_("La orden histórica contiene productos sin código (SKU). Por favor, contacta a Servicio al Cliente (CS) para su revisión."))
                    
                    product_o18 = request.env['product.product'].sudo().with_company(current_company).search([('default_code', '=', code)], limit=1)
                    if not product_o18: 
                        # Mensaje explícito para CS
                        raise UserError(_("El producto con SKU '%s' ya no existe o fue inhabilitado en nuestro sistema actual. Por favor, contacta a Servicio al Cliente (CS) proporcionando tu número de orden histórico.") % code)
                    
                    income_acc = product_o18.property_account_income_id or product_o18.categ_id.property_account_income_categ_id
                    
                    # -----------------------------------------------------------------
                    # RECUPERAR IMPUESTOS DE ODOO 18 PARA APLICAR EL IVA TRASLADADO CORRECTO
                    # -----------------------------------------------------------------
                    valid_taxes = product_o18.taxes_id.filtered(
                        lambda t: not t.company_id or t.company_id.id == current_company.id
                    )

                    invoice_lines.append((0, 0, {
                        'product_id': product_o18.id,
                        'name': l['name'],
                        'quantity': l['product_uom_qty'],
                        'price_unit': l['price_unit'], # SE RESPETA EL COSTO HISTÓRICO DE ODOO 15
                        'account_id': income_acc.id if income_acc else False,
                        'tax_ids': [(6, 0, valid_taxes.ids)], # IMPUESTOS DIRECTOS DE ODOO 18 (CERO FALLOS)
                        'l10n_mx_edi_customs_number': l.get('l10n_mx_edi_customs_number', False), # INYECCIÓN DEL PEDIMENTO
                    }))

                # 3. Factura Nominativa asegurando la compañía
                invoice = request.env['account.move'].sudo().create({
                    'move_type': 'out_invoice',
                    'company_id': current_company.id, # Forzamos la compañía
                    'partner_id': int(partner_id),
                    'invoice_line_ids': invoice_lines,
                    'legacy_order_reference': legacy_data['order_name'],
                    'is_legacy_autoinvoice': True,
                    'from_autoinvoice': True,
                })

                # 4. Nota de Crédito (solo si existe Factura Global timbrada en Odoo 15)
                #    global_uuid == None → Factura huérfana, no se crea NC
                #    global_uuid == str  → Flujo completo, NC referenciada al UUID global
                if legacy_data.get('global_uuid'):
                    public_partner = request.env['res.partner'].sudo().search([('vat', '=', 'XAXX010101000')], limit=1)
                    pm_o18 = request.env['l10n_mx_edi.payment.method'].sudo().search([('code', '=', legacy_data['payment_method_code'])], limit=1)

                    nc_lines = [(0, 0, dict(l[2])) for l in invoice_lines]

                    nc = request.env['account.move'].sudo().create({
                        'move_type': 'out_refund',
                        'company_id': current_company.id,
                        'partner_id': public_partner.id,
                        'invoice_line_ids': nc_lines,
                        'legacy_order_reference': legacy_data['order_name'],
                        'is_legacy_autoinvoice': True,
                        'from_autoinvoice': True,
                        'l10n_mx_edi_cfdi_origin': f"01|{legacy_data['global_uuid']}",
                        'l10n_mx_edi_usage': 'G02',
                        'l10n_mx_edi_payment_method_id': pm_o18.id if pm_o18 else False,
                    })
                    request.session['autoinvoice_draft_nc_id'] = nc.id

                template = request.env['ir.ui.view']._render_template('wb_data_autoinvoice.additional_information')
                return {'invoice_id': invoice.id, 'template': template}

        except Exception as error:
            _logger.exception("Error en /select_address Legacy.")
            msg = error.args[0] if isinstance(error, UserError) and error.args else _('No se pudo crear la factura espejo.')
            return {'error': str(msg)}


    @http.route('/wb_data_autoinvoice/validate_invoice', type='json', auth='public', website=True, csrf=False)
    def autoinvoice_validate_invoice(self, invoice_id, fiscal_regime=False, use_of_cfdi=False, payment_method=False):
        customer_invoice_draft = request.env['account.move'].sudo().browse(int(invoice_id))
        
        # Si no es legacy, flujo normal
        if not customer_invoice_draft.is_legacy_autoinvoice:
            return super().autoinvoice_validate_invoice(invoice_id, fiscal_regime, use_of_cfdi, payment_method)

        # FLUJO LEGACY: Timbrado espejo y Neutralización interna
        was_frontend = getattr(request, 'is_frontend', False)
        request.is_frontend = False
        clean_context = dict(request.env.context, inherit_branding=False)
        clean_context.pop('website_id', None)
        
        customer_invoice_draft = customer_invoice_draft.with_context(clean_context)
        nc_id = request.session.get('autoinvoice_draft_nc_id')

        try:
            # 1. Preparar Factura Nominativa
            payment_method_id = request.env['l10n_mx_edi.payment.method'].sudo().search([('code', '=', payment_method)], limit=1).id
            customer_invoice_draft.write({
                'l10n_mx_edi_usage': use_of_cfdi,
                'l10n_mx_edi_payment_method_id': payment_method_id,
            })
            
            _logger.info(f'\n\n payment_method_id: {payment_method_id} \n\n')
            
            customer_invoice_draft.partner_id.write({'l10n_mx_edi_fiscal_regime': fiscal_regime})

            # 2. Timbrar Factura Nominativa
            customer_invoice_draft.action_post()
            customer_invoice_draft._autoinvoice_stamp_via_wizard()
            
            _logger.info(f'\n\n TIMBRADO FACTURA \n\n')

            # 3. Timbrar Nota de Crédito Espejo
            if nc_id:
                _logger.info(f'\n\n nc_id: {nc_id} \n\n')
                
                nc = request.env['account.move'].sudo().with_context(clean_context).browse(nc_id)
                nc.action_post()
                nc._autoinvoice_stamp_via_wizard()

                # 4. Conciliación Neutralizada (Matamos Cuentas por Cobrar en Odoo 18)
                inv_receivable = customer_invoice_draft.line_ids.filtered(lambda l: l.account_id.account_type == 'asset_receivable' and not l.reconciled)
                ref_receivable = nc.line_ids.filtered(lambda l: l.account_id.account_type == 'asset_receivable' and not l.reconciled)
                
                _logger.info(f'\n\n inv_receivable: {inv_receivable} \n\n')
                _logger.info(f'\n\n ref_receivable: {ref_receivable} \n\n')
                
                if inv_receivable and ref_receivable:
                    (inv_receivable | ref_receivable).reconcile()
                    
            for key in ['autoinvoice_draft_nc_id', 'legacy_order_data', 'autoinvoice_partner_backup']:
                request.session.pop(key, None)

            request.is_frontend = was_frontend 
            template = request.env['ir.ui.view'].sudo()._render_template('wb_data_autoinvoice.download', {'invoice_id': customer_invoice_draft.id})
            
            _logger.info(f'\n\n template type: {type(template)} \n\n')
            
            return {'template': template}

        except Exception as e:
            _logger.error(">>> ERROR AL TIMBRAR LEGACY <<<", exc_info=True)
            # Lógica de rollback
            if customer_invoice_draft.exists():
                customer_invoice_draft._autoinvoice_safe_cancel_and_unlink()
            if nc_id:
                nc = request.env['account.move'].sudo().browse(nc_id)
                if nc.exists(): nc._autoinvoice_safe_cancel_and_unlink()
                
            request.is_frontend = was_frontend
            return {'restart_flow': True, 'error': _(f'Revise sus datos. Error de timbrado en registro histórico. {e}')}