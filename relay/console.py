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
    approve_request: WARN, approved: OK, answer: OK, stop: BAD, resumed: WARN};
  const PHASE = {pending: ['Waiting', IDLE], down: ['Down', INFO], awaiting_check: ['Being checked', INFO],
    failed: ['Check failed', BAD], done: ['Done', OK], skipped: ['Skipped', BAD]};
  const CONFLICT = new Set(['object', 'refused', 'help', 'timeout', 'answer', 'resumed']);
  const CHECKS = new Set(['check_request', 'check_result', 'rollback', 'going_down', 'back']);
  let token = '', last = 0, filter = 'all', state = null;
  const msgs = [];
  let pendingBacks = [];  // back messages shown before the state that holds their down span arrived

  // The hub's own times (State.down_spans, by the hub's clock): when a machine went down and when it came back.
  const hm = ts => new Date(ts * 1000).toISOString().slice(11, 16);
  function spanText(sp) {
    if (!sp || sp[0] == null) return '';
    if (sp[1] == null) return 'down since ' + hm(sp[0]) + ' UTC';
    return hm(sp[0]) + '\u2013' + hm(sp[1]) + ' UTC (' + Math.round((sp[1] - sp[0]) / 60) + ' min)';
  }
  function backSpan(m) {
    const spans = ((state && state.down_spans) || {})[m.from] || [];
    const sec = Math.floor(Date.parse(m.at) / 1000);
    return spans.find(sp => sp[1] != null && Math.floor(sp[1]) === sec) || null;
  }
  function fillBacks() {
    pendingBacks = pendingBacks.filter(({m, node}) => {
      const sp = backSpan(m);
      if (sp) node.textContent = 'Down \u2192 back by the hub\u2019s clock: ' + spanText(sp);
      return !sp;
    });
  }
  // The approval brief (approve_request data.machines): one line per machine, from whatever fields it carries.
  function when(v) {
    if (typeof v === 'number') return hm(v);
    if (typeof v === 'string' && v.length >= 16 && v[10] === 'T') return v.slice(11, 16);
    return v == null ? '' : String(v);
  }
  function briefLine(name, r) {
    const parts = [(r.slot != null ? 'slot ' + r.slot + ' ' : '') + name];
    if (r.opens != null || r.projected != null) parts.push('opens ' + when(r.opens != null ? r.opens : r.projected));
    if (r.expected_minutes != null) parts.push(r.expected_minutes + ' min' + ((r.minutes_from || r.source) ? ' (' + (r.minutes_from || r.source) + ')' : ''));
    parts.push(r.updates != null ? r.updates + ' updates' : 'updates unknown');
    if (r.reboot_expected) parts.push('reboots');
    if (r.production) parts.push('production');
    if (Array.isArray(r.guests) && r.guests.length) parts.push('guests: ' + r.guests.slice(0, 3).join(', ') + (r.guests.length > 3 ? ' \u2026' : ''));
    if (Array.isArray(r.guests_unknown) && r.guests_unknown.length) parts.push('guests unknown');
    if (r.reboot_blocked_by_guests) parts.push('reboot blocked until allowed');
    if (r.priv_error) parts.push('relay-priv: ' + r.priv_error);
    if (Array.isArray(r.job_overlaps) && r.job_overlaps.length) parts.push('near ' + r.job_overlaps.map(j =>
      typeof j === 'string' ? j : (j && (j.job || j.name)) || 'a job').join(', '));
    return parts.join(' \u00b7 ');
  }
  function brief(d) {
    if (!d || typeof d !== 'object') return null;
    const box = el('details', {style: 'font-size:13px'}, el('summary', {class: 'muted', text: 'Approval brief'}));
    (Array.isArray(d.warnings) ? d.warnings : []).forEach(w => box.append(el('div', {style: 'color:' + WARN, text: '\u26a0 ' + w})));
    Object.entries(d.machines && typeof d.machines === 'object' ? d.machines : {}).forEach(([name, r]) =>
      box.append(el('div', {class: 'mono', text: briefLine(name, r || {})})));
    if (Array.isArray(d.reboot_blocked) && d.reboot_blocked.length) box.append(el('div', {style: 'color:' + BAD,
      text: 'Reboot blocked by running containers or VMs: ' + d.reboot_blocked.join(', ')}));
    if (Array.isArray(d.production) && d.production.length) box.append(el('div', {class: 'muted', text: 'Production: ' + d.production.join(', ')}));
    return box.childNodes.length > 1 ? box : null;
  }
  // T1, the guests texts: rules.guests_text (and rules.one_approval_text) with their placeholders M, G, N, HELP_ID,
  // copied here verbatim (tests compare them), the same as the brief, relay status and the agent: only the person's
  // allowance lifts a guests block, by mode (the machine's survey dry_run) and moment (before approval: approve;
  // after it: the answer to the agent's help).
  const REAL_BEFORE =
    'Reboot blocked by running guests on M (G). Allow it at approval: relay approve N --allow-reboot M. Either stop the guests before its slot (then no file is needed), or keep them running and, as root on M, run touch /var/lib/relay-priv/allow-reboot before its slot. Remove it after the day if it was not used: sudo rm -f /var/lib/relay-priv/allow-reboot.';
  const REAL_AFTER =
    'Reboot blocked by running guests on M (G). Allow it with: relay answer HELP_ID --allow-reboot (approve is no longer possible). Either stop the guests before its slot (then no file is needed), or keep them running and, as root on M, run touch /var/lib/relay-priv/allow-reboot before its slot. Remove it after the day if it was not used: sudo rm -f /var/lib/relay-priv/allow-reboot.';
  // rules.stopped_allow_text: relay-priv's list made after the person's answer shows no guest running; G are the
  // survey's guests, named as seen at the survey, and no file is offered. Chosen when the agent's help says so
  // (its data.guests_stopped, which the agent's runtime fills).
  const REAL_STOPPED_BEFORE =
    'Reboot blocked by guests on M seen at the survey (G); the latest list shows none running, so no allow-reboot file is needed. Allow it at approval: relay approve N --allow-reboot M.';
  const REAL_STOPPED_AFTER =
    'Reboot blocked by guests on M seen at the survey (G); the latest list shows none running, so no allow-reboot file is needed. Allow it with: relay answer HELP_ID --allow-reboot (approve is no longer possible).';
  const DRY_ALLOW =
    'Reboot blocked by running guests on M (G); dry run: allow it with relay approve N --allow-reboot M (before approval) or relay answer HELP_ID --allow-reboot (after approval). Do not stop any guest and do not create the allow-reboot file in a dry run.';
  const ONE_APPROVAL =
    'One approval allows them all: relay approve N --allow-reboot M.';
  function fillGuests(t, vals) { return t.replace(/\b(M|G|N|HELP_ID)\b/g, k => String(vals[k] != null ? vals[k] : k)); }
  // rules.guest_names: up to three guests (each cut to 60 characters as rules._short does) and how many more.
  function shortName(g) { const t = String(g).split(/\s+/).filter(Boolean).join(' '); return t.length <= 60 ? t : t.slice(0, 57) + '...'; }
  // The guests a text names: the ones the agent's help names (its data.guests, filled by the agent's runtime from
  // what its gate saw), else the ones the machine's survey saw.
  function guestNames(m, fromHelp) {
    const f = ((state && state.survey_facts) || {})[m];
    const g = (Array.isArray(fromHelp) && fromHelp.length) ? fromHelp.map(String) : (f && Array.isArray(f.guests)) ? f.guests.map(String) : [];
    return g.length ? g.slice(0, 3).map(shortName).join(', ') + (g.length > 3 ? ', +' + (g.length - 3) + ' more' : '') : 'guests unknown';
  }
  // The data of machine m's help `id` when its agent's runtime named the guests in it (data.guests), else null.
  function helpGuests(id, m) {
    const h = id != null ? msgs.find(x => x.id === id) : null;
    const d = h && h.from === m && h.data && typeof h.data === 'object' ? h.data : null;
    return d && Array.isArray(d.guests) && d.guests.length ? d : null;
  }
  function agentHelp(m) {
    const h = (state.helps || []).find(x => x.reason === 'agent' && (x.machine === m ||
      (x.machine == null && (msgs.find(y => y.id === x.id) || {}).from === m)));
    return h ? h.id : 'HELP_ID';
  }
  function guestsText(m, v, approved, helpId) {
    const id = helpId != null ? helpId : agentHelp(m), hd = helpGuests(id, m);
    const vals = {M: m, G: guestNames(m, hd && hd.guests), N: v, HELP_ID: id};
    const stopped = !!(hd && hd.guests_stopped === true) && !isDry(m);
    return fillGuests(stopped ? (approved ? REAL_STOPPED_AFTER : REAL_STOPPED_BEFORE) :
      isDry(m) ? DRY_ALLOW : (approved ? REAL_AFTER : REAL_BEFORE), vals);
  }
  function isDry(m) { const f = ((state && state.survey_facts) || {})[m]; return !!(f && f.dry_run === true); }
  function approveRequest(version) {
    for (let i = msgs.length - 1; i >= 0; i--) {
      const m = msgs[i];
      if (m.type === 'approve_request' && m.data && m.data.version === version) return m;
    }
    return null;
  }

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
    if (m.type === 'resumed') label = 'hub resumed';
    let extra = null;
    if (m.type === 'back') {
      extra = el('div', {class: 'muted', style: 'font-size:13px'});
      pendingBacks.push({m, node: extra});
      fillBacks();
    } else if (m.type === 'approve_request') {
      extra = brief(m.data);
    } else if (m.type === 'resumed' && m.data) {
      // The hub was not running (ms1 restarted, say): open deadlines count again from this message.
      extra = el('div', {class: 'muted', style: 'font-size:13px', text: 'Deadlines restarted at ' + when(m.data.at) +
        ' UTC' + (m.data.gap_s != null ? '; ' + Math.round(m.data.gap_s / 60) + ' min while the hub was not running' : '') +
        (m.data.would_have_passed ? '; ' + m.data.would_have_passed + ' would have passed while the hub was down' : '')});
    }
    const body = el('div', {style: 'min-width:0;display:flex;flex-direction:column;gap:3px'},
      el('div', {class: 'head'}, el('b', {style: 'font-size:13px', text: m.from}),
        el('span', {class: 'muted', style: 'font-size:13px', text: '→ ' + (m.to || []).join(', ')}),
        el('span', {class: 'chip', style: 'color:' + color + ';background:' + color + '22', text: label})),
      m.body ? el('div', {style: 'white-space:pre-line', text: m.body}) : null,
      m.why ? el('div', {class: 'why', text: 'Why: ' + m.why}) : null, extra);
    const li = el('li', {}, el('span', {class: 't mono', text: hhmm(m.at)}), body);
    const log = document.getElementById('log');
    const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
    log.append(li);
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function redraw() { const log = document.getElementById('log'); log.replaceChildren(); pendingBacks = []; msgs.forEach(addMsg); }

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
          (state.rollbacks[name] ? ' · ' + state.rollbacks[name] + ' rollback' : '')}),
        ((state.down_spans || {})[name] || []).length ? el('div', {class: 'muted mono', style: 'font-size:12px',
          text: 'Down: ' + state.down_spans[name].map(spanText).join('; ')}) : null));
    });
    fillBacks();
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
    if (state.approve_requested && !state.approved) {
      const v = state.approve_requested, req = approveRequest(v);
      const blocked = (req && Array.isArray(req.data.reboot_blocked)) ? req.data.reboot_blocked : [];
      items.push('Approve schedule version ' + v + ': relay approve ' + v);
      // T1: before approval the reboot is allowed with approve (a dry run never stops guests or creates the file).
      blocked.forEach(m => items.push(guestsText(m, v, false)));
      if (blocked.length > 1) items.push(fillGuests(ONE_APPROVAL, {N: v, M: blocked.join(',')}));
    }
    const allowed = state.allow_reboot || [];
    const guestHelps = {};
    (state.helps || (state.help_open || []).map(id => ({id}))).forEach(h => {
      const asked = msgs.find(m => m.id === h.id);
      const guests = h.reason === 'agent' && asked && /allow-reboot|containers or VMs|guests/i.test(asked.body || '');
      if (guests) guestHelps[asked.from] = h.id;
      // T1: after approval only the answer allows the reboot (approve is refused once a version is approved).
      items.push('Answer help #' + h.id + ': relay answer ' + h.id + ' "…"' +
        (h.reason === 'services_held' ? ' --decision down|wait|skip' :
         h.reason === 'condition' ? ' --decision confirmed|skip' :
         ['overdue', 'timeout', 'no_checker', 'move', 'services_away'].includes(h.reason) ? ' --decision wait|skip' : '') +
        (guests && !allowed.includes(asked.from) ? ' (' + guestsText(asked.from, state.approved || state.approve_requested, !!state.approved, h.id) + ')' : ''));
    });
    if (state.approved) (state.reboot_blocked || []).filter(m => !allowed.includes(m) && !(m in guestHelps))
      .forEach(m => items.push(guestsText(m, state.approved, true)));
    if (state.stopped) items.push('The run is stopped.');
    card.classList.toggle('needs', items.length > 0);
    if (!items.length) needs.append(el('p', {style: 'margin:0', text: 'Nothing right now.'}));
    items.forEach(t => needs.append(el('p', {class: 'mono', style: 'margin:0 0 6px;font-size:13px', text: t})));
    if ((state.allow_reboot || []).length) needs.append(el('p', {class: 'muted', style: 'margin:6px 0 0;font-size:13px',
      text: 'You allowed the reboot with containers or VMs running on: ' + state.allow_reboot.join(', ')}));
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
