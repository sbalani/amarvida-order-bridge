const { createHash, randomUUID } = require('node:crypto');

const VERSION = '001-order-bridge-indexes';
const CHECKSUM = createHash('sha256').update('orderrequests accountId+idempotencyKey unique; accountId+reference unique; orderrequestlimits accountId+key unique; TTL expiresAt; bridge lease index; no deletion').digest('hex');

async function assertHealthy(db) {
  const record = await db.collection('orderbridgemigrations').findOne({ _id: VERSION });
  if (!record || record.checksum !== CHECKSUM) throw new Error('Migration ledger missing or mismatched; startup refused');
  for (const [collection, indexes] of [['orderrequests', ['accountId_idempotencyKey', 'accountId_reference', 'accountId_bridge_state']],
    ['orderrequestlimits', ['accountId_key', 'expiresAt_ttl']]]) {
    const installed = await db.collection(collection).indexes();
    for (const name of indexes) if (!installed.some(index => index.name === name)) throw new Error(`Missing index ${collection}.${name}`);
  }
}

async function migrate(db) {
  // Unique lock lives outside the order transaction; only one app instance may
  // install the immutable indexes/ledger. Expired lock can be safely reclaimed.
  const token = randomUUID();
  const now = new Date();
  const lock = db.collection('orderbridgemigrationlocks');
  try {
    await lock.insertOne({ _id: 'schema', token, expiresAt: new Date(now.getTime() + 180000) });
  } catch (error) {
    if (error.code !== 11000) throw error;
    const owned = await lock.findOneAndUpdate({ _id: 'schema', expiresAt: { $lte: now } },
      { $set: { token, expiresAt: new Date(now.getTime() + 180000) } }, { returnDocument: 'after' });
    if (!owned || owned.token !== token) throw new Error('Migration locked; startup refused');
  }
  try {
    let lost = false;
    const heartbeat = setInterval(async () => {
      try {
        const result = await lock.updateOne({ _id: 'schema', token }, { $set: { expiresAt: new Date(Date.now() + 180000) } });
        if (result.matchedCount !== 1) lost = true;
      } catch { lost = true; }
    }, 30000);
    try {
    const ledger = db.collection('orderbridgemigrations');
    const existing = await ledger.findOne({ _id: VERSION });
    if (existing && existing.checksum !== CHECKSUM) throw new Error('Immutable migration checksum changed');
    const orders = db.collection('orderrequests');
    await orders.createIndex({ accountId: 1, idempotencyKey: 1 }, { name: 'accountId_idempotencyKey', unique: true });
    await orders.createIndex({ accountId: 1, reference: 1 }, { name: 'accountId_reference', unique: true });
    await orders.createIndex({ accountId: 1, 'bridge.state': 1, 'bridge.nextAttemptAt': 1, 'bridge.leaseUntil': 1 },
      { name: 'accountId_bridge_state' });
    const limits = db.collection('orderrequestlimits');
    await limits.createIndex({ accountId: 1, key: 1 }, { name: 'accountId_key', unique: true });
    await limits.createIndex({ expiresAt: 1 }, { name: 'expiresAt_ttl', expireAfterSeconds: 0 });
    if (lost || !await lock.findOne({ _id: 'schema', token })) throw new Error('Migration lock lost; startup refused');
    await ledger.updateOne({ _id: VERSION }, { $setOnInsert: { checksum: CHECKSUM, appliedAt: new Date() } }, { upsert: true });
    await assertHealthy(db);
    } finally { clearInterval(heartbeat); }
  } finally { await lock.deleteOne({ _id: 'schema', token }); }
}

module.exports = { migrate, assertHealthy, VERSION };
