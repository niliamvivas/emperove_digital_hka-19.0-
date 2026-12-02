from odoo import models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    def get_partner_id_type(self):
        """Return the HKA identification type code (Catálogo 8).

        V - Persona Natural, J - Jurídica, E - Extranjero,
        P - Pasaporte, G - Gubernamental, C - Comunal
        """
        self.ensure_one()
        if self.company_type == 'company':
            rif = (self.rif or '').strip().upper()
            if rif:
                first_char = rif[0]
                if first_char in ('J', 'G', 'C'):
                    return first_char
            return 'J'
        else:
            nationality = getattr(self, 'nationality', False)
            if nationality in ('V', 'E', 'P'):
                return nationality
            return 'V'

    def _get_hka_address(self):
        """Return the full address for HKA documents.

        Format: street, street2, city, municipality, parish, state,
        zip code, country.
        """
        self.ensure_one()
        parts = [self.street or '']
        if self.street2:
            parts.append(self.street2)
        if self.city:
            parts.append(self.city)
        if self.municipality_id:
            parts.append(self.municipality_id.name)
        if self.parish_id:
            parts.append(self.parish_id.name)
        if self.state_id:
            parts.append(self.state_id.name)
        if self.zip:
            parts.append(self.zip)
        if self.country_id:
            parts.append(self.country_id.name)
        return ', '.join(p for p in parts if p) or 'N/A'
