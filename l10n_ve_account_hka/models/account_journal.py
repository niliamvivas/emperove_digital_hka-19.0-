from odoo import models, fields

class AccountJournal(models.Model):
    _inherit = 'account.journal'

    is_digital_invoice = fields.Boolean(string="Is Digital Invoice", default=False)

    hka_payment_form = fields.Selection(
        selection=[
            ('01', 'Depósito en cuenta'),
            ('02', 'Pago Móvil'),
            ('03', 'Transferencia de fondos'),
            ('04', 'Orden de Pago'),
            ('05', 'Tarjeta de Débito'),
            ('06', 'Tarjeta de Crédito (Nacional o Internacional)'),
            ('07', 'Cheques (NO NEGOCIABLE / INTRANSFERIBLES / NO A LA ORDEN)'),
            ('08', 'Efectivo Moneda Curso Legal'),
            ('09', 'Efectivo Divisas'),
            ('10', 'Medios de pago usados en Comercio Exterior'),
            ('11', 'Transferencias - Comercio Exterior'),
            ('12', 'Cheques bancarios - Comercio Exterior'),
            ('13', 'Orden de pago simple - Comercio Exterior'),
            ('14', 'Orden de pago documentario - Comercio Exterior'),
            ('15', 'Remesa simple - Comercio Exterior'),
            ('16', 'Remesa documentaria - Comercio Exterior'),
            ('17', 'Carta de crédito simple - Comercio Exterior'),
            ('18', 'Carta de crédito documentario - Comercio Exterior'),
            ('99', 'Otros medios de pago'),
        ],
        string='Forma de Pago HKA (Catálogo 11)',
        help='Forma de pago del Catálogo 11 que se reporta al emitir facturas digitales HKA para los pagos registrados en este diario.',
    )
