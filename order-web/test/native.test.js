const test = require('node:test');
const assert = require('node:assert/strict');
const { MongoClient, ObjectId } = require('mongodb');
const http = require('node:http');
const { randomUUID } = require('node:crypto');
const { migrate, assertHealthy } = require('../migration');
const { submit, claim, workOne, postalReviewRequired, parseOrder, assertAccountActive } = require('../lib');
const { listen } = require('../server');
const { main: appOperation } = require('../ops');
const SECRET = 'synthetic-only-32-character-hmac-test';
const bridgeConfig = { company_id: 1, product_id: 6, pricelist_id: 1 };
const guardedOdoo = () => ({ health: async () => ({ status: 'ok', version: '18.0.1.4.0', currency: 'EUR', ...bridgeConfig }),
  reconcile: async () => { throw new Error('Postal hold must not call Odoo reconcile'); },
  importQuotation: async () => { throw new Error('Postal hold must not import Odoo quote'); } });
const submitOrder = ({ db, accountId, ip, body: payload }) => submit({ db, accountId, ip, rateSecret: SECRET, body: payload });

async function seedView(db, accountId) {
  await db.collection('accounts').insertOne({ _id: accountId, status: 'active', deletion: {},
    providerSecret: 'must never be exposed to restricted role' });
  await db.createCollection('amarvida_order_account_state', { viewOn: 'accounts', pipeline: [
    { $match: { _id: accountId } },
    { $project: { _id: 1, status: 1, 'deletion.requestedAt': 1 } },
  ] });
}

const body = () => ({ company: 'Empresa sintética', contactName: 'Contacto sintético', email: 'test@example.invalid',
  phone: '', address: 'Calle Ficticia 1', postalCode: '28001', city: 'Madrid', country: 'España',
  notes: '', boxes: 3, termsAccepted: true, website: '', idempotencyKey: randomUUID() });

test('real replica set: immutable migration, idempotency, scoped orders, limits and leases', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId(), otherAccount = new ObjectId();
  try {
    await seedView(db, accountId);
    await assert.rejects(assertHealthy(db), /ledger/);
    await migrate(db); await migrate(db); await assertHealthy(db);
    const request = body();
    const first = await submitOrder({ db, accountId, ip: 'synthetic-hash', body: request });
    assert.equal(first.code, 201);
    assert.deepEqual(await submitOrder({ db, accountId, ip: 'synthetic-hash', body: request }), { code: 200, reference: first.reference });
    assert.equal((await submitOrder({ db, accountId, ip: 'synthetic-hash', body: { ...request, boxes: 7 } })).code, 409);
    const stored = await db.collection('orderrequests').findOne({ accountId, reference: first.reference });
    assert.equal(stored.status, 'pending');
    assert.equal(stored.country, 'ES');
    assert.deepEqual([stored.units, stored.paidUnits, stored.freeUnits, stored.grams, stored.subtotalCents], [18, 9, 9, 55800, 16461]);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 1);
    await assert.rejects(submitOrder({ db, accountId: otherAccount, ip: 'synthetic-hash', body: request }), /Account missing/);
    const lease = await claim(db, accountId, 'worker-1');
    assert.equal(lease.reference, first.reference);
    assert.equal(await claim(db, accountId, 'worker-2'), null);
    await assert.rejects(claim(db, otherAccount, 'worker-2'), /Account missing/);
    const pending = await db.collection('orderrequests').findOne({ accountId });
    assert.equal(pending.bridge.owner, 'worker-1');
    assert.equal(pending.bridge.state, 'processing');
    for (let n = 0; n < 4; n++) {
      assert.equal((await submitOrder({ db, accountId, ip: 'synthetic-hash', body: body() })).code, 201);
    }
    assert.equal((await submitOrder({ db, accountId, ip: 'synthetic-hash', body: body() })).code, 429);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 5);
    assert.equal(await db.collection('orderrequestlimits').countDocuments({ accountId, key: /^ip:/ }), 1);
    assert.equal(await db.collection('orderrequestlimits').countDocuments({ accountId, key: /test@example.invalid/ }), 0);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('invalid input, unknown countries and missing terms fail before writing', () => {
  for (const change of [{ termsAccepted: false }, { website: 'bot' }, { boxes: 101 },
    { country: 'Inventado' }, { price: 0 }, { address: '' }]) {
    assert.throws(() => parseOrder({ ...body(), ...change }));
  }
});

test('mainland and Balearics pass postal precheck; held destinations do not', () => {
  for (const postal of ['01001', '07001', '28001', '50001']) {
    assert.equal(postalReviewRequired('ES', postal), false);
  }
  for (const postal of ['abcde', '1234', '00001', '53001', '35001', '38001', '51001', '52001']) {
    assert.equal(postalReviewRequired('ES', postal), true);
  }
});

test('standalone account lifecycle view denies paused, deleting, missing and unrelated accounts', async () => {
  const client = new MongoClient(process.env.MONGODB_URI);
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await seedView(db, accountId);
    await migrate(db);
    await assertAccountActive(db, accountId);
    await assert.rejects(assertAccountActive(db, new ObjectId()), /Account missing/);
    await db.collection('accounts').updateOne({ _id: accountId }, { $set: { status: 'paused' } });
    await assert.rejects(submitOrder({ db, accountId, ip: 'one', body: body() }), /Account missing/);
    await assert.rejects(claim(db, accountId, 'worker'), /Account missing/);
    await db.collection('accounts').updateOne({ _id: accountId }, { $set: { status: 'active', 'deletion.requestedAt': new Date() } });
    await assert.rejects(submitOrder({ db, accountId, ip: 'one', body: body() }), /Account missing/);
    await db.collection('accounts').deleteOne({ _id: accountId });
    await assert.rejects(assertAccountActive(db, accountId), /Account missing/);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 0);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('legacy mango order without bridge is claimed once; other offers are untouched', async () => {
  const client = new MongoClient(process.env.MONGODB_URI);
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await seedView(db, accountId); await migrate(db);
    const legacy = { accountId, offer: 'mango-1mas1', status: 'pending', reference: randomUUID(),
      idempotencyKey: randomUUID(), country: 'España', createdAt: new Date() };
    await db.collection('orderrequests').insertMany([legacy,
      { ...legacy, _id: new ObjectId(), reference: randomUUID(), idempotencyKey: randomUUID(), offer: 'other' }]);
    const first = await claim(db, accountId, 'one');
    assert.equal(first.reference, legacy.reference);
    assert.equal(first.bridge.version, 1);
    assert.equal(await claim(db, accountId, 'two'), null);
    assert.equal((await db.collection('orderrequests').findOne({ offer: 'other' })).bridge, undefined);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('pre-existing Mongoose index name is reused; checksum, options and lock fail closed', async () => {
  const client = new MongoClient(process.env.MONGODB_URI);
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const bad = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  try {
    await db.collection('orderrequests').createIndex({ accountId: 1, idempotencyKey: 1 },
      { unique: true, name: 'accountId_1_idempotencyKey_1' });
    await db.collection('orderrequests').createIndex({ accountId: 1, createdAt: -1 },
      { name: 'accountId_1_createdAt_-1' });
    await db.collection('orderbridgemigrationlocks').insertOne({ _id: 'schema', token: 'other',
      expiresAt: new Date(Date.now() + 180000) });
    await assert.rejects(migrate(db), /locked/);
    await db.collection('orderbridgemigrationlocks').deleteOne({ _id: 'schema' });
    await migrate(db); await migrate(db); await assertHealthy(db);
    assert.equal((await db.collection('orderrequests').indexes()).filter(index =>
      JSON.stringify(index.key) === JSON.stringify({ accountId: 1, idempotencyKey: 1 }))[0].name,
      'accountId_1_idempotencyKey_1');
    await db.collection('orderbridgemigrations').updateOne({}, { $set: { checksum: 'tampered' } });
    await assert.rejects(assertHealthy(db), /ledger/);
    await assert.rejects(migrate(db), /checksum/);
    await bad.collection('orderrequests').createIndex({ accountId: 1, idempotencyKey: 1 }, { unique: false });
    await assert.rejects(migrate(bad), /Incompatible/);
  } finally { await db.dropDatabase(); await bad.dropDatabase(); await client.close(); }
});

test('restricted account view role cannot read raw accounts, contacts or campaigns', async () => {
  if (!process.env.MONGODB_TEST_AUTH) return; // auth suite runs on standalone and replica set in CI
  const root = new MongoClient(process.env.MONGODB_URI);
  await root.connect();
  const dbname = `amarvida_synthetic_${randomUUID().replaceAll('-', '')}`;
  const db = root.db(dbname);
  const accountId = new ObjectId();
  let scoped;
  try {
    await seedView(db, accountId);
    await db.command({ createRole: 'bridge_view', privileges: [
      { resource: { db: dbname, collection: 'amarvida_order_account_state' }, actions: ['find'] },
    ], roles: [] });
    await db.command({ createUser: 'bridge_test', pwd: 'synthetic-only-restricted-role-test', roles: ['bridge_view'] });
    scoped = new MongoClient(`mongodb://bridge_test:synthetic-only-restricted-role-test@127.0.0.1:27017/${dbname}?authSource=${dbname}${process.env.MONGODB_TEST_REPLICA ? '&replicaSet=rs0' : ''}`);
    await scoped.connect();
    await assertAccountActive(scoped.db(dbname), accountId);
    for (const collection of ['accounts', 'contacts', 'campaigns']) {
      await assert.rejects(scoped.db(dbname).collection(collection).findOne({}), /not authorized/i);
    }
  } finally { if (scoped) await scoped.close(); await db.dropDatabase(); await root.close(); }
});

test('real replica set: email/day and account-global/day budgets reject excess without an order', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await seedView(db, accountId);
    await migrate(db);
    for (let n = 0; n < 5; n++) {
      assert.equal((await submitOrder({ db, accountId, ip: `different-ip-${n}`, body: body() })).code, 201);
    }
    assert.equal((await submitOrder({ db, accountId, ip: 'different-ip-6', body: body() })).code, 429);
    for (let n = 5; n < 100; n++) {
      assert.equal((await submitOrder({ db, accountId, ip: `different-ip-${n}`,
        body: { ...body(), email: `test${n}@example.invalid` } })).code, 201);
    }
    assert.equal((await submitOrder({ db, accountId, ip: 'different-ip-101',
      body: { ...body(), email: 'last@example.invalid' } })).code, 429);
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 100);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('real Mongo: hold invalid Spanish postal/province before import, keeping durable pending orders', async () => {
  const client = new MongoClient(process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0');
  await client.connect();
  const db = client.db(`amarvida_synthetic_${randomUUID().replaceAll('-', '')}`);
  const accountId = new ObjectId();
  try {
    await seedView(db, accountId);
    await migrate(db);
    for (const [index, postalCode] of ['abcde', '1234', '00001', '53001', '35001', '38001', '51001', '52001'].entries()) {
      const request = { ...body(), postalCode, email: `postal${index}@example.invalid` };
      await submitOrder({ db, accountId, ip: `synthetic-ip-${index}`, body: request });
      assert.equal(await workOne({ db, accountId, owner: 'one', odoo: guardedOdoo(), bridgeConfig,
        approvedCountries: ['ES'] }), false);
      const failed = await db.collection('orderrequests').findOne({ accountId, idempotencyKey: request.idempotencyKey });
      assert.equal(failed.bridge.state, 'manual_reconcile');
      assert.equal(failed.bridge.mailOutbox, undefined);
      assert.equal(failed.status, 'pending');
    }
    assert.equal(await db.collection('orderrequests').countDocuments({ accountId }), 8);
  } finally { await db.dropDatabase(); await client.close(); }
});

test('HTTP page and guarded POST use synthetic account only; no public UUID lookup', async () => {
  const dbname = `amarvida_synthetic_${randomUUID().replaceAll('-', '')}`;
  const accountId = new ObjectId();
  const setup = new MongoClient(process.env.MONGODB_URI);
  await setup.connect();
  await seedView(setup.db(dbname), accountId);
  await setup.close();
  const appConfig = { MONGODB_URI: process.env.MONGODB_URI,
    MONGODB_DB: dbname, ACCOUNT_ID: accountId.toHexString() };
  assert.deepEqual(await appOperation('migrate', appConfig), { status: 'ok', command: 'migrate' });
  assert.deepEqual(await appOperation('db-check', appConfig), { status: 'ok', command: 'db-check' });
  assert.deepEqual(await appOperation('errors', appConfig), { status: 'ok', command: 'errors',
    counts: { manual_reconcile: 0, retry: 0 } });
  const app = await listen({ PUBLIC_ORIGIN: 'https://pedido.amarvidamango.com', ACCOUNT_ID: accountId.toHexString(),
    MONGODB_URI: process.env.MONGODB_URI || 'mongodb://127.0.0.1:27017/?replicaSet=rs0',
    MONGODB_DB: dbname, RATE_HASH_KEY: SECRET, PORT: '0',
    OPERATOR_TOKEN: 'synthetic-only-operator-token-32-characters' });
  await new Promise(resolve => app.server.once('listening', resolve));
  const url = `http://127.0.0.1:${app.server.address().port}`;
  try {
    assert.deepEqual(await appOperation('health', { APP_URL: url }), { status: 'ok', command: 'health' });
    assert.deepEqual(await appOperation('release-check', { ...appConfig, APP_URL: url }),
      { status: 'ok', command: 'release-check' });
    const healthy = await fetch(`${url}/healthz`);
    assert.equal(healthy.status, 200);
    assert.deepEqual(await healthy.json(), { status: 'ok' });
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
    await app.client.db(dbname).collection('accounts').updateOne({ _id: accountId }, { $set: { status: 'paused' } });
    assert.equal((await fetch(`${url}/healthz`)).status, 503);
    await assert.rejects(appOperation('release-check', { ...appConfig, APP_URL: url }), /Account missing/);
    assert.equal((await post('https://pedido.amarvidamango.com', body())).status, 403);
    assert.equal((await fetch(`${url}/internal/bridges`, { headers: { authorization: 'Bearer synthetic-only-operator-token-32-characters' } })).status, 404);
    await app.client.db(dbname).collection('accounts').updateOne({ _id: accountId }, { $set: { status: 'active' } });
    assert.equal((await fetch(`${url}/healthz`)).status, 200);
    const split = { ...body(), company: 'Compañía sintética',
      address: 'Dirección con acento', notes: 'Primera\r\nSegunda' };
    const encoded = Buffer.from(JSON.stringify(split));
    const accented = encoded.indexOf(Buffer.from('ñ'));
    assert.ok(accented > 0);
    const responseStatus = await new Promise((resolve, reject) => {
      const requestStream = http.request(`${url}/api/pedido`, { method: 'POST',
        headers: { origin: 'https://pedido.amarvidamango.com', 'content-type': 'application/json' } }, response => {
        response.resume(); response.on('end', () => resolve(response.statusCode));
      });
      requestStream.on('error', reject);
      requestStream.write(encoded.subarray(0, accented + 1));
      setImmediate(() => requestStream.end(encoded.subarray(accented + 1)));
    });
    assert.equal(responseStatus, 201);
    const saved = await app.client.db(dbname).collection('orderrequests').findOne({ accountId, idempotencyKey: split.idempotencyKey });
    assert.equal(saved.company, split.company);
    assert.equal(saved.address, split.address);
    assert.equal(saved.notes, 'Primera\nSegunda');
    await app.client.db(dbname).collection('orderbridgemigrations').updateOne({}, { $set: { checksum: 'invalid' } });
    const unavailable = await fetch(`${url}/healthz`);
    assert.equal(unavailable.status, 503);
    assert.deepEqual(await unavailable.json(), { status: 'unavailable' });
  } finally { await app.client.db(dbname).dropDatabase(); await app.close(); }
});
