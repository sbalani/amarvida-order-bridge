// Dependency-free contract functions for a future MailCheap adapter. Never call
// this module with untrusted extra fields or pass a website UUID as PDF access.
const { createHash } = require('node:crypto');

function canonicalRequest(order) {
  const required = ['order_uuid', 'company', 'contactName', 'email', 'address', 'postalCode', 'city', 'country', 'boxes'];
  const optional = ['phone', 'notes'];
  if (!order || typeof order !== 'object' || Array.isArray(order) ||
      required.some(field => !Object.hasOwn(order, field)) ||
      Object.keys(order).some(field => !required.includes(field) && !optional.includes(field))) {
    throw new Error('unexpected order fields');
  }
  const { boxes, order_uuid: uuid } = order;
  const limits = { company: 160, contactName: 120, email: 254, phone: 40,
    address: 250, postalCode: 20, city: 120, country: 80, notes: 1000 };
  if (typeof uuid !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(uuid) ||
      !Number.isInteger(boxes) || boxes < 1 || boxes > 100) throw new Error('invalid order');
  const payload = { order_uuid: uuid, boxes };
  for (const [field, limit] of Object.entries(limits)) {
    const raw = Object.hasOwn(order, field) ? order[field] : '';
    if (typeof raw !== 'string') throw new Error(`invalid ${field}`);
    let value = (field === 'notes' ? raw.replace(/\r\n/g, '\n') : raw).trim();
    const controls = field === 'notes' ? /[\x00-\x09\x0b-\x1f]/ : /[\x00-\x1f]/;
    if ((required.includes(field) && !value) || Array.from(value).length > limit || controls.test(value)) {
      throw new Error(`invalid ${field}`);
    }
    if (field === 'email') value = value.toLowerCase();
    if (field === 'country') value = ['es', 'españa', 'espana'].includes(value.toLowerCase()) ? 'ES' : value.toUpperCase();
    payload[field] = value;
  }
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(payload.email) || !/^[A-Z]{2}$/.test(payload.country)) {
    throw new Error('invalid email or ISO country');
  }
  const canonical = Object.fromEntries(Object.entries(payload).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0));
  const hash = createHash('sha256').update(JSON.stringify(canonical)).digest('hex');
  return { payload, hash };
}

function cents(value) {
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(String(value));
  if (!match) throw new Error('invalid money');
  return BigInt(match[1]) * 100n + BigInt((match[2] || '').padEnd(2, '0'));
}

function assertQuote(quote, payload, hash) {
  if (!quote || quote.order_uuid !== payload.order_uuid || quote.request_hash !== hash ||
      quote.state !== 'draft' || quote.currency !== 'EUR' ||
      !Number.isSafeInteger(quote.order_id) || quote.order_id < 1) {
    throw new Error('quotation mismatch: stop and reconcile manually');
  }
  try {
    if (cents(quote.untaxed) !== BigInt(payload.boxes * 3 * 1829)) throw new Error('bad cents');
  } catch {
    throw new Error('quotation mismatch: stop and reconcile manually');
  }
  return quote;
}

async function reconcileOrImport(odoo, order) {
  const { payload, hash } = canonicalRequest(order);
  // Always reconcile first, including after crashes, timeouts and expired leases.
  // If import's outcome is unknown, never assume failure or issue a blind retry.
  let quote = await odoo.reconcile(payload.order_uuid, hash);
  if (!quote) {
    try {
      quote = await odoo.importQuotation(payload);
      if (quote?.reconcile_required === true) {
        if (quote.order_uuid !== payload.order_uuid || quote.request_hash !== hash) {
          throw Object.assign(new Error('invalid reconciliation signal'), { permanent: true });
        }
        quote = await odoo.reconcile(payload.order_uuid, hash);
        if (!quote) throw Object.assign(new Error('winner not yet visible: manual reconciliation required'), { ambiguous: true });
      }
    } catch (error) {
      if (!error.ambiguous) throw error;
      quote = await odoo.reconcile(payload.order_uuid, hash);
      if (!quote) throw new Error('ambiguous Odoo commit: manual reconciliation required');
    }
  }
  return assertQuote(quote, payload, hash);
}

function verifyProforma(pdf, quote) {
  if (!pdf || pdf.order_id !== quote.order_id || pdf.order_uuid !== quote.order_uuid ||
      pdf.request_hash !== quote.request_hash || typeof pdf.pdf_base64 !== 'string') {
    throw new Error('proforma ownership mismatch');
  }
  const bytes = Buffer.from(pdf.pdf_base64, 'base64');
  if (!bytes.subarray(0, 4).equals(Buffer.from('%PDF')) ||
      createHash('sha256').update(bytes).digest('hex') !== pdf.pdf_sha256) {
    throw new Error('proforma integrity mismatch');
  }
  return bytes;
}

function retryDecision(attempt, error, now = Date.now()) {
  if (error.ambiguous || attempt >= 5 || error.permanent) return { state: 'manual_reconcile', nextAttemptAt: null };
  return { state: 'retry', nextAttemptAt: new Date(now + Math.min(60 * 60 * 1000, 30_000 * 2 ** (attempt - 1))) };
}

module.exports = { canonicalRequest, assertQuote, reconcileOrImport, verifyProforma, retryDecision };
