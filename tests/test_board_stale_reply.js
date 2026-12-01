// Out-of-order replies on the supervisor board (01/12/2026).
//
// The board opened on 02/12 Bao Binh; the supervisor picked 01/12 and the board
// moved to Bac Nam. The 02/12 GPS reply came back 17 s AFTER Bac Nam's list and
// redrew Bao Binh's 22 trucks under "Bac Nam, 01/12"; Submit saved them over
// Bac Nam's 50 PM rows. A superseded load is now dropped, and Save refuses
// unless the table on screen was drawn for the company + day picked.
const fs = require('fs'), vm = require('vm');
const html = fs.readFileSync('app/templates/shift_board.html', 'utf8');
const blocks = (html.match(/<script>([\s\S]*?)<\/script>/g) || [])
  .map(b => b.slice(8, -9)).filter(js => !/{%|{{/.test(js));

// The rendered inputs, by selector. Only row 1 is on screen.
const onScreen = {};
const input = (v, checked) => ({value: v, checked: !!checked});
const el = () => ({innerHTML:'', value:'', textContent:'', style:{}, dataset:{},
  classList:{add(){},remove(){},toggle(){},contains(){return false}},
  addEventListener(){}, querySelector(){return el()}, querySelectorAll(){return []},
  appendChild(){}, getBoundingClientRect(){ return {left:0,top:0,bottom:0,right:0,width:0,height:0}; }});
const store = {};
const sandbox = {
  window: {}, console,
  document: {addEventListener(){}, createElement: el, body: el(),
    documentElement: {style: {setProperty(){}, removeProperty(){}}},
    getElementById(id){ return store[id] || (store[id] = el()); },
    querySelector(sel){
      if (typeof sel === 'string' && sel.charAt(0) === '#')
        return store[sel.slice(1)] || (store[sel.slice(1)] = el());
      return onScreen[sel] || null;
    },
    querySelectorAll(sel){
      return Object.keys(onScreen).filter(k => k.indexOf(sel) === 0).map(k => onScreen[k]);
    }},
  fetch: () => new Promise(() => {}), setTimeout, clearTimeout, setInterval: () => 0,
  Date, Math, JSON, Set, Object, Array, requestAnimationFrame: fn => fn(),
  ResizeObserver: function(){ this.observe = () => {}; }, encodeURIComponent,
  navigator: {}, localStorage: {getItem(){return null}, setItem(){}},
  location: {search:'', hash:''}, history: {replaceState(){}},
  addEventListener(){}, removeEventListener(){}, alert(){}, confirm(){ return true; },
  TV: {view: r => r.map((_, i) => i), cols: [], head(){ return ''; }, wire(){}},
  rowNo: () => '', noHead: () => '',
};
sandbox.window = sandbox; sandbox.globalThis = sandbox;
vm.createContext(sandbox);
try { vm.runInContext(blocks.join('\n'), sandbox, {filename: 'board.js'}); } catch (e) {}

let fail = 0;
function is(label, got, want){
  const ok = JSON.stringify(got) === JSON.stringify(want); if (!ok) fail++;
  console.log((ok ? '  PASS  ' : '  FAIL  ') + label.padEnd(58)
    + (ok ? '' : 'got ' + JSON.stringify(got) + ' want ' + JSON.stringify(want)));
}
const run = js => vm.runInContext(js, sandbox);

// Replies we release by hand, in any order.
const pending = [];
sandbox.__get = url => new Promise(res => pending.push({url, res}));
run("jget = u => __get(u); var POSTS = []; jpost = (u, b) => { POSTS.push(b); return Promise.resolve({ok:true, data:{}}); };");
run("$('#day').value = '2026-12-02'; SUBID = '3';");

(async () => {
  run("var P1 = loadList();");                     // 02/12 Bao Binh: slow
  run("$('#day').value = '2026-12-01'; SUBID = '13';");
  run("var P2 = loadList();");                     // 01/12 Bac Nam
  is('two loads in flight', pending.length, 4);
  is('nothing drawn while loading', run('DRAWN'), null);
  // Save pressed while loading: refused, nothing posted.
  is('save while loading refused', await run('save(true)'), false);
  is('  nothing sent', run('POSTS.length'), 0);
  // The OLD load's replies land LAST.
  const bb = {rows: [{plate: '37H09305'}], state: 'draft', can: {edit: true}};
  const bn = {rows: [{plate: '20H01498'}], state: 'draft', can: {edit: true}};
  pending[2].res(bn); pending[3].res({});
  try { await run('P2'); } catch (e) {}
  run("var AFTER_NEW = LIST;");
  pending[0].res(bb); pending[1].res({});
  try { await run('P1'); } catch (e) {}
  is('late reply for 02/12 Bao Binh dropped', run('LIST === AFTER_NEW'), true);
  is('  table still Bac Nam', run('LIST.rows[0].plate'), '20H01498');

  // DRAWN says what the table is: save only when it matches the picker.
  run("DRAWN = {date:'2026-12-02', sub:'3'};");
  is('table for another sheet: save refused', await run('save(true)'), false);
  is('  nothing sent', run('POSTS.length'), 0);
  run("DRAWN = {date:'2026-12-01', sub:'13'}; collectRows = () => [];");
  is('table for this sheet: save goes', await run('save(true)'), true);
  is('  sends what the table was drawn for', run('POSTS[0].drawn'), {date:'2026-12-01', sub:'13'});
  console.log(fail ? fail + ' FAIL' : 'ALL PASS');
  process.exit(fail ? 1 : 0);
})();
