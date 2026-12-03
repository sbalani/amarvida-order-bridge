# Run with `odoo shell` against a synthetic DB ONLY. The shell supplies `env`.
from uuid import uuid4

company = env.company
company.currency_id = env.ref('base.EUR')
product = env['product.product'].create({'name': 'Synthetic mango', 'default_code': 'MAN-04',
    'sale_ok': True, 'list_price': 999, 'taxes_id': [(5, 0, 0)],
    'uom_id': env.ref('uom.product_uom_unit').id})
pricelist = env['product.pricelist'].create({'name': 'Synthetic EUR', 'currency_id': env.ref('base.EUR').id})
prefix = 'amarvida_quotation_bridge.%s.' % company.id
env['ir.config_parameter'].sudo().set_param(prefix + 'product_id', str(product.id))
env['ir.config_parameter'].sudo().set_param(prefix + 'pricelist_id', str(pricelist.id))
env['ir.config_parameter'].sudo().set_param(prefix + 'product_sku', product.default_code)
env['ir.config_parameter'].sudo().set_param('report.url', 'http://127.0.0.1:8069')
group = env.ref('amarvida_quotation_bridge.group_quotation_bridge')
user = env['res.users'].create({'name': 'Synthetic bridge HTTP', 'login': 'synthetic-bridge-http',
    'password': 'synthetic-only-http-test', 'company_id': company.id,
    'company_ids': [(6, 0, [company.id])],
    'groups_id': [(6, 0, [group.id])]})
assert not user.has_group('base.group_portal') and not user.has_group('base.group_user')
assert not env['sale.order'].with_user(user).check_access_rights('create', raise_exception=False)
# Synthetic pre-existing quote with an English partner. The bridge-specific
# proforma must still render Spanish; this never touches the target instance.
english_payload = {'order_uuid': 'a7d978fe-42e6-41f0-882e-b751c45bdd61',
    'company': 'Empresa de prueba', 'contactName': 'Contacto sintético',
    'email': 'english-quote@example.invalid', 'phone': '',
    'address': 'Calle Ficticia 4', 'postalCode': '28001', 'city': 'Madrid',
    'country': 'ES', 'notes': '', 'boxes': 1}
existing = env['sale.order'].with_user(user).bridge_import_quotation(english_payload)
env['sale.order'].sudo().browse(existing['order_id']).partner_id.lang = 'en_US'
env.cr.commit()  # A separate HTTP worker must see the fixture and its report assets.
