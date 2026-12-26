import os
import json
from flask import Blueprint, render_template, redirect, url_for, Response, abort, request
from flask_login import login_required, current_user

bp = Blueprint("views", __name__)

# Mirror the tool's localStorage to the shared server store. Pull on load,
# push on write (unless the user is view-only).
#
# The pull REPLACES rather than merges. Overwriting only the keys the server
# happens to hold left anything deleted server-side alive in the browser, and
# the next write pushed it straight back - so a dataset cleared on the server
# reappeared from whichever tab still had it. The server is the record; a key
# missing there is missing everywhere.
#
# The two big stores - GPS timing and weighbridge - are kept in MEMORY and never
# written to localStorage (26/12/2026). Together they passed the browser's
# ~5.24 million character limit about 12/12: setItem threw, the catch swallowed
# it, and a browser that already held both kept its old GPS timing for good, so
# the VT team's Daily page read "No GPS" for every truck from 13/12 on while a
# browser without the old copy looked right. getItem / setItem / removeItem
# answer for these keys from memory, so the tool itself does not change.
_BRIDGE = """<script>
(function(){
  var BASE='/api/kv';
  var BIG={'actualGpsTiming_v1':1,'actualGpsWeigh_v1':1}, MEM={};
  function big(o,k){ return o===window.localStorage && Object.prototype.hasOwnProperty.call(BIG,k); }
  try{
    var x=new XMLHttpRequest(); x.open('GET',BASE+'?_='+Date.now(),false); try{x.setRequestHeader('Cache-Control','no-store');}catch(e){} x.send();
    if(x.status===200){
      var d=JSON.parse(x.responseText||'{}');
      // Drop local keys in the tool's namespace that the server does not have.
      // Done BEFORE the prototype is patched below, so these removals are local
      // only and do not fire DELETEs back at a server that never had them.
      // Only runs on a successful pull: a failed request must never wipe data.
      try{
        var kill=[], i, k;
        for(i=0;i<window.localStorage.length;i++){
          k=window.localStorage.key(i);
          if(k && k.indexOf('actualGps')===0 && !Object.prototype.hasOwnProperty.call(d,k)) kill.push(k);
        }
        for(i=0;i<kill.length;i++) window.localStorage.removeItem(kill[i]);
        if(kill.length) console.info('shared-store: cleared '+kill.length+' key(s) no longer on the server');
      }catch(e){}
      // The copies older pages left behind go first: they are what filled the store.
      Object.keys(BIG).forEach(function(k){
        try{ window.localStorage.removeItem(k); }catch(e){}
        if(Object.prototype.hasOwnProperty.call(d,k)) MEM[k]=String(d[k]);
      });
      Object.keys(d).forEach(function(k){ if(k.indexOf('coalRpt')===0 || BIG[k]) return; try{ window.localStorage.setItem(k,d[k]); }catch(e){} });
    }
  }catch(e){ console.warn('shared-store pull failed', e); }
  var _set=Storage.prototype.setItem, _rem=Storage.prototype.removeItem, _get=Storage.prototype.getItem;
  Storage.prototype.getItem=function(k){
    if(big(this,k)) return Object.prototype.hasOwnProperty.call(MEM,k) ? MEM[k] : null;
    return _get.call(this,k);
  };
  Storage.prototype.setItem=function(k,v){
    if(big(this,k)) MEM[k]=String(v); else _set.call(this,k,v);
    if(this===window.localStorage && !window.__READONLY__){
      try{ fetch(BASE+'/'+encodeURIComponent(k),{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({value:String(v)})}); }catch(e){}
    }
  };
  Storage.prototype.removeItem=function(k){
    if(big(this,k)) delete MEM[k];
    _rem.call(this,k);
    if(this===window.localStorage && !window.__READONLY__){ try{ fetch(BASE+'/'+encodeURIComponent(k),{method:'DELETE'}); }catch(e){} }
  };
})();
</script>"""

# Apply per-user settings to the tool: username top-right, default language,
# allowed tabs, default landing page, and read-only (no uploads / no saving).
_GUARD = """<script>
// The page the address bar arrived with, read here in <head> and kept.
// It has to be captured now: the restore below reads it only after an async
// /api/me, and the recorder further down fires on DOMContentLoaded - which is
// sooner. The recorder saw the markup's own default still active, decided the
// hash was out of date and rewrote it, so by the time the restore looked, the
// page it was meant to return to had been replaced by the default.
window.__bootPage='';
try{ window.__bootPage=decodeURIComponent((window.location.hash||'').slice(1)); }catch(e){}
// Nothing may write to the address bar until the restore has had its turn.
window.__pageReady=false;
window.__landedKey=null;

// The markup opens on Performance, so until the right page is chosen that is
// what would be painted. Hold the panels back rather than show the wrong one
// and correct it a moment later. Always lifted - by the restore, or by the
// failsafe below if anything goes wrong - so this can never strand a blank page.
(function(){
  try{
    var st=document.createElement('style');
    st.textContent='html.__booting [data-page-panel]{visibility:hidden!important}';
    (document.head||document.documentElement).appendChild(st);
    document.documentElement.className+=' __booting';
  }catch(e){}
})();
window.__reveal=function(){
  try{ document.documentElement.classList.remove('__booting'); }catch(e){}
};
// If /api/me hangs or a script throws, the page still appears.
setTimeout(function(){ window.__reveal(); }, 1500);

(function(){
  var IDLE_MS=30*60*1000, timer;
  function reset(){ clearTimeout(timer); timer=setTimeout(function(){ try{location.href='/logout';}catch(e){} }, IDLE_MS); }
  ['mousemove','mousedown','keydown','scroll','touchstart','click'].forEach(function(ev){ document.addEventListener(ev, reset, {passive:true}); });
  reset();

  document.addEventListener('DOMContentLoaded', function(){
    fetch('/api/me').then(function(r){return r.json();}).then(function(me){
      if(!me) return;

      // username + links, top-right
      try{
        var btn=document.getElementById('exportHtmlBtn');
        if(btn && !document.getElementById('__whoami')){
          var html='<span id="__whoami" style="color:#fff;font-size:12px;opacity:.9">&#128100; '+(me.username||'')+'</span>';
          html+=' <a href="/" style="color:#9cd0ff;font-size:12px;text-decoration:none">Home</a>';
          if(me.is_admin) html+=' <a href="/admin" style="color:#9cd0ff;font-size:12px;text-decoration:none">Admin</a>';
          if(me.can_edit===false) html+=' <span style="background:#5a4a1a;color:#ffd479;font-size:11px;border-radius:999px;padding:1px 7px">view-only</span>';
          html+=' <a href="/logout" style="color:#9cd0ff;font-size:12px;text-decoration:none">Log out</a>';
          btn.insertAdjacentHTML('beforebegin', html);
        }
      }catch(e){}

      // default language
      try{
        var want=(me.lang==='vi')?'vi':'en';
        var lb=document.querySelector('#langToggle button[data-lang="'+want+'"]');
        if(lb && !lb.classList.contains('active')) lb.click();
      }catch(e){}

      // read-only: block uploads + saving/sharing
      if(me.can_edit===false){
        window.__READONLY__=true;
        try{
          document.querySelectorAll('input[type=file]').forEach(function(i){ i.disabled=true; });
          var css=document.createElement('style');
          css.textContent='[id$="Dz"],.dz,.dropzone{pointer-events:none!important;opacity:.5!important}';
          document.head.appendChild(css);
        }catch(e){}
      }

      // allowed tabs (hide the rest)
      var nav=document.getElementById('pageNav');
      if(nav && me.tabs){
        var allow={}; me.tabs.forEach(function(k){ allow[k]=1; });
        nav.querySelectorAll('button[data-page]').forEach(function(b){
          var k=b.getAttribute('data-perm')||b.getAttribute('data-page');
          if(!allow[k]) b.style.display='none';
        });
        var sub=['anchors','data','gps','plan','truckstatus','weigh','fleet'];
        if(!sub.some(function(k){return allow[k];})){ var di=document.getElementById('navDataInput'); if(di) di.style.display='none'; }
      }

      // Where to land. The default page is where you ARRIVE, not somewhere you
      // are sent back to: this used to re-click it on every load, so refreshing
      // threw away whatever you were working on. The hash carries the current
      // page, so a reload returns to it; arriving from login carries no hash
      // and still lands on the default.
      if(nav){
        var ok=function(k){ return !me.tabs || me.tabs.indexOf(k)>=0; };
        var keyOf=function(b){ var pg=b.getAttribute('data-page'), sb=b.getAttribute('data-subtab');
                               return sb ? pg+':'+sb : pg; };
        // A hidden tab is never restored - the tab list may have been narrowed
        // since the link was last used.
        var find=function(k){ if(!k) return null;
          return Array.prototype.find.call(nav.querySelectorAll('button[data-page]'),
            function(b){ if(b.style.display==='none') return false;
              return keyOf(b)===k || (b.getAttribute('data-perm')||b.getAttribute('data-page'))===k;
            }) || null; };
        // Already landed above, and allowed to be there: leave it alone.
        var landed=window.__landedKey;
        var target=null;
        if(landed && ok(String(landed).split(':')[0])){
          target=null;
        } else {
          if(landed) window.__landedKey=null;   // restored a tab this user cannot open
          target=find(window.__bootPage);
          if(!target && me.default_page && ok(me.default_page)) target=find(me.default_page);
        }
        var active=nav.querySelector('button[data-page].active');
        if(!target && !window.__landedKey && active && active.style.display==='none'){
          target=Array.prototype.find.call(nav.querySelectorAll('button[data-page]'), function(b){ return b.style.display!=='none'; });
        }
        if(target) target.click();
      }
      window.__reveal();
      window.__pageReady=true;      // the recorder may write from here on
    }).catch(function(){ window.__reveal(); window.__pageReady=true; });
  });
})();

// Keep the address bar pointing at the page on screen, so a refresh - or a
// link someone pastes to a colleague - comes back to it rather than to the
// default. Deliberately replaceState: the back button has never stepped
// between tool pages, and making it start would be its own surprise.
document.addEventListener('DOMContentLoaded', function(){
  var nav=document.getElementById('pageNav');
  if(!nav) return;

  // The remembered page needs nothing from the server, so it should not wait
  // for it. /api/me still runs, and still has the last word if this tab turns
  // out not to be allowed - it just no longer decides what is painted first.
  (function(){
    var want=window.__bootPage;
    if(!want) return;                       // fresh arrival; the default decides
    var b=Array.prototype.find.call(nav.querySelectorAll('button[data-page]'),
      function(x){ var pg=x.getAttribute('data-page'), sb=x.getAttribute('data-subtab');
                   return (sb? pg+':'+sb : pg)===want || pg===want; });
    if(!b) return;                          // unknown page; let the default win
    b.click();
    window.__landedKey=want;
    window.__reveal();
  })();

  function remember(){
    if(!window.__pageReady) return;   // the restore has not run yet
    var b=nav.querySelector('button[data-page].active'); if(!b) return;
    var pg=b.getAttribute('data-page'), sb=b.getAttribute('data-subtab');
    var k=sb? pg+':'+sb : pg;
    if(!k || ('#'+k)===window.location.hash) return;
    try { history.replaceState(null,'','#'+k); } catch(e){}
  }
  nav.addEventListener('click', function(e){
    if(e.target.closest && e.target.closest('button[data-page]')) setTimeout(remember,60);
  });
  // Sub-tabs inside a page move the active button too, without a nav click.
  setInterval(remember, 1500);
});

(function(){
  var area=null, since=Date.now();
  function cur(){ var nav=document.getElementById('pageNav'); if(!nav) return null;
    var b=nav.querySelector('button[data-page].active'); if(!b) return null;
    var a=b.getAttribute('data-page'), sub=b.getAttribute('data-subtab'); return sub? a+':'+sub : a; }
  // Operations reports its own positions (ops:readiness, ...), finer than the
  // tool can see from out here - counting it again here would double it.
  function send(a,sec){ if(!a||sec<1||a==='ops') return; try{ fetch('/api/track',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({page:a,seconds:sec}),keepalive:true}); }catch(e){} }
  function flush(){ var now=Date.now(), sec=Math.round((now-since)/1000); if(area) send(area,sec); since=now; }
  function setArea(){ flush(); area=cur(); }
  setTimeout(function(){ area=cur(); since=Date.now(); }, 1200);
  // In <head>, so the nav does not exist yet - wait for it, or this listener is
  // attached to nothing and every minute is credited to the first page opened.
  document.addEventListener('DOMContentLoaded', function(){
    var nav=document.getElementById('pageNav');
    if(nav) nav.addEventListener('click', function(e){ if(e.target.closest('button[data-page]')) setTimeout(setArea,60); });
  });
  setInterval(flush, 60000);
  document.addEventListener('visibilitychange', function(){ if(document.hidden) flush(); });
  window.addEventListener('beforeunload', flush);
})();
</script>"""

_TOOL_HTML = None


# Capture discrete user actions (tab opens, sorts, uploads, Calculate, exports,
# manual-time edits, language switches) via global event delegation — no tool
# internals are touched. Events are batched and flushed to /api/event.
# A tab whose login is gone goes to the login page instead of sitting on stale
# data - the tool polls the bridge and would otherwise get 401 after 401 in
# silence. Same file every other page loads from _rowno.html.
_SESSION = '<script src="/static/session_guard.js"></script>'

_EVENTS = """<script>
(function(){
  var Q=[], lastK='', lastT=0;
  function push(action, detail){
    var k=action+'|'+detail, now=Date.now();
    if(k===lastK && (now-lastT)<1500) return;   // de-dupe rapid repeats
    lastK=k; lastT=now;
    Q.push({action:action, detail:String(detail||'').slice(0,300)});
    if(Q.length>=25) flush();
  }
  function flush(){
    if(!Q.length) return;
    var batch=Q.splice(0,Q.length);
    try{ fetch('/api/event',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({events:batch}),keepalive:true}); }catch(e){}
  }
  function curTab(){
    var nav=document.getElementById('pageNav'); if(!nav) return '';
    var b=nav.querySelector('button[data-page].active'); return b? (b.textContent||'').trim() : '';
  }
  function txt(el){ return (el.textContent||'').replace(/[\\u25B2\\u25BC\\u2191\\u2193]/g,'').trim().slice(0,60); }

  document.addEventListener('click', function(e){
    var t=e.target;
    var nb=t.closest && t.closest('#pageNav button[data-page]');
    if(nb){ setTimeout(function(){ push('open_tab', curTab()); }, 80); return; }
    var th=t.closest && t.closest('th[data-dsort],th[data-sort]');
    if(th){ push('sort', txt(th) || th.getAttribute('data-dsort') || th.getAttribute('data-sort')); return; }
    var lb=t.closest && t.closest('#langToggle button[data-lang]');
    if(lb){ push('language', lb.getAttribute('data-lang')); return; }
    var cx=t.closest && t.closest('#dinCtxPop button');
    if(cx){ push('manual_time', txt(cx) || 'set'); return; }
    // Send Plan: a driver's WhatsApp message opened (01/10/2026). One line per
    // driver - by the truck's own button, or by Open WhatsApp while stepping
    // through Send all - so the record says who sent which truck's plan. The
    // plate only: a phone number has no business in an activity log.
    var planDay=function(){ var s=document.getElementById('sendDateSel'); return (s && s.value) || ''; };
    var ws=t.closest && t.closest('.wa-send');
    if(ws){ push('whatsapp', 'Send plan '+planDay()+': '+(ws.getAttribute('data-plate')||'')); return; }
    var wo=t.closest && t.closest('#waOpen');
    if(wo){
      var ti=document.getElementById('waTitle');
      var pl=((ti && ti.textContent) || '').split('\\u00B7')[0].trim();
      push('whatsapp', 'Send plan '+planDay()+': '+pl+' (Send all)'); return;
    }
    var sa=t.closest && t.closest('#sendAllBtn');
    if(sa){ push('whatsapp', 'Send plan '+planDay()+': Send all started ('+(txt(sa).replace(/[^0-9]/g,'')||'0')+' drivers)'); return; }
    var btn=t.closest && t.closest('button,a.btn,[role=button]');
    if(btn){
      var s=txt(btn);
      if(/calculat/i.test(s)) push('calculate', s);
      else if(/export|download|baked|\\.xlsx|excel|\\bpng\\b|image|screenshot|\\bsave\\b/i.test(s)) push('export', s);
    }
  }, true);

  document.addEventListener('change', function(e){
    var i=e.target;
    if(i && i.tagName==='INPUT' && i.type==='file' && i.files && i.files.length){
      var names=[]; for(var j=0;j<i.files.length;j++) names.push(i.files[j].name);
      var ctx=curTab(); push('upload', (ctx?ctx+': ':'')+names.join(', '));
    }
  }, true);

  setInterval(flush, 4000);
  document.addEventListener('visibilitychange', function(){ if(document.hidden) flush(); });
  window.addEventListener('pagehide', flush);
  window.addEventListener('beforeunload', flush);
})();
</script>"""


def _tool_html():
    global _TOOL_HTML
    if _TOOL_HTML is None:
        path = os.path.join(os.path.dirname(__file__), "tool", "index.html")
        with open(path, encoding="utf-8") as f:
            html = f.read()
        # A classic script tag, so it BLOCKS parsing and finishes before the
        # tool's own loaders read localStorage. Async would race them and the
        # page would come up empty, then silently fill in behind the operator.
        seed = '<script src="/api/tool/seed.js"></script>'
        # Dates read day first here too (DD/MM/YYYY), as on every other page.
        dfmt = os.path.join(os.path.dirname(__file__), "static", "datefmt.js")
        dates = '<script src="/static/datefmt.js?v=%d"></script>' % int(os.path.getmtime(dfmt))
        _TOOL_HTML = html.replace("<head>", "<head>" + _SESSION + _BRIDGE + _GUARD + _EVENTS
                                  + seed + dates, 1)
    return _TOOL_HTML



APPS = [("tms", "TMS : Coal project", "/tool"),
        ("report", "Daily/Weekly performance report", "/report")]


def _app_allowed(key):
    raw = getattr(current_user, "allowed_apps", None)
    if not raw:
        return True   # NULL = all apps
    try:
        return key in json.loads(raw)
    except Exception:
        return True


@bp.route("/")
@login_required
def index():
    apps = [{"key": k, "label": lbl, "url": url} for (k, lbl, url) in APPS if _app_allowed(k)]
    return render_template("hub.html", apps=apps,
                           username=current_user.username,
                           is_admin=getattr(current_user, "is_admin", False))


@bp.route("/tool")
@login_required
def tool():
    if not _app_allowed("tms"):
        return redirect(url_for("views.index"))
    # No cache headers at all meant browsers applied their own guess, and kept
    # serving a stale copy of a 2 MB page - so a fix to the injected scripts
    # reached nobody until they cleared the cache. Revalidate every time; the
    # body is held in memory and unchanged between restarts, so the usual
    # answer is a 304 and nothing is re-sent.
    resp = Response(_tool_html(), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    resp.add_etag()
    return resp.make_conditional(request)


@bp.route("/report")
@login_required
def report():
    if not _app_allowed("report"):
        return redirect(url_for("views.index"))
    return render_template("report.html",
                           username=current_user.username,
                           is_admin=getattr(current_user, "is_admin", False))


@bp.route("/admin")
@login_required
def admin():
    if not getattr(current_user, "is_admin", False):
        abort(403)
    return render_template("admin.html")


@bp.route("/admin/activity")
@login_required
def admin_activity_page():
    if not getattr(current_user, "is_admin", False):
        abort(403)
    return render_template("activity.html")


# Rebuilt app pages (kept; separate SQLite-backed store from /tool)
def _page(name):
    @login_required
    def view():
        return render_template(name + ".html")
    view.__name__ = name
    return view


for _n in ["performance", "daily", "pva", "subfleet", "parameter", "data",
           "gps", "plan", "truckstatus", "weigh", "fleet", "guide"]:
    bp.add_url_rule("/" + _n, _n, _page(_n))


@bp.route("/dashboard")
@login_required
def dashboard():
    return redirect(url_for("views.tool"))
