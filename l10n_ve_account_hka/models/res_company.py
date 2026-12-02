from odoo import fields, models

class ResCompany(models.Model):

    _inherit = 'res.company'

    hka_user = fields.Char(string='Hka User')
    hka_password = fields.Char(string='Hka Password')
    hka_base_url = fields.Char(string='Hka Url')
    is_production = fields.Boolean(string='Producción')