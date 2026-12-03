const BRIDGE_VERSION = '18.0.1.4.0';

async function assertBridgeReady(odoo, config) {
  const expected = ['company_id', 'product_id', 'pricelist_id'];
  if (!config || expected.some(key => !Number.isSafeInteger(Number(config[key])) || Number(config[key]) < 1)) {
    throw new Error('Configured Odoo company/product/pricelist IDs required');
  }
  const health = await odoo.health();
  if (!health || health.status !== 'ok' || health.version !== BRIDGE_VERSION || health.currency !== 'EUR' ||
      expected.some(key => health[key] !== Number(config[key]))) {
    throw new Error('Odoo bridge version or offer mapping mismatch');
  }
  return health;
}

async function createOdoo(config) {
  const url = new URL(config.url);
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['127.0.0.1', 'localhost'].includes(url.hostname))) {
    throw new Error('Odoo requires HTTPS (except isolated loopback tests)');
  }
  let seq = 0;
  async function rpc(service, method, args) {
    let response;
    try {
      response = await fetch(new URL('/jsonrpc', url), { method: 'POST', redirect: 'error', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', id: ++seq, method: 'call', params: { service, method, args } }),
        signal: AbortSignal.timeout(15000) });
    } catch (error) {
      error.ambiguous = true;
      throw error;
    }
    if (!response.ok) throw Object.assign(new Error('Odoo RPC HTTP error'), { ambiguous: true });
    let data;
    try { data = await response.json(); } catch { throw Object.assign(new Error('Odoo RPC truncated'), { ambiguous: true }); }
    if (data.error) throw Object.assign(new Error('Odoo rejected request'), { permanent: true });
    return data.result;
  }
  const uid = await rpc('common', 'authenticate', [config.db, config.login, config.password, {}]);
  if (!Number.isInteger(uid) || uid < 1) throw new Error('Odoo authentication failed');
  const execute = (method, args) => rpc('object', 'execute_kw', [config.db, uid, config.password, 'sale.order', method, args, {}]);
  return {
    health: () => execute('bridge_health', []),
    reconcile: (uuid, hash) => execute('bridge_reconcile_quotation', [uuid, hash]),
    importQuotation: payload => execute('bridge_import_quotation', [payload]),
    renderProforma: (uuid, hash) => execute('bridge_render_proforma', [uuid, hash]),
  };
}
module.exports = { createOdoo, assertBridgeReady, BRIDGE_VERSION };
