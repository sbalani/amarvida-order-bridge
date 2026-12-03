// Run in CI only: synthetic Mongo replica set + committed synthetic Odoo HTTP.
const assert = require('node:assert/strict');
const { MongoClient, ObjectId, Binary } = require('mongodb');
const { randomUUID } = require('node:crypto');
const { migrate, assertHealthy } = require('../migration');
const { submit, workOne } = require('../lib');
const { listen } = require('../server');
const { createOdoo } = require('../odoo');
const { main: appOperation } = require('../ops');

async function main() {
  const uri = process.env.MONGODB_URI;
  if (!uri) throw new Error('Synthetic Mongo URI required');
  const client = new MongoClient(uri);
  await client.connect();
  const name = `amarvida_synthetic_${randomUUID().replaceAll('-', '')}`;
  const db = client.db(name);
  const accountId = new ObjectId();
  let app;
  try {
    await db.collection('accounts').insertOne({ _id: accountId, status: 'active', deletion: {} });
    await db.createCollection('amarvida_order_account_state', { viewOn: 'accounts', pipeline: [
      { $match: { _id: accountId } },
      { $project: { _id: 1, status: 1, 'deletion.requestedAt': 1 } },
    ] });
    await migrate(db); await assertHealthy(db);
    const body = { company: 'Empresa sintética', contactName: 'Contacto sintético',
      email: 'worker@example.invalid', phone: '', address: 'Calle Ficticia 4', postalCode: '28001',
      city: 'Madrid', country: 'España', notes: '', boxes: 7, website: '', termsAccepted: true,
      idempotencyKey: randomUUID() };
    const { reference, code } = await submit({ db, accountId, ip: 'synthetic-only-ip-hash',
      rateSecret: 'synthetic-only-rate-key-with-32-characters', body });
    assert.equal(code, 201);
    const odoo = await createOdoo({ url: 'http://127.0.0.1:8069', db: 'amarvida_bridge_synthetic',
      login: 'synthetic-bridge-http', password: 'synthetic-only-http-test' });
    const healthy = await odoo.health();
    const bridgeConfig = { company_id: healthy.company_id, product_id: healthy.product_id,
      pricelist_id: healthy.pricelist_id };
    assert.deepEqual(await appOperation('bridge-check', {
      ODOO_URL: 'http://127.0.0.1:8069', ODOO_DB: 'amarvida_bridge_synthetic',
      ODOO_LOGIN: 'synthetic-bridge-http', ODOO_PASSWORD: 'synthetic-only-http-test',
      ODOO_COMPANY_ID: String(bridgeConfig.company_id), ODOO_PRODUCT_ID: String(bridgeConfig.product_id),
      ODOO_PRICELIST_ID: String(bridgeConfig.pricelist_id),
    }), { status: 'ok', command: 'bridge-check' });
    assert.equal(await workOne({ db, accountId, owner: 'synthetic-worker', odoo, bridgeConfig,
      approvedCountries: ['ES'] }), true);
    const order = await db.collection('orderrequests').findOne({ accountId, reference });
    assert.equal(order.status, 'pending');
    assert.equal(order.subtotalCents, 38409);
    assert.equal(order.bridge.state, 'ready');
    assert.equal(order.bridge.quote.name.startsWith('S'), true);
    assert.equal(order.bridge.mailOutbox, undefined); // default-off; no send transport exists
    assert.equal(order.bridge.pdf instanceof Binary, true);
    assert.equal(order.bridge.pdf.buffer.subarray(0, 4).toString(), '%PDF');
    assert.equal((await odoo.reconcile(reference, order.bridge.quote.requestHash)).order_id, order.bridge.quote.id);
    const { _id, bridge, ...legacyFields } = order;
    const legacyReference = randomUUID();
    await db.collection('orderrequests').insertOne({ ...legacyFields, reference: legacyReference,
      idempotencyKey: randomUUID(), email: 'legacy@example.invalid', country: 'España',
      createdAt: new Date(Date.now() + 1000) });
    assert.equal(await workOne({ db, accountId, owner: 'synthetic-worker', odoo, bridgeConfig,
      approvedCountries: ['ES'] }), true);
    const legacy = await db.collection('orderrequests').findOne({ accountId, reference: legacyReference });
    assert.equal(legacy.status, 'pending');
    assert.equal(legacy.bridge.state, 'ready');
    assert.equal(legacy.bridge.mailOutbox, undefined);
    assert.equal(legacy.bridge.pdf.buffer.subarray(0, 4).toString(), '%PDF');
    app = await listen({ PUBLIC_ORIGIN: 'https://pedido.amarvidamango.com', ACCOUNT_ID: accountId.toHexString(),
      MONGODB_URI: uri, MONGODB_DB: name, RATE_HASH_KEY: 'synthetic-only-rate-key-with-32-characters',
      OPERATOR_TOKEN: 'synthetic-only-operator-token-32-characters', PORT: '0',
      WORKER_ENABLED: 'true', ODOO_URL: 'http://127.0.0.1:8069', ODOO_DB: 'amarvida_bridge_synthetic',
      ODOO_COMPANY_ID: String(bridgeConfig.company_id), ODOO_PRODUCT_ID: String(bridgeConfig.product_id),
      ODOO_PRICELIST_ID: String(bridgeConfig.pricelist_id),
      ODOO_LOGIN: 'synthetic-bridge-http', ODOO_PASSWORD: 'synthetic-only-http-test' });
    await new Promise(resolve => app.server.once('listening', resolve));
    let workerReady = false;
    for (let attempt = 0; attempt < 12; attempt++) {
      const response = await fetch(`http://127.0.0.1:${app.server.address().port}/healthz`);
      if (response.status === 200) {
        assert.deepEqual(await response.json(), { status: 'ok' });
        workerReady = true;
        break;
      }
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    assert.equal(workerReady, true, 'Worker-enabled health requires Odoo auth and version check');
    const url = `http://127.0.0.1:${app.server.address().port}/internal/orders/${reference}/pdf`;
    const headers = { authorization: 'Bearer synthetic-only-operator-token-32-characters',
      'x-request-hash': order.bridge.quote.requestHash };
    assert.equal((await fetch(url)).status, 404);
    assert.equal((await fetch(url, { headers: { ...headers, 'x-request-hash': '0'.repeat(64) } })).status, 404);
    const pdf = await fetch(url, { headers });
    assert.equal(pdf.status, 200);
    assert.equal(Buffer.from(await pdf.arrayBuffer()).subarray(0, 4).toString(), '%PDF');
    console.log('Synthetic Mongo + Odoo worker verified real private PDF; mail off');
  } finally {
    if (app) await app.close();
    await db.dropDatabase();
    await client.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
