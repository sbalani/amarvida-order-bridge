const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const { createOdoo } = require('../odoo');

test('307 and 308 cannot replay Odoo password or body to redirect target', async () => {
  for (const status of [307, 308]) {
    let targetRequests = 0;
    const target = http.createServer((_req, res) => { targetRequests++; res.end('received'); });
    await new Promise(resolve => target.listen(0, '127.0.0.1', resolve));
    const destination = `http://127.0.0.1:${target.address().port}/stolen`;
    const origin = http.createServer((_req, res) => { res.writeHead(status, { Location: destination }); res.end(); });
    await new Promise(resolve => origin.listen(0, '127.0.0.1', resolve));
    try {
      await assert.rejects(createOdoo({ url: `http://127.0.0.1:${origin.address().port}`,
        db: 'synthetic', login: 'synthetic', password: 'synthetic-only-secret' }));
      assert.equal(targetRequests, 0);
    } finally {
      await Promise.all([new Promise(resolve => origin.close(resolve)), new Promise(resolve => target.close(resolve))]);
    }
  }
});
