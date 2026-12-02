
from odoo import models, _
from odoo.exceptions import UserError
import requests
import logging
import json
from datetime import datetime, timedelta

_logger = logging.getLogger(__name__)

# Module-level token cache: {company_id: {'token': str, 'expires': datetime}}
_token_cache = {}


class HkaService(models.AbstractModel):
    _name = 'hka.service'
    _description = 'HKA Digital Invoicing API Service'

    # ---------------------------------------------------------------------------
    # Authentication
    # ---------------------------------------------------------------------------

    def _get_hka_config(self, company=None):
        """Return HKA configuration from company settings."""
        company = company or self.env.company
        if not company.hka_base_url or not company.hka_user or not company.hka_password:
            raise UserError(_(
                "La configuración de HKA no está completa. "
                "Vaya a Ajustes > HKA para configurar las credenciales."
            ))
        return {
            'base_url': company.hka_base_url.rstrip('/'),
            'user': company.hka_user,
            'password': company.hka_password,
        }

    def _get_token(self, company=None):
        """Get a valid JWT token, using cache if available (tokens valid for 12h)."""
        company = company or self.env.company
        cache_key = company.id
        now = datetime.now()

        cached = _token_cache.get(cache_key)
        if cached and cached.get('expires') and cached['expires'] > now:
            return cached['token']

        config = self._get_hka_config(company)
        auth_url = config['base_url'] + '/api/autenticacion'
        payload = {
            'Usuario': config['user'],
            'clave': config['password'],
        }
        try:
            resp = requests.post(auth_url, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise UserError(_("Error de conexión con HKA al autenticar: %s") % str(e))

        data = resp.json()
        token = data.get('token')
        if not token:
            raise UserError(_(
                "No se pudo obtener el token de autenticación HKA. Respuesta: %s"
            ) % str(data))

        _token_cache[cache_key] = {
            'token': token,
            'expires': now + timedelta(hours=11),  # 11h margin for safety
        }
        return token

    # ---------------------------------------------------------------------------
    # Generic API call
    # ---------------------------------------------------------------------------

    def _call_api(self, endpoint, payload, company=None):
        """Execute an authenticated POST request to the HKA API.

        Returns the parsed JSON response dict.
        Raises UserError on connection errors or API-level errors.
        """
        company = company or self.env.company
        config = self._get_hka_config(company)
        token = self._get_token(company)
        url = config['base_url'] + endpoint
        headers = {
            'Authorization': 'Bearer %s' % token,
            'Content-Type': 'application/json',
        }

        _logger.info("HKA API call: %s", endpoint)
        _logger.info("HKA payload: %s", json.dumps(payload, ensure_ascii=False, indent=2))

        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=60)
        except requests.exceptions.RequestException as e:
            raise UserError(_("Error de conexión con HKA: %s") % str(e))

        # Handle HTTP-level errors
        if resp.status_code == 401:
            # Token expired, clear cache and retry once
            _token_cache.pop(company.id, None)
            token = self._get_token(company)
            headers['Authorization'] = 'Bearer %s' % token
            try:
                resp = requests.post(url, json=payload, headers=headers, timeout=60)
            except requests.exceptions.RequestException as e:
                raise UserError(_("Error de conexión con HKA (reintento): %s") % str(e))

        try:
            result = resp.json()
        except Exception:
            raise UserError(_(
                "Respuesta inválida del servidor HKA (HTTP %s): %s"
            ) % (resp.status_code, resp.text[:500]))

        _logger.info("HKA response code: %s", result.get('codigo'))
        return result

    # ---------------------------------------------------------------------------
    # Convenience methods for each endpoint
    # ---------------------------------------------------------------------------

    def emit_document(self, payload, company=None):
        """Emit a digital document (invoice, credit note, debit note).
        Returns the API result dict.
        """
        result = self._call_api('/api/emision', payload, company)
        codigo = str(result.get('codigo', ''))

        if codigo == '200':
            return result
        elif codigo == '201':
            raise UserError(_("Documento duplicado. El documento ya fue emitido anteriormente.\n%s") %
                            result.get('mensaje', ''))
        elif codigo == '203':
            validaciones = result.get('validaciones', [])
            msg = '\n'.join(validaciones) if isinstance(validaciones, list) else str(validaciones)
            raise UserError(_("Documento rechazado por validación HKA (203):\n%s") % msg)
        elif codigo == '204':
            raise UserError(_("Error al generar número de control HKA (204):\n%s") %
                            result.get('mensaje', ''))
        elif codigo == '205':
            raise UserError(_("No cumple las validaciones mínimas Art. 28 (205):\n%s") %
                            result.get('mensaje', ''))
        else:
            raise UserError(_("Error HKA (%s):\n%s") % (codigo, result.get('mensaje', str(result))))

    def void_document(self, payload, company=None):
        """Void/annul a digital document."""
        result = self._call_api('/api/Anular', payload, company)
        codigo = str(result.get('codigo', ''))
        if codigo == '200':
            return result
        else:
            raise UserError(_("Error al anular documento HKA (%s):\n%s") %
                            (codigo, result.get('mensaje', str(result))))

    def get_document_status(self, payload, company=None):
        """Query the status of a digital document."""
        result = self._call_api('/api/EstadoDocumento', payload, company)
        return result

    def download_document_pdf(self, payload, company=None):
        """Download the PDF of a digital document."""
        result = self._call_api('/api/DescargaArchivo', payload, company)
        return result

    def apply_retention(self, payload, company=None):
        """Apply retention (IVA/ISLR) to a digital document."""
        result = self._call_api('/api/AplicarRetencion', payload, company)
        codigo = str(result.get('codigo', ''))
        if codigo == '200':
            return result
        else:
            raise UserError(_("Error al aplicar retención HKA (%s):\n%s") %
                            (codigo, result.get('mensaje', str(result))))

    def send_email(self, payload, company=None):
        """Send document via email through HKA."""
        result = self._call_api('/api/Correo/Enviar', payload, company)
        return result
