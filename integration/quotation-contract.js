// Dependency-free contract functions for a future MailCheap adapter. Never call
// this module with untrusted extra fields or pass a website UUID as PDF access.
const { createHash } = require('node:crypto');

function canonicalRequest(order) {
  if (!order || Object.keys(order).sort().join(',') !== 'boxes,email,name,order_uuid') {
    throw new Error('unexpected order fields');
  }
  const { boxes, email, name, order_uuid: uuid } = order;
  if (typeof uuid !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(uuid) ||
      typeof name !== 'string' || !name.trim() || Array.from(name.trim()).length > 120 || /[\x00-\x1f]/.test(name.trim()) ||
      typeof email !== 'string' || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim()) || email.trim().length > 254 ||
      !Number.isInteger(boxes) || boxes < 1 || boxes > 2) throw new Error('invalid order');
  const payload = { order_uuid: uuid, name: name.trim(), email: email.trim().toLowerCase(), boxes };
  const canonical = { boxes: payload.boxes, email: payload.email, name: payload.name, order_uuid: payload.order_uuid };
  const hash = createHash('sha256').update(JSON.stringify(canonical)).digest('hex');
  return { payload, hash };
}

function assertQuote(quote, payload, hash) {
  if (!quote || quote.order_uuid !== payload.order_uuid || quote.request_hash !== hash ||
      quote.state !== 'draft' || quote.currency !== 'EUR' ||
      Number(quote.untaxed) !== payload.boxes * 54.87 ||
      !Number.isSafeInteger(quote.order_id) || quote.order_id < 1) {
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
