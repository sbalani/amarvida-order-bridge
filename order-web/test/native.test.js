const test = require('node:test');
const assert = require('node:assert/strict');
const { MongoClient, ObjectId } = require('mongodb');
const { randomUUID } = require('node:crypto');
const { migrate, assertHealthy } = require('../migration');
const { submit, claim, workOne, parseOrder } = require('../lib');
const { listen } = require('../server');

const body = () => ({ company: 'Empresa sintética', contactName: 'Contacto sintético', email: 'test@example.invalid',
  phone: '', address: 'Calle Ficticia 1', postalCode: '28001', city: 'Madrid', country: 'España',
  notes: '', boxes: 3, termsAccepted: true, website: '', idempotencyKey: randomUUID() });

test('real replica set: immutable migration, idempotency, scoped orders, limits and leases', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId(), otherAccount = new ObjectId();
  try {
    await assert.rejects(assertHealthy(db), /ledger/);
    await migrate(db); await migrate(db); await assertHealthy(db);
    const request = body();
    const first = await submit({ client, db, accountId, ip: 'synthetic-hash', body: request });
    assert.equal(first.code, 201);
    assert.deepEqual(await submit({ client, db, accountId, ip: 'synthetic-hash', body: request }), { code: 200, reference: first.reference });
    assert.equal((await submit({ client, db, accountId, ip: 'synthetic-hash', body: { ...request, boxes: 7 } })).code, 409);
    const stored = await db.collection('orderrequests').findOne({ accountId, reference: first.reference });
    assert.equal(stored.status, 'pending');
    assert.equal(stored.country, 'ES');
    assert.deepEqual([stored.units, stored.paidUnits, stored.freeUnits, stored.grams, stored.subtotalCents], [18, 9, 9, 55800, 16461]);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 1);
    const second = await submit({ client, db, accountId: otherAccount, ip: 'synthetic-hash', body: request });
    assert.equal(second.code, 201);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId: otherAccount }), 1);
    const lease = await claim(db, accountId, 'worker-1');
    assert.equal(lease.reference, first.reference);
    assert.equal(await claim(db, accountId, 'worker-2'), null);
    assert.equal(await claim(db, otherAccount, 'worker-2') !== null, true);
    const pending = await db.collection('orderrequests').findOne({ accountId });
    assert.equal(pending.bridge.owner, 'worker-1');
    assert.equal(pending.bridge.state, 'processing');
    for (let n = 0; n < 4; n++) {
      assert.equal((await submit({ client, db, accountId, ip: 'synthetic-hash', body: body() })).code, 201);
    }
    assert.equal((await submit({ client, db, accountId, ip: 'synthetic-hash', body: body() })).code, 429);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 5);
    assert.equal(await db.collection('orderrequestlimits').countDocuments({ accountId, key: /^ip:/ }), 1);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('invalid input, unknown countries and missing terms fail before writing', () => {
  for (const change of [{ termsAccepted: false }, { website: 'bot' }, { boxes: 101 },
    { country: 'Inventado' }, { price: 0 }, { address: '' }]) {
    assert.throws(() => parseOrder({ ...body(), ...change }));
  }
});

test('real replica set: email/day and account-global/day budgets reject excess without an order', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await migrate(db);
    for (let n = 0; n < 5; n++) {
      assert.equal((await submit({ client, db, accountId, ip: `different-ip-${n}`, body: body() })).code, 201);
    }
    assert.equal((await submit({ client, db, accountId, ip: 'different-ip-6', body: body() })).code, 429);
    for (let n = 5; n < 100; n++) {
      assert.equal((await submit({ client, db, accountId, ip: `different-ip-${n}`,
        body: { ...body(), email: `test${n}@example.invalid` } })).code, 201);
    }
    assert.equal((await submit({ client, db, accountId, ip: 'different-ip-101',
      body: { ...body(), email: 'last@example.invalid' } })).code, 429);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 100);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('real replica set: worker reclaims lease, gates tax destination and never prepares mail by default', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await migrate(db);
    const request = body();
    await submit({ client, db, accountId, ip: 'synthetic-hash', body: request });
    assert.equal(await workOne({ db, accountId, owner: 'one', odoo: {}, approvedCountries: [] }), false);
    const failed = await db.collection('orderrequests').findOne({ accountId });
    assert.equal(failed.bridge.state, 'manual_reconcile');
    assert.equal(failed.bridge.mailOutbox, undefined);
    assert.equal(failed.status, 'pending');
  } finally { await db.dropDatabase(); await client.close(); }
});

test('HTTP page and guarded POST use synthetic account only; no public UUID lookup', async () => {
  const dbname = `amarvida_synthetic_${randomUUID().replaceAll('-', '')}`;
  const accountId = new ObjectId();
  const app = await listen({ PUBLIC_ORIGIN: 'https://pedido.amarvidamango.com', ACCOUNT_ID: accountId.toHexString(),
    MONGODB_URI: process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0',
    MONGODB_DB: dbname, RATE_HASH_KEY: 'synthetic-only-32-character-hmac-test', PORT: '0',
    OPERATOR_TOKEN: 'synthetic-only-operator-token-32-characters' });
  await new Promise(resolve => app.server.once('listening', resolve));
  const url = `http://127.0.0.1:${app.server.address().port}`;
  try {
    const page = await fetch(url);
    assert.equal(page.status, 200);
    assert.match(await page.text(), /3 pagadas y 3 gratis/);
    const request = body();
    const post = (origin, payload) => fetch(`${url}/api/pedido`, { method: 'POST',
      headers: { origin, 'content-type': 'application/json' }, body: JSON.stringify(payload) });
    assert.equal((await post('https://unrelated.invalid', request)).status, 403);
    const response = await post('https://pedido.amarvidamango.com', request);
    assert.equal(response.status, 201);
    const { reference } = await response.json();
    assert.equal((await fetch(`${url}/api/pedido/${reference}`)).status, 404);
    assert.equal((await fetch(`${url}/internal/bridges`)).status, 404);
    assert.equal((await fetch(`${url}/internal/bridges`, { headers: { authorization: 'Bearer synthetic-only-operator-token-32-characters' } })).status, 200);
    assert.equal((await fetch(`${url}/internal/orders/${reference}/pdf`, { headers: { authorization: 'Bearer synthetic-only-operator-token-32-characters', 'x-request-hash': '0'.repeat(64) } })).status, 404);
    assert.equal((await post('https://pedido.amarvidamango.com', request)).status, 200);
  } finally { await app.client.db(dbname).dropDatabase(); await app.close(); }
});
