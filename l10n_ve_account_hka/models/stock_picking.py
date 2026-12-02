from odoo import api, models, fields, _
from odoo.exceptions import UserError
from datetime import datetime
import base64
import logging

_logger = logging.getLogger(__name__)


def fmt(amount):
    """Format amount to string with 2 decimal places."""
    return "%.2f" % (amount or 0.0)


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    # -----------------------------------------------------------------------
    # HKA Guía de Despacho fields
    # -----------------------------------------------------------------------

    pdf_invoice = fields.Binary(string='PDF Guía de Despacho', copy=False)
    pdf_invoice_name = fields.Char(string='Nombre PDF', default='guia_despacho.pdf', copy=False)
    hka_assigned_date = fields.Char(string='Fecha de Asignación HKA', copy=False)
    url_query = fields.Char(string='URL de Consulta HKA', copy=False)
    hka_status = fields.Selection([
        ('not_sent', 'No enviado'),
        ('sent', 'Enviado'),
        ('voided', 'Anulado'),
    ], string='Estado HKA', default='not_sent', copy=False, tracking=True)
    hka_void_reason = fields.Char(string='Motivo de Anulación', copy=False)

    # nro_ctrl ya existe en l10n_ve_full (Número de Control); se reutiliza.

    # -----------------------------------------------------------------------
    # Guía de Despacho (sección 5.1.5 / Catálogos 14-17)
    # -----------------------------------------------------------------------

    es_guia_despacho = fields.Boolean(
        string='Es Guía de Despacho',
        default=True,
        help="Si está activo el documento se emite como Guía de Despacho (1); "
             "si no, como Nota de Entrega (0).",
    )
    motivo_traslado = fields.Selection([
        ('Reparación o perfeccionamiento', 'Reparación o perfeccionamiento'),
        ('Traslado de depósito, almacenes o bodegas propio', 'Traslado de depósito, almacenes o bodegas propio'),
        ('Almacenes, depósitos o bodegas de otros', 'Almacenes, depósitos o bodegas de otros'),
        ('Tránsito aduanero', 'Tránsito aduanero'),
        ('Otras causas (especifique)', 'Otras causas (especifique)'),
    ], string='Motivo de Traslado')  # Catálogo 14
    descripcion_servicio = fields.Char(string='Descripción del Servicio')
    tipo_producto = fields.Selection([
        ('Alcohol', 'Alcohol'),
        ('Cigarrillos', 'Cigarrillos'),
    ], string='Tipo de Producto')  # Catálogo 15
    origen_producto = fields.Selection([
        ('Nacional', 'Nacional'),
        ('Importado', 'Importado'),
        ('Nacional e Importado', 'Nacional e Importado'),
    ], string='Origen del Producto')  # Catálogo 16
    destino_producto = fields.Selection([
        ('Tierra Firme', 'Tierra Firme'),
        ('Régimen Especial', 'Régimen Especial'),
    ], string='Destino del Producto')  # Catálogo 17
    peso_volumen_total = fields.Char(
        string='Peso/Volumen Total',
        compute='_compute_peso_volumen_total',
        readonly=True,
        help="Peso total calculado a partir de la suma de los pesos de los productos despachados.",
    )
    total_quantity = fields.Float(
        string='Cantidad Total a Despachar',
        compute='_compute_total_quantity',
        help="Suma de las cantidades despachadas en el albarán.",
    )

    @api.depends(
        'move_line_ids',
        'move_line_ids.product_id',
        'move_line_ids.quantity',
    )
    def _compute_peso_volumen_total(self):
        for picking in self:
            total = sum(
                (line.product_id.weight or 0.0) * line.quantity
                for line in picking.move_line_ids
                if line.product_id
            )
            picking.peso_volumen_total = '%s kg' % fmt(total)

    @api.depends(
        'move_line_ids',
        'move_line_ids.quantity',
    )
    def _compute_total_quantity(self):
        for picking in self:
            picking.total_quantity = sum(
                line.quantity
                for line in picking.move_line_ids
            )

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    def _get_hka_guia_lines(self):
        """Return the move lines to include in the dispatch guide.

        Only lines with a positive (reserved or done) quantity are dispatched.
        """
        self.ensure_one()
        return self.move_line_ids.filtered(
            lambda l: l.quantity > 0
        )

    def _get_hka_line_lot_names(self, line):
        """Return the lot names of a dispatch-guide move line."""
        names = []
        if line.lot_id:
            names.append(line.lot_id.name)
        elif line.lot_name:
            names.append(line.lot_name)
        return [n for n in names if n]

    def _build_hka_guia_despacho(self):
        """Build the GuiaDespacho node for the dispatch-guide payload."""
        self.ensure_one()
        guia = {
            "esGuiaDespacho": "1" if self.es_guia_despacho else "0",
        }
        if self.motivo_traslado:
            guia["motivoTraslado"] = self.motivo_traslado
        if self.descripcion_servicio:
            guia["descripcionServicio"] = self.descripcion_servicio
        if self.tipo_producto:
            guia["tipoProducto"] = self.tipo_producto
        if self.origen_producto:
            guia["origenProducto"] = self.origen_producto
        if self.destino_producto:
            guia["destinoProducto"] = self.destino_producto
        if self.peso_volumen_total:
            guia["PesoOVolumenTotal"] = self.peso_volumen_total
        return guia

    # -----------------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------------

    def _validate_hka_guia_despacho(self):
        """Validate stock.picking fields before sending the HKA dispatch guide."""
        self.ensure_one()
        errors = []

        partner = self.partner_id
        if not partner:
            errors.append(_("El albarán no tiene un cliente/contacto asignado."))
        else:
            id_type = partner.get_partner_id_type()
            if not id_type or id_type not in ('V', 'J', 'E', 'P', 'G', 'C'):
                errors.append(_(
                    "El tipo de identificación del contacto '%s' no es válido. "
                    "Valores permitidos: V, J, E, P, G, C."
                ) % partner.display_name)

            if partner.company_type == 'company':
                fiscal_id = (partner.rif or '').strip()
                if len(fiscal_id) <= 1:
                    errors.append(_(
                        "El contacto '%s' no tiene RIF válido configurado."
                    ) % partner.display_name)
            else:
                fiscal_id = (partner.identification_id or '').strip()
                if not fiscal_id:
                    errors.append(_(
                        "El contacto '%s' no tiene documento de identidad configurado."
                    ) % partner.display_name)

            if not partner.name or len(partner.name) > 100:
                errors.append(_("La Razón Social del contacto debe tener entre 1 y 100 caracteres."))
            if not partner.street:
                errors.append(_("El contacto '%s' no tiene dirección configurada.") % partner.display_name)
            if not partner.country_id or not partner.country_id.code:
                errors.append(_("El contacto '%s' no tiene país configurado.") % partner.display_name)

        if not self.name:
            errors.append(_("El albarán no tiene número de referencia."))

        if not self._get_hka_guia_lines():
            errors.append(_("El albarán no tiene líneas/movimientos para despachar."))

        if errors:
            raise UserError(_("Errores de validación Guía de Despacho HKA:\n\n") + '\n'.join(errors))

    # -----------------------------------------------------------------------
    # Build JSON payload for guía de despacho (tipo 04)
    # -----------------------------------------------------------------------

    def _build_hka_guia_despacho_payload(self):
        """Build the full JSON payload for the HKA guía de despacho (tipo 04).

        Mirrors the sale.order guía de despacho payload, but with every monetary
        amount set to zero (a dispatch guide carries no money values).
        """
        self.ensure_one()
        partner = self.partner_id
        company = self.company_id or self.env.company

        # --- Partner fiscal ID ---
        if partner.company_type == 'company':
            partner_fiscal_id = (partner.rif or '').strip()
            if partner_fiscal_id and partner_fiscal_id[0].isalpha():
                partner_fiscal_id = partner_fiscal_id[1:]
        else:
            partner_fiscal_id = (partner.identification_id or '').strip()

        # --- Dates ---
        now = datetime.now()
        fecha_dt = self.date_done or self.scheduled_date
        fecha_emision = fecha_dt.strftime('%d/%m/%Y') if fecha_dt else now.strftime('%d/%m/%Y')
        hora_emision = now.strftime('%I:%M:%S %p').lower()
        fecha_vencimiento = fecha_emision

        # --- Buyer address ---
        buyer_address = partner._get_hka_address()[:255]

        # --- IdentificacionDocumento ---
        id_doc = {
            "TipoDocumento": '04',
            "NumeroDocumento": self.name,
            "FechaEmision": fecha_emision,
            "HoraEmision": hora_emision,
            "FechaVencimiento": fecha_vencimiento,
            "serie": "",
            "TipoDeVenta": "Interna",
            "TipoDePago": "Contado",
            "Moneda": company.currency_id.name,
        }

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

        # Las guías de despacho no transportan montos monetarios, por lo que
        # HKA omite por completo los nodos Totales y totalesOtraMoneda.
        lines = self._get_hka_guia_lines()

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
                },
                "DetallesItems": [],
            }
        }

        # --- DetallesItems (montos monetarios en 0) ---
        line_number = 0
        for line in lines:
            line_number += 1
            product = line.product_id
            cantidad = line.quantity
            lot_names = self._get_hka_line_lot_names(line)

            item = {
                "numeroLinea": str(line_number),
                "indicadorBienoServicio": "2" if product.type == 'service' else "1",
                "descripcion": (product.name or 'Producto')[:255],
                "codigoPLU": (product.default_code or product.barcode or ''),
                "cantidad": fmt(cantidad),
                "unidadMedida": "NIU",
                "precioUnitario": "0.0000",
                "descuentoMonto": "0.00",
                "precioItem": "0.00",
                "codigoImpuesto": "E",
                "tasaIVA": "0.00",
                "valorIVA": "0.00",
                "valorTotalItem": "0.00",
            }
            if lot_names:
                item["InfoAdicionalItem"] = [
                    {"campo": "Lote", "valor": ",".join(lot_names)},
                ]
            payload['documentoElectronico']['DetallesItems'].append(item)

        # --- GuiaDespacho (obligatorio para Guía de Despacho) ---
        payload['documentoElectronico']['GuiaDespacho'] = self._build_hka_guia_despacho()

        # --- InfoAdicional (5.1.4) ---
        info_adicional = [
            {"campo": "ref", "valor": (partner.ref or '')},
            {
                "campo": "TotalFacturado",
                "valor": str(self.total_quantity or ''),
            },
        ]
        payload['documentoElectronico']['InfoAdicional'] = info_adicional

        return payload

    # -----------------------------------------------------------------------
    # Main actions for guía de despacho
    # -----------------------------------------------------------------------

    def issue_digital_guia_despacho(self):
        """Emit a digital guía de despacho (tipo 04) via HKA API from a stock.picking."""
        hka = self.env['hka.service']
        for picking in self:
            if picking.state != 'done':
                raise UserError(_(
                    "Solo se pueden emitir guías de despacho para albaranes "
                    "en estado 'Hecho'."
                ))
            if picking.nro_ctrl:
                raise UserError(_(
                    "Este albarán ya tiene una guía de despacho emitida. "
                    "Número de control: %s"
                ) % picking.nro_ctrl)

            picking._validate_hka_guia_despacho()
            payload = picking._build_hka_guia_despacho_payload()
            result = hka.emit_document(payload, picking.company_id)

            resultado = result.get('resultado', {})
            picking.write({
                'nro_ctrl': resultado.get('numeroControl', ''),
                'hka_assigned_date': resultado.get('fechaAsignacion', ''),
                'url_query': resultado.get('urlConsulta', ''),
                'hka_status': 'sent',
            })
            _logger.info(
                "HKA Guía de Despacho emitida: %s -> control: %s",
                picking.name, picking.nro_ctrl
            )

    def void_digital_guia_despacho(self):
        """Void a digital guía de despacho in HKA."""
        hka = self.env['hka.service']
        for picking in self:
            if not picking.nro_ctrl:
                raise UserError(_("Este albarán no tiene número de control asignado."))
            if picking.hka_status == 'voided':
                raise UserError(_("Esta guía de despacho ya fue anulada."))

            now = datetime.now()
            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": picking.name,
                "motivoAnulacion": picking.hka_void_reason or "Anulación solicitada",
                "fechaAnulacion": now.strftime('%d/%m/%Y'),
                "horaAnulacion": now.strftime('%I:%M:%S %p').lower(),
            }
            hka.void_document(payload, picking.company_id)

            picking.write({'hka_status': 'voided'})
            _logger.info("HKA Guía de Despacho anulada: %s", picking.name)

    def download_digital_guia_despacho_pdf(self):
        """Download the PDF of a digital guía de despacho from HKA."""
        hka = self.env['hka.service']
        for picking in self:
            if not picking.nro_ctrl:
                raise UserError(_(
                    "Emita la guía de despacho primero para obtener el PDF."
                ))

            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": picking.name,
            }
            result = hka.download_document_pdf(payload, picking.company_id)
            codigo = str(result.get('codigo', ''))

            if codigo == '200':
                pdf_data = result.get('archivo', '')
                if pdf_data:
                    picking.write({
                        'pdf_invoice': pdf_data if isinstance(pdf_data, str) else base64.b64encode(pdf_data),
                        'pdf_invoice_name': 'guia_despacho_%s.pdf' % picking.name.replace('/', '_'),
                    })
                else:
                    raise UserError(_("HKA no devolvió contenido PDF."))
            else:
                raise UserError(_(
                    "Error al descargar PDF HKA (%s): %s"
                ) % (codigo, result.get('mensaje', '')))

    def check_hka_guia_despacho_status(self):
        """Check the status of a digital guía de despacho in HKA."""
        hka = self.env['hka.service']
        for picking in self:
            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": picking.name,
            }
            result = hka.get_document_status(payload, picking.company_id)
            mensaje = result.get('mensaje', '')
            resultado = result.get('estado', {})

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Estado Guía de Despacho HKA'),
                    'message': _('Estado: %s\nDetalle: %s') % (mensaje, str(resultado)),
                    'type': 'info',
                    'sticky': True,
                },
            }
