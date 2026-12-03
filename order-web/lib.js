const { createHash, createHmac, randomUUID } = require('node:crypto');
const { ObjectId } = require('mongodb');
const { canonicalRequest, reconcileOrImport, verifyProforma, retryDecision } = require('../integration/quotation-contract');
const { assertBridgeReady } = require('./odoo');

const OFFER = 'mango-1mas1';
const TERMS = 'pedido-2026-12';
const SENDER_HOST = 'https://pedido.amarvidamango.com';
const FIELDS = ['company', 'contactName', 'email', 'phone', 'address', 'postalCode', 'city', 'country', 'notes', 'boxes'];

function postalReviewRequired(country, postalCode) {
  if (country !== 'ES') return false;
  if (!/^\d{5}$/.test(postalCode)) return true;
  const province = Number(postalCode.slice(0, 2));
  return province < 1 || province > 52 || [35, 38, 51, 52].includes(province);
}

function parseOrder(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body) ||
      Object.keys(body).some(k => ![...FIELDS, 'idempotencyKey', 'termsAccepted', 'website'].includes(k)) ||
      !FIELDS.filter(k => !['phone', 'notes'].includes(k)).every(k => Object.hasOwn(body, k)) ||
      body.website !== '' || body.termsAccepted !== true ||
      typeof body.idempotencyKey !== 'string' || !/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(body.idempotencyKey)) {
    throw new Error('Solicitud inválida');
  }
  const { payload } = canonicalRequest({ order_uuid: randomUUID(), ...Object.fromEntries(FIELDS.filter(k => Object.hasOwn(body, k)).map(k => [k, body[k]])) });
  const { order_uuid, ...values } = payload;
  const requestHash = createHash('sha256').update(JSON.stringify(Object.fromEntries(Object.entries(values).sort(([a], [b]) => a < b ? -1 : 1)))).digest('hex');
  return { values, requestHash, idempotencyKey: body.idempotencyKey };
}

function rateKeys(values, ip, now, rateSecret) {
  if (!rateSecret || rateSecret.length < 32) throw new Error('Rate key not configured');
  const hash = subject => createHmac('sha256', rateSecret).update(subject).digest('hex');
  const quarter = Math.floor(now.getTime() / 900000);
  const day = now.toISOString().slice(0, 10);
  return [[`ip:${hash(`ip:${ip}`)}:${quarter}`, 5, new Date((quarter + 1) * 900000)],
    [`email:${hash(`email:${values.email}`)}:${day}`, 5, new Date(Date.parse(day + 'T00:00:00Z') + 86400000)],
    [`global:${day}`, 100, new Date(Date.parse(day + 'T00:00:00Z') + 86400000)]];
}

class AccountInactive extends Error {
  constructor() { super('Account missing, paused or deleting'); this.status = 403; }
}

async function assertAccountActive(db, accountId) {
  // Operator-owned view contains only this account's lifecycle fields.
  const account = await db.collection('amarvida_order_account_state').findOne({ _id: accountId },
    { projection: { _id: 1, status: 1, deletion: 1 } });
  if (!account || !account._id.equals(accountId) || account.status !== 'active' || account.deletion?.requestedAt) {
    throw new AccountInactive();
  }
}

async function submit({ db, accountId, ip, rateSecret, body, now = new Date() }) {
  const { values, requestHash, idempotencyKey } = parseOrder(body);
  await assertAccountActive(db, accountId);
  const orders = db.collection('orderrequests');
  const existing = await orders.findOne({ accountId, idempotencyKey });
  if (existing) return existing.requestHash === requestHash ? { code: 200, reference: existing.reference } : { code: 409 };
  try {
    for (const [key, limit, expiresAt] of rateKeys(values, ip, now, rateSecret)) {
      // Atomic per-key increments work on standalone Mongo. A later rejection
      // may consume a budget slot; never credit it back across documents.
      const result = await db.collection('orderrequestlimits').findOneAndUpdate(
        { accountId, key, count: { $lt: limit } },
        { $inc: { count: 1 }, $setOnInsert: { accountId, key, expiresAt } },
        { upsert: true, returnDocument: 'after' });
      if (!result) return { code: 429 };
    }
    await assertAccountActive(db, accountId);
    const reference = randomUUID();
    await orders.insertOne({ accountId, reference, idempotencyKey, requestHash, offer: OFFER,
      status: 'pending', ...values, units: values.boxes * 6, paidUnits: values.boxes * 3,
      freeUnits: values.boxes * 3, grams: values.boxes * 18600, subtotalCents: values.boxes * 5487,
      termsVersion: TERMS, termsAcceptedAt: now, createdAt: now, updatedAt: now,
      bridge: { state: 'pending', attempts: 0, nextAttemptAt: now, version: 0 } });
    return { code: 201, reference };
  } catch (error) {
    if (error.code === 11000) {
      const committed = await orders.findOne({ accountId, idempotencyKey });
      if (committed) return committed.requestHash === requestHash ? { code: 200, reference: committed.reference } : { code: 409 };
      return { code: 429 };
    }
    throw error;
  }
}

async function claim(db, accountId, owner, now = new Date()) {
  await assertAccountActive(db, accountId);
  return db.collection('orderrequests').findOneAndUpdate({ accountId, offer: OFFER, status: 'pending',
    $or: [{ 'bridge.state': { $in: ['pending', 'retry'] }, 'bridge.nextAttemptAt': { $lte: now } },
      { 'bridge.state': 'processing', 'bridge.leaseUntil': { $lte: now } },
      { bridge: { $exists: false } }] },
  { $set: { 'bridge.state': 'processing', 'bridge.owner': owner,
    'bridge.leaseUntil': new Date(now.getTime() + 120000), updatedAt: now },
    $inc: { 'bridge.version': 1, 'bridge.attempts': 1 } },
  { sort: { createdAt: 1 }, returnDocument: 'after' });
}

async function workOne({ db, accountId, owner, odoo, bridgeConfig, approvedCountries = [], prepareMail = false, sender = '', replyTo = '', now = new Date() }) {
  await assertAccountActive(db, accountId);
  await assertBridgeReady(odoo, bridgeConfig);
  const order = await claim(db, accountId, owner, now);
  if (!order) return false;
  const match = { _id: order._id, accountId, 'bridge.owner': owner, 'bridge.version': order.bridge.version, 'bridge.state': 'processing' };
  const save = async bridge => {
    await assertAccountActive(db, accountId);
    const result = await db.collection('orderrequests').updateOne(match, { $set: { bridge, updatedAt: new Date() } });
    if (result.matchedCount !== 1) throw new Error('Lease perdida; detener trabajador');
  };
  try {
    const raw = { order_uuid: order.reference, ...Object.fromEntries(FIELDS.map(k => [k, order[k] ?? ''])) };
    const { payload } = canonicalRequest(raw);
    if (!approvedCountries.includes(payload.country)) throw Object.assign(new Error('Destino o impuestos pendientes de revisión'), { permanent: true });
    if (postalReviewRequired(payload.country, payload.postalCode)) {
      throw Object.assign(new Error('Código postal: revisión fiscal y de entrega necesaria'), { permanent: true });
    }
    const quote = await reconcileOrImport(odoo, payload);
    const pdf = await odoo.renderProforma(order.reference, quote.request_hash);
    const bytes = verifyProforma(pdf, quote);
    if (bytes.length > 2 * 1024 * 1024) throw Object.assign(new Error('Proforma demasiado grande'), { permanent: true });
    const { owner: oldOwner, leaseUntil, ...previous } = order.bridge;
    const bridge = { ...previous, state: 'ready', quote: { id: quote.order_id, name: quote.order_name,
      requestHash: quote.request_hash, total: quote.total, tax: quote.tax, pdfSha256: pdf.pdf_sha256 },
      pdf: bytes, nextAttemptAt: null, error: null };
    if (prepareMail) {
      if (![sender, replyTo].every(value => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value))) {
        throw Object.assign(new Error('Remitente o respuesta verificados no configurados'), { permanent: true });
      }
      bridge.mailOutbox = { state: 'prepared', recipient: order.email, sender,
        pdfSha256: pdf.pdf_sha256, replyTo };
    }
    await save(bridge);
    return true;
  } catch (error) {
    if (error instanceof AccountInactive) throw error;
    const decision = retryDecision(order.bridge.attempts, error, now.getTime());
    const { owner: oldOwner, leaseUntil, ...previous } = order.bridge;
    await save({ ...previous, state: decision.state, nextAttemptAt: decision.nextAttemptAt,
      error: String(error.message).slice(0, 250) });
    return false;
  }
}

module.exports = { parseOrder, submit, claim, workOne, postalReviewRequired, rateKeys, assertAccountActive, AccountInactive, SENDER_HOST, ObjectId };
