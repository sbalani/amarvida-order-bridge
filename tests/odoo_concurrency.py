# Run with `odoo shell` on the committed synthetic fixture only.
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from odoo import api


company = env.company
user = env['res.users'].search([('login', '=', 'synthetic-bridge-http')], limit=1)
assert user and len(user.company_ids) == 1
payload = {'order_uuid': str(uuid4()), 'company': 'Empresa sintética',
    'contactName': 'Contacto sintético', 'email': 'concurrent@example.invalid',
    'phone': '', 'address': 'Calle Ficticia 2', 'postalCode': '28002',
    'city': 'Madrid', 'country': 'ES', 'notes': '', 'boxes': 7}
barrier = Barrier(2)


def import_once(_):
    with env.registry.cursor() as cr:
        scoped = api.Environment(cr, user.id, {'allowed_company_ids': [company.id]})
        barrier.wait(timeout=10)
        result = scoped['sale.order'].bridge_import_quotation(payload)
        cr.commit()
        return result


with ThreadPoolExecutor(max_workers=2) as pool:
    first, second = list(pool.map(import_once, range(2)))
assert first == second, (first, second)
orders = env['sale.order'].sudo().search([('company_id', '=', company.id),
    ('amarvida_external_uuid', '=', payload['order_uuid'])])
assert len(orders) == 1 and orders.state == 'draft'
assert orders.amount_untaxed == 384.09 and not orders.invoice_ids
assert len(env['res.partner'].sudo().search([('company_id', '=', company.id),
    ('email', '=', payload['email']), ('parent_id', '=', False)])) == 1
assert env['sale.order'].with_user(user).bridge_reconcile_quotation(payload['order_uuid'], first['request_hash']) == first
if 'stock.move' in env.registry.models:
    assert not env['stock.move'].sudo().search([('sale_line_id', 'in', orders.order_line.ids)])
print('Concurrent import and post-commit reconciliation verified:', first['order_name'])
