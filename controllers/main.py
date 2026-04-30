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
        res = super().autoinvoice_order(number_order=number_order, amount_total=amount_total)
        
        if res.get('error') == 'No se encontró la orden de venta.':
            ICP = request.env['ir.config_parameter'].sudo()
            if ICP.get_param('wb_data_autoinvoice_legacy.bridge_enabled') != 'True':
                return res

            regex = ICP.get_param('wb_data_autoinvoice_legacy.order_regex', r'^SO\d{1,7}$')
            min_id = int(ICP.get_param('wb_data_autoinvoice_legacy.order_min_id', 377))

            _logger.info(f'\n\n Regex: {regex} / Orden: {number_order} \n\n')
            if re.match(regex, number_order):
                _logger.info(f'\n\n regex TRUE \n\n')
                num_part = re.sub(r'\D', '', number_order)
                if num_part and int(num_part) >= min_id:
                    # VALIDACIÓN DE REFACTURACIÓN PREVIA EN ODOO 18
                    already_invoiced = request.env['account.move'].sudo().search([
                        ('legacy_order_reference', '=', number_order),
                        ('is_legacy_autoinvoice', '=', True),
                        ('move_type', '=', 'out_invoice'),
                        ('amount_total', '=', amount_total),
                        ('state', 'not in', ('cancel',)) 
                    ], limit=1)
                    
                    if already_invoiced:
                        return {'error': _('Esta orden ya fue facturada previamente en el sistema actual. Si requiere ayuda, contacte a soporte.')}
                    
                    return self._process_legacy_order(number_order, amount_total)
        
        return res

    def _process_legacy_order(self, number_order, amount_total):
        """Lógica de validación unificada consultando Odoo 15"""
        client = request.env['wb.autoinvoice.legacy.odoo15.client'].sudo()
        if not client.is_configured():
            return {'error': _('El puente con el sistema anterior no está configurado.')}

        legacy_order = client.find_order_by_name(number_order)
        if not legacy_order:
            return {'error': _('No se encontró la orden ni en el sistema actual ni en el histórico.')}

        tolerance = float(request.env['ir.config_parameter'].sudo().get_param('wb_data_autoinvoice.autoinvoice_tolerance', default='0.0'))
        if abs(float(legacy_order['amount_total']) - float(amount_total)) > tolerance:
            return {'error': _('El monto no coincide con la orden histórica.')}

        # -----------------------------------------------------------------
        # SEMÁFORO INTELIGENTE: ¿Es virgen o es de Factura Global?
        # -----------------------------------------------------------------
        inv_ids = legacy_order.get('invoice_ids', [])
        
        global_uuid = False
        requires_credit_note = False
        pm_code = '01'
        usage = 'G03'

        if inv_ids:
            # Buscamos todas las facturas publicadas de esa orden
            posted_invs = client.search_read(
                model='account.move',
                domain=[('id', 'in', inv_ids), ('move_type', '=', 'out_invoice'), ('state', '=', 'posted')],
                fields=['partner_id', 'l10n_mx_edi_cfdi_uuid', 'l10n_mx_edi_usage', 'l10n_mx_edi_payment_method_id']
            )

            if posted_invs:
                # Revisar si hay alguna a Público General (Factura Global)
                partner_ids = [inv['partner_id'][0] for inv in posted_invs if inv.get('partner_id')]
                partners = client.read('res.partner', partner_ids, ['vat'])
                partner_vats = {p['id']: p.get('vat') for p in partners}

                global_inv = next((inv for inv in posted_invs if partner_vats.get(inv['partner_id'][0]) == 'XAXX010101000'), None)
                specific_inv = next((inv for inv in posted_invs if partner_vats.get(inv['partner_id'][0]) != 'XAXX010101000'), None)

                if specific_inv:
                    return {'error': _('Esta orden histórica ya fue facturada previamente a un cliente específico.')}

                if global_inv:
                    if not global_inv.get('l10n_mx_edi_cfdi_uuid'):
                        return {'error': _('La Factura Global histórica no tiene un UUID válido. Contacte a soporte.')}
                    
                    global_uuid = global_inv['l10n_mx_edi_cfdi_uuid']
                    usage = global_inv.get('l10n_mx_edi_usage') or 'G03'
                    requires_credit_note = True
                    
                    pm_legacy_id = global_inv.get('l10n_mx_edi_payment_method_id')
                    if pm_legacy_id:
                        pm_data = client.read('l10n_mx_edi.payment.method', [pm_legacy_id[0]], ['code'])
                        if pm_data: pm_code = pm_data[0]['code']

        # Validamos el estado SÓLO si no tiene factura global
        if not requires_credit_note and legacy_order.get('invoice_status') != 'to invoice':
            return {'error': _('La orden histórica ya fue procesada o no está en estado "Por facturar".')}

        # -----------------------------------------------------------------
        # LECTURA LIGERA CORREGIDA (Sin pedir el campo fantasma de pedimento)
        # -----------------------------------------------------------------
        line_ids = legacy_order.get('order_line', [])
        legacy_lines = client.read('sale.order.line', line_ids, [
            'product_id', 'name', 'product_uom_qty', 'price_unit'
        ])
        
        product_ids = [l['product_id'][0] for l in legacy_lines if l.get('product_id')]
        products_o15 = client.read('product.product', product_ids, ['default_code'])
        code_map = {p['id']: p['default_code'] for p in products_o15}
        
        for l in legacy_lines:
            l['default_code'] = code_map.get(l['product_id'][0]) if l.get('product_id') else False

        request.session['legacy_order_data'] = {
            'order_name': number_order,
            'lines': legacy_lines,
            'global_uuid': global_uuid,
            'usage': usage,
            'payment_method_code': pm_code,
            'requires_credit_note': requires_credit_note, 
        }

        template = request.env['ir.ui.view']._render_template('wb_data_autoinvoice.address', {
            'country_id': request.env.ref('base.mx'),
        })
        return {'order_id': number_order, 'template': template}
    

    @http.route('/wb_data_autoinvoice/select_address', type='json', auth='public', website=True, csrf=False)
    def autoinvoice_select_address(self, order_id, partner_id):
        legacy_data = request.session.get('legacy_order_data')
        
        if not legacy_data or legacy_data['order_name'] != str(order_id):
            return super().autoinvoice_select_address(order_id, partner_id)

        try:
            with request.env.cr.savepoint(flush=True):
                current_company = request.website.company_id
                invoice_lines = []

                for l in legacy_data['lines']:
                    code = l.get('default_code')
                    if not code: 
                        raise UserError(_("La orden histórica contiene productos sin código (SKU). Por favor, contacta a Servicio a Cliente."))
                    
                    product_o18 = request.env['product.product'].sudo().with_company(current_company).search([('default_code', '=', code)], limit=1)
                    if not product_o18: 
                        raise UserError(_("El producto con SKU '%s' ya no existe o fue inhabilitado en nuestro sistema actual. Por favor, contacta a Servicio a Cliente.") % code)
                    
                    income_acc = product_o18.property_account_income_id or product_o18.categ_id.property_account_income_categ_id
                    
                    valid_taxes = product_o18.taxes_id.filtered(
                        lambda t: not t.company_id or t.company_id.id == current_company.id
                    )

                    invoice_lines.append((0, 0, {
                        'product_id': product_o18.id,
                        'name': l['name'],
                        'quantity': l['product_uom_qty'],
                        'price_unit': l['price_unit'], 
                        'account_id': income_acc.id if income_acc else False,
                        'tax_ids': [(6, 0, valid_taxes.ids)], 
                    }))

                # 1. Factura Nominativa (SIEMPRE SE CREA)
                invoice = request.env['account.move'].sudo().create({
                    'move_type': 'out_invoice',
                    'company_id': current_company.id,
                    'partner_id': int(partner_id),
                    'invoice_line_ids': invoice_lines,
                    'legacy_order_reference': legacy_data['order_name'],
                    'is_legacy_autoinvoice': True,
                    'from_autoinvoice': True,
                })

                # 2. Nota de Crédito (SOLO SI SE REQUIERE)
                if legacy_data.get('requires_credit_note'):
                    public_partner = request.env['res.partner'].sudo().search([('vat', '=', 'XAXX010101000')], limit=1)
                    pm_o18 = request.env['l10n_mx_edi.payment.method'].sudo().search([('code', '=', legacy_data['payment_method_code'])], limit=1)

                    nc_lines = [(0, 0, dict(line[2])) for line in invoice_lines]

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
                else:
                    request.session.pop('autoinvoice_draft_nc_id', None)

                template = request.env['ir.ui.view']._render_template('wb_data_autoinvoice.additional_information')
                return {'invoice_id': invoice.id, 'template': template}

        except Exception as error:
            _logger.exception("Error en /select_address Legacy.")
            msg = error.args[0] if isinstance(error, UserError) and error.args else _('No se pudo crear la factura espejo.')
            return {'error': str(msg)}


    @http.route('/wb_data_autoinvoice/validate_invoice', type='json', auth='public', website=True, csrf=False)
    def autoinvoice_validate_invoice(self, invoice_id, fiscal_regime=False, use_of_cfdi=False, payment_method=False):
        customer_invoice_draft = request.env['account.move'].sudo().browse(int(invoice_id))
        
        if not customer_invoice_draft.is_legacy_autoinvoice:
            return super().autoinvoice_validate_invoice(invoice_id, fiscal_regime, use_of_cfdi, payment_method)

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
            
            customer_invoice_draft.partner_id.write({'l10n_mx_edi_fiscal_regime': fiscal_regime})

            # 2. Timbrar Factura Nominativa
            customer_invoice_draft.action_post()
            customer_invoice_draft._autoinvoice_stamp_via_wizard()
            
            _logger.info(f'\n\n TIMBRADO FACTURA HUERFANA ODOO 18 OK \n\n')

            # 3. Timbrar Nota de Crédito Espejo y Conciliar (Solo si existía Factura Global)
            if nc_id:
                nc = request.env['account.move'].sudo().with_context(clean_context).browse(nc_id)
                nc.action_post()
                nc._autoinvoice_stamp_via_wizard()
                _logger.info(f'\n\n TIMBRADO NC ESPEJO ODOO 18 OK \n\n')

                # Conciliación Neutralizada
                inv_receivable = customer_invoice_draft.line_ids.filtered(lambda l: l.account_id.account_type == 'asset_receivable' and not l.reconciled)
                ref_receivable = nc.line_ids.filtered(lambda l: l.account_id.account_type == 'asset_receivable' and not l.reconciled)
                
                if inv_receivable and ref_receivable:
                    (inv_receivable | ref_receivable).reconcile()
                    
            for key in ['autoinvoice_draft_nc_id', 'legacy_order_data', 'autoinvoice_partner_backup']:
                request.session.pop(key, None)

            request.is_frontend = was_frontend 
            template = request.env['ir.ui.view'].sudo()._render_template('wb_data_autoinvoice.download', {'invoice_id': customer_invoice_draft.id})
            
            return {'template': template}

        except Exception as e:
            _logger.error(">>> ERROR AL TIMBRAR LEGACY <<<", exc_info=True)
            if customer_invoice_draft.exists():
                customer_invoice_draft._autoinvoice_safe_cancel_and_unlink()
            if nc_id:
                nc = request.env['account.move'].sudo().browse(nc_id)
                if nc.exists(): nc._autoinvoice_safe_cancel_and_unlink()
                
            request.is_frontend = was_frontend
            return {'restart_flow': True, 'error': _(f'Revise sus datos. Error de timbrado en registro histórico. {e}')}