# -*- coding: utf-8 -*-
from odoo import _, api, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # ----------------------------------------------------------------
    # Habilitación general
    # ----------------------------------------------------------------
    legacy_bridge_enabled = fields.Boolean(
        string='Habilitar bridge a Odoo 15',
        config_parameter='wb_data_autoinvoice_legacy.bridge_enabled',
        default=False,
        help='Cuando está apagado, el controller ignora por completo las rutas '
             'legacy y responde como el módulo base.',
    )

    # ----------------------------------------------------------------
    # Conexión
    # ----------------------------------------------------------------
    legacy_odoo15_url = fields.Char(
        string='URL Odoo 15',
        config_parameter='wb_data_autoinvoice_legacy.odoo15_url',
        help='Ejemplo: https://odoo15.tudominio.com (sin slash final, aunque si lo ponen se recorta).',
    )
    legacy_odoo15_db = fields.Char(
        string='Base de datos Odoo 15',
        config_parameter='wb_data_autoinvoice_legacy.odoo15_db',
    )
    legacy_odoo15_username = fields.Char(
        string='Usuario Odoo 15 (read-only)',
        config_parameter='wb_data_autoinvoice_legacy.odoo15_username',
        help='Debe ser una cuenta con permisos de SOLO LECTURA. El cliente bloquea '
             'escrituras desde el código, pero defensivamente el usuario remoto '
             'también debe carecer de permisos de escritura.',
    )
    legacy_odoo15_password = fields.Char(
        string='Password / API key Odoo 15',
        config_parameter='wb_data_autoinvoice_legacy.odoo15_password',
        help='Advertencia: este valor se guarda en ir.config_parameter en texto plano. '
             'En producción considera migrar a variables de entorno o secret manager.',
    )

    # ----------------------------------------------------------------
    # Detección de órdenes legacy
    # ----------------------------------------------------------------
    legacy_order_regex = fields.Char(
        string='Regex de órdenes legacy',
        config_parameter='wb_data_autoinvoice_legacy.order_regex',
        default=r'^S0{3,4}\d{1,4}$',
        help='Patrón para identificar un nombre de orden como candidato a Odoo 15. '
             'Por defecto matchea S00001..S09999. Las órdenes que matchean pero existen '
             'en Odoo 18 se tratan como locales (no legacy).',
    )
    legacy_order_min_id = fields.Integer(
        string='Primer índice numérico legacy',
        config_parameter='wb_data_autoinvoice_legacy.order_min_id',
        default=377,
        help='Las 376 primeras órdenes con nomenclatura vieja fueron migradas a Odoo 18. '
             'El bridge solo actúa para índices >= este valor.',
    )

    # ----------------------------------------------------------------
    # Sunset
    # ----------------------------------------------------------------
    legacy_bridge_end_date = fields.Datetime(
        string='Fecha de cierre del bridge',
        config_parameter='wb_data_autoinvoice_legacy.end_date',
        help='Después de esta fecha el bridge rechaza todas las solicitudes...'
    )

    # ----------------------------------------------------------------
    # Acción: test de conexión
    # ----------------------------------------------------------------
    def action_test_odoo15_connection(self):
        """
        Botón en la sección de configuración. Llama ping() del cliente y
        muestra una notificación con el resultado.
        """
        self.ensure_one()
        # Nota: al estar en TransientModel, los valores actuales ya están persistidos
        # en ir.config_parameter por la UI antes de disparar acciones. Usamos sudo
        # porque ir.config_parameter es sudo-only por defecto.
        result = self.env['wb.autoinvoice.legacy.odoo15.client'].sudo().ping()

        if result.get('success'):
            title = _('Conexión exitosa')
            message = _('Autenticación OK. UID remoto: %s') % result.get('uid')
            type_ = 'success'
        else:
            title = _('Conexión fallida')
            message = result.get('error') or _('Error desconocido')
            type_ = 'danger'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title,
                'message': message,
                'type': type_,
                'sticky': False,
            },
        }
