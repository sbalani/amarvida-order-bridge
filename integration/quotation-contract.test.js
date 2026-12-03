const test = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { canonicalRequest, reconcileOrImport, verifyProforma, retryDecision } = require('./quotation-contract');

const order = { order_uuid: '8b02c980-b4a9-4db4-b4b2-3649d35b1b19', name: ' Synthetic Buyer ', email: 'Buyer@Example.Invalid ', boxes: 2 };
function quote(hash) {
  return { order_id: 24, order_uuid: order.order_uuid, request_hash: hash, state: 'draft', currency: 'EUR', untaxed: '109.74' };
}

test('canonical normalization and server offer contract', () => {
  const { payload, hash } = canonicalRequest(order);
  assert.equal(payload.email, 'buyer@example.invalid');
  assert.equal(hash, createHash('sha256').update(JSON.stringify({ boxes: 2, email: 'buyer@example.invalid', name: 'Synthetic Buyer', order_uuid: order.order_uuid })).digest('hex'));
  assert.throws(() => canonicalRequest({ ...order, price: 0 }), /unexpected/);
  assert.throws(() => canonicalRequest({ ...order, boxes: 3 }), /invalid/);
});

test('reconciles an earlier commit without another import', async () => {
  const { hash } = canonicalRequest(order);
  let imports = 0;
  const result = await reconcileOrImport({ reconcile: async () => quote(hash), importQuotation: async () => { imports++; } }, order);
  assert.equal(result.order_id, 24);
  assert.equal(imports, 0);
});

test('lost reply after commit reconciles by UUID and hash', async () => {
  const { hash } = canonicalRequest(order);
  let calls = 0;
  const result = await reconcileOrImport({
    reconcile: async () => (++calls === 1 ? false : quote(hash)),
    importQuotation: async () => { const error = new Error('timeout'); error.ambiguous = true; throw error; },
  }, order);
  assert.equal(result.order_id, 24);
  assert.equal(calls, 2);
});

test('unknown outcome with no visible quote stops for manual reconciliation', async () => {
  await assert.rejects(reconcileOrImport({
    reconcile: async () => false,
    importQuotation: async () => { const error = new Error('timeout'); error.ambiguous = true; throw error; },
  }, order), /manual reconciliation/);
});

test('tampered totals and crossed attachments fail closed', async () => {
  const { hash } = canonicalRequest(order);
  await assert.rejects(reconcileOrImport({ reconcile: async () => ({ ...quote(hash), untaxed: '0' }) }, order), /mismatch/);
  const bytes = Buffer.from('%PDF synthetic');
  const pdf = { order_id: 24, order_uuid: order.order_uuid, request_hash: hash, pdf_base64: bytes.toString('base64'), pdf_sha256: createHash('sha256').update(bytes).digest('hex') };
  assert.deepEqual(verifyProforma(pdf, quote(hash)), bytes);
  assert.throws(() => verifyProforma({ ...pdf, order_id: 25 }, quote(hash)), /ownership/);
  assert.throws(() => verifyProforma({ ...pdf, pdf_sha256: '0' }, quote(hash)), /integrity/);
});

test('retries are bounded; ambiguity is gated', () => {
  assert.equal(retryDecision(1, {}, 0).nextAttemptAt.getTime(), 30_000);
  assert.equal(retryDecision(5, {}).state, 'manual_reconcile');
  assert.equal(retryDecision(1, { ambiguous: true }).state, 'manual_reconcile');
});
