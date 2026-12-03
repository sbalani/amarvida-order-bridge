// App-scoped operator checks. No shell, Docker socket or provider credentials.
const { MongoClient, ObjectId } = require('mongodb');
const { assertAccountActive } = require('./lib');
const { migrate, assertHealthy } = require('./migration');
const { createOdoo, assertBridgeReady } = require('./odoo');

async function checkDatabase(config, write = false) {
  if (!config.MONGODB_URI || !config.MONGODB_DB || !/^[0-9a-f]{24}$/i.test(config.ACCOUNT_ID || '')) {
    throw new Error('App-scoped Mongo configuration required');
  }
  const client = new MongoClient(config.MONGODB_URI);
  await client.connect();
  try {
    const db = client.db(config.MONGODB_DB);
    await assertAccountActive(db, new ObjectId(config.ACCOUNT_ID));
    if (write) await migrate(db);
    await db.command({ ping: 1 });
    await assertHealthy(db);
  } finally { await client.close(); }
}

async function checkHealth(url) {
  const target = new URL(url);
  if (target.protocol !== 'https:' && !(target.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(target.hostname))) {
    throw new Error('Health target must be HTTPS or isolated loopback');
  }
  const response = await fetch(new URL('/healthz', target), { redirect: 'error', signal: AbortSignal.timeout(10000) });
  if (response.status !== 200 || JSON.stringify(await response.json()) !== '{"status":"ok"}') {
    throw new Error('App readiness failed');
  }
}

async function checkBridge(config) {
  const odoo = await createOdoo({ url: config.ODOO_URL, db: config.ODOO_DB,
    login: config.ODOO_LOGIN, password: config.ODOO_PASSWORD });
  await assertBridgeReady(odoo, { company_id: config.ODOO_COMPANY_ID,
    product_id: config.ODOO_PRODUCT_ID, pricelist_id: config.ODOO_PRICELIST_ID });
}

async function errorCounts(config) {
  if (!config.MONGODB_URI || !config.MONGODB_DB || !/^[0-9a-f]{24}$/i.test(config.ACCOUNT_ID || '')) {
    throw new Error('App-scoped Mongo configuration required');
  }
  const client = new MongoClient(config.MONGODB_URI);
  await client.connect();
  try {
    const db = client.db(config.MONGODB_DB);
    const accountId = new ObjectId(config.ACCOUNT_ID);
    await assertAccountActive(db, accountId);
    const counts = {};
    for (const state of ['manual_reconcile', 'retry']) {
      counts[state] = await db.collection('orderrequests').countDocuments({ accountId,
        offer: 'mango-1mas1', 'bridge.state': state });
    }
    return counts;
  } finally { await client.close(); }
}

async function main(command, config = process.env) {
  if (command === 'migrate') await checkDatabase(config, true);
  else if (command === 'db-check') await checkDatabase(config);
  else if (command === 'bridge-check') await checkBridge(config);
  else if (command === 'health') await checkHealth(config.APP_URL);
  else if (command === 'errors') return { status: 'ok', command, counts: await errorCounts(config) };
  else if (command === 'release-check') {
    await checkDatabase(config);
    await checkHealth(config.APP_URL);
  } else throw new Error('Expected migrate, db-check, bridge-check, health, errors or release-check');
  return { status: 'ok', command };
}

if (require.main === module) main(process.argv[2]).then(result => console.log(JSON.stringify(result)))
  .catch(error => { console.error('App check failed:', error.message); process.exitCode = 1; });

module.exports = { main, checkDatabase, checkHealth };
