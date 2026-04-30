# -*- coding: utf-8 -*-
"""
Cliente JSON-RPC read-only contra Odoo 15 legacy.

Diseño:
- AbstractModel: stateless, se invoca vía self.env['wb.autoinvoice.legacy.odoo15.client'].
- No escribe en Odoo 15 bajo ninguna circunstancia. El método execute_kw está
  bloqueado a un allow-list de modelos y operaciones de lectura.
- Timeouts explícitos (connect/read) y retry con backoff exponencial.
- Credenciales desde ir.config_parameter. NOTA: esto es texto plano en DB.
  En un entorno con requisitos de seguridad más estrictos, migrar a variables
  de entorno del servidor o a un secret manager.

La detección de órdenes legacy (regex + rango) vive en res_config_settings
y se consume desde el controller, no desde aquí, para que este cliente sea
reutilizable para cualquier lectura cross-version.
"""

import json
import logging
import time

import requests

from odoo import _, api, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


# ---------- Parámetros de red ----------
CONNECT_TIMEOUT = 5    # segundos para establecer la conexión TCP
READ_TIMEOUT = 10      # segundos para que Odoo 15 responda
MAX_RETRIES = 2        # reintentos adicionales (total de intentos = MAX_RETRIES + 1)
RETRY_BACKOFF_BASE = 1.0  # segundos: 1, 1.5, 2.25...
RETRY_BACKOFF_FACTOR = 1.5

# ---------- Allow-list de lectura ----------
# Si necesitas leer otro modelo de Odoo 15, agrégalo aquí explícitamente.
# Esto actúa como defensa en profundidad contra un bug que intente escribir.
ALLOWED_READ_MODELS = frozenset({
    'sale.order',
    'sale.order.line',
    'account.move',
    'account.move.line',
    'product.product',
    'product.template',
    'res.partner',
    'l10n_mx_edi.payment.method',
})

ALLOWED_READ_METHODS = frozenset({
    'search',
    'search_read',
    'read',
    'search_count',
    'fields_get',
})


class Odoo15Client(models.AbstractModel):
    _name = 'wb.autoinvoice.legacy.odoo15.client'
    _description = 'Cliente JSON-RPC read-only contra Odoo 15 legacy'

    # ------------------------------------------------------------------
    # Configuración
    # ------------------------------------------------------------------
    @api.model
    def _get_config(self):
        ICP = self.env['ir.config_parameter'].sudo()
        return {
            'url': (ICP.get_param('wb_data_autoinvoice_legacy.odoo15_url') or '').rstrip('/'),
            'db': ICP.get_param('wb_data_autoinvoice_legacy.odoo15_db') or '',
            'username': ICP.get_param('wb_data_autoinvoice_legacy.odoo15_username') or '',
            'password': ICP.get_param('wb_data_autoinvoice_legacy.odoo15_password') or '',
            'enabled': ICP.get_param('wb_data_autoinvoice_legacy.bridge_enabled') == 'True',
        }

    @api.model
    def is_configured(self):
        """True si el bridge está habilitado y todos los campos necesarios están llenos."""
        cfg = self._get_config()
        return cfg['enabled'] and all(cfg[k] for k in ('url', 'db', 'username', 'password'))

    # ------------------------------------------------------------------
    # Transporte JSON-RPC
    # ------------------------------------------------------------------
    @api.model
    def _post_jsonrpc(self, service, method, args):
        """
        Llama al endpoint /jsonrpc de Odoo 15 con retry y timeouts.
        Retorna el campo 'result'. Si Odoo 15 devuelve un 'error' a nivel
        protocolo, levanta UserError con mensaje limpio.
        """
        cfg = self._get_config()
        if not self.is_configured():
            raise UserError(_('El bridge de Odoo 15 no está configurado o está deshabilitado.'))

        url = f"{cfg['url']}/jsonrpc"
        body = json.dumps({
            'jsonrpc': '2.0',
            'method': 'call',
            'params': {
                'service': service,
                'method': method,
                'args': args,
            },
            'id': int(time.time() * 1000),
        })
        headers = {'Content-Type': 'application/json'}

        last_exc = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = requests.post(
                    url,
                    data=body,
                    headers=headers,
                    timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                )
                resp.raise_for_status()
                data = resp.json()

                if 'error' in data:
                    err = data['error']
                    # El mensaje útil de Odoo suele estar en data.message
                    err_msg = (
                        (err.get('data') or {}).get('message')
                        or err.get('message')
                        or 'desconocido'
                    )
                    _logger.warning("Odoo15 JSON-RPC error: %s", err_msg)
                    raise UserError(_('Error de Odoo 15: %s') % err_msg)

                return data.get('result')

            except (requests.ConnectionError, requests.Timeout) as e:
                last_exc = e
                if attempt < MAX_RETRIES:
                    wait = RETRY_BACKOFF_BASE * (RETRY_BACKOFF_FACTOR ** attempt)
                    _logger.info(
                        "Odoo15 conexión falló (intento %d/%d): %s. Reintentando en %.1fs",
                        attempt + 1, MAX_RETRIES + 1, e, wait,
                    )
                    time.sleep(wait)
                    continue
                _logger.error("Odoo15 JSON-RPC falló tras %d intentos: %s", MAX_RETRIES + 1, e)
                raise UserError(_('No se pudo conectar con el sistema legacy. Intenta más tarde.'))

            except ValueError as e:
                _logger.error("Odoo15 respuesta no-JSON: %s", e)
                raise UserError(_('Respuesta inválida del sistema legacy.'))

            except requests.HTTPError as e:
                _logger.error("Odoo15 HTTP error: %s", e)
                raise UserError(_('Odoo 15 respondió con un error HTTP: %s') % e)

        # Teóricamente inalcanzable, pero por si acaso:
        raise UserError(_('Fallo inesperado al comunicar con Odoo 15: %s') % last_exc)

    # ------------------------------------------------------------------
    # Autenticación
    # ------------------------------------------------------------------
    @api.model
    def _authenticate(self):
        """
        Devuelve el uid válido para llamadas posteriores.

        Nota de perf: en esta primera versión no cacheamos el uid entre
        llamadas. Cada invocación hace login + operación = 2 round-trips.
        Para el caso típico (1-2 lecturas por flujo de facturación) es
        aceptable. Si el volumen crece, cachear en un dict {cfg_hash: (uid, ts)}
        con TTL corto.
        """
        cfg = self._get_config()
        uid = self._post_jsonrpc(
            service='common',
            method='authenticate',
            args=[cfg['db'], cfg['username'], cfg['password'], {}],
        )
        if not uid:
            raise UserError(_('Autenticación con Odoo 15 falló. Verifica credenciales.'))
        return uid

    # ------------------------------------------------------------------
    # Ejecución controlada (solo lectura)
    # ------------------------------------------------------------------
    @api.model
    def _execute_kw_readonly(self, model, method, args, kwargs=None):
        """
        Wrapper sobre execute_kw que bloquea cualquier modelo/método fuera
        de allow-lists. Esta es la defensa definitiva contra escrituras
        accidentales en Odoo 15.
        """
        if model not in ALLOWED_READ_MODELS:
            raise UserError(
                _('Modelo no permitido en bridge read-only: %s') % model
            )
        if method not in ALLOWED_READ_METHODS:
            raise UserError(
                _('Método no permitido en bridge read-only: %s') % method
            )

        cfg = self._get_config()
        uid = self._authenticate()
        return self._post_jsonrpc(
            service='object',
            method='execute_kw',
            args=[cfg['db'], uid, cfg['password'], model, method, args, kwargs or {}],
        )

    # ------------------------------------------------------------------
    # API pública de alto nivel
    # ------------------------------------------------------------------
    @api.model
    def search_read(self, model, domain, fields, limit=None, order=None):
        """search_read remoto. Fields debe ser lista explícita (nada de read all)."""
        if not isinstance(fields, (list, tuple)) or not fields:
            raise UserError(_('Debes especificar una lista de campos a leer.'))
        kwargs = {'fields': list(fields)}
        if limit:
            kwargs['limit'] = int(limit)
        if order:
            kwargs['order'] = order
        return self._execute_kw_readonly(model, 'search_read', [list(domain)], kwargs)

    @api.model
    def read(self, model, ids, fields):
        """read por ids."""
        if not isinstance(fields, (list, tuple)) or not fields:
            raise UserError(_('Debes especificar una lista de campos a leer.'))
        return self._execute_kw_readonly(model, 'read', [list(ids), list(fields)])

    @api.model
    def search_count(self, model, domain):
        return self._execute_kw_readonly(model, 'search_count', [list(domain)])

    @api.model
    def ping(self):
        """
        Test de conectividad + autenticación. Devuelve dict compatible con
        display_notification. Usado por el botón en Configuración.
        """
        try:
            uid = self._authenticate()
            return {'success': True, 'uid': uid}
        except UserError as e:
            msg = e.args[0] if e.args else _('Error desconocido')
            return {'success': False, 'error': str(msg)}
        except Exception as e:
            _logger.exception("Ping a Odoo 15 falló inesperadamente")
            return {'success': False, 'error': str(e)}

    # ------------------------------------------------------------------
    # Helper para el controller (se usará en B-3)
    # ------------------------------------------------------------------
    @api.model
    def find_order_by_name(self, name):
        """
        Busca una orden en Odoo 15 por nombre exacto.
        Retorna dict con los campos clave o None si no existe.

        Este helper vive aquí (no en el controller) para que todo el
        conocimiento sobre el esquema de Odoo 15 esté centralizado.
        """
        results = self.search_read(
            model='sale.order',
            domain=[('name', '=', name)],
            fields=[
                'id', 'name', 'amount_total', 'amount_untaxed',
                'date_order', 'state', 'invoice_status',
                'partner_id', 'partner_invoice_id',
                'invoice_ids', 'order_line',
                'company_id', 'currency_id',
            ],
            limit=1,
        )
        return results[0] if results else None
