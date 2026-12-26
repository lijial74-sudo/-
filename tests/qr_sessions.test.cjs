const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync(require.resolve('../dafeiyu_lite/web_assets/app.js'), 'utf8');
const handlers = app.slice(app.indexOf('function stopIntegrationQrPoll('),
  app.indexOf('async function clearIntegrationSecrets('));

function setup() {
  const requests = [];
  const timers = new Set();
  const box = {};
  const ctx = {
    AbortController, state: { qrSessions: new Map() }, box, requests, timers,
    $: () => box, esc: String,
    setInterval(fn) { timers.add(fn); return fn; },
    clearInterval(fn) { timers.delete(fn); },
    // Simulate a response already in transit when abort() runs.
    api(url, { signal }) {
      return new Promise((resolve, reject) => requests.push({ signal, resolve, reject }));
    },
  };
  vm.runInNewContext(handlers, ctx);
  return ctx;
}

test('refresh ignores stale poll results and errors', async () => {
  for (const outcome of ['expired', 'confirmed', 'reject']) {
    const ui = setup();
    const first = ui.startIntegrationQrLogin('demo');
    ui.requests[0].resolve({ qr_key: 'old' });
    await first;
    const pending = [...ui.timers][0]();
    const next = ui.startIntegrationQrLogin('demo');
    assert.ok(ui.requests[1].signal.aborted);
    ui.requests[2].resolve({ qr_key: 'new' });
    await next;
    if (outcome === 'reject') ui.requests[1].reject(new Error('late'));
    else ui.requests[1].resolve({ status: outcome, message: 'stale' });
    await pending;
    assert.equal(ui.timers.size, 1);
    assert.equal(ui.box.textContent, undefined);
    const current = [...ui.timers][0]();
    ui.requests[3].resolve({ status: 'expired', message: 'current' });
    await current;
    assert.equal(ui.box.textContent, 'current');
    assert.equal(ui.timers.size, 0);
  }
});

test('closing the drawer cancels pending QR creation', async () => {
  const ui = setup();
  const pending = ui.startIntegrationQrLogin('demo');
  ui.stopAllQrPolls();
  assert.ok(ui.requests[0].signal.aborted);
  ui.requests[0].resolve({ qr_key: 'late' });
  await pending;
  assert.equal(ui.timers.size, 0);
  assert.equal(ui.state.qrSessions.size, 0);
});
