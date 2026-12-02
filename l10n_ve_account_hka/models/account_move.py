
from odoo import api, models, fields, _
from odoo.exceptions import ValidationError, UserError
from datetime import datetime
import base64
import logging

_logger = logging.getLogger(__name__)


def fmt(amount):
    """Format amount to string with 2 decimal places."""
    return "%.2f" % amount


def fmt_rate(amount):
    """Format a currency conversion rate with 4 decimal places."""
    return "%.4f" % amount


class AccountMove(models.Model):
    _inherit = "account.move"

    # -----------------------------------------------------------------------
    # Fields
    # -----------------------------------------------------------------------

    pdf_invoice = fields.Binary(string='PDF Factura Digital', copy=False)
    pdf_invoice_name = fields.Char(string='Nombre PDF', default='factura_digital.pdf', copy=False)

    is_digital_invoice = fields.Boolean(
        string='Es Factura Digital',
        related='journal_id.is_digital_invoice', readonly=True)
    hka_assigned_date = fields.Char(string='Fecha de Asignación HKA', copy=False)
    url_query = fields.Char(string='URL de Consulta HKA', copy=False)
    hka_status = fields.Selection([
        ('not_sent', 'No enviado'),
        ('sent', 'Enviado'),
        ('voided', 'Anulado'),
    ], string='Estado HKA', default='not_sent', copy=False, tracking=True)
    hka_void_reason = fields.Char(string='Motivo de Anulación', copy=False)

    # -----------------------------------------------------------------------
    # Constraints
    # -----------------------------------------------------------------------

    @api.constrains('is_digital_invoice', 'state')
    def _check_digital_invoice_cancel(self):
        for move in self:
            if (move.is_digital_invoice
                    and move.state == 'cancel'
                    and move.nro_ctrl
                    and move.hka_status != 'voided'):
                raise ValidationError(_(
                    "No puedes cancelar una factura digital que ya tiene número de control asignado. "
                    "Utilice la función de Anulación Digital."
                ))

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    def _get_conversion_rate(self, doc):
        """Get conversion rate from document currency to company currency."""
        if doc.currency_id == doc.company_currency_id:
            return 1.0
        return doc.currency_id._get_conversion_rate(
            doc.currency_id, doc.company_currency_id,
            doc.company_id, doc.date or fields.Date.today()
        )

    def _get_hka_igtf_amounts(self):
        """Return IGTF amounts in (company, document, document base).

        The IGTF is not an Odoo tax: the amount is taken from
        `amount_igtf_calculated` (account_dual_currency module), which is
        expressed in company currency. The taxable base is the foreign-currency
        payment amount on which the 3% IGTF was applied (expressed in document
        currency). Returns (0.0, 0.0, 0.0) when the document has no IGTF.

        Without payments, `amount_igtf_calculated` is only the 3% estimate
        (not generated IGTF), so it is not included.
        """
        self.ensure_one()
        if not hasattr(self, 'amount_igtf_calculated'):
            return 0.0, 0.0, 0.0
        if not self.matched_payment_ids:
            return 0.0, 0.0, 0.0
        igtf_company = self.amount_igtf_calculated or 0.0
        if igtf_company <= 0:
            return 0.0, 0.0, 0.0
        conversion_rate = self._get_conversion_rate(self)  # documento -> compañía
        igtf_document = igtf_company / conversion_rate if conversion_rate else igtf_company

        # Base del IGTF: monto de los pagos en divisa sobre los que se aplicó.
        igtf_base_document = 0.0
        for payment in self.matched_payment_ids:
            if not (payment.amount_igtf > 0 or payment.move_id_igtf_divisa):
                continue
            if payment.currency_id == self.currency_id:
                igtf_base_document += payment.amount
            else:
                igtf_base_document += payment.currency_id._convert(
                    payment.amount, self.currency_id, self.company_id,
                    payment.date or fields.Date.today())
        return igtf_company, igtf_document, igtf_base_document

    def _get_hka_document_type(self):
        """Return HKA document type code based on Odoo move_type.

        Catálogo 1 HKA:
            01 - Factura
            02 - Nota de Crédito (out_refund)
            03 - Nota de Débito (out_invoice con debit_origin_id)
        """
        self.ensure_one()
        if self.move_type == 'out_refund':
            return '02'
        if self.move_type == 'out_invoice':
            if hasattr(self, 'debit_origin_id') and self.debit_origin_id:
                return '03'
            return '01'
        raise UserError(_(
            "Tipo de documento '%s' no soportado para facturación digital HKA."
        ) % self.move_type)

    def _get_hka_affected_invoice(self):
        """Return the affected invoice for credit/debit notes, or False."""
        self.ensure_one()
        tipo = self._get_hka_document_type()
        if tipo == '02':
            return self.reversed_entry_id or False
        if tipo == '03':
            return self.debit_origin_id if hasattr(self, 'debit_origin_id') else False
        return False

    # -----------------------------------------------------------------------
    # Tax totals parsing (Odoo 19 structure)
    # -----------------------------------------------------------------------

    def _parse_hka_tax_groups(self):
        """Parse Odoo 19 tax_totals structure into HKA tax data.

        Odoo 19 tax_totals uses:
            subtotals: [{name, tax_groups: [{group_name, base_amount_currency, tax_amount_currency}]}]
        Returns: (total_exempt, total_taxed, total_iva, item_tax_list)
        """
        self.ensure_one()
        total_exempt = 0.0
        total_taxed = 0.0
        total_iva = 0.0
        item_tax = []

        if not self.tax_totals:
            return total_exempt, total_taxed, total_iva, item_tax

        subtotals = self.tax_totals.get('subtotals', [])
        for subtotal in subtotals:
            for tg in subtotal.get('tax_groups', []):
                group_name = tg.get('group_name', '')
                base_amount = tg.get('base_amount_currency', 0.0)
                tax_amount = tg.get('tax_amount_currency', 0.0)

                if 'IVA 0%' in group_name or 'Exento' in group_name:
                    total_exempt += base_amount
                    tax_code, tax_aliquot = 'E', '0.00'
                elif 'IVA 16%' in group_name or 'General' in group_name:
                    total_iva += tax_amount
                    total_taxed += base_amount
                    tax_code, tax_aliquot = 'G', '16.00'
                elif 'IVA 31%' in group_name or 'Adicional' in group_name:
                    total_iva += tax_amount
                    total_taxed += base_amount
                    tax_code, tax_aliquot = 'A', '31.00'
                elif 'IVA 8%' in group_name or 'Reducid' in group_name:
                    total_iva += tax_amount
                    total_taxed += base_amount
                    tax_code, tax_aliquot = 'R', '8.00'
                else:
                    continue

                item_tax.append({
                    "codigoTotalImp": tax_code,
                    "alicuotaImp": tax_aliquot,
                    "baseImponibleImp": fmt(base_amount),
                    "valorTotalImp": fmt(tax_amount),
                })

        return total_exempt, total_taxed, total_iva, item_tax

    # -----------------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------------

    def _validate_hka_document(self):
        """Validate document fields before sending to HKA API."""
        self.ensure_one()
        errors = []

        partner = self.partner_id
        if not partner:
            errors.append(_("El documento no tiene un cliente asignado."))
        else:
            id_type = partner.get_partner_id_type()
            if not id_type or id_type not in ('V', 'J', 'E', 'P', 'G', 'C'):
                errors.append(_(
                    "El tipo de identificación del cliente '%s' no es válido. "
                    "Valores permitidos: V, J, E, P, G, C."
                ) % partner.display_name)

            if partner.company_type == 'company':
                fiscal_id = (partner.rif or '').strip()
                if len(fiscal_id) <= 1:
                    errors.append(_(
                        "El cliente '%s' no tiene RIF válido configurado."
                    ) % partner.display_name)
            else:
                fiscal_id = (partner.identification_id or '').strip()
                if not fiscal_id:
                    errors.append(_(
                        "El cliente '%s' no tiene documento de identidad configurado."
                    ) % partner.display_name)

            if not partner.name or len(partner.name) > 100:
                errors.append(_("La Razón Social del cliente debe tener entre 1 y 100 caracteres."))
            if not partner.street:
                errors.append(_("El cliente '%s' no tiene dirección configurada.") % partner.display_name)
            if not partner.country_id or not partner.country_id.code:
                errors.append(_("El cliente '%s' no tiene país configurado.") % partner.display_name)

        if not self.name:
            errors.append(_("El documento no tiene número asignado."))
        if not self.currency_id:
            errors.append(_("El documento no tiene moneda configurada."))

        tipo_doc = self._get_hka_document_type()
        if tipo_doc in ('02', '03'):
            affected = self._get_hka_affected_invoice()
            if not affected:
                errors.append(_("Las notas de crédito/débito deben referenciar la factura afectada."))
            elif not affected.name:
                errors.append(_("La factura afectada no tiene número de documento."))

        product_lines = self.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
        if not product_lines:
            errors.append(_("El documento no tiene líneas de productos/servicios."))
        for line in product_lines:
            if not line.product_id and not line.name:
                errors.append(_("Existe una línea sin producto ni descripción."))
            if line.quantity <= 0:
                errors.append(_("La línea '%s' tiene cantidad inválida.") % (line.name or ''))
            if not line.tax_ids:
                errors.append(_(
                    "La línea '%s' no tiene impuestos. Todas las líneas requieren al menos un impuesto."
                ) % (line.name or ''))

        if not self.tax_totals or not self.tax_totals.get('subtotals'):
            errors.append(_("No se encontraron grupos de impuestos en el documento."))

        if errors:
            raise UserError(_("Errores de validación HKA:\n\n") + '\n'.join(errors))

    def _is_hka_retention_partial(self, partial):
        """True if a partial reconcile belongs to an IVA/ISLR retention entry.

        ``ret_and_reconcile`` (l10n_ve_full) names retention journal entries
        with the ``COMP. RET.`` prefix. Those entries reduce the receivable but
        must not be reported as regular payments: they are emitted separately
        as "Retencion de IVA" / "Retencion de ISLR".
        """
        for line in (partial.debit_move_id, partial.credit_move_id):
            if not line:
                continue
            if (line.name or '').upper().startswith('COMP. RET.'):
                return True
            if (line.move_id.ref or '').upper().startswith('COMP. RET.'):
                return True
        return False

    def _get_hka_paid_company_amount(self):
        """Return the amount actually paid in company currency.

        Sums the reconciled partials (which are always expressed in company
        currency) excluding retention entries, since those are reported as
        separate "Retencion de ..." payment forms.
        """
        self.ensure_one()
        pay_term_lines = self.line_ids.filtered(
            lambda line: line.account_type in ('asset_receivable', 'liability_payable'))
        partials = pay_term_lines.matched_debit_ids | pay_term_lines.matched_credit_ids
        total = 0.0
        for partial in partials:
            if self._is_hka_retention_partial(partial):
                continue
            total += abs(partial.amount or 0.0)
        return total

    def _get_hka_retention_amounts(self):
        """Return (iva, islr) sales withholding amounts in company currency.

        Only customer retentions (``type == 'out_invoice'``) in ``done`` state
        (Realizado) are considered, since only those have actually reduced the
        customer receivable. Draft/confirmed/cancelled retentions are ignored.
        """
        self.ensure_one()
        ret_iva = 0.0
        ret_islr = 0.0

        for line in self.env['account.wh.iva.line'].search([('invoice_id', '=', self.id)]):
            retention = line.retention_id
            if retention.type != 'out_invoice' or retention.state != 'done':
                continue
            ret_iva += sum(tl.amount_ret or 0.0 for tl in line.tax_line)

        islr_invoices = self.env['account.wh.islr.doc.invoices'].search(
            [('invoice_id', '=', self.id)])
        for inv_line in islr_invoices:
            retention = inv_line.islr_wh_doc_id
            if retention.type != 'out_invoice' or retention.state != 'done':
                continue
            # `amount_islr_ret` ya está en moneda de la compañía (l10n_ve_full
            # calcula la base de retención en moneda de la compañía). El campo
            # `currency_amount_islr_ret` está mal calculado (multiplica por
            # tax_today en lugar de dividir), por lo que se ignora.
            ret_islr += inv_line.amount_islr_ret or 0.0

        return ret_iva, ret_islr

    def _get_hka_payment_forms(self):
        """Build the 'formasPago' list (Catálogo 11) from the reconciled payments.

        Section 5.1.1.6.3 of the HKA technical reference. One entry is created
        per payment (partial reconciliation) applied to this document:
            descripcion -> payment journal name
            fecha       -> payment date (DD/MM/YYYY)
            forma       -> journal.hka_payment_form (Catálogo 11)
            monto       -> amount paid, expressed in the company currency
            moneda      -> company currency code (ISO 4217)
            tipoCambio  -> "1.0000" for foreign-currency documents, else ""

        Returns an empty list when the document has no reconciled payments.
        """
        self.ensure_one()
        company_currency = self.company_currency_id
        foreign_document = self.currency_id != company_currency

        pay_term_lines = self.line_ids.filtered(
            lambda line: line.account_type in ('asset_receivable', 'liability_payable'))
        invoice_line_ids = set(pay_term_lines.ids)

        formas = []
        partials = pay_term_lines.matched_debit_ids | pay_term_lines.matched_credit_ids
        for partial in partials:
            # Retentions (IVA/ISLR) are reported as separate payment forms.
            if self._is_hka_retention_partial(partial):
                continue

            if partial.debit_move_id.id in invoice_line_ids:
                counterpart_line = partial.credit_move_id
            else:
                counterpart_line = partial.debit_move_id

            payment = counterpart_line.move_id.origin_payment_id
            if payment:
                journal = payment.journal_id
                fecha = payment.date
            else:
                journal = counterpart_line.move_id.journal_id
                fecha = counterpart_line.move_id.date

            # `partial.amount` is always expressed in the company currency,
            # which is the currency of `Totales.totalAPagar`. Every formasPago
            # monto must be in that same currency so their sum matches
            # `totalAPagar` (HKA rule 1016).
            amount = partial.amount
            if not amount:
                continue

            # Los documentos en divisas exigen `tipoCambio`; 1.0 = sin
            # conversión porque el monto ya está en moneda de la compañía.
            tipo_cambio = '1.0000' if foreign_document else ''

            formas.append({
                'descripcion': (journal.name or '')[:100],
                'fecha': datetime.strptime(
                    str(fecha or self.invoice_date or fields.Date.today()), '%Y-%m-%d'
                ).strftime('%d/%m/%Y'),
                'forma': journal.hka_payment_form or '99',
                'monto': fmt(abs(amount)),
                'moneda': company_currency.name,
                'tipoCambio': tipo_cambio,
            })

        return formas

    def _get_hka_line_lot_names(self, line):
        """Return the lot names delivered for an invoice line, deduplicated.

        Lots come from the done ``stock.move.line`` records of the sales order
        lines linked to this invoice line. Returns a sorted list of lot names
        (possibly empty).
        """
        sale_lines = line.sale_line_ids
        # ``move_ids`` is added by sale_stock; guard for instances where the
        # sale/stock bridge is not installed.
        if not sale_lines or 'move_ids' not in sale_lines._fields:
            return []
        move_lines = sale_lines.move_ids.move_line_ids.filtered(
            lambda sml: sml.state == 'done' and sml.lot_id)
        return sorted(dict.fromkeys(move_lines.mapped('lot_id.name')))

    # -----------------------------------------------------------------------
    # Build JSON payload
    # -----------------------------------------------------------------------

    def _build_hka_payload(self):
        """Build the full JSON payload for HKA document emission."""
        self.ensure_one()
        partner = self.partner_id
        tipo_doc = self._get_hka_document_type()

        # --- Partner fiscal ID ---
        if partner.company_type == 'company':
            partner_fiscal_id = (partner.rif or '').strip()
            if partner_fiscal_id and partner_fiscal_id[0].isalpha():
                partner_fiscal_id = partner_fiscal_id[1:]
        else:
            partner_fiscal_id = (partner.identification_id or '').strip()

        # --- Tax calculations (Odoo 19 structure) ---
        same_currency = self.currency_id == self.company_currency_id
        conversion_rate = self._get_conversion_rate(self)
        total_exempt, total_taxed, total_iva, item_tax = self._parse_hka_tax_groups()

        # --- Dates ---
        now = datetime.now()
        fecha_emision = datetime.strptime(
            str(self.invoice_date or fields.Date.today()), '%Y-%m-%d'
        ).strftime('%d/%m/%Y')
        hora_emision = now.strftime('%I:%M:%S %p').lower()
        fecha_vencimiento = ''
        if self.invoice_date_due:
            fecha_vencimiento = datetime.strptime(
                str(self.invoice_date_due), '%Y-%m-%d'
            ).strftime('%d/%m/%Y')

        # --- Buyer address ---
        buyer_address = partner._get_hka_address()[:255]

        # --- IdentificacionDocumento ---
        # tipoDePago: condición/plazo de pago de la factura. Sin término de pago
        # se asume "Contado". Se trunca a 16 caracteres (límite de la API HKA).
        tipo_de_pago = (self.invoice_payment_term_id.name or 'Contado')[:16]
        id_doc = {
            "TipoDocumento": tipo_doc,
            "NumeroDocumento": self.name,
            "FechaEmision": fecha_emision,
            "HoraEmision": hora_emision,
            "FechaVencimiento": fecha_vencimiento,
            "serie": "",
            "TipoDeVenta": "Interna",
            "TipoDePago": tipo_de_pago,
            "Moneda": self.currency_id.name,
        }

        # --- NC/ND: affected invoice fields ---
        if tipo_doc in ('02', '03'):
            affected = self._get_hka_affected_invoice()
            if affected:
                id_doc.update({
                    "TipoTransaccion": "02",
                    "SerieFacturaAfectada": "",
                    "NumeroFacturaAfectada": affected.name or '',
                    "FechaFacturaAfectada": datetime.strptime(
                        str(affected.invoice_date), '%Y-%m-%d'
                    ).strftime('%d/%m/%Y') if affected.invoice_date else '',
                    "MontoFacturaAfectada": fmt(affected.amount_total),
                    "ComentarioFacturaAfectada": (self.ref or self.narration or '')[:255],
                })

        # --- Comprador ---
        comprador = {
            "TipoIdentificacion": partner.get_partner_id_type(),
            "NumeroIdentificacion": partner_fiscal_id,
            "RazonSocial": (partner.name or '')[:100],
            "Direccion": buyer_address,
            "Pais": partner.country_id.code or 'VE',
        }
        if partner.phone:
            comprador["Telefono"] = [partner.phone]
        if partner.email:
            comprador["Correo"] = [partner.email]

        # --- Totales ---
        subtotal = total_taxed + total_exempt
        total_con_iva = subtotal + total_iva
        total_a_pagar = self.amount_total

        # --- IGTF (Catálogo 10) ---
        # No es un impuesto de Odoo: el monto proviene de
        # `amount_igtf_calculated` (account_dual_currency) y se suma al total
        # a pagar. La alícuota se toma del porcentaje configurado en la compañía.
        # `montoTotalConIVA` NO incluye IGTF (ver referencia HKA).
        igtf_company, igtf_document, igtf_base_document = self._get_hka_igtf_amounts()
        igtf_alicuota = self.company_id.igtf_divisa_porcentage or 3.0
        if igtf_company > 0:
            item_tax.append({
                "codigoTotalImp": "IGTF",
                "alicuotaImp": fmt(igtf_alicuota),
                "baseImponibleImp": fmt(igtf_base_document),
                "valorTotalImp": fmt(igtf_document),
            })
            total_a_pagar = self.amount_total + igtf_document

        # Determinar monedas y tasas según el caso
        secondary_currency = self.company_id.currency_id_dif

        if same_currency:
            # Factura en moneda de la compañía:
            #   totales     → en moneda de la compañía (valores originales)
            #   otra moneda → convertidos a moneda secundaria de la compañía
            primary_currency = self.company_currency_id
            otra_currency = secondary_currency if secondary_currency and secondary_currency != primary_currency else primary_currency

            if otra_currency != primary_currency:
                otra_rate = primary_currency._get_conversion_rate(
                    primary_currency, otra_currency,
                    self.company_id, self.date or fields.Date.today()
                )
            else:
                otra_rate = 1.0

            # Totales: valores originales en moneda de la compañía
            totales_amounts = {
                "montoGravadoTotal": total_taxed,
                "montoExentoTotal": total_exempt,
                "subtotal": subtotal,
                "totalAPagar": total_a_pagar,
                "totalIVA": total_iva,
                "montoTotalConIVA": total_con_iva,
            }
            totales_currency = primary_currency
            totales_tipo_cambio = self.tax_today
            items_rate = 1.0

            # Otra moneda: convertidos a moneda secundaria
            otra_amounts = {k: v * otra_rate for k, v in totales_amounts.items()}
            otra_currency_name = otra_currency.name
            otra_tipo_cambio = self.tax_today

            # Impuestos: totales originales, otra moneda convertidos
            totales_item_tax = item_tax
            otra_item_tax = []
            for it in item_tax:
                otra_item_tax.append({
                    "codigoTotalImp": it["codigoTotalImp"],
                    "alicuotaImp": it["alicuotaImp"],
                    "baseImponibleImp": fmt(float(it["baseImponibleImp"]) * otra_rate),
                    "valorTotalImp": fmt(float(it["valorTotalImp"]) * otra_rate),
                })
        else:
            # Factura en moneda distinta a la de la compañía:
            #   totales     → convertidos a moneda de la compañía
            #   otra moneda → valores originales en moneda de la factura
            rate = conversion_rate
            primary_currency = self.company_currency_id
            otra_currency = self.currency_id

            # Totales: convertidos a moneda de la compañía
            totales_amounts = {
                "montoGravadoTotal": total_taxed * rate,
                "montoExentoTotal": total_exempt * rate,
                "subtotal": subtotal * rate,
                "totalAPagar": total_a_pagar * rate,
                "totalIVA": total_iva * rate,
                "montoTotalConIVA": total_con_iva * rate,
            }
            totales_currency = primary_currency
            totales_tipo_cambio = self.tax_today
            # Los precios de los items se envían en la moneda de la factura
            # (documento), no en la de la compañía. `Totales` y
            # `totalesOtraMoneda` se mantienen tal cual (primario en moneda de
            # la compañía, otra moneda en moneda de la factura).
            items_rate = 1.0

            # Otra moneda: valores originales en moneda de la factura
            otra_amounts = {
                "montoGravadoTotal": total_taxed,
                "montoExentoTotal": total_exempt,
                "subtotal": subtotal,
                "totalAPagar": total_a_pagar,
                "totalIVA": total_iva,
                "montoTotalConIVA": total_con_iva,
            }
            otra_currency_name = otra_currency.name
            otra_tipo_cambio = self.tax_today

            # Impuestos: totales convertidos, otra moneda originales
            totales_item_tax = []
            for it in item_tax:
                totales_item_tax.append({
                    "codigoTotalImp": it["codigoTotalImp"],
                    "alicuotaImp": it["alicuotaImp"],
                    "baseImponibleImp": fmt(float(it["baseImponibleImp"]) * rate),
                    "valorTotalImp": fmt(float(it["valorTotalImp"]) * rate),
                })
            otra_item_tax = item_tax

        # --- Formas de pago ---
        # La API exige al menos una forma de pago y que la suma de sus montos
        # (en moneda de la compañía) coincida con `totalAPagar`. Los pagos
        # conciliados se listan tal cual; además se agregan las retenciones
        # (IVA/ISLR), el IGTF y, si el cliente aún adeuda, el "saldo pendiente".
        formas_pago = self._get_hka_payment_forms()

        ret_iva, ret_islr = self._get_hka_retention_amounts()
        retention_tipo_cambio = "1.0000" if not same_currency else ""
        if ret_iva > 0:
            formas_pago.append({
                "descripcion": "Retencion de IVA",
                "fecha": fecha_emision,
                "forma": "99",
                "monto": fmt(ret_iva),
                "moneda": self.company_currency_id.name,
                "tipoCambio": retention_tipo_cambio,
            })
        if ret_islr > 0:
            formas_pago.append({
                "descripcion": "Retencion de ISLR",
                "fecha": fecha_emision,
                "forma": "99",
                "monto": fmt(ret_islr),
                "moneda": self.company_currency_id.name,
                "tipoCambio": retention_tipo_cambio,
            })

        if igtf_company > 0:
            formas_pago.append({
                "descripcion": "IGTF",
                "fecha": fecha_emision,
                "forma": "99",
                "monto": fmt(igtf_company),
                "moneda": self.company_currency_id.name,
                "tipoCambio": retention_tipo_cambio,
            })

        # Saldo pendiente: lo que el cliente aún adeuda, descontando pagos y
        # retenciones. Se calcula sobre montos exactos en moneda de la compañía.
        total_base_compania = float(totales_amounts["montoTotalConIVA"])
        pagado_compania = self._get_hka_paid_company_amount()
        saldo_pendiente = total_base_compania - pagado_compania - ret_iva - ret_islr
        if not formas_pago or saldo_pendiente > 0.005:
            formas_pago.append({
                "descripcion": "saldo pendiente",
                "fecha": fecha_emision,
                "forma": "99",
                "monto": fmt(saldo_pendiente),
                "moneda": self.company_currency_id.name,
                "tipoCambio": retention_tipo_cambio,
            })

        nro_items = str(len(self.invoice_line_ids.filtered(lambda l: l.display_type == 'product')))

        totales = {
            "nroItems": str(len(self.invoice_line_ids.filtered(lambda l: l.display_type == 'product'))),
            "montoGravadoTotal": fmt(totales_amounts["montoGravadoTotal"]),
            "montoExentoTotal": fmt(totales_amounts["montoExentoTotal"]),
            "subtotal": fmt(totales_amounts["subtotal"]),
            "totalAPagar": fmt(totales_amounts["totalAPagar"]),
            "TotalIVA": fmt(totales_amounts["totalIVA"]),
            "montoTotalConIVA": fmt(totales_amounts["montoTotalConIVA"]),
            "impuestosSubtotal": totales_item_tax,
            "formasPago": formas_pago,
        }

        # --- Vendedor (5.1.1.2) ---
        vendedor = {
            "Nombre": (self.user_id.name or '')[:255],
        }

        payload = {
            "documentoElectronico": {
                "Encabezado": {
                    "IdentificacionDocumento": id_doc,
                    "Vendedor": vendedor,
                    "Comprador": comprador,
                    "Totales": totales,
                },
                "DetallesItems": [],
            }
        }

        # --- TotalesOtraMoneda ---
        payload['documentoElectronico']['Encabezado']['totalesOtraMoneda'] = {
            "moneda": otra_currency_name,
            "tipoCambio": fmt_rate(otra_tipo_cambio),
            "montoGravadoTotal": fmt(otra_amounts["montoGravadoTotal"]),
            "montoExentoTotal": fmt(otra_amounts["montoExentoTotal"]),
            "subtotal": fmt(otra_amounts["subtotal"]),
            "totalAPagar": fmt(otra_amounts["totalAPagar"]),
            "totalIVA": fmt(otra_amounts["totalIVA"]),
            "montoTotalConIVA": fmt(otra_amounts["montoTotalConIVA"]),
            "totalDescuento": "0.00",
            "impuestosSubtotal": otra_item_tax,
        }

        # --- DetallesItems ---
        # Odoo 19: product.type = 'service' | 'consu' | 'combo'
        line_number = 0
        for line in self.invoice_line_ids.filtered(lambda l: l.display_type == 'product'):
            line_number += 1
            tax_indicator = "E"
            tax_amount_pct = 0.0
            for tax in line.tax_ids:
                if tax.amount == 16:
                    tax_indicator = "G"
                elif tax.amount == 31:
                    tax_indicator = "A"
                elif tax.amount == 8:
                    tax_indicator = "R"
                elif tax.amount == 0:
                    tax_indicator = "E"
                tax_amount_pct = tax.amount

            precio_unitario = (line.price_subtotal / line.quantity if line.quantity else 0.0) * items_rate
            precio_item = line.price_subtotal * items_rate
            valor_iva = (line.price_total - line.price_subtotal) * items_rate
            valor_total_item = line.price_total * items_rate

            lot_names = self._get_hka_line_lot_names(line)

            item = {
                "numeroLinea": str(line_number),
                "indicadorBienoServicio": "2" if line.product_id.type == 'service' else "1",
                "descripcion": (line.product_id.name or line.name or 'Producto')[:255],
                "codigoPLU": (line.product_id.default_code or line.product_id.barcode or ''),
                "cantidad": fmt(line.quantity),
                "unidadMedida": "NIU",
                "precioUnitario": fmt_rate(precio_unitario),
                "precioItem": fmt(precio_item),
                "codigoImpuesto": tax_indicator,
                "tasaIVA": fmt(tax_amount_pct),
                "valorIVA": fmt(valor_iva),
                "valorTotalItem": fmt(valor_total_item),
            }
            if lot_names:
                item["InfoAdicionalItem"] = [
                    {"campo": "Lote", "valor": ",".join(lot_names)},
                ]
            payload['documentoElectronico']['DetallesItems'].append(item)

        # --- InfoAdicional (5.1.4) ---
        info_adicional = [
            {"campo": "ref", "valor": (partner.ref or '')},
        ]
        # TotalFacturado: en facturas (01) y notas de débito (03), y solo si el
        # campo `total_invoice_quantity` existe en account.move.
        if tipo_doc in ('01', '03') and 'total_invoice_quantity' in self._fields:
            info_adicional.append({
                "campo": "TotalFacturado",
                "valor": str(self.total_invoice_quantity or ''),
            })
        payload['documentoElectronico']['InfoAdicional'] = info_adicional

        return payload

    # -----------------------------------------------------------------------
    # Main actions
    # -----------------------------------------------------------------------

    def issue_digital_invoice(self):
        """Emit a digital invoice/credit note/debit note via HKA API."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.is_digital_invoice:
                raise UserError(_("Este documento no está configurado para facturación digital."))
            if doc.nro_ctrl:
                raise UserError(_(
                    "Este documento ya fue emitido digitalmente. Número de control: %s"
                ) % doc.nro_ctrl)
            if doc.state != 'posted':
                raise UserError(_("Solo se pueden emitir documentos en estado 'Publicado'."))

            doc._validate_hka_document()
            payload = doc._build_hka_payload()
            result = hka.emit_document(payload, doc.company_id)

            resultado = result.get('resultado', {})
            doc.write({
                'nro_ctrl': resultado.get('numeroControl', ''),
                'hka_assigned_date': resultado.get('fechaAsignacion', ''),
                'url_query': resultado.get('urlConsulta', ''),
                'hka_status': 'sent',
            })
            _logger.info("HKA emitido: %s -> control: %s", doc.name, doc.nro_ctrl)

    def void_digital_invoice(self):
        """Void a digital document in HKA and then cancel it in Odoo."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.is_digital_invoice:
                raise UserError(_("Este documento no es una factura digital."))
            if not doc.nro_ctrl:
                raise UserError(_("Este documento no tiene número de control asignado."))
            if doc.hka_status == 'voided':
                raise UserError(_("Este documento ya fue anulado."))

            now = datetime.now()
            payload = {
                "serie": "",
                "tipoDocumento": doc._get_hka_document_type(),
                "numeroDocumento": doc.name,
                "motivoAnulacion": doc.hka_void_reason or "Anulación solicitada",
                "fechaAnulacion": now.strftime('%d/%m/%Y'),
                "horaAnulacion": now.strftime('%I:%M:%S %p').lower(),
            }
            hka.void_document(payload, doc.company_id)

            doc.write({'hka_status': 'voided'})
            _logger.info("HKA anulado: %s", doc.name)

            doc.button_draft()
            doc.button_cancel()
            _logger.info("Documento cancelado en Odoo: %s", doc.name)

    def download_digital_pdf(self):
        """Download the PDF of a digital document from HKA."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.is_digital_invoice:
                raise UserError(_("Este documento no es una factura digital."))
            if not doc.nro_ctrl:
                raise UserError(_("Emita el documento primero para obtener el PDF."))

            payload = {
                "serie": "",
                "tipoDocumento": doc._get_hka_document_type(),
                "numeroDocumento": doc.name,
            }
            result = hka.download_document_pdf(payload, doc.company_id)
            codigo = str(result.get('codigo', ''))

            if codigo == '200':
                pdf_data = result.get('archivo', '')
                if pdf_data:
                    doc.write({
                        'pdf_invoice': pdf_data if isinstance(pdf_data, str) else base64.b64encode(pdf_data),
                        'pdf_invoice_name': 'factura_%s.pdf' % doc.name.replace('/', '_'),
                    })
                else:
                    raise UserError(_("HKA no devolvió contenido PDF."))
            else:
                raise UserError(_(
                    "Error al descargar PDF HKA (%s): %s"
                ) % (codigo, result.get('mensaje', '')))

    def check_hka_status(self):
        """Check the status of a digital document in HKA."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.is_digital_invoice:
                raise UserError(_("Este documento no es una factura digital."))

            payload = {
                "serie": "",
                "tipoDocumento": doc._get_hka_document_type(),
                "numeroDocumento": doc.name,
            }
            result = hka.get_document_status(payload, doc.company_id)
            mensaje = result.get('mensaje', '')
            resultado = result.get('estado', {})

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Estado del Documento HKA'),
                    'message': _('Estado: %s\nDetalle: %s') % (mensaje, str(resultado)),
                    'type': 'info',
                    'sticky': True,
                },
            }

    def open_hka_url(self):
        """Open the HKA consultation URL in a new browser tab."""
        self.ensure_one()
        if not self.url_query:
            raise UserError(_("Este documento no tiene URL de consulta HKA."))
        return {
            'type': 'ir.actions.act_url',
            'url': self.url_query,
            'target': 'new',
        }
