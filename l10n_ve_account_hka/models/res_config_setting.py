# -*- coding: utf-8 -*-
from odoo import fields, models

class ResConfigSettings(models.TransientModel):

    _inherit = 'res.config.settings'

    hka_user = fields.Char(string='Hka User', related='company_id.hka_user', check_company=True, readonly=False)
    hka_password = fields.Char(string='Hka Password', related='company_id.hka_password', check_company=True, readonly=False)
    hka_base_url = fields.Char(string='Hka Url', related='company_id.hka_base_url', check_company=True, readonly=False)
    is_production = fields.Boolean(string='Producción', related='company_id.is_production', check_company=True, readonly=False)