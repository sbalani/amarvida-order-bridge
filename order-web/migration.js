const { createHash, randomUUID } = require('node:crypto');

const VERSION = '001-order-bridge-indexes';
const CHECKSUM = createHash('sha256').update('standalone additive index compatibility: existing idempotency unique; unique reference; atomic limit unique and TTL; bridge lease index; view guard; no deletion').digest('hex');

const SPEC = [
  ['orderrequests', { accountId: 1, idempotencyKey: 1 }, { unique: true }],
  ['orderrequests', { accountId: 1, reference: 1 }, { unique: true }],
  ['orderrequests', { accountId: 1, 'bridge.state': 1, 'bridge.nextAttemptAt': 1, 'bridge.leaseUntil': 1 }, {}],
  ['orderrequestlimits', { accountId: 1, key: 1 }, { unique: true }],
  ['orderrequestlimits', { expiresAt: 1 }, { expireAfterSeconds: 0 }],
];

async function ensureIndex(db, collection, key, options, create = false) {
  const indexes = await db.collection(collection).indexes().catch(error => {
    if (error.codeName === 'NamespaceNotFound') return [];
    throw error;
  });
  const found = indexes.find(index => JSON.stringify(index.key) === JSON.stringify(key));
  if (found) {
    if (Boolean(found.unique) !== Boolean(options.unique) ||
        (Object.hasOwn(options, 'expireAfterSeconds') && found.expireAfterSeconds !== options.expireAfterSeconds) ||
        (!Object.hasOwn(options, 'expireAfterSeconds') && found.expireAfterSeconds !== undefined)) {
      throw new Error(`Incompatible existing index on ${collection}; startup refused`);
    }
    return;
  }
  if (!create) throw new Error(`Missing index on ${collection}; startup refused`);
  await db.collection(collection).createIndex(key, options);
}

async function assertHealthy(db) {
  const record = await db.collection('orderbridgemigrations').findOne({ _id: VERSION });
  if (!record || record.checksum !== CHECKSUM) throw new Error('Migration ledger missing or mismatched; startup refused');
  for (const [collection, key, options] of SPEC) await ensureIndex(db, collection, key, options);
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
    for (const [collection, key, options] of SPEC) await ensureIndex(db, collection, key, options, true);
    if (lost || !await lock.findOne({ _id: 'schema', token })) throw new Error('Migration lock lost; startup refused');
    await ledger.updateOne({ _id: VERSION }, { $setOnInsert: { checksum: CHECKSUM, appliedAt: new Date() } }, { upsert: true });
    await assertHealthy(db);
    } finally { clearInterval(heartbeat); }
  } finally { await lock.deleteOne({ _id: 'schema', token }); }
}

module.exports = { migrate, assertHealthy, VERSION };
