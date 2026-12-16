"""The live console: one HTML page and one script, served by the hub without a token.

The page gets its data with the console (or person) token, which the person puts in the URL fragment
(`/console#token=...`); a fragment never reaches the server or its logs. The script reads `/state` and
streams `/events` with fetch(), and builds every element with textContent, never innerHTML, because
message text comes from the models. The Content-Security-Policy allows only this script.
"""

CONSOLE_CSP = (
    "default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

CONSOLE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>relay console</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#06080c;color:#e4ebf3;font:14px/1.45 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:#60c3ff}
.mono{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
.muted{color:#96a3b4}
header{display:flex;flex-wrap:wrap;align-items:center;gap:12px 20px;padding:14px 24px;border-bottom:1px solid #19212c;background:#0b0f15}
header .brand{font-weight:700;font-size:16px}
.live{display:flex;align-items:center;gap:8px;font-size:13px}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;flex:none}
.wrap{display:flex;flex-wrap:wrap;gap:20px;padding:20px 24px;align-items:flex-start}
.col-l{flex:1 1 250px;max-width:300px;display:flex;flex-direction:column;gap:10px}
.col-m{flex:999 1 520px;min-width:0;background:#0b0f15;border:1px solid #19212c;border-radius:6px}
.col-r{flex:1 1 280px;max-width:360px;display:flex;flex-direction:column;gap:14px}
.card{background:#0b0f15;border:1px solid #19212c;border-radius:6px;padding:12px 14px}
h2{margin:0;font-size:15px;font-weight:600}
h2.cap{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:#96a3b4}
.mrow{display:flex;align-items:center;gap:8px}
.mrow b{font-size:15px}
.mstate{margin-left:auto;font-size:12px;font-weight:600}
.chan-head{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid #19212c}
.filters{display:flex;gap:6px;margin-left:auto}
.filters button{font:inherit;font-size:12px;padding:6px 12px;border-radius:4px;border:1px solid #263243;background:transparent;color:#96a3b4;cursor:pointer;min-height:32px}
.filters button[aria-pressed=true]{background:#182030;color:#e4ebf3}
ol.log{list-style:none;margin:0;padding:6px 0;max-height:calc(100vh - 170px);overflow-y:auto}
ol.log li{display:flex;gap:14px;padding:9px 18px;border-bottom:1px solid #111722}
ol.log .t{flex:none;width:44px;color:#96a3b4;font-size:12px;padding-top:2px}
.head{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.chip{font-family:"JetBrains Mono",ui-monospace,monospace;font-size:11px;font-weight:500;letter-spacing:.04em;padding:1px 7px;border-radius:4px}
.why{color:#96a3b4;font-size:13px;font-style:italic}
.slots{list-style:none;margin:8px 0 0;padding:0;display:flex;flex-direction:column;gap:8px}
.slots li{display:flex;align-items:center;gap:10px;font-size:13px}
.stats{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:10px}
.stats b{display:block;font-size:22px;font-weight:700}
.stats span{color:#96a3b4;font-size:12px}
#login{max-width:520px;margin:80px auto;padding:24px}
#login input{width:100%;font:inherit;padding:10px;border-radius:4px;border:1px solid #263243;background:#0b0f15;color:#e4ebf3;margin:8px 0}
#login button{font:inherit;padding:10px 16px;border-radius:4px;border:1px solid #263243;background:#182030;color:#e4ebf3;min-height:44px}
.needs{border-color:#f5b324}
</style>
<script src="/console.js" defer></script>
</head>
<body>
<div id="login" hidden>
  <h1 style="font-size:22px">relay console</h1>
  <p class="muted">Paste the console token from the hub's tokens file. It stays in this tab only.</p>
  <label for="tok">Console token</label>
  <input id="tok" type="password" autocomplete="off">
  <button id="go" type="button">Open the console</button>
  <p id="err" style="color:#f2545b"></p>
</div>
<div id="app" hidden>
  <header>
    <span class="brand">relay</span>
    <span class="muted" id="run"></span>
    <span style="flex-grow:1"></span>
    <span class="live mono muted"><span class="dot" id="live-dot" style="background:#5f6b7a"></span><span id="live">Connecting</span></span>
    <a href="#" id="report">Report</a>
  </header>
  <div class="wrap">
    <section class="col-l" aria-label="Machines"><h2 class="cap">Machines</h2><div id="machines" style="display:flex;flex-direction:column;gap:10px"></div></section>
    <section class="col-m" aria-label="Channel">
      <div class="chan-head">
        <div><h2 style="font-size:16px">Channel</h2><p class="muted" style="margin:2px 0 0;font-size:13px">Every message the agents send each other</p></div>
        <div class="filters" role="group" aria-label="Show">
          <button type="button" data-f="all" aria-pressed="true">All</button>
          <button type="button" data-f="conflicts" aria-pressed="false">Conflicts</button>
          <button type="button" data-f="checks" aria-pressed="false">Checks</button>
        </div>
      </div>
      <ol class="log" id="log"></ol>
    </section>
    <aside class="col-r">
      <section class="card"><h2 id="sched-title">Schedule</h2><p class="muted" id="sched-sub" style="margin:2px 0 0;font-size:13px"></p><ol class="slots" id="slots"></ol></section>
      <section class="card" id="needs-card"><h2>Needs you</h2><div id="needs" style="margin-top:6px"></div></section>
      <section class="card"><h2>This run</h2><div class="stats" id="stats"></div></section>
    </aside>
  </div>
</div>
</body>
</html>
"""

CONSOLE_JS = r"""'use strict';
(function () {
  const OK = '#2fbf71', WARN = '#f5b324', BAD = '#f2545b', INFO = '#3b9eff', IDLE = '#96a3b4';
  const CHIP = {survey: IDLE, propose: INFO, object: WARN, agree: OK, evidence: IDLE, going_down: INFO, back: INFO,
    check_result: OK, rollback: WARN, help: BAD, check_request: IDLE, refused: BAD, timeout: BAD,
    approve_request: WARN, approved: OK, answer: OK, stop: BAD};
  const PHASE = {pending: ['Waiting', IDLE], down: ['Down', INFO], awaiting_check: ['Being checked', INFO],
    failed: ['Check failed', BAD], done: ['Done', OK], skipped: ['Skipped', BAD]};
  const CONFLICT = new Set(['object', 'refused', 'help', 'timeout', 'answer']);
  const CHECKS = new Set(['check_request', 'check_result', 'rollback', 'going_down', 'back']);
  let token = '', last = 0, filter = 'all', state = null;
  const msgs = [];

  function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'style') n.style.cssText = v; else if (k === 'text') n.textContent = v; else n.setAttribute(k, v);
    }
    for (const k of kids) if (k != null) n.append(k.nodeType ? k : document.createTextNode(String(k)));
    return n;
  }
  const hhmm = at => (at || '').slice(11, 16);
  const api = (path, opts) => fetch(path, Object.assign({headers: {Authorization: 'Bearer ' + token}, cache: 'no-store'}, opts || {}));

  function login() {
    const m = /(?:^|&)token=([^&]+)/.exec(location.hash.slice(1));
    if (m) { sessionStorage.setItem('relay-token', decodeURIComponent(m[1])); history.replaceState(null, '', location.pathname); }
    token = sessionStorage.getItem('relay-token') || '';
    if (!token) { show(false); return; }
    api('/state').then(r => {
      if (r.status === 401) { sessionStorage.removeItem('relay-token'); show(false, 'That token was not accepted.'); return; }
      show(true); r.json().then(s => { state = s; renderState(); }); stream(); setInterval(refresh, 5000);
    }).catch(() => show(false, 'The hub cannot be reached.'));
  }
  function show(app, err) {
    document.getElementById('app').hidden = !app;
    document.getElementById('login').hidden = app;
    document.getElementById('err').textContent = err || '';
  }
  function refresh() { api('/state').then(r => r.ok && r.json()).then(s => { if (s) { state = s; renderState(); } }).catch(() => {}); }

  async function stream() {
    for (;;) {
      try {
        setLive('Live', OK);
        const r = await api('/events?after=' + last);
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const reader = r.body.getReader(), dec = new TextDecoder();
        let buf = '';
        for (;;) {
          const {value, done} = await reader.read();
          if (done) break;
          buf += dec.decode(value, {stream: true});
          let i;
          while ((i = buf.indexOf('\n\n')) >= 0) {
            const block = buf.slice(0, i); buf = buf.slice(i + 2);
            const data = block.split('\n').filter(l => l.startsWith('data: ')).map(l => l.slice(6)).join('\n');
            if (data) { const m = JSON.parse(data); if (m.id > last) { last = m.id; msgs.push(m); addMsg(m); refresh(); } }
          }
        }
      } catch (e) { /* reconnect below */ }
      setLive('Reconnecting', WARN);
      await new Promise(res => setTimeout(res, 2000));
    }
  }
  function setLive(text, color) {
    document.getElementById('live').textContent = text + ' · ' + new Date().toISOString().slice(11, 16) + ' UTC';
    document.getElementById('live-dot').style.background = color;
  }

  function visible(m) {
    if (filter === 'conflicts') return CONFLICT.has(m.type);
    if (filter === 'checks') return CHECKS.has(m.type);
    return true;
  }
  function addMsg(m) {
    if (!visible(m)) return;
    let label = m.type.replace('_', ' '), color = CHIP[m.type] || IDLE;
    if (m.type === 'check_result') { const p = m.data && m.data.pass; label = p ? 'check pass' : 'check fail'; color = p ? OK : BAD; }
    if (m.type === 'refused') label = 'refused · ' + ((m.data && m.data.rule) || '');
    const body = el('div', {style: 'min-width:0;display:flex;flex-direction:column;gap:3px'},
      el('div', {class: 'head'}, el('b', {style: 'font-size:13px', text: m.from}),
        el('span', {class: 'muted', style: 'font-size:13px', text: '→ ' + (m.to || []).join(', ')}),
        el('span', {class: 'chip', style: 'color:' + color + ';background:' + color + '22', text: label})),
      m.body ? el('div', {text: m.body}) : null,
      m.why ? el('div', {class: 'why', text: 'Why: ' + m.why}) : null);
    const li = el('li', {}, el('span', {class: 't mono', text: hhmm(m.at)}), body);
    const log = document.getElementById('log');
    const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    log.append(li);
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function redraw() { const log = document.getElementById('log'); log.replaceChildren(); msgs.forEach(addMsg); }

  function renderState() {
    if (!state) return;
    document.getElementById('run').textContent = 'Run ' + state.run;
    const mbox = document.getElementById('machines');
    mbox.replaceChildren();
    const slotOf = {};
    (state.schedule || []).forEach(r => { slotOf[r.machine] = r; });
    Object.entries(state.phases).forEach(([name, phase]) => {
      const [label, color] = PHASE[phase] || [phase, IDLE];
      const slot = slotOf[name];
      mbox.append(el('div', {class: 'card'},
        el('div', {class: 'mrow'}, el('span', {class: 'dot', style: 'background:' + color}), el('b', {text: name}),
          el('span', {class: 'mstate', style: 'color:' + color, text: label})),
        el('div', {class: 'muted', style: 'font-size:13px', text: (slot ? 'Slot ' + slot.slot + (slot.start ? ' at ' + slot.start : '') : 'No slot yet') +
          ' · sent ' + (state.sent[name] || 0) + '/' + ((state.budgets && state.budgets[name]) || state.budget) +
          (state.rollbacks[name] ? ' · ' + state.rollbacks[name] + ' rollback' : '')})));
    });
    document.getElementById('sched-title').textContent = 'Schedule v' + state.version;
    document.getElementById('sched-sub').textContent = state.approved ? 'Approved (version ' + state.approved + ')' :
      (state.approve_requested ? 'Waiting for your approval of version ' + state.approve_requested : 'Agents are negotiating');
    const slots = document.getElementById('slots');
    slots.replaceChildren();
    (state.schedule || []).forEach(r => {
      const [label, color] = PHASE[state.phases[r.machine]] || ['', IDLE];
      const open = state.open_slot === r.slot;
      slots.append(el('li', {}, el('span', {class: 'mono muted', style: 'width:20px', text: String(r.slot)}),
        el('b', {style: 'width:100px', text: r.machine}), el('span', {class: 'mono muted', style: 'width:46px', text: r.start || ''}),
        el('span', {style: 'margin-left:auto;font-weight:600;color:' + (open && label === 'Waiting' ? INFO : color), text: open && label === 'Waiting' ? 'Open now' : label})));
    });
    const needs = document.getElementById('needs');
    needs.replaceChildren();
    const card = document.getElementById('needs-card');
    const items = [];
    if (state.approve_requested && !state.approved) items.push('Approve schedule version ' + state.approve_requested + ': relay approve ' + state.approve_requested);
    (state.helps || (state.help_open || []).map(id => ({id}))).forEach(h => items.push(
      'Answer help #' + h.id + ': relay answer ' + h.id + ' "…"' +
      (['overdue', 'timeout', 'no_checker'].includes(h.reason) ? ' --decision wait|skip' : '')));
    if (state.stopped) items.push('The run is stopped.');
    card.classList.toggle('needs', items.length > 0);
    if (!items.length) needs.append(el('p', {style: 'margin:0', text: 'Nothing right now.'}));
    items.forEach(t => needs.append(el('p', {class: 'mono', style: 'margin:0 0 6px;font-size:13px', text: t})));
    const conflicts = msgs.filter(m => m.type === 'object' || m.type === 'refused').length;
    const person = msgs.filter(m => m.from === 'person').length;
    const first = msgs.length ? Date.parse(msgs[0].at) : Date.now();
    const finished = state.stopped || Object.values(state.phases).every(p => p === 'done' || p === 'skipped');
    const end = finished && msgs.length ? Date.parse(msgs[msgs.length - 1].at) : Date.now();
    const mins = Math.max(0, Math.round((end - first) / 60000));
    const stats = document.getElementById('stats');
    stats.replaceChildren();
    [[Math.floor(mins / 60) + 'h ' + (mins % 60) + 'm', 'elapsed'], [String(msgs.length), 'messages'],
     [String(conflicts), 'objections and refusals'], [String(person), 'your interventions']].forEach(([b, s]) =>
      stats.append(el('div', {}, el('b', {text: b}), el('span', {text: s}))));
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('go').addEventListener('click', () => {
      const v = document.getElementById('tok').value.trim();
      if (v) { sessionStorage.setItem('relay-token', v); login(); }
    });
    document.querySelectorAll('.filters button').forEach(b => b.addEventListener('click', () => {
      filter = b.dataset.f;
      document.querySelectorAll('.filters button').forEach(x => x.setAttribute('aria-pressed', String(x === b)));
      redraw();
    }));
    document.getElementById('report').addEventListener('click', ev => {
      ev.preventDefault();
      api('/report').then(r => r.text()).then(t => {
        const url = URL.createObjectURL(new Blob([t], {type: 'text/html'}));
        window.open(url, '_blank', 'noopener');
      });
    });
    login();
  });
})();
"""
