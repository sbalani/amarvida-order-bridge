const test = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { canonicalRequest, reconcileOrImport, verifyProforma, retryDecision } = require('./quotation-contract');

const order = { order_uuid: '8b02c980-b4a9-4db4-b4b2-3649d35b1b19', company: 'Synthetic buyer SL',
  contactName: ' Synthetic Buyer ', email: 'Buyer@Example.Invalid ', phone: '+34910000000',
  address: 'Calle Sintética 1', postalCode: '28001', city: 'Madrid', country: 'es', notes: 'Revisión', boxes: 2 };
function quote(hash, boxes = 2) {
  return { order_id: 24, order_uuid: order.order_uuid, request_hash: hash, state: 'draft', currency: 'EUR', untaxed: `${Math.floor(boxes * 5487 / 100)}.${String(boxes * 5487 % 100).padStart(2, '0')}` };
}

test('canonical normalization and server offer contract', () => {
  const { payload, hash } = canonicalRequest(order);
  assert.equal(payload.email, 'buyer@example.invalid');
  assert.equal(payload.country, 'ES');
  assert.equal(canonicalRequest({ ...order, country: 'España' }).hash, hash);
  assert.equal(payload.contactName, 'Synthetic Buyer');
  assert.equal(hash, createHash('sha256').update(JSON.stringify(Object.fromEntries(Object.entries(payload).sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0)))).digest('hex'));
  // Independent Python json.dumps(sort_keys=True, ensure_ascii=False) vector.
  assert.equal(hash, '5753dc82cdbc24e494e64b733001a8eb86a653d22c6a8a0eb3273c709ab67699');
  assert.throws(() => canonicalRequest({ ...order, price: 0 }), /unexpected/);
  assert.throws(() => canonicalRequest({ ...order, boxes: 101 }), /invalid/);
  assert.throws(() => canonicalRequest({ ...order, address: '' }), /invalid/);
  assert.throws(() => canonicalRequest({ ...order, country: 'Spain' }), /invalid/);
  assert.notEqual(canonicalRequest({ ...order, address: 'Otra calle' }).hash, hash);
  assert.throws(() => canonicalRequest({ ...order, company: undefined }), /invalid/);
  assert.equal(canonicalRequest({ ...order, notes: 'Uno\r\nDos' }).hash,
    canonicalRequest({ ...order, notes: 'Uno\nDos' }).hash);
  assert.throws(() => canonicalRequest({ ...order, address: 'Calle\nsegunda' }), /invalid/);
  assert.throws(() => canonicalRequest({ ...order, notes: 'Uno\rDos' }), /invalid/);
});

test('one to one hundred boxes use exact cent totals', async () => {
  for (const boxes of [1, 3, 7, 100]) {
    const request = { ...order, boxes };
    const { hash } = canonicalRequest(request);
    assert.equal((await reconcileOrImport({ reconcile: async () => quote(hash, boxes) }, request)).order_id, 24);
  }
  for (const boxes of [0, 101, 2.5, true]) assert.throws(() => canonicalRequest({ ...order, boxes }), /invalid/);
  const { hash } = canonicalRequest({ ...order, boxes: 100 });
  await assert.rejects(reconcileOrImport({ reconcile: async () => ({ ...quote(hash, 100), untaxed: '5487.01' }) }, { ...order, boxes: 100 }), /mismatch/);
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

test('repeatable-read losing insert reconciles in a fresh RPC', async () => {
  const { hash } = canonicalRequest(order);
  let lookups = 0;
  let imports = 0;
  const result = await reconcileOrImport({
    reconcile: async () => ++lookups === 1 ? false : quote(hash),
    importQuotation: async () => { imports++; return { reconcile_required: true, order_uuid: order.order_uuid, request_hash: hash }; },
  }, order);
  assert.equal(result.order_id, 24);
  assert.equal(imports, 1);
  assert.equal(lookups, 2);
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
