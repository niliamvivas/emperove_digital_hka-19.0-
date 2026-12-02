from odoo import models, fields, api, _
from odoo.exceptions import UserError
import logging

_logger = logging.getLogger(__name__)


class HkaDocumentStatus(models.TransientModel):
    _name = "hka.document.status"
    _description = "Consulta de estado de documento digital HKA"

    document_number = fields.Char(
        string="Número de Documento",
        required=True,
    )
    document_type = fields.Selection([
        ('01', 'Factura'),
        ('02', 'Nota de Crédito'),
        ('03', 'Nota de Débito'),
        ('04', 'Nota de Entrega'),
    ], string="Tipo de Documento", required=True, default='01')
    serie = fields.Char(string="Serie", default="")
    status_code = fields.Char(string="Código", readonly=True)
    status_message = fields.Char(string="Mensaje", readonly=True)
    status_detail = fields.Text(string="Detalle", readonly=True)

    def search_status(self):
        """Query HKA for document status."""
        self.ensure_one()
        if not self.document_number:
            raise UserError(_("Ingrese un número de documento."))

        hka = self.env['hka.service']
        payload = {
            "serie": self.serie or "",
            "tipoDocumento": self.document_type,
            "numeroDocumento": self.document_number,
        }

        try:
            result = hka.get_document_status(payload)
            self.write({
                'status_code': str(result.get('codigo', '')),
                'status_message': result.get('mensaje', ''),
                'status_detail': str(result.get('resultado', {})),
            })
        except UserError as e:
            self.write({
                'status_code': 'Error',
                'status_message': str(e),
                'status_detail': '',
            })

        return {
            'type': 'ir.actions.act_window',
            'res_model': 'hka.document.status',
            'view_mode': 'form',
            'res_id': self.id,
            'target': 'new',
        }
