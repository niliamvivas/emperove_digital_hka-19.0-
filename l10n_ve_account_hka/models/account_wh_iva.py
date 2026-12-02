
from odoo import models, fields, _
from odoo.exceptions import UserError
from datetime import datetime
import base64
import logging

_logger = logging.getLogger(__name__)


def _fmt(amount):
    return "%.2f" % (amount or 0.0)


def _date_fmt(date_val):
    """Convert a date field to DD/MM/YYYY string."""
    if not date_val:
        return ''
    return datetime.strptime(str(date_val), '%Y-%m-%d').strftime('%d/%m/%Y')


def _get_retained_doc_type(invoice):
    """Return the HKA document type of the retained invoice.
    01=Factura, 02=NC, 03=ND
    """
    if invoice.move_type in ('out_refund', 'in_refund'):
        return '02'
    # Debit note: same move_type as invoice but with debit_origin_id
    if hasattr(invoice, 'debit_origin_id') and invoice.debit_origin_id:
        return '03'
    return '01'


class AccountWhIva(models.Model):
    _inherit = 'account.wh.iva'

    hka_retention_sent = fields.Boolean(
        string='Retención IVA enviada a HKA', default=False, copy=False)

    # --- HKA document tracking fields ---
    nro_ctrl = fields.Char(string='N° Control HKA', copy=False)
    hka_assigned_date = fields.Char(string='Fecha de Asignación HKA', copy=False)
    url_query = fields.Char(string='URL de Consulta HKA', copy=False)
    hka_status = fields.Selection([
        ('not_sent', 'No enviado'),
        ('sent', 'Enviado'),
        ('voided', 'Anulado'),
    ], string='Estado HKA', default='not_sent', copy=False, tracking=True)
    hka_void_reason = fields.Char(string='Motivo de Anulación', copy=False)
    pdf_invoice = fields.Binary(string='PDF Documento Digital', copy=False)
    pdf_invoice_name = fields.Char(string='Nombre PDF', default='documento_hka.pdf', copy=False)

    def confirm_check(self):
        """Override to send IVA retention to HKA after confirm_check succeeds."""
        res = super(AccountWhIva, self).confirm_check()
        if res:
            self._send_hka_iva_retention()
        return res

    def confirm_check_without_hka(self):
        """Confirmar la retención de IVA sin enviarla a la API de HKA.

        Ejecuta la confirmación original (l10n_ve_full) omitiendo el envío
        automático a HKA que realiza `confirm_check`. Solo procesa registros
        en estado borrador.
        """
        for retention in self:
            if retention.state == 'draft':
                super(AccountWhIva, retention).confirm_check()
        return True

    # ------------------------------------------------------------------
    # Dispatcher: sales vs purchases
    # ------------------------------------------------------------------

    def _send_hka_iva_retention(self):
        """Route IVA retention to the correct HKA endpoint.

        - Sales  (out_*): /api/AplicarRetencion  (notify HKA that our
          customer retained IVA on our digital invoice)
        - Purchases (in_*): /api/emision with TipoDocumento=05
          (emit the IVA retention voucher as a digital document)
        """
        self.ensure_one()
        if self.type in ('out_invoice', 'out_refund', 'out_debit'):
            self._send_hka_iva_sale()
        elif self.type in ('in_invoice', 'in_refund', 'in_debit'):
            self._send_hka_iva_purchase()

    # ------------------------------------------------------------------
    # Sales: /api/AplicarRetencion
    # ------------------------------------------------------------------

    def _send_hka_iva_sale(self):
        """Send IVA retention on SALES to HKA via /api/AplicarRetencion.

        Only for invoices that were emitted digitally (have nro_ctrl).
        tipoDocumento: 01 for invoice, 03 for debit note.
        """
        hka = self.env['hka.service']
        has_digital = False

        for line in self.wh_lines:
            invoice = line.invoice_id
            if not invoice or not invoice.is_digital_invoice or not invoice.nro_ctrl:
                continue

            has_digital = True
            total_base = sum(tl.base for tl in line.tax_line)
            total_iva = sum(tl.amount for tl in line.tax_line)
            total_retenido = sum(tl.amount_ret for tl in line.tax_line)

            payload = {
                "serie": "",
                "tipoDocumento": _get_retained_doc_type(invoice),
                "numeroDocumento": invoice.name,
                "numeroControl": invoice.nro_ctrl,
                "totalRetencion": {
                    "totalBaseImponible": _fmt(total_base),
                    "numeroCompRetencion": self.number or self.name or '',
                    "fechaEmisionCR": _date_fmt(self.date_ret or fields.Date.today()),
                    "totalIVA": _fmt(total_iva),
                    "totalRetenido": _fmt(total_retenido),
                },
            }

            try:
                hka.apply_retention(payload, invoice.company_id)
                _logger.info("HKA AplicarRetencion IVA venta: %s", invoice.name)
            except UserError:
                raise

        if has_digital:
            self.write({
                'hka_retention_sent': True,
                'hka_status': 'sent',
            })

    # ------------------------------------------------------------------
    # Purchases: /api/emision  TipoDocumento=05
    # ------------------------------------------------------------------

    def _send_hka_iva_purchase(self):
        """Emit IVA retention voucher for PURCHASES via /api/emision (tipo 05)."""
        hka = self.env['hka.service']
        company = self.env.company

        # Check HKA is configured
        try:
            hka._get_hka_config(company)
        except UserError:
            return  # HKA not configured, skip silently

        # Aggregate totals across all lines
        total_base = 0.0
        total_iva = 0.0
        total_retenido = 0.0
        detalles = []
        line_num = 0

        for line in self.wh_lines:
            invoice = line.invoice_id
            if not invoice:
                continue

            # Separar base gravada (alícuota > 0) de la exenta (alícuota = 0).
            line_base = sum(
                tl.base for tl in line.tax_line if (tl.alicuota or 0.0) > 0.0)
            line_exento = sum(
                tl.base for tl in line.tax_line if (tl.alicuota or 0.0) == 0.0)
            line_iva = sum(tl.amount for tl in line.tax_line)
            line_retenido = sum(tl.amount_ret for tl in line.tax_line)
            # Alicuota: use first non-zero alicuota from tax lines
            alicuota = 0.0
            for tl in line.tax_line:
                if tl.alicuota:
                    alicuota = tl.alicuota
                    break

            total_base += line_base
            total_iva += line_iva
            total_retenido += line_retenido
            line_num += 1

            # Monto total del documento = exento + base imponible + IVA.
            monto_total = line_exento + line_base + line_iva
            percibido = monto_total - line_retenido
            wh_rate = (line.wh_iva_rate or 75.0) / 100.0

            detalles.append({
                "NumeroLinea": str(line_num),
                "FechaDocumento": _date_fmt(invoice.invoice_date or invoice.date),
                "SerieDocumento": None,
                "TipoDocumento": _get_retained_doc_type(invoice),
                "NumeroDocumento": invoice.supplier_invoice_number or invoice.name or '',
                "NumeroControl": invoice.nro_ctrl or '',
                "MontoTotal": _fmt(monto_total),
                "MontoExento": _fmt(line_exento),
                "BaseImponible": _fmt(line_base),
                "Porcentaje": _fmt(alicuota / 100.0) if alicuota else "0.16",
                "PorcentajeRetencion": _fmt(wh_rate),
                "Sustraendo": "0.00",
                "MontoIVA": _fmt(line_iva),
                "Retenido": _fmt(line_retenido),
                "Percibido": _fmt(percibido),
                "Moneda": invoice.currency_id.name or 'VES',
                "InfoAdicionalItem": [],
            })

        if not detalles:
            return

        # Build SujetoRetenido from the partner (supplier)
        partner = self.partner_id
        fiscal_id = ''
        if partner.company_type == 'company':
            fiscal_id = (partner.rif or '').strip()
            if fiscal_id and fiscal_id[0].isalpha():
                fiscal_id = fiscal_id[1:]
        else:
            fiscal_id = (partner.identification_id or '').strip()

        now = datetime.now()
        payload = {
            "documentoElectronico": {
                "Encabezado": {
                    "IdentificacionDocumento": {
                        "TipoDocumento": "05",
                        "NumeroDocumento": self.number or self.name or '',
                        "FechaEmision": _date_fmt(self.date_ret or fields.Date.today()),
                        "HoraEmision": now.strftime('%I:%M:%S %p').lower(),
                        "Anulado": False,
                        "Serie": "",
                        "TipoDeVenta": "INTERNA",
                        "Moneda": company.currency_id.name or 'VES',
                    },
                    "SujetoRetenido": {
                        "TipoIdentificacion": partner.get_partner_id_type(),
                        "NumeroIdentificacion": fiscal_id,
                        "RazonSocial": (partner.name or '')[:100],
                        "Direccion": partner._get_hka_address()[:255],
                        "Pais": partner.country_id.code or 'VE',
                        "Notificar": "Si" if partner.email else "No",
                        "Telefono": [partner.phone] if partner.phone else None,
                        "Correo": [partner.email] if partner.email else None,
                    },
                    "TotalesRetencion": {
                        "TotalBaseImponible": _fmt(total_base),
                        "NumeroCompRetencion": self.number or self.name or '',
                        "FechaEmisionCR": _date_fmt(self.date_ret or fields.Date.today()),
                        "TotalIVA": _fmt(total_iva),
                        "TotalRetenido": _fmt(total_retenido),
                        "EsNegativo": None,
                    },
                },
                "DetallesRetencion": detalles,
            }
        }

        result = hka.emit_document(payload, company)
        resultado = result.get('resultado', {})
        _logger.info(
            "HKA emisión retención IVA compra: %s -> control: %s",
            self.name, resultado.get('numeroControl', '')
        )
        self.write({
            'hka_retention_sent': True,
            'nro_ctrl': resultado.get('numeroControl', ''),
            'hka_assigned_date': resultado.get('fechaAsignacion', ''),
            'url_query': resultado.get('urlConsulta', ''),
            'hka_status': 'sent',
        })

    # ------------------------------------------------------------------
    # HKA actions: check status & download PDF
    # ------------------------------------------------------------------

    def _get_hka_document_type_wh(self):
        """Return HKA document type for this retention.
        05 = IVA Retention
        """
        self.ensure_one()
        return '05'

    def check_hka_status(self):
        """Check the status of this digital document in HKA."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.nro_ctrl:
                raise UserError(_(
                    "Este documento no tiene número de control asignado. "
                    "Debe emitirlo digitalmente primero."
                ))

            payload = {
                "serie": "",
                "tipoDocumento": doc._get_hka_document_type_wh(),
                "numeroDocumento": doc.number or doc.name or '',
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

    def download_digital_pdf(self):
        """Download the PDF of this digital document from HKA."""
        hka = self.env['hka.service']
        for doc in self:
            if not doc.nro_ctrl:
                raise UserError(_(
                    "Este documento no tiene número de control asignado. "
                    "Emítalo digitalmente primero para obtener el PDF."
                ))

            payload = {
                "serie": "",
                "tipoDocumento": doc._get_hka_document_type_wh(),
                "numeroDocumento": doc.number or doc.name or '',
            }
            result = hka.download_document_pdf(payload, doc.company_id)
            codigo = str(result.get('codigo', ''))

            if codigo == '200':
                pdf_data = result.get('archivo', '')
                if pdf_data:
                    doc.write({
                        'pdf_invoice': pdf_data if isinstance(pdf_data, str) else base64.b64encode(pdf_data),
                        'pdf_invoice_name': 'retencion_iva_%s.pdf' % (doc.name or doc.number or '').replace('/', '_'),
                    })
                else:
                    raise UserError(_("HKA no devolvió contenido PDF."))
            else:
                raise UserError(_(
                    "Error al descargar PDF HKA (%s): %s"
                ) % (codigo, result.get('mensaje', '')))
