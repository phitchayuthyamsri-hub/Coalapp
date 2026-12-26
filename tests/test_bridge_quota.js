// The team's GPS timing reaches every browser, whatever its localStorage already holds (26/12/2026).
//
// Run: node tests/test_bridge_quota.js
//
// GPS timing (3.68M characters) + weighbridge (2.29M) passed the browser's
// ~5.24M limit about 12/12. A browser holding both from before could not store
// the new timing, so its Daily page read "No GPS" for every truck from 13/12.
// The bridge now keeps both in memory.
const fs = require('fs'), path = require('path'), vm = require('vm');
let FAIL = 0;
function check(label, got, want) {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) FAIL++;
  console.log((ok ? '  PASS  ' : '  FAIL  ') + label.padEnd(66) + (ok ? '' : 'got ' + JSON.stringify(got) + ' want ' + JSON.stringify(want)));
}
const QUOTA = 5 * 1024 * 1024;
function browser(init, server, status) {
  const m = new Map(Object.entries(init)), calls = [];
  function Storage() {}
  Storage.prototype.getItem = function (k) { return m.has(k) ? m.get(k) : null; };
  Storage.prototype.setItem = function (k, v) {
    let n = k.length + String(v).length; for (const [a, b] of m) if (a !== k) n += a.length + b.length;
    if (n > QUOTA) throw new Error('QuotaExceededError');
    m.set(k, String(v));
  };
  Storage.prototype.removeItem = function (k) { m.delete(k); };
  Storage.prototype.key = i => [...m.keys()][i];
  Object.defineProperty(Storage.prototype, 'length', { get: () => m.size });
  const ls = new Storage();
  const ctx = {
    window: { localStorage: ls }, Storage, JSON, console: { warn() {}, info() {} },
    XMLHttpRequest: function () { this.open = this.setRequestHeader = () => {}; this.send = () => { this.status = status || 200; this.responseText = JSON.stringify(server); }; },
    fetch: (u, o) => { calls.push(o.method + ' ' + u); },
  };
  vm.createContext(ctx);
  const py = fs.readFileSync(path.join(__dirname, '..', 'app', 'views.py'), 'utf8');
  vm.runInContext(py.match(/_BRIDGE = """<script>([\s\S]*?)<\/script>"""/)[1], ctx);
  return { ls, m, calls, w: ctx.window };
}
const T = 'actualGpsTiming_v1', W = 'actualGpsWeigh_v1';
const server = { [T]: 'N'.repeat(3677846), [W]: 'W'.repeat(2292430), actualGpsFleet_v2: 'F'.repeat(30258), coalRptMeta_v1: 'x' };

let b = browser({ [T]: 'O'.repeat(2900000), [W]: 'w'.repeat(2292430) }, server);
check('browser with an old copy reads the NEW timing', [b.ls.getItem(T).length, b.ls.getItem(T)[0]], [3677846, 'N']);
check('and the weighbridge', b.ls.getItem(W).length, 2292430);
check('the old copies are gone from the store', [b.m.has(T), b.m.has(W)], [false, false]);
check('small stores still go to localStorage', b.m.get('actualGpsFleet_v2').length, 30258);
check('report stores are still left alone', b.m.has('coalRptMeta_v1'), false);
check('loading writes nothing back to the server', b.calls, []);

b = browser({}, server);
check('fresh browser reads both', [b.ls.getItem(T).length, b.ls.getItem(W).length], [3677846, 2292430]);

b.ls.setItem(T, 'upload');
check('a save is read back and sent to the team', [b.ls.getItem(T), b.m.has(T), b.calls], ['upload', false, ['PUT /api/kv/' + T]]);
b.w.__READONLY__ = true;
b.ls.setItem(W, 'mine');
check('a view-only save stays in the browser', [b.ls.getItem(W), b.calls.length], ['mine', 1]);
b.w.__READONLY__ = false;
b.ls.removeItem(T);
check('a delete clears it and tells the server', [b.ls.getItem(T), b.calls[1]], [null, 'DELETE /api/kv/' + T]);

b = browser({ [T]: 'old' }, {}, 500);
check('a failed pull shows nothing rather than an old copy', b.ls.getItem(T), null);

console.log(FAIL ? FAIL + ' FAILED' : 'all passed');
process.exit(FAIL ? 1 : 0);
