from odoo import api, models, fields, _
from odoo.exceptions import UserError
from datetime import datetime
import base64
import logging

_logger = logging.getLogger(__name__)


def fmt(amount):
    """Format amount to string with 2 decimal places."""
    return "%.2f" % (amount or 0.0)


def fmt_rate(amount):
    """Format a currency conversion rate with 4 decimal places."""
    return "%.4f" % (amount or 0.0)


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    # -----------------------------------------------------------------------
    # HKA Delivery Note fields
    # -----------------------------------------------------------------------

    pdf_invoice = fields.Binary(string='PDF Nota de Entrega', copy=False)
    pdf_invoice_name = fields.Char(string='Nombre PDF', default='nota_entrega.pdf', copy=False)
    hka_assigned_date = fields.Char(string='Fecha de Asignación HKA', copy=False)
    url_query = fields.Char(string='URL de Consulta HKA', copy=False)
    hka_status = fields.Selection([
        ('not_sent', 'No enviado'),
        ('sent', 'Enviado'),
        ('voided', 'Anulado'),
    ], string='Estado HKA', default='not_sent', copy=False, tracking=True)
    hka_void_reason = fields.Char(string='Motivo de Anulación', copy=False)
    nro_ctrl = fields.Char(string='N° Control HKA', copy=False)

    # -----------------------------------------------------------------------
    # HKA Guía de Despacho fields (sección 5.1.5 / Catálogos 14-17)
    # -----------------------------------------------------------------------

    es_guia_despacho = fields.Boolean(
        string='Es Guía de Despacho',
        default=False,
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
        help="Peso total calculado a partir de la suma de los pesos de los productos.",
    )
    total_invoice_quantity = fields.Float(
        string='Cantidad Total a Facturar',
        compute='_compute_total_invoice_quantity',
        help="Suma de las cantidades de las líneas de producto de la orden, "
             "excluyendo líneas de entrega y anticipos.",
    )

    @api.depends('order_line', 'order_line.product_id', 'order_line.product_uom_qty')
    def _compute_peso_volumen_total(self):
        for order in self:
            total = sum(
                (line.product_id.weight or 0.0) * line.product_uom_qty
                for line in order.order_line
                if line.product_id
            )
            order.peso_volumen_total = '%s kg' % fmt(total)

    @api.depends(
        'order_line.product_uom_qty',
        'order_line.is_downpayment',
        'order_line.product_id',
    )
    def _compute_total_invoice_quantity(self):
        for order in self:
            order.total_invoice_quantity = sum(
                line.product_uom_qty
                for line in order.order_line
                if not line._is_delivery() and not line.is_downpayment
            )

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    def _get_conversion_rate(self, doc):
        """Get conversion rate from document currency to company currency."""
        if doc.currency_id == doc.company_id.currency_id:
            return 1.0
        return doc.currency_id._get_conversion_rate(
            doc.currency_id, doc.company_id.currency_id,
            doc.company_id, (doc.date_order or fields.Date.today())
        )

    def _get_hka_document_type(self):
        """Return HKA document type code for delivery note.
        Catálogo 1 HKA: 04 - Nota de Entrega
        """
        return '04'

    def _set_control_number(self):
        """Override l10n_ve_full to NOT generate control number from sequence.
        For HKA integration, the control number is provided by the API
        when the delivery note is emitted, not from an Odoo sequence.
        """
        self.ensure_one()
        # Do nothing - control number comes from HKA API
        return

    def _get_hka_tax_groups(self):
        """Compute tax groups from sale order lines for HKA payload.
        Returns: (total_exempt, total_taxed, total_iva, item_tax_list)
        """
        self.ensure_one()
        total_exempt = 0.0
        total_taxed = 0.0
        total_iva = 0.0
        item_tax = []

        # Group tax amounts by rate
        tax_groups = {}  # {tax_rate: {'base': 0.0, 'amount': 0.0}}

        product_lines = self.order_line.filtered(
            lambda l: not l._is_delivery() and not l.is_downpayment and l.product_template_id
        )

        for line in product_lines:
            for tax in line.tax_ids:
                rate = tax.amount
                if rate not in tax_groups:
                    tax_groups[rate] = {'base': 0.0, 'amount': 0.0}
                base_portion = (round(line.price_subtotal, 2) / len(line.tax_ids)) if line.tax_ids else 0.0
                tax_portion = (round(line.price_tax, 2) / len(line.tax_ids)) if line.tax_ids else 0.0
                tax_groups[rate]['base'] += base_portion
                tax_groups[rate]['amount'] += tax_portion

        for rate, data in tax_groups.items():
            if rate == 0:
                total_exempt += data['base']
                tax_code, tax_aliquot = 'E', '0.00'
            elif rate == 8:
                total_iva += data['amount']
                total_taxed += data['base']
                tax_code, tax_aliquot = 'R', '8.00'
            elif rate == 16:
                total_iva += data['amount']
                total_taxed += data['base']
                tax_code, tax_aliquot = 'G', '16.00'
            elif rate == 31:
                total_iva += data['amount']
                total_taxed += data['base']
                tax_code, tax_aliquot = 'A', '31.00'
            else:
                continue

            item_tax.append({
                "codigoTotalImp": tax_code,
                "alicuotaImp": tax_aliquot,
                "baseImponibleImp": fmt(data['base']),
                "valorTotalImp": fmt(data['amount']),
            })

        return total_exempt, total_taxed, total_iva, item_tax

    # -----------------------------------------------------------------------
    # Validation
    # -----------------------------------------------------------------------

    def _validate_hka_delivery_note(self):
        """Validate sale order fields before sending to HKA API."""
        self.ensure_one()
        errors = []

        partner = self.partner_id
        if not partner:
            errors.append(_("La orden de venta no tiene un cliente asignado."))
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
            errors.append(_("La orden de venta no tiene número de referencia."))
        if not self.currency_id:
            errors.append(_("La orden de venta no tiene moneda configurada."))

        product_lines = self.order_line.filtered(
            lambda l: not l._is_delivery() and not l.is_downpayment
        )
        if not product_lines:
            errors.append(_("La orden de venta no tiene líneas de productos/servicios."))
        for line in product_lines:
            if not line.product_template_id and not line.name:
                errors.append(_("Existe una línea sin producto ni descripción."))
            if line.product_uom_qty <= 0:
                errors.append(_("La línea '%s' tiene cantidad inválida.") % (line.name or ''))
            if not line.tax_ids:
                errors.append(_(
                    "La línea '%s' no tiene impuestos. Todas las líneas requieren al menos un impuesto."
                ) % (line.name or ''))

        if errors:
            raise UserError(_("Errores de validación Nota de Entrega HKA:\n\n") + '\n'.join(errors))

    # -----------------------------------------------------------------------
    # Guía de Despacho node (sección 5.1.5)
    # -----------------------------------------------------------------------

    def _build_hka_guia_despacho(self):
        """Build the GuiaDespacho node for the delivery note payload."""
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

    def _get_hka_line_lot_names(self, line):
        """Return the lot names of a delivery-note line, deduplicated.

        Only applies when ``sale.order.line`` defines an optional ``lot_id``
        field (provided by a custom module). Returns a sorted list of lot
        names (possibly empty).
        """
        if 'lot_ids' not in line._fields:
            return []
        lots = line.lot_ids
        if not lots:
            return []
        return sorted(dict.fromkeys(name for name in lots.mapped('name') if name))

    # -----------------------------------------------------------------------
    # Build JSON payload for delivery note (tipo 04)
    # -----------------------------------------------------------------------

    def _build_hka_delivery_note_payload(self):
        """Build the full JSON payload for HKA delivery note (tipo 04) emission.
        Uses the same structure as invoices but with TipoDocumento = 04.
        """
        self.ensure_one()
        partner = self.partner_id

        # --- Partner fiscal ID ---
        if partner.company_type == 'company':
            partner_fiscal_id = (partner.rif or '').strip()
            if partner_fiscal_id and partner_fiscal_id[0].isalpha():
                partner_fiscal_id = partner_fiscal_id[1:]
        else:
            partner_fiscal_id = (partner.identification_id or '').strip()

        # --- Tax calculations ---
        same_currency = self.currency_id == self.company_id.currency_id
        conversion_rate = self._get_conversion_rate(self)
        total_exempt, total_taxed, total_iva, item_tax = self._get_hka_tax_groups()

        product_lines = self.order_line.filtered(
            lambda l: not l._is_delivery() and not l.is_downpayment
        )

        # --- Dates ---
        now = datetime.now()
        if self.date_order:
            fecha_emision = self.date_order.strftime('%d/%m/%Y')
        else:
            fecha_emision = now.strftime('%d/%m/%Y')
        hora_emision = now.strftime('%I:%M:%S %p').lower()
        if self.validity_date:
            fecha_vencimiento = self.validity_date.strftime('%d/%m/%Y')
        else:
            fecha_vencimiento = now.strftime('%d/%m/%Y')

        # --- Buyer address ---
        buyer_address = partner._get_hka_address()[:255]

        # --- IdentificacionDocumento ---
        # tipoDePago: condición/plazo de pago de la orden. Sin término de pago
        # se asume "Contado". Se trunca a 16 caracteres (límite de la API HKA).
        tipo_de_pago = (self.payment_term_id.name or 'Contado')[:16]
        id_doc = {
            "TipoDocumento": '04',
            "NumeroDocumento": self.name,
            "FechaEmision": fecha_emision,
            "HoraEmision": hora_emision,
            "FechaVencimiento": fecha_vencimiento,
            "serie": "",
            "TipoDeVenta": "Interna",
            "TipoDePago": tipo_de_pago,
            "Moneda": self.currency_id.name,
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

        # --- Totales ---
        # Redondear a 2 decimales para evitar errores de punto flotante al
        # acumular líneas (p. ej. price_tax con decimales repetidos).
        total_taxed = round(total_taxed, 2)
        total_exempt = round(total_exempt, 2)
        total_iva = round(total_iva, 2)
        subtotal = round(total_taxed + total_exempt, 2)
        total_con_iva = round(subtotal + total_iva, 2)
        total_a_pagar = round(self.amount_total, 2)
        total_descuento = round(sum(
            max(0.0, (l.price_unit * l.product_uom_qty) - l.price_subtotal)
            for l in product_lines
        ), 2)

        secondary_currency = self.company_id.currency_id_dif

        # Moneda primaria = moneda de la compañía (curso legal). Los ítems se
        # envían en la moneda del documento y HKA los convierte con el
        # `tipoCambio` de `totalesOtraMoneda` (regla 1024).
        primary_currency = self.company_id.currency_id

        if same_currency:
            # Orden en moneda de la compañía: la "otra moneda" es la divisa
            # secundaria configurada en la compañía (si existe y difiere).
            otra_currency = secondary_currency if secondary_currency and secondary_currency != primary_currency else primary_currency
            rate = 1.0
        else:
            # Orden en moneda extranjera: la "otra moneda" es la moneda de la
            # orden; los totales primarios se convierten a la de la compañía.
            otra_currency = self.currency_id
            rate = conversion_rate

        # Totales primarios en moneda de la compañía, respetando las fórmulas
        # HKA: subtotal = gravado + exento; montoTotalConIVA = subtotal +
        # totalIVA; totalAPagar = montoTotalConIVA (sin IGTF en nota de entrega).
        monto_gravado_total = round(total_taxed * rate, 2)
        monto_exento_total = round(total_exempt * rate, 2)
        subtotal_ves = round(monto_gravado_total + monto_exento_total, 2)
        total_iva_ves = round(total_iva * rate, 2)
        monto_total_con_iva_ves = round(subtotal_ves + total_iva_ves, 2)
        total_descuento_ves = round(total_descuento * rate, 2)

        totales_amounts = {
            "montoGravadoTotal": monto_gravado_total,
            "montoExentoTotal": monto_exento_total,
            "subtotal": subtotal_ves,
            "totalAPagar": monto_total_con_iva_ves,
            "totalIVA": total_iva_ves,
            "montoTotalConIVA": monto_total_con_iva_ves,
            "totalDescuento": total_descuento_ves,
        }
        totales_currency = primary_currency

        # Otra moneda: valores en moneda del documento (la orden).
        if same_currency:
            otra_rate = primary_currency._get_conversion_rate(
                primary_currency, otra_currency,
                self.company_id, (self.date_order or fields.Date.today())
            ) if otra_currency != primary_currency else 1.0
            otra_amounts = {k: v * otra_rate for k, v in totales_amounts.items()}
            otra_item_tax = []
            for it in item_tax:
                otra_item_tax.append({
                    "codigoTotalImp": it["codigoTotalImp"],
                    "alicuotaImp": it["alicuotaImp"],
                    "baseImponibleImp": fmt(float(it["baseImponibleImp"]) * otra_rate),
                    "valorTotalImp": fmt(float(it["valorTotalImp"]) * otra_rate),
                })
        else:
            otra_amounts = {
                "montoGravadoTotal": total_taxed,
                "montoExentoTotal": total_exempt,
                "subtotal": subtotal,
                "totalAPagar": total_a_pagar,
                "totalIVA": total_iva,
                "montoTotalConIVA": total_con_iva,
                "totalDescuento": total_descuento,
            }
            otra_item_tax = item_tax
        otra_currency_name = otra_currency.name

        # HKA (regla 1024): otraMoneda.totalAPagar = totalAPagar / tipoCambio,
        # por lo que tipoCambio es la tasa (otra -> primaria).
        otra_tipo_cambio = primary_currency._get_conversion_rate(
            otra_currency, primary_currency,
            self.company_id, (self.date_order or fields.Date.today())
        ) if otra_currency != primary_currency else 1.0

        # Impuestos del total primario (moneda de la compañía).
        totales_item_tax = []
        for it in item_tax:
            totales_item_tax.append({
                "codigoTotalImp": it["codigoTotalImp"],
                "alicuotaImp": it["alicuotaImp"],
                "baseImponibleImp": fmt(float(it["baseImponibleImp"]) * rate),
                "valorTotalImp": fmt(float(it["valorTotalImp"]) * rate),
            })

        nro_items = str(len(product_lines))

        totales = {
            "nroItems": nro_items,
            "montoGravadoTotal": fmt(totales_amounts["montoGravadoTotal"]),
            "montoExentoTotal": fmt(totales_amounts["montoExentoTotal"]),
            "subtotal": fmt(totales_amounts["subtotal"]),
            "totalAPagar": fmt(totales_amounts["totalAPagar"]),
            "TotalIVA": fmt(totales_amounts["totalIVA"]),
            "montoTotalConIVA": fmt(totales_amounts["montoTotalConIVA"]),
            "totalDescuento": fmt(totales_amounts["totalDescuento"]),
            "impuestosSubtotal": totales_item_tax,
            "formasPago": [{
                "descripcion": "Otra forma de pago",
                "fecha": fecha_emision,
                "forma": "99",
                "monto": fmt(totales_amounts["totalAPagar"]),
                "moneda": totales_currency.name,
                "tipoCambio": "1.0000" if not same_currency else "",
            }],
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
            "totalDescuento": fmt(otra_amounts["totalDescuento"]),
            "impuestosSubtotal": otra_item_tax,
        }

        # --- DetallesItems ---
        line_number = 0
        for line in product_lines:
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

            precio_unitario = line.price_unit
            precio_item = line.price_subtotal
            valor_iva = round(line.price_tax, 2)
            valor_total_item = line.price_total
            descuento = max(0.0, (precio_unitario * line.product_uom_qty) - precio_item)

            lot_names = self._get_hka_line_lot_names(line)

            # Odoo 19 uses product.type instead of product.detailed_type
            item = {
                "numeroLinea": str(line_number),
                "indicadorBienoServicio": "2" if line.product_id.type == 'service' else "1",
                "descripcion": (line.product_id.name or line.name or 'Producto')[:255],
                "codigoPLU": (line.product_id.default_code or line.product_id.barcode or ''),
                "cantidad": fmt(line.product_uom_qty),
                "unidadMedida": "NIU",
                "precioUnitario": fmt_rate(precio_unitario),
                "descuentoMonto": fmt(descuento),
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

        # --- GuiaDespacho (obligatorio para Nota de Entrega / Guía de Despacho) ---
        payload['documentoElectronico']['GuiaDespacho'] = self._build_hka_guia_despacho()

        # --- InfoAdicional (5.1.4) ---
        info_adicional = [
            {"campo": "ref", "valor": (partner.ref or '')},
            {
                "campo": "TotalFacturado",
                "valor": str(self.total_invoice_quantity or ''),
            },
        ]
        payload['documentoElectronico']['InfoAdicional'] = info_adicional

        return payload

    # -----------------------------------------------------------------------
    # Main actions for delivery notes
    # -----------------------------------------------------------------------

    def issue_digital_delivery_note(self):
        """Emit a digital delivery note (tipo 04) via HKA API from a sale order."""
        hka = self.env['hka.service']
        for order in self:
            if order.state not in ('sale', 'done'):
                raise UserError(_(
                    "Solo se pueden emitir notas de entrega para órdenes de venta "
                    "en estado 'Confirmada' o 'Entregada'."
                ))
            if order.nro_ctrl:
                raise UserError(_(
                    "Esta orden de venta ya tiene una nota de entrega emitida. "
                    "Número de control: %s"
                ) % order.nro_ctrl)

            order._validate_hka_delivery_note()
            payload = order._build_hka_delivery_note_payload()
            result = hka.emit_document(payload, order.company_id)

            resultado = result.get('resultado', {})
            order.write({
                'nro_ctrl': resultado.get('numeroControl', ''),
                'hka_assigned_date': resultado.get('fechaAsignacion', ''),
                'url_query': resultado.get('urlConsulta', ''),
                'hka_status': 'sent',
            })
            _logger.info(
                "HKA Nota de Entrega emitida: %s -> control: %s",
                order.name, order.nro_ctrl
            )

    def void_digital_delivery_note(self):
        """Void a digital delivery note in HKA."""
        hka = self.env['hka.service']
        for order in self:
            if not order.nro_ctrl:
                raise UserError(_("Esta orden de venta no tiene número de control asignado."))
            if order.hka_status == 'voided':
                raise UserError(_("Esta nota de entrega ya fue anulada."))

            now = datetime.now()
            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": order.name,
                "motivoAnulacion": order.hka_void_reason or "Anulación solicitada",
                "fechaAnulacion": now.strftime('%d/%m/%Y'),
                "horaAnulacion": now.strftime('%I:%M:%S %p').lower(),
            }
            hka.void_document(payload, order.company_id)

            order.write({'hka_status': 'voided'})
            _logger.info("HKA Nota de Entrega anulada: %s", order.name)

    def download_digital_delivery_note_pdf(self):
        """Download the PDF of a digital delivery note from HKA."""
        hka = self.env['hka.service']
        for order in self:
            if not order.nro_ctrl:
                raise UserError(_(
                    "Emita la nota de entrega primero para obtener el PDF."
                ))

            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": order.name,
            }
            result = hka.download_document_pdf(payload, order.company_id)
            codigo = str(result.get('codigo', ''))

            if codigo == '200':
                pdf_data = result.get('archivo', '')
                if pdf_data:
                    order.write({
                        'pdf_invoice': pdf_data if isinstance(pdf_data, str) else base64.b64encode(pdf_data),
                        'pdf_invoice_name': 'nota_entrega_%s.pdf' % order.name.replace('/', '_'),
                    })
                else:
                    raise UserError(_("HKA no devolvió contenido PDF."))
            else:
                raise UserError(_(
                    "Error al descargar PDF HKA (%s): %s"
                ) % (codigo, result.get('mensaje', '')))

    def check_hka_delivery_note_status(self):
        """Check the status of a digital delivery note in HKA."""
        hka = self.env['hka.service']
        for order in self:
            payload = {
                "serie": "",
                "tipoDocumento": '04',
                "numeroDocumento": order.name,
            }
            result = hka.get_document_status(payload, order.company_id)
            mensaje = result.get('mensaje', '')
            resultado = result.get('estado', {})

            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Estado Nota de Entrega HKA'),
                    'message': _('Estado: %s\nDetalle: %s') % (mensaje, str(resultado)),
                    'type': 'info',
                    'sticky': True,
                },
            }
