# -*- coding: utf-8 -*-
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestHkaPaymentForms(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        # l10n_ve_full requires every invoice line to carry a tax (alícuota), and
        # the IVA taxes live in the Venezuelan company (chart_template == 've'),
        # which is not necessarily the default environment company. Derive the
        # company from a 0% exempt sale IVA tax so every record stays consistent.
        cls.exempt_tax = cls.env['account.tax'].search([
            ('type_tax_use', '=', 'sale'),
            ('type_tax', '=', 'iva'),
            ('amount', '=', 0.0),
            ('appl_type', '=', 'exento'),
        ], limit=1)
        if not cls.exempt_tax:
            raise AssertionError('No se encontró un impuesto IVA exento (0%) de venta')

        cls.company = cls.exempt_tax.company_id
        cls.currency = cls.company.currency_id

        # Two payment journals with distinct "forma de pago" from Catálogo 11.
        cls.bank_journal = cls.env['account.journal'].create({
            'name': 'Banco Pago Móvil',
            'type': 'bank',
            'code': 'BNK01',
            'company_id': cls.company.id,
            'hka_payment_form': '02',
        })
        cls.cash_journal = cls.env['account.journal'].create({
            'name': 'Caja Efectivo',
            'type': 'cash',
            'code': 'CSH01',
            'company_id': cls.company.id,
            'hka_payment_form': '08',
        })

        # A payment only generates its journal entry when the inbound payment
        # method line has an outstanding account; otherwise _create_payments()
        # leaves the payment in_process with no move and nothing gets reconciled.
        outstanding_account = cls.env['account.account'].search([
            ('company_ids', 'in', cls.company.ids),
            ('account_type', '=', 'asset_cash'),
        ], limit=1)
        if not outstanding_account:
            raise AssertionError('No se encontró una cuenta de banco/efectivo (asset_cash)')
        for journal in (cls.bank_journal, cls.cash_journal):
            journal.default_account_id = outstanding_account
            journal.inbound_payment_method_line_ids[0].payment_account_id = outstanding_account

        # Sales journal flagged as digital invoice.
        cls.sale_journal = cls.env['account.journal'].create({
            'name': 'Ventas Digitales',
            'type': 'sale',
            'code': 'SALE1',
            'company_id': cls.company.id,
            'is_digital_invoice': True,
        })

        cls.partner = cls.env['res.partner'].create({'name': 'Cliente de Prueba'})

        income_account = cls.env['account.account'].search([
            ('company_ids', 'in', cls.company.ids),
            ('account_type', 'in', ('income', 'income_other')),
        ], limit=1)

        cls.invoice = cls.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': cls.partner.id,
            'journal_id': cls.sale_journal.id,
            'invoice_date': '2026-01-05',
            'date': '2026-01-05',
            'invoice_line_ids': [
                (0, 0, {
                    'name': 'Servicio de prueba',
                    'quantity': 1.0,
                    'price_unit': 300.0,
                    'account_id': income_account.id,
                    'tax_ids': [(6, 0, cls.exempt_tax.ids)],
                }),
            ],
        })
        cls.invoice.action_post()

    def _register_payment(self, journal, amount, payment_date):
        """Register an inbound customer payment and reconcile it to the invoice."""
        return (
            self.env['account.payment.register']
            .with_company(self.company)
            .with_context(active_model='account.move', active_ids=self.invoice.ids)
            .create({
                'journal_id': journal.id,
                'amount': amount,
                'payment_date': payment_date,
            })
            ._create_payments()
        )

    def test_multiple_payments_mapped_to_formas_pago(self):
        """Two payments must produce two 'formasPago' items with the right mapping."""
        self._register_payment(self.bank_journal, 100.0, '2026-01-10')
        self._register_payment(self.cash_journal, 200.0, '2026-01-12')

        formas = self.invoice._get_hka_payment_forms()

        self.assertEqual(len(formas), 2, "Debe existir un item por cada pago")

        # Order is not guaranteed, so sort by monto to make assertions deterministic.
        formas_sorted = sorted(formas, key=lambda item: float(item['monto']))

        self.assertEqual(formas_sorted[0], {
            'descripcion': self.bank_journal.name,
            'fecha': '10/01/2026',
            'forma': '02',
            'monto': '100.00',
            'moneda': self.currency.name,
            'tipoCambio': '',
        })
        self.assertEqual(formas_sorted[1], {
            'descripcion': self.cash_journal.name,
            'fecha': '12/01/2026',
            'forma': '08',
            'monto': '200.00',
            'moneda': self.currency.name,
            'tipoCambio': '',
        })

        # The sum of the payments must match the invoice total.
        self.assertEqual(
            sum(float(item['monto']) for item in formas),
            self.invoice.amount_total,
        )

    def test_payments_are_present_in_the_hka_payload(self):
        """The generated payload must expose the payment forms under Totales.formasPago."""
        self._register_payment(self.bank_journal, 150.0, '2026-01-10')
        self._register_payment(self.cash_journal, 150.0, '2026-01-12')

        payload = self.invoice._build_hka_payload()
        formas_pago = payload['documentoElectronico']['Encabezado']['Totales']['formasPago']

        self.assertEqual(len(formas_pago), 2)

        by_forma = {item['forma']: item for item in formas_pago}
        self.assertIn('02', by_forma)
        self.assertIn('08', by_forma)
        self.assertEqual(by_forma['02']['monto'], '150.00')
        self.assertEqual(by_forma['08']['monto'], '150.00')

    def test_fallback_when_no_payments(self):
        """Without reconciled payments, formasPago must fall back to a single item."""
        # New unpaid invoice (the setUpClass invoice is shared, so build another).
        income_account = self.env['account.account'].search([
            ('company_ids', 'in', self.company.ids),
            ('account_type', 'in', ('income', 'income_other')),
        ], limit=1)
        invoice = self.env['account.move'].create({
            'move_type': 'out_invoice',
            'partner_id': self.partner.id,
            'journal_id': self.sale_journal.id,
            'invoice_date': '2026-01-05',
            'date': '2026-01-05',
            'invoice_line_ids': [
                (0, 0, {
                    'name': 'Servicio sin pagar',
                    'quantity': 1.0,
                    'price_unit': 50.0,
                    'account_id': income_account.id,
                    'tax_ids': [(6, 0, self.exempt_tax.ids)],
                }),
            ],
        })
        invoice.action_post()

        self.assertEqual(invoice._get_hka_payment_forms(), [])

        payload = invoice._build_hka_payload()
        formas_pago = payload['documentoElectronico']['Encabezado']['Totales']['formasPago']
        self.assertEqual(len(formas_pago), 1)
        self.assertEqual(formas_pago[0]['forma'], '99')
        self.assertEqual(formas_pago[0]['monto'], '50.00')
