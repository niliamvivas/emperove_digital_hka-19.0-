
from odoo import models, fields, _
from odoo.exceptions import UserError
from datetime import datetime
import base64
import logging

_logger = logging.getLogger(__name__)


def _fmt(amount):
    return "%.2f" % (amount or 0.0)


def _date_fmt(date_val):
    if not date_val:
        return ''
    return datetime.strptime(str(date_val), '%Y-%m-%d').strftime('%d/%m/%Y')


def _get_retained_doc_type(invoice):
    """01=Factura, 02=NC, 03=ND."""
    if invoice.move_type in ('out_refund', 'in_refund'):
        return '02'
    if hasattr(invoice, 'debit_origin_id') and invoice.debit_origin_id:
        return '03'
    return '01'


class AccountWhIslrDoc(models.Model):
    _inherit = 'account.wh.islr.doc'

    hka_retention_sent = fields.Boolean(
        string='Retención ISLR enviada a HKA', default=False, copy=False)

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

    def action_done(self):
        """Override to send ISLR purchase retention to HKA after processing."""
        res = super(AccountWhIslrDoc, self).action_done()
        for retention in self:
            retention._send_hka_islr_retention()
        return res

    def action_done_without_hka(self):
        """Finalizar la retención de ISLR sin enviarla a HKA.

        Reproduce el flujo original (l10n_ve_full): confirma si está en
        borrador y luego la marca como realizada, omitiendo el envío
        automático a HKA que realiza `action_done`.
        """
        for retention in self:
            if retention.state == 'draft':
                retention.action_confirm()
            if retention.state == 'confirmed':
                super(AccountWhIslrDoc, retention).action_done()
        return True

    def _send_hka_islr_retention(self):
        """Emit ISLR retention voucher for PURCHASES via /api/emision (tipo 06).

        ISLR retentions on sales are NOT sent to HKA.
        """
        self.ensure_one()

        # Only purchases
        if self.type not in ('in_invoice', 'in_refund'):
            return

        hka = self.env['hka.service']
        company = self.env.company

        try:
            hka._get_hka_config(company)
        except UserError:
            return  # HKA not configured

        # Collect lines and totals
        # invoice_ids -> account.wh.islr.doc.invoices
        # each has iwdl_ids -> account.wh.islr.doc.line (concepts)
        total_base = 0.0
        total_islr = 0.0
        detalles = []
        line_num = 0

        for inv_line in self.invoice_ids:
            invoice = inv_line.invoice_id
            if not invoice:
                continue

            # Get the concept lines for this invoice
            doc_lines = self.env['account.wh.islr.doc.line'].search([
                ('islr_wh_doc_id', '=', self.id),
                ('invoice_id', '=', invoice.id),
            ])

            for dl in doc_lines:
                line_num += 1
                base = dl.base_amount or 0.0
                retenido = dl.amount or 0.0
                subtract = dl.subtract or 0.0
                retencion_pct = (dl.retencion_islr or 0.0) / 100.0
                # `base_amount` y `amount` están en moneda de la compañía (VES);
                # convertir el total de la factura a esa misma moneda para que
                # `percibido` (monto_total - retenido) sea consistente.
                monto_total = invoice.currency_id._convert(
                    invoice.amount_total, invoice.company_currency_id,
                    invoice.company_id, invoice.date or fields.Date.today())
                percibido = monto_total - retenido

                # CodigoConcepto: search in account.wh.islr.rates
                # for the rate that matches this concept and retention %
                concept_code = ''
                if dl.concept_id and dl.concept_id.rate_ids:
                    for rate in dl.concept_id.rate_ids:
                        if rate.wh_perc == dl.retencion_islr:
                            concept_code = rate.code or ''
                            break
                    # Fallback: use first rate's code if no exact match
                    if not concept_code:
                        concept_code = dl.concept_id.rate_ids[0].code or ''

                total_base += base
                total_islr += retenido

                detalles.append({
                    "NumeroLinea": str(line_num).zfill(3),
                    "FechaDocumento": _date_fmt(invoice.invoice_date or invoice.date),
                    "SerieDocumento": None,
                    "TipoDocumento": _get_retained_doc_type(invoice),
                    "NumeroDocumento": invoice.supplier_invoice_number or invoice.name or '',
                    "NumeroControl": invoice.nro_ctrl or '',
                    "MontoTotal": _fmt(monto_total),
                    "MontoExento": None,
                    "BaseImponible": _fmt(base),
                    "Porcentaje": _fmt(retencion_pct),
                    "PorcentajeRetencion": _fmt(retencion_pct),
                    "Sustraendo": _fmt(subtract),
                    "Retenido": _fmt(retenido),
                    "Percibido": _fmt(percibido),
                    "CodigoConcepto": concept_code,
                    "Moneda": invoice.company_currency_id.name or 'VES',
                    "InfoAdicionalItem": None,
                })

        if not detalles:
            return

        # SujetoRetenido: the supplier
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
                        "TipoDocumento": "06",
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
                        "TotalISRL": _fmt(total_islr),
                        "TipoComprobante": "1",
                        "EsNegativo": None,
                    },
                },
                "DetallesRetencion": detalles,
            }
        }
        _logger.info("HKA emisión retención ISLR compra: %s", payload)

        result = hka.emit_document(payload, company)
        resultado = result.get('resultado', {})
        _logger.info(
            "HKA emisión retención ISLR compra: %s -> control: %s",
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
        06 = ISLR Retention
        """
        self.ensure_one()
        return '06'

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
                        'pdf_invoice_name': 'retencion_islr_%s.pdf' % (doc.name or doc.number or '').replace('/', '_'),
                    })
                else:
                    raise UserError(_("HKA no devolvió contenido PDF."))
            else:
                raise UserError(_(
                    "Error al descargar PDF HKA (%s): %s"
                ) % (codigo, result.get('mensaje', '')))
