const http = require('node:http');
const { readFile } = require('node:fs/promises');
const { randomUUID, timingSafeEqual } = require('node:crypto');
const path = require('node:path');
const { MongoClient, ObjectId } = require('mongodb');
const { parseOrder, submit, workOne, assertAccountActive, AccountInactive, SENDER_HOST } = require('./lib');
const { migrate, assertHealthy } = require('./migration');
const { createOdoo, assertBridgeReady } = require('./odoo');

function clientIp(req, trustedProxies) {
  const peer = req.socket.remoteAddress;
  if (!trustedProxies.includes(peer)) return peer;
  const forwarded = req.headers['x-real-ip'];
  if (typeof forwarded !== 'string' || !/^[0-9a-fA-F:.]{3,45}$/.test(forwarded)) throw new Error('Proxy IP inválida');
  return forwarded;
}

function operatorAllowed(req, token) {
  if (!token || token.length < 32 || !req.headers.authorization?.startsWith('Bearer ')) return false;
  const supplied = Buffer.from(req.headers.authorization.slice(7));
  const expected = Buffer.from(token);
  return supplied.length === expected.length && timingSafeEqual(supplied, expected);
}

async function listen(config = process.env) {
  if (config.PUBLIC_ORIGIN !== SENDER_HOST || !/^[0-9a-f]{24}$/i.test(config.ACCOUNT_ID || '') ||
      !config.MONGODB_URI || !config.RATE_HASH_KEY || config.RATE_HASH_KEY.length < 32) {
    throw new Error('Required order-only configuration missing');
  }
  const accountId = new ObjectId(config.ACCOUNT_ID);
  const client = new MongoClient(config.MONGODB_URI);
  await client.connect();
  const db = client.db(config.MONGODB_DB || 'mailcheap');
  try { await assertAccountActive(db, accountId); await migrate(db); await assertHealthy(db); }
  catch (error) { await client.close(); throw error; }
  const page = await readFile(path.join(__dirname, 'index.html'));
  const proxy = (config.TRUSTED_PROXY_IPS || '').split(',').filter(Boolean);
  let interval;
  let odoo;
  let workerStopped = false;
  const bridgeConfig = { company_id: config.ODOO_COMPANY_ID,
    product_id: config.ODOO_PRODUCT_ID, pricelist_id: config.ODOO_PRICELIST_ID };
  const server = http.createServer(async (req, res) => {
    const respond = (code, data) => {
      res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer' });
      res.end(JSON.stringify(data));
    };
    if (req.method === 'GET' && req.url === '/healthz') {
      try {
        await db.command({ ping: 1 });
        await assertHealthy(db);
        await assertAccountActive(db, accountId);
        if (config.WORKER_ENABLED === 'true') {
          if (workerStopped || !odoo) throw new Error('Worker unavailable');
          await assertBridgeReady(odoo, bridgeConfig);
        }
        respond(200, { status: 'ok' });
      } catch { respond(503, { status: 'unavailable' }); }
      return;
    }
    if (req.method === 'GET' && req.url === '/') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src https://newsletter.sharanbalani.com; connect-src 'self'; form-action 'self'; base-uri 'none'" });
      res.end(page); return;
    }
    if (req.method === 'GET' && req.url.startsWith('/internal/')) {
      if (!operatorAllowed(req, config.OPERATOR_TOKEN)) { respond(404, { error: 'No encontrado' }); return; }
      try { await assertAccountActive(db, accountId); }
      catch { respond(404, { error: 'No encontrado' }); return; }
      if (req.url === '/internal/bridges') {
        const rows = await db.collection('orderrequests').find({ accountId, 'bridge.state': { $in: ['manual_reconcile', 'retry', 'ready'] } },
          { projection: { _id: 0, reference: 1, 'bridge.state': 1, 'bridge.attempts': 1,
            'bridge.error': 1, 'bridge.quote.name': 1 } }).sort({ createdAt: -1 }).limit(50).toArray();
        respond(200, { rows }); return;
      }
      const match = /^\/internal\/orders\/([0-9a-f-]{36})\/pdf$/.exec(req.url);
      if (match && /^[0-9a-f]{64}$/.test(req.headers['x-request-hash'] || '')) {
        const order = await db.collection('orderrequests').findOne({ accountId, reference: match[1],
          'bridge.quote.requestHash': req.headers['x-request-hash'] }, { projection: { 'bridge.pdf': 1 } });
        if (order?.bridge?.pdf) {
          res.writeHead(200, { 'Content-Type': 'application/pdf', 'Content-Disposition': 'attachment; filename="proforma.pdf"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
          res.end(order.bridge.pdf.buffer || order.bridge.pdf); return;
        }
      }
      respond(404, { error: 'No encontrado' }); return;
    }
    if (req.method !== 'POST' || req.url !== '/api/pedido') { respond(404, { error: 'No encontrado' }); return; }
    if (req.headers.origin !== SENDER_HOST || !/^application\/json(?:;\s*charset=utf-8)?$/i.test(req.headers['content-type'] || '')) {
      respond(403, { error: 'Origen no permitido' }); return;
    }
    const chunks = [];
    let size = 0;
    try {
      for await (const chunk of req) {
        size += chunk.length;
        if (size > 12 * 1024) { respond(413, { error: 'Solicitud demasiado grande' }); return; }
        chunks.push(chunk);
      }
      const body = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)));
      parseOrder(body);
      await assertHealthy(db);
      const ip = clientIp(req, proxy);
      const result = await submit({ db, accountId, ip, rateSecret: config.RATE_HASH_KEY, body });
      respond(result.code, result.reference ? { reference: result.reference } : { error: result.code === 409 ? 'Referencia reutilizada con datos distintos' : 'Límite alcanzado' });
    } catch (error) {
      respond(error.status || (error.message === 'Solicitud inválida' || error.message.startsWith('invalid') || error instanceof SyntaxError || error instanceof TypeError ? 400 : 503),
        { error: error.status === 429 ? 'Límite alcanzado' : 'No se pudo procesar la solicitud' });
    }
  });
  server.listen(Number(config.PORT || 8080), config.BIND || '127.0.0.1');
  if (config.WORKER_ENABLED === 'true') {
    const owner = randomUUID();
    let running = false;
    const countries = (config.APPROVED_COUNTRIES || '').split(',').filter(Boolean);
    interval = setInterval(async () => {
      if (running) return;
      running = true;
      try {
        await assertHealthy(db);
        await assertAccountActive(db, accountId);
        odoo ||= await createOdoo({ url: config.ODOO_URL, db: config.ODOO_DB,
          login: config.ODOO_LOGIN, password: config.ODOO_PASSWORD });
        await workOne({ db, accountId, owner, odoo, bridgeConfig, approvedCountries: countries,
          prepareMail: config.MAIL_PREPARE_ENABLED === 'true', sender: config.VERIFIED_SENDER || '',
          replyTo: config.REPLY_TO || '' });
      } catch (error) {
        console.error('order worker stopped on error:', error.message);
        if (error instanceof AccountInactive || /Migration|index/i.test(error.message)) {
          workerStopped = true;
          clearInterval(interval);
          interval = null;
        }
      }
      finally { running = false; }
    }, 5000);
  }
  return { server, client, close: async () => { if (interval) clearInterval(interval); server.close(); await client.close(); } };
}

if (require.main === module) listen().catch(error => { console.error('order startup refused:', error.message); process.exitCode = 1; });
module.exports = { listen, clientIp };
