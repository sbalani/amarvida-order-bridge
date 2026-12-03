const { createHash, randomUUID } = require('node:crypto');
const { ObjectId } = require('mongodb');
const { canonicalRequest, reconcileOrImport, verifyProforma, retryDecision } = require('../integration/quotation-contract');

const OFFER = 'mango-1mas1';
const TERMS = 'pedido-2026-12';
const SENDER_HOST = 'https://pedido.amarvidamango.com';
const FIELDS = ['company', 'contactName', 'email', 'phone', 'address', 'postalCode', 'city', 'country', 'notes', 'boxes'];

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

function rateKeys(values, ip, now) {
  const quarter = Math.floor(now.getTime() / 900000);
  const day = now.toISOString().slice(0, 10);
  return [[`ip:${ip}:${quarter}`, 5, new Date((quarter + 1) * 900000)],
    [`email:${values.email}:${day}`, 5, new Date(Date.parse(day + 'T00:00:00Z') + 86400000)],
    [`global:${day}`, 100, new Date(Date.parse(day + 'T00:00:00Z') + 86400000)]];
}

async function submit({ client, db, accountId, ip, body, now = new Date() }) {
  const { values, requestHash, idempotencyKey } = parseOrder(body);
  const session = client.startSession();
  try {
    return await session.withTransaction(async () => {
      const orders = db.collection('orderrequests');
      const existing = await orders.findOne({ accountId, idempotencyKey }, { session });
      if (existing) {
        if (existing.requestHash !== requestHash) return { code: 409 };
        return { code: 200, reference: existing.reference };
      }
      for (const [key, limit, expiresAt] of rateKeys(values, ip, now)) {
        const result = await db.collection('orderrequestlimits').findOneAndUpdate(
          { accountId, key, count: { $lt: limit } },
          { $inc: { count: 1 }, $setOnInsert: { accountId, key, expiresAt } },
          { upsert: true, returnDocument: 'after', session });
        if (!result) throw Object.assign(new Error('Límite alcanzado'), { status: 429 });
      }
      const reference = randomUUID();
      await orders.insertOne({ accountId, reference, idempotencyKey, requestHash, offer: OFFER,
        status: 'pending', ...values, units: values.boxes * 6, paidUnits: values.boxes * 3,
        freeUnits: values.boxes * 3, grams: values.boxes * 18600, subtotalCents: values.boxes * 5487,
        termsVersion: TERMS, termsAcceptedAt: now, createdAt: now, updatedAt: now,
        bridge: { state: 'pending', attempts: 0, nextAttemptAt: now, version: 0 } }, { session });
      return { code: 201, reference };
    });
  } catch (error) {
    if (error.code === 11000) {
      const existing = await db.collection('orderrequests').findOne({ accountId, idempotencyKey });
      if (existing) return existing.requestHash === requestHash ? { code: 200, reference: existing.reference } : { code: 409 };
      return { code: 429 };
    }
    throw error;
  } finally { await session.endSession(); }
}

async function claim(db, accountId, owner, now = new Date()) {
  return db.collection('orderrequests').findOneAndUpdate({ accountId,
    $or: [{ 'bridge.state': { $in: ['pending', 'retry'] }, 'bridge.nextAttemptAt': { $lte: now } },
      { 'bridge.state': 'processing', 'bridge.leaseUntil': { $lte: now } }] },
  { $set: { 'bridge.state': 'processing', 'bridge.owner': owner,
    'bridge.leaseUntil': new Date(now.getTime() + 120000), updatedAt: now },
    $inc: { 'bridge.version': 1, 'bridge.attempts': 1 } },
  { sort: { createdAt: 1 }, returnDocument: 'after' });
}

async function workOne({ db, accountId, owner, odoo, approvedCountries = [], prepareMail = false, sender = '', replyTo = '', now = new Date() }) {
  const order = await claim(db, accountId, owner, now);
  if (!order) return false;
  const match = { _id: order._id, accountId, 'bridge.owner': owner, 'bridge.version': order.bridge.version, 'bridge.state': 'processing' };
  const save = async bridge => {
    const result = await db.collection('orderrequests').updateOne(match, { $set: { bridge, updatedAt: new Date() } });
    if (result.matchedCount !== 1) throw new Error('Lease perdida; detener trabajador');
  };
  try {
    const raw = { order_uuid: order.reference, ...Object.fromEntries(FIELDS.map(k => [k, order[k] ?? ''])) };
    const { payload } = canonicalRequest(raw);
    if (!approvedCountries.includes(payload.country)) throw Object.assign(new Error('Destino o impuestos pendientes de revisión'), { permanent: true });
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
    const decision = retryDecision(order.bridge.attempts, error, now.getTime());
    const { owner: oldOwner, leaseUntil, ...previous } = order.bridge;
    await save({ ...previous, state: decision.state, nextAttemptAt: decision.nextAttemptAt,
      error: String(error.message).slice(0, 250) });
    return false;
  }
}

module.exports = { parseOrder, submit, claim, workOne, rateKeys, SENDER_HOST, ObjectId };
