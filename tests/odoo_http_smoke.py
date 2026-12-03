"""Committed synthetic DB + separate HTTP server: real wkhtmltopdf, no fake bytes."""
import base64
import io
import json
import uuid

import requests
from odoo.tools.pdf import PdfFileReader


URL = 'http://127.0.0.1:8069/jsonrpc'
counter = 0


def rpc(service, method, args):
    global counter
    counter += 1
    response = requests.post(URL, json={'jsonrpc': '2.0', 'method': 'call', 'id': counter,
        'params': {'service': service, 'method': method, 'args': args}}, timeout=60)
    response.raise_for_status()
    value = response.json()
    if 'error' in value:
        raise RuntimeError(value['error'])
    return value['result']


db = 'amarvida_bridge_synthetic'
user = 'synthetic-bridge-http'
password = 'synthetic-only-http-test'
uid = rpc('common', 'authenticate', [db, user, password, {}])
assert uid


def execute(method, args):
    return rpc('object', 'execute_kw', [db, uid, password, 'sale.order', method, args, {}])


payload = {'order_uuid': str(uuid.uuid4()), 'company': 'Empresa sintética',
    'contactName': 'Contacto sintético', 'email': 'nobody@example.invalid',
    'phone': '', 'address': 'Calle Ficticia 1', 'postalCode': '28001',
    'city': 'Madrid', 'country': 'ES', 'notes': '', 'boxes': 3}
quote = execute('bridge_import_quotation', [payload])
assert quote['state'] == 'draft' and quote['currency'] == 'EUR' and quote['untaxed'] == '164.61', quote
assert execute('bridge_reconcile_quotation', [payload['order_uuid'], quote['request_hash']]) == quote
pdf = execute('bridge_render_proforma', [payload['order_uuid'], quote['request_hash']])
data = base64.b64decode(pdf['pdf_base64'])
assert data.startswith(b'%PDF') and len(data) > 1000 and pdf['order_id'] == quote['order_id']
reader = PdfFileReader(io.BytesIO(data))
text = ' '.join(page.extract_text() for page in reader.pages)
assert quote['order_name'] in text, text
assert 'Presupuesto pendiente de revisión comercial' in text, text
assert '18,29' in text or '18.29' in text, text
assert '0,00' in text or '0.00' in text, text
assert '164,61' in text or '164.61' in text, text
print('Real native PDF verified: %s bytes, quote %s, Spanish notice and paid/free prices' % (len(data), quote['order_name']))
