# -*- coding: utf-8 -*-
{
    'name': "HKA Digital Invoicing Connector",
    'summary': "Conector de Facturación Digital con The Factory HKA Venezuela",
    'description': """
        Integración con la API de Facturación Digital de The Factory HKA Venezuela.
        - Emisión de facturas, notas de crédito, notas de débito y notas de entrega
        - Validaciones según documentación TFHKA
        - Anulación de documentos digitales
        - Consulta de estado de documentos
        - Descarga de PDF desde HKA
        - Registro de retenciones IVA e ISLR
        - Soporte multimoneda (TotalesOtraMoneda)
    """,
    'website': 'https://emperotechnologies.com',
    'author': 'Empero Technologies LLC',
    'category': 'Localization',
    'version': '19.0.1.0',
    'depends': [
        'account',
        'account_debit_note',
        'l10n_ve_full',
        'forma_libre_report',
        'sale',
        'stock',
    ],
    'data': [
        'security/ir.model.access.csv',
        'views/res_config_settings.xml',
        'views/account_move_view.xml',
        'views/account_wh_view.xml',
        'views/sale_order_view.xml',
        'views/stock_picking_view.xml',
        'data/server_actions.xml',
        'wizard/search_encf_status_view.xml',
    ],
    'license': 'LGPL-3',
}
