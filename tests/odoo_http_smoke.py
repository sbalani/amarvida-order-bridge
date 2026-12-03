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


health = execute('bridge_health', [])
assert health['status'] == 'ok' and health['version'] == '18.0.1.4.0' and health['currency'] == 'EUR'
assert all(key in health for key in ('company_id', 'product_id', 'pricelist_id'))
assert not any(key in health for key in ('email', 'partner_id', 'order_id', 'pdf_base64'))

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
assert 'Pro-Forma Invoice' not in text and 'Issued Date' not in text and 'Quotation Date' not in text, text
assert 'factura proforma' in text.lower() and 'Fecha de emisión' in text, text
english_payload = {'order_uuid': 'a7d978fe-42e6-41f0-882e-b751c45bdd61',
    'company': 'Empresa de prueba', 'contactName': 'Contacto sintético',
    'email': 'english-quote@example.invalid', 'phone': '',
    'address': 'Calle Ficticia 4', 'postalCode': '28001', 'city': 'Madrid',
    'country': 'ES', 'notes': '', 'boxes': 1}
existing = execute('bridge_import_quotation', [english_payload])
assert existing['state'] == 'draft' and existing['untaxed'] == '54.87'
english_pdf = execute('bridge_render_proforma', [english_payload['order_uuid'], existing['request_hash']])
english_bytes = base64.b64decode(english_pdf['pdf_base64'])
assert english_bytes.startswith(b'%PDF') and english_pdf['order_id'] == existing['order_id']
english_text = ' '.join(page.extract_text() for page in PdfFileReader(io.BytesIO(english_bytes)).pages)
assert existing['order_name'] in english_text and 'factura proforma' in english_text.lower() and 'Fecha de emisión' in english_text, english_text
assert 'Pro-Forma Invoice' not in english_text and 'Issued Date' not in english_text, english_text
print('Real native PDF verified: %s bytes, quote %s, Spanish notice and paid/free prices' % (len(data), quote['order_name']))
print('Existing English-partner quote rendered via bridge-only Spanish native PDF: %s bytes' % len(english_bytes))
