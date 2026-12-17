// Hub: one dashboard for the Predictions Bot, CPTB and PCBP. Loaded after app.js (shares its helpers).
let VIEW = 'overview', ME = null, lastAlertId = null;
const BOTS = {hub: 'Predictions Bot', cptb: 'CPTB', pcbp: 'PCBP', all: 'All bots'};
const isAdmin = () => ME && ME.role === 'admin';
const lvlPill = (l) => `<span class="pill lvl-${esc(l)}">${esc(l)}</span>`;

// ---------- views ----------
function showView(v) {
  const bot = v === 'hub' || v === 'cptb' || v === 'pcbp';
  if (bot && v !== WS) { WS = v; resetWorkspace(); }
  VIEW = bot ? 'bot' : v;
  document.querySelectorAll('#gnav button').forEach(b => b.classList.toggle('active', b.dataset.view === v));
  document.querySelectorAll('.view').forEach(s => s.classList.toggle('active', s.id === 'view-' + (bot ? 'bot' : v)));
  if (bot) {
    $('wsName').textContent = BOTS[v];
    $('advTabBtn').hidden = v !== 'hub';
    if (v !== 'hub' && currentTab === 'advisors') document.querySelector('#nav [data-tab=overview]').click();
    $('killTitle').textContent = `Kill switch: ${BOTS[v]}`;
  }
  try { localStorage.setItem('hub.view', v); } catch (e) {}
  if (location.hash !== '#' + v) history.replaceState(null, '', '#' + v);
  tick();
}
$('gnav').onclick = (e) => { const b = e.target.closest('button'); if (b) showView(b.dataset.view); };
document.addEventListener('click', (e) => { const g = e.target.closest('[data-goto]'); if (g) showView(g.dataset.goto); });

function wsUp(up, msg) {
  $('wsDown').hidden = up;
  if (!up) $('wsDown').textContent = `${BOTS[WS]} isn't answering: ${msg}`;
}

// ---------- me, roles, 2FA ----------
async function loadMe() {
  ME = await api('/api/me', undefined, {raw: true});
  $('userName').textContent = ME.username; $('userRole').textContent = ME.role;
  document.body.classList.toggle('role-viewer', ME.role !== 'admin');
  document.body.classList.toggle('role-admin', ME.role === 'admin');
  if (ME.require_2fa && !ME.totp_enabled) show2faGate();
}
function twofaSetupHtml(prefix) {
  return `<div class="field"><label for="${prefix}Pw">Your password</label><input id="${prefix}Pw" type="password" autocomplete="current-password"></div>
    <div class="row" style="margin-top:10px"><button class="btn primary" id="${prefix}Start">Show QR code</button></div>
    <div id="${prefix}Qr" hidden>
      <p class="small">1. Scan this with your authenticator app (or enter the key by hand).</p>
      <div class="qr" id="${prefix}QrImg"></div><p class="mono small center" id="${prefix}Key"></p>
      <p class="small">2. Enter the 6-digit code it shows.</p>
      <div class="field"><input id="${prefix}Code" inputmode="numeric" maxlength="7" autocomplete="one-time-code" placeholder="123456"></div>
      <div class="row" style="margin-top:10px"><button class="btn primary" id="${prefix}Enable">Turn on 2FA</button></div></div>
    <p class="neg small" id="${prefix}Err"></p>`;
}
function wire2fa(prefix, done) {
  $(prefix + 'Start').onclick = async () => {
    $(prefix + 'Err').textContent = '';
    try {
      const r = await api('/api/me/2fa/setup', {password: $(prefix + 'Pw').value}, {raw: true});
      $(prefix + 'QrImg').innerHTML = r.qr_svg;  // server-generated SVG (no scripts; CSP blocks inline script anyway)
      $(prefix + 'Key').textContent = r.secret.replace(/(.{4})/g, '$1 ').trim();
      $(prefix + 'Qr').hidden = false; $(prefix + 'Code').focus();
    } catch (e) { $(prefix + 'Err').textContent = e.message; }
  };
  $(prefix + 'Enable').onclick = async () => {
    try { await api('/api/me/2fa/enable', {code: $(prefix + 'Code').value.replace(/\s/g, '')}, {raw: true}); toast('2FA is on'); await loadMe(); done(); }
    catch (e) { $(prefix + 'Err').textContent = e.message; }
  };
}
let gateShown = false, gateDone = null;
function show2faGate() {
  if (gateShown) return; gateShown = true;
  $('gateBox').innerHTML = twofaSetupHtml('g');
  wire2fa('g', () => { $('gateModal').classList.remove('open'); gateShown = false; if (gateDone) gateDone(); tick(); });
  $('gateModal').classList.add('open');
}
$('gateLogout').onclick = async () => { await api('/api/logout', {}, {raw: true}).catch(() => {}); location.href = BASE + '/login'; };

// user menu + account
$('userBtn').onclick = (e) => { e.stopPropagation(); $('userMenu').hidden = !$('userMenu').hidden; };
document.addEventListener('click', () => { $('userMenu').hidden = true; });
$('logoutBtn').onclick = async () => { await api('/api/logout', {}, {raw: true}).catch(() => {}); location.href = BASE + '/login'; };
$('acctBtn').onclick = () => {
  const on = ME.totp_enabled;
  $('twofaBox').innerHTML = `<h3>Two-factor sign-in</h3>` + (on
    ? `<p class="small"><span class="pill win">on</span> Signing in needs your authenticator code. ${ME.require_2fa ? 'Required on this dashboard: to move it to a new phone, ask an admin to reset it, then set it up again.' : ''}</p>`
    : twofaSetupHtml('a'));
  if (!on) wire2fa('a', () => $('acctBtn').click());
  $('acctModal').classList.add('open');
};
$('acctClose').onclick = () => $('acctModal').classList.remove('open');
$('pwBtn').onclick = () => act(async () => {
  await api('/api/password', {current: $('pwCur').value, new: $('pwNew').value}, {raw: true}); $('pwCur').value = $('pwNew').value = '';
}, 'Password updated — other sessions are signed out');

// ---------- global controls ----------
$('pauseAllBtn').onclick = () => {
  const pause = $('pauseAllBtn').dataset.state !== 'paused';
  if (!confirm(pause ? 'Pause new trades on all three bots? Open positions keep their stops.' : 'Resume trading on all three bots?')) return;
  act(async () => {
    const r = await api('/api/hub/pause_all', {pause}, {raw: true});
    const bad = Object.entries(r.results).filter(([, v]) => v !== 'ok');
    if (bad.length) toast('Not reached: ' + bad.map(([k, v]) => `${BOTS[k]} (${v})`).join('; '), true);
  }, pause ? 'All bots paused' : 'All bots resumed');
};
$('killAllBtn').onclick = () => { $('kaOut').innerHTML = ''; $('killAllModal').classList.add('open'); };
$('kaCancel').onclick = () => $('killAllModal').classList.remove('open');
async function killAll(close) {
  try {
    const r = await api('/api/hub/kill_all', {close}, {raw: true});
    $('kaOut').innerHTML = Object.entries(r.results).map(([k, v]) => `<div class="${v === 'ok' ? 'trade' : 'error'}">${esc(BOTS[k] || k)}: ${esc(v)}</div>`).join('');
    toast('Kill switch ON for all bots'); tick();
  } catch (e) { $('kaOut').innerHTML = `<div class="error">${esc(e.message)}</div>`; }
}
$('kaOnly').onclick = () => killAll(false);
$('kaClose').onclick = () => confirm('Sell every bot position on all three accounts now?') && killAll(true);

// ---------- overview ----------
function botCard(b) {
  const up = b.up, st = !up ? 'down' : b.kill_switch ? 'kill' : !b.trading_enabled ? 'paused' : b.locked ? 'locked' : b.trading ? 'on' : 'paused';
  const label = {down: 'not answering', kill: 'KILL SWITCH', on: 'trading', paused: 'paused', locked: 'proving predictions'}[st];
  const m = b.model || {};
  const model = m.version ? `v${m.version}${m.auc != null ? ` · AUC ${m.auc.toFixed(3)}` : ''}${m.training ? ' · training…' : ''}` : (m.training ? 'training first model…' : 'no model yet');
  const tf = `${b.timeframe || ''} · ${b.horizon_hours ?? ''}h ahead`;
  return `<div class="card botcard st-${st}">
    <div class="row between"><div class="bname"><span class="bd ${up ? 'up' : ''}"></span>${esc(b.label)}</div>
      <span class="row">${up ? `<span class="badge ${b.mode === 'live' ? 'live' : 'paper'}">${esc(String(b.mode || '').toUpperCase())}</span>` : ''}<span class="state">${label}</span></span></div>
    ${up ? `<div class="bmain"><div><div class="muted small">Equity</div><div class="v mono">${usd(b.equity)}</div>
        <div class="small ${cls(b.day_pnl)}">${b.day_pnl != null ? usd(b.day_pnl) + ' today' : '&nbsp;'}</div></div>
      <div><div class="muted small">Positions</div><div class="v mono">${b.positions ?? 0}</div></div></div>
      <div class="kv small"><span>Model</span><b>${esc(model)}</b><span>Coins</span><b>${esc((b.symbols || []).join(', '))}</b>
        <span>Candles</span><b>${esc(tf)}</b><span>Last loop</span><b>${ago(b.last_tick)}</b></div>
      ${b.account_error ? `<p class="neg small">Alpaca: ${esc(b.account_error)}</p>` : ''}${b.offline ? '<p class="warn small">Offline simulator: not real prices</p>' : ''}`
    : `<p class="neg small">${esc(b.error || 'not answering')}</p>`}
    <div class="row" style="margin-top:10px"><button class="btn ro" data-goto="${b.name}">Open</button>
      ${up ? `<button class="btn ctl" data-bottoggle="${b.name}" data-on="${b.trading_enabled ? 1 : 0}">${b.trading_enabled ? 'Pause' : 'Resume'}</button>` : ''}</div></div>`;
}
let ovCache = null;
async function refreshOverview() {
  const ov = await api('/api/hub/overview', undefined, {raw: true}); ovCache = ov;
  $('ovTotal').textContent = usd(ov.total_equity);
  $('ovUpdated').textContent = 'updated ' + new Date().toLocaleTimeString();
  $('botCards').innerHTML = ['hub', 'cptb', 'pcbp'].map(k => botCard(ov.bots[k])).join('');
  dots(ov);
  const al = await api('/api/alerts?limit=6', undefined, {raw: true});
  $('ovAlerts').innerHTML = alertRows(al.alerts, al.last_seen, true) || '<p class="muted">No alerts yet</p>';
  if (!valLoaded || Date.now() - valLoaded > 300000) refreshValidation();
}
function dots(ov) {
  for (const k of ['hub', 'cptb', 'pcbp']) {
    const b = ov.bots[k], d = $('gdot-' + k);
    d.className = 'bd ' + (!b.up ? 'down' : b.kill_switch ? 'kill' : 'up');
    d.title = b.up ? (b.kill_switch ? 'kill switch on' : b.trading ? 'trading' : 'paused') : 'not answering';
  }
  const anyOn = Object.values(ov.bots).some(b => b.up && b.trading_enabled);
  $('pauseAllBtn').dataset.state = anyOn ? '' : 'paused';
  $('pauseAllBtn').textContent = anyOn ? 'Pause all' : 'Resume all';
}
document.addEventListener('click', (e) => {
  const t = e.target.closest('[data-bottoggle]'); if (!t) return;
  const bot = t.dataset.bottoggle, on = t.dataset.on === '1';
  const call = bot === 'hub' ? ['/api/trading', {enabled: !on}] : [`/api/bot/${bot}/trading`, {enabled: !on}];
  act(() => api(call[0], call[1], {raw: true}), `${BOTS[bot]} ${on ? 'paused' : 'resumed'}`);
});
let valLoaded = 0;
async function refreshValidation() {
  valLoaded = Date.now();
  try {
    const v = await api('/api/hub/validate', undefined, {raw: true});
    $('valGrid').innerHTML = ['hub', 'cptb', 'pcbp'].map(k => {
      const r = v.bots[k];
      const bad = r.checks.filter(c => c.level !== 'ok');
      return `<details class="val st-${r.status}"><summary><span class="light ${r.status}"></span><b>${esc(r.label)}</b>
          <span class="muted small">${r.status === 'ok' ? 'all checks pass' : `${bad.length} of ${r.checks.length} need attention`}</span></summary>
        <table>${r.checks.map(c => `<tr><td><span class="light ${c.level}"></span>${esc(c.name)}</td><td class="muted small wrap">${esc(c.detail)}</td></tr>`).join('')}</table></details>`;
    }).join('');
  } catch (e) { $('valGrid').innerHTML = `<p class="neg">${esc(e.message)}</p>`; }
}
$('valRefresh').onclick = () => refreshValidation();

// ---------- alerts ----------
function alertRows(rows, seen, compact) {
  return rows.map(a => `<div class="alert lvl-${esc(a.level)} ${a.id > seen ? 'unseen' : ''}">
    <div class="row between"><b>${esc(a.title)}</b><span class="muted small">${dt(a.ts)}</span></div>
    <div class="small">${lvlPill(a.level)} <span class="pill">${esc(BOTS[a.bot] || a.bot)}</span> <span class="muted">${esc(a.kind)}</span>
      ${a.message ? `<span class="wrap"> · ${esc(a.message)}</span>` : ''}</div>
    ${a.delivery && isAdmin() && !compact ? `<div class="muted tiny">${Object.entries(a.delivery).map(([k, v]) => `${esc(k)}: ${esc(v)}`).join(' · ')}</div>` : ''}</div>`).join('');
}
let alertsAll = [];
async function refreshAlerts() {
  const r = await api('/api/alerts?limit=300', undefined, {raw: true});
  alertsAll = r.alerts;
  const bot = $('alBot').value, lvl = $('alLevel').value;
  const rows = r.alerts.filter(a => (!bot || a.bot === bot) && (!lvl || a.level === lvl));
  $('alList').innerHTML = alertRows(rows, r.last_seen) || '<p class="muted">No alerts</p>';
  notifyState();
  if (isAdmin() && !alertsFormLoaded) loadAlertSettings();
}
$('alBot').onchange = $('alLevel').onchange = () => refreshAlerts();
$('alSeen').onclick = () => alertsAll.length && act(() => api('/api/alerts/seen', {id: alertsAll[0].id}, {raw: true}), 'Marked as read');
let alertsFormLoaded = false;
async function loadAlertSettings() {
  const c = await api('/api/alerts/settings', undefined, {raw: true}); alertsFormLoaded = true;
  $('alHook').value = ''; $('alHookNow').textContent = c.discord_set ? `Set (${c.discord_hint}). Leave blank to keep it.` : 'Not set';
  $('alTo').value = c.email_to || ''; $('alHost').value = c.smtp.host || ''; $('alPort').value = c.smtp.port || 587;
  $('alSec').value = c.smtp.security || 'starttls'; $('alUser').value = c.smtp.user || ''; $('alFrom').value = c.smtp.from || '';
  $('alPass').value = ''; $('alPassNow').textContent = c.smtp.password_set ? 'Set. Leave blank to keep it.' : 'Not set';
  $('alMin').value = c.min_level;
  $('alEvents').innerHTML = Object.entries(c.kinds).map(([k, d]) =>
    `<label class="check"><input type="checkbox" value="${esc(k)}" ${c.events.includes(k) ? 'checked' : ''}> ${esc(d)}</label>`).join('');
}
$('alSave').onclick = () => act(async () => {
  const body = {email_to: $('alTo').value.trim(), min_level: $('alMin').value,
    events: [...document.querySelectorAll('#alEvents input:checked')].map(x => x.value),
    smtp: {host: $('alHost').value, port: Number($('alPort').value || 587), security: $('alSec').value, user: $('alUser').value,
           from: $('alFrom').value, password: $('alPass').value}};
  if ($('alHook').value.trim()) body.discord_webhook = $('alHook').value.trim();
  await api('/api/alerts/settings', body, {raw: true}); alertsFormLoaded = false;
}, 'Alert settings saved');
$('alClearHook').onclick = () => confirm('Remove the Discord webhook?') && act(async () => { await api('/api/alerts/settings', {clear_discord: true}, {raw: true}); alertsFormLoaded = false; }, 'Webhook removed');
$('alTest').onclick = async () => {
  $('alTestOut').innerHTML = '<div>Sending…</div>';
  try {
    const r = await api('/api/alerts/test', {}, {raw: true});
    $('alTestOut').innerHTML = Object.entries(r.result).map(([k, v]) => `<div class="${String(v).startsWith('failed') ? 'error' : String(v) === 'sent' ? 'trade' : ''}">${esc(k)}: ${esc(v)}</div>`).join('');
  } catch (e) { $('alTestOut').innerHTML = `<div class="error">${esc(e.message)}</div>`; }
};
function notifyState() {
  let st = 'not supported';
  try { st = window.Notification ? Notification.permission : 'not supported'; } catch (e) {}
  $('notifyState').textContent = {granted: 'On in this browser', denied: 'Blocked in this browser\'s site settings', default: 'Off'}[st] || st;
  $('notifyBtn').hidden = $('notifyBtn2').hidden = st === 'granted';
}
async function enableNotify() {
  if (!window.Notification) return toast('This browser does not support desktop notifications', true);
  const p = await Notification.requestPermission();
  toast(p === 'granted' ? 'Desktop alerts on' : 'Desktop alerts blocked by the browser', p !== 'granted'); notifyState();
}
$('notifyBtn').onclick = enableNotify; $('notifyBtn2').onclick = enableNotify;

// poll for new alerts: bell count + desktop pop-ups (every bot, whatever page is open)
async function pollAlerts() {
  if (gateShown) return;
  try {
    const r = await api('/api/alerts?limit=20' + (lastAlertId ? '&since=' + lastAlertId : ''), undefined, {raw: true});
    const fresh = r.alerts.slice().reverse();
    if (lastAlertId !== null) for (const a of fresh) {
      if (a.level !== 'info' || a.kind === 'trade' || a.kind === 'backup') { const who = BOTS[a.bot] || a.bot; toast(String(a.title).startsWith(who) ? a.title : `${who}: ${a.title}`, a.level === 'error'); }
      try { if (window.Notification && Notification.permission === 'granted') new Notification(a.title, {body: `${BOTS[a.bot] || a.bot} · ${a.message || a.kind}`, tag: 'hub-' + a.id}); } catch (e) {}
    }
    if (r.alerts.length) lastAlertId = Math.max(lastAlertId || 0, r.alerts[0].id); else if (lastAlertId === null) lastAlertId = 0;
    $('bellCount').hidden = !r.unseen; $('bellCount').textContent = r.unseen > 99 ? '99+' : r.unseen;
  } catch (e) { /* not fatal */ }
}
$('bellBtn').onclick = () => showView('alerts');

// ---------- system ----------
const mb = (b) => b == null ? '—' : b > 1e9 ? (b / 1e9).toFixed(1) + ' GB' : (b / 1e6).toFixed(1) + ' MB';
let bkTouched = false;
async function refreshSystem() {
  const [s, b] = await Promise.all([api('/api/hub/system', undefined, {raw: true}), api('/api/backups', undefined, {raw: true})]);
  const h = s.health, lat = b.status.latest;
  $('sysKpis').innerHTML = [
    ['CPTB', h.cptb.connected ? (h.cptb.up ? 'up' : 'DOWN') : 'not connected', h.cptb.ms != null ? `${h.cptb.ms} ms` : (h.cptb.error || '')],
    ['PCBP', h.pcbp.connected ? (h.pcbp.up ? 'up' : 'DOWN') : 'not connected', h.pcbp.ms != null ? `${h.pcbp.ms} ms` : (h.pcbp.error || '')],
    ['Last backup', lat ? ago(lat.started_at) : 'never', lat ? (lat.ok ? `ok · ${mb(Object.values(lat.bots).reduce((n, x) => n + (x.bytes || 0), 0))}` : 'FAILED') : 'runs daily'],
    ['Backup disk free', b.status.disk ? mb(b.status.disk.free) : '—', b.status.disk ? `of ${mb(b.status.disk.total)}` : 'backups folder not mounted'],
    ['Alerts out', [s.alerts.discord && 'Discord', s.alerts.email && 'email'].filter(Boolean).join(' + ') || 'dashboard only', 'set on the Alerts page'],
    ['Version', s.version, s.timezone],
  ].map(([t, v, d]) => `<div class="card kpi"><h3>${t}</h3><div class="v">${esc(v)}</div><div class="s">${esc(d)}</div></div>`).join('');
  $('bkNote').textContent = b.status.running ? 'A backup is running…' : `${b.backups.length} backups kept in ${b.status.dir}. Each holds all three bots' data, copied safely while they run.`;
  $('bkRun').disabled = b.status.running;
  $('bkTbl').innerHTML = '<tr><th>When</th><th>Result</th><th>Why</th><th>Files</th><th>Download</th></tr>' + (b.backups.map(x =>
    `<tr><td>${dt(x.started_at)}</td><td>${x.ok ? '<span class="pill win">ok</span>' : `<span class="pill loss" title="${esc(x.error || '')}">failed</span>`}</td><td class="muted small">${esc(x.reason)}</td>
     <td class="small">${Object.entries(x.bots).map(([k, v]) => `${esc(BOTS[k] || k)} ${mb(v.bytes)}${(v.skipped || []).length ? ` <span class="muted" title="${esc(v.skipped.join('\n'))}">(${v.skipped.length} skipped)</span>` : ''}`).join(' · ')}</td>
     <td class="small">${Object.entries(x.bots).filter(([, v]) => v.archive).map(([k]) => `<a href="${BASE}/api/backups/${esc(x.name)}/${k}.tar.gz">${k}</a>`).join(' · ')}</td></tr>`).join('')
    || '<tr><td colspan="5" class="muted">No backups yet</td></tr>');
  if (!bkTouched) { $('bkHour').value = b.settings.hour; $('bkKeep').value = b.settings.keep_days; }
  const sec = s.security;
  const yes = (ok, t, f) => ok ? `<span class="light ok"></span>${t}` : `<span class="light warn"></span>${f}`;
  $('sysSec').innerHTML = `<table>
    <tr><td>${yes(sec.require_2fa, '2FA required for every account', '2FA optional (REQUIRE_2FA=false)')}</td></tr>
    <tr><td>${yes(sec.cookie_secure, 'Secure (HTTPS-only) cookies', 'Cookies not HTTPS-only (set COOKIE_SECURE=true behind Traefik)')}</td></tr>
    <tr><td>${yes(sec.cptb_token_set, 'CPTB internal key set', 'CPTB_TOKEN missing or under 16 characters')}</td></tr>
    <tr><td>${yes(sec.pcbp_token_set, 'PCBP internal key set', 'PCBP_TOKEN missing or under 16 characters')}</td></tr>
    <tr><td class="muted small">Forwarded IPs trusted from: ${esc(sec.forwarded_allow_ips)}</td></tr></table>`;
  const m = s.monitor;
  $('sysMon').innerHTML = `<p class="small">${m.running ? '<span class="light ok"></span>running' : '<span class="light fail"></span>stopped'} · last pass ${ago(m.last_run)}</p>` +
    (m.errors.length ? `<div class="log small">${m.errors.map(e => `<div class="error">${esc(e)}</div>`).join('')}</div>` : '');
  $('sysDisk').innerHTML = '<tr><th>Folder</th><th>Used</th><th>Free on disk</th></tr>' + Object.entries(s.disks).map(([k, d]) =>
    `<tr><td>${esc(k)} <span class="muted small">${esc(d.path)}</span></td><td class="num">${d.missing ? 'not mounted' : mb(d.used_by_folder)}</td><td class="num">${d.missing ? '' : mb(d.free)}</td></tr>`).join('');
  const mig = Object.entries(s.migrations);
  $('sysMig').innerHTML = mig.length ? '<tr><th>Bot</th><th>Result</th><th>When</th></tr>' + mig.map(([k, r]) =>
    `<tr><td>${esc(BOTS[k] || k)}</td><td class="wrap small">${esc(r.result || '')}${r.databases ? ' · ' + esc(JSON.stringify(r.databases)) : ''}</td><td>${dt(r.at || r.finished_at)}</td></tr>`).join('')
    : '<tr><td class="muted">No migration records (the stack was set up fresh, or the migrate step hasn\'t run)</td></tr>';
  refreshAssist().catch(e => { $('asNote').textContent = e.message; });
}
['bkHour', 'bkKeep'].forEach(id => $(id).addEventListener('input', () => bkTouched = true));
$('bkSave').onclick = () => act(async () => { await api('/api/backups/settings', {hour: Number($('bkHour').value), keep_days: Number($('bkKeep').value)}, {raw: true}); bkTouched = false; }, 'Backup schedule saved');
$('bkRun').onclick = () => act(() => api('/api/backups/run', {}, {raw: true}), 'Backup started');

// ---------- AI assist ----------
const PROV = {openrouter: 'OpenRouter', zai: 'Z.ai'};
let asCfg = null, asModels = {}, asTouched = false;
async function loadAssistModels(p, fresh) {
  if (!p) return [];
  if (!asModels[p] || fresh) {
    try { asModels[p] = (await api(`/api/assist/models?provider=${p}${fresh ? '&fresh=true' : ''}`, undefined, {raw: true})).models; }
    catch (e) { $('asModelInfo').textContent = e.message; asModels[p] = []; }
  }
  return asModels[p];
}
function fillModels(list) {
  $('asModelList').innerHTML = list.map(m => `<option value="${esc(m.id)}">${esc(m.name)}${m.price_in != null ? ` · $${(+m.price_in).toFixed(2)}/$${(+m.price_out).toFixed(2)} per M tokens` : ''}${m.json ? '' : ' · no JSON mode'}</option>`).join('');
  const m = list.find(x => x.id === $('asModel').value);
  $('asModelInfo').textContent = !list.length ? 'Add this provider\'s API key to list its models' :
    m ? [m.context ? `${(m.context / 1000).toFixed(0)}k context` : '', m.price_in != null ? `$${(+m.price_in).toFixed(2)} in / $${(+m.price_out).toFixed(2)} out per million tokens` : '', m.json ? 'JSON output' : 'no JSON mode (still parsed)'].filter(Boolean).join(' · ')
      : `${list.length} models`;
}
async function refreshAssist() {
  const a = asCfg = await api('/api/assist', undefined, {raw: true});
  const avail = a.available;
  if (!asTouched) {
    $('asProvider').innerHTML = '<option value="">' + (avail.length ? 'choose…' : 'add an API key below first') + '</option>' +
      avail.map(p => `<option value="${p}"${p === a.provider ? ' selected' : ''}>${PROV[p]}</option>`).join('');
    $('asModel').value = a.model || '';
    $('asMode').value = a.mode;
    $('asInterval').value = a.interval_hours;
    $('asWeb').checked = a.web; $('asCtx').checked = a.context; $('asCtxHours').value = a.context_hours;
    $('asBots').innerHTML = ['hub', 'cptb', 'pcbp'].map(k => `<label class="small chk"><input type="checkbox" value="${k}"${a.bots.includes(k) ? ' checked' : ''}> ${esc(BOTS[k] || k)}</label>`).join(' ');
  }
  const src = (p) => a.keys[p] ? `saved (${a.keys[p]}) · leave empty to keep` : 'not set';
  $('asOrKey').placeholder = src('openrouter');
  $('asZaiKey').placeholder = src('zai');
  fillModels(await loadAssistModels($('asProvider').value));
  $('asReview').disabled = a.state.running || a.mode === 'off' || !a.provider || !a.model;
  $('asNote').textContent = a.state.running ? 'Reviewing…' : a.state.last_error ? `Last review problem: ${a.state.last_error}` :
    a.state.last_run ? `Last review ${ago(a.state.last_run)}` : '';
  const cx = a.context_now, cs = cx.state, im = a.context_in_model || {};
  $('asCtxRun').disabled = cs.running || !a.context || a.mode === 'off' || !a.provider || !a.model;
  $('asCtxNote').innerHTML = (cs.running ? 'Searching…' : cs.last_error ? `<span class="neg">Last update failed: ${esc(cs.last_error)}</span>` :
    cx.recorded_at ? `Updated ${ago(cx.recorded_at)} · ${cx.readings_total.toLocaleString()} readings so far` + (cs.last_market ? ` · ${esc(cs.last_market)}` : '')
    : (a.context ? 'No readings yet: the first runs within a few minutes.' : 'Off.'))
    + (im.rows_with_context != null ? ` · current model trained on ${(+im.rows_with_context).toLocaleString()} rows with context` : '');
  const tone = (v, inv) => v == null ? '—' : `<span class="${(inv ? -v : v) > 0.15 ? 'pos' : (inv ? -v : v) < -0.15 ? 'neg' : ''}">${(+v).toFixed(2)}</span>`;
  $('asCtxTbl').innerHTML = cx.coins.length ? '<tr><th>Coin</th><th>News</th><th>Shock risk</th><th>Summary</th><th>Sources</th></tr>' + cx.coins.map(c =>
    `<tr><td>${esc(c.symbol)}</td><td class="num">${tone(c.sentiment)}</td><td class="num">${tone(c.event_risk, true)}</td><td class="small wrap">${esc(c.summary || '')}</td>
     <td class="small wrap">${c.events.map(e => `<a href="${esc(e.url)}" target="_blank" rel="noopener noreferrer">${esc((e.title || e.url).slice(0, 60))}</a>`).join('<br>') || '<span class="muted">none</span>'}</td></tr>`).join('') : '';
  const revs = Object.entries(a.reviews);
  $('asReviews').innerHTML = !revs.length ? '<p class="muted small">No reviews yet.</p>' : revs.map(([bot, r]) => {
    const rows = r.suggestions.map(x => `<tr><td><label><input type="checkbox" class="asPick" data-bot="${bot}" value="${esc(x.setting)}"${r.applied.includes(x.setting) ? ' disabled checked' : ''}> ${esc(x.setting)}</label></td>
      <td class="num">${esc(x.current)} → <b>${esc(x.value)}</b></td><td class="small wrap">${esc(x.reason)}${x.risk_up ? ' <span class="pill loss">more risk</span>' : ''}${x.learning ? ' <span class="pill">retrains</span>' : ''}${r.applied.includes(x.setting) ? ' <span class="pill win">applied</span>' : ''}</td></tr>`).join('');
    return `<div class="card" style="margin-top:10px"><div class="row between"><h3>${esc(BOTS[bot] || bot)}</h3><span class="muted small">${dt(r.at)} · ${esc(PROV[r.provider] || r.provider)} ${esc(r.model)} · ${r.seconds}s</span></div>
      <p class="small">${esc(r.assessment)}</p>${r.regime ? `<p class="muted small">Market: ${esc(r.regime)}</p>` : ''}
      ${rows ? `<div class="tbl"><table><tr><th>Setting</th><th>Change</th><th>Why</th></tr>${rows}</table></div>
        <div class="row" style="margin-top:8px"><button class="btn asApply" data-bot="${bot}" data-id="${r.id}">Apply selected</button></div>` : '<p class="muted small">No changes suggested.</p>'}
      ${(r.sources || []).length ? `<p class="muted small">Looked at: ${r.sources.slice(0, 5).map(x => `<a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc((x.title || x.url).slice(0, 50))}</a>`).join(' · ')}</p>` : ''}
      ${r.rejected.length ? `<p class="muted small">Discarded (outside the limits): ${r.rejected.map(x => esc(`${x.setting}: ${x.why}`)).join('; ')}</p>` : ''}
      ${r.apply_error ? `<p class="neg small">Auto-apply failed: ${esc(r.apply_error)}</p>` : ''}</div>`;
  }).join('');
  document.querySelectorAll('.asApply').forEach(b => b.onclick = () => {
    const picks = [...document.querySelectorAll(`.asPick[data-bot="${b.dataset.bot}"]:checked:not(:disabled)`)].map(x => x.value);
    if (!picks.length) return toast('Tick the changes to apply first', true);
    act(async () => { await api('/api/assist/apply', {bot: b.dataset.bot, review_id: Number(b.dataset.id), settings: picks}, {raw: true}); refreshAssist(); }, 'Applied');
  });
}
['asModel', 'asMode', 'asInterval', 'asCtxHours'].forEach(id => $(id).addEventListener('input', () => asTouched = true));
$('asBots').addEventListener('change', () => asTouched = true);
['asWeb', 'asCtx'].forEach(id => $(id).addEventListener('change', () => asTouched = true));
$('asCtxRun').onclick = () => act(async () => { await api('/api/assist/context', {}, {raw: true}); refreshAssist(); }, 'Searching for market context (takes a minute)');
$('asProvider').onchange = async () => { asTouched = true; $('asModel').value = ''; fillModels(await loadAssistModels($('asProvider').value)); };
$('asModel').addEventListener('change', () => fillModels(asModels[$('asProvider').value] || []));
$('asSave').onclick = () => act(async () => {
  const body = {provider: $('asProvider').value, model: $('asModel').value.trim(), mode: $('asMode').value,
    interval_hours: Number($('asInterval').value), bots: [...$('asBots').querySelectorAll('input:checked')].map(x => x.value),
    web: $('asWeb').checked, context: $('asCtx').checked, context_hours: Number($('asCtxHours').value)};
  if ($('asOrKey').value) body.openrouter_key = $('asOrKey').value;
  if ($('asZaiKey').value) body.zai_key = $('asZaiKey').value;
  if ($('asOrClear').checked) body.clear_openrouter_key = true;
  if ($('asZaiClear').checked) body.clear_zai_key = true;
  // a key added in this save makes its provider available: save the key first, then the choice
  if (body.openrouter_key || body.zai_key || body.clear_openrouter_key || body.clear_zai_key) {
    await api('/api/assist/settings', {openrouter_key: body.openrouter_key, zai_key: body.zai_key,
      clear_openrouter_key: body.clear_openrouter_key, clear_zai_key: body.clear_zai_key}, {raw: true});
    asModels = {};
  }
  await api('/api/assist/settings', {provider: body.provider, model: body.model, mode: body.mode, interval_hours: body.interval_hours, bots: body.bots,
    web: body.web, context: body.context, context_hours: body.context_hours}, {raw: true});
  ['asOrKey', 'asZaiKey'].forEach(id => $(id).value = '');
  ['asOrClear', 'asZaiClear'].forEach(id => $(id).checked = false);
  asTouched = false; refreshAssist();
}, 'AI assist saved');
$('asReview').onclick = () => act(async () => { await api('/api/assist/review', {}, {raw: true}); refreshAssist(); }, 'Review started (takes a minute)');

// ---------- users ----------
async function refreshUsers() {
  const rows = await api('/api/users', undefined, {raw: true});
  $('usrTbl').innerHTML = '<tr><th>User</th><th>Role</th><th>2FA</th><th>Status</th><th>Last sign-in</th><th></th></tr>' + rows.map(u => {
    const me = u.username === ME.username;
    return `<tr><td>${esc(u.username)}${me ? ' <span class="pill">you</span>' : ''}</td>
      <td>${me ? esc(u.role) : `<select class="btn" data-urole="${u.id}"><option ${u.role === 'admin' ? 'selected' : ''}>admin</option><option ${u.role === 'viewer' ? 'selected' : ''}>viewer</option></select>`}</td>
      <td>${u.totp_enabled ? '<span class="pill win">on</span>' : '<span class="pill">not set up</span>'}</td>
      <td>${u.disabled ? '<span class="pill loss">disabled</span>' : 'active'}</td><td>${u.last_login ? dt(u.last_login) : 'never'}</td>
      <td class="row">${me ? '' : `<button class="btn" data-ureset="${u.id}" data-name="${esc(u.username)}">Reset password</button>
        ${u.totp_enabled ? `<button class="btn" data-u2fa="${u.id}" data-name="${esc(u.username)}">Reset 2FA</button>` : ''}
        <button class="btn" data-udis="${u.id}" data-v="${u.disabled ? 0 : 1}">${u.disabled ? 'Enable' : 'Disable'}</button>
        <button class="btn danger" data-udel="${u.id}" data-name="${esc(u.username)}">Delete</button>`}</td></tr>`;
  }).join('');
}
$('usrTbl').onchange = (e) => { const id = e.target.dataset.urole; if (id) act(() => api(`/api/users/${id}`, {role: e.target.value}, {raw: true}), 'Role changed'); };
$('usrTbl').onclick = (e) => {
  const t = e.target, d = t.dataset;
  if (d.ureset) { const pw = prompt(`New temporary password for ${d.name} (10+ characters):`); if (pw) act(() => api(`/api/users/${d.ureset}`, {password: pw}, {raw: true}), 'Password reset — they are signed out'); }
  if (d.u2fa && confirm(`Reset 2FA for ${d.name}? They set it up again at their next sign-in.`)) act(() => api(`/api/users/${d.u2fa}`, {reset_2fa: true}, {raw: true}), '2FA reset');
  if (d.udis) act(() => api(`/api/users/${d.udis}`, {disabled: d.v === '1'}, {raw: true}), d.v === '1' ? 'User disabled' : 'User enabled');
  if (d.udel && confirm(`Delete ${d.name}? This can't be undone (their audit history is kept).`)) act(() => api(`/api/users/${d.udel}/delete`, {}, {raw: true}), 'User deleted');
};
$('nuAdd').onclick = () => act(async () => {
  await api('/api/users', {username: $('nuName').value.trim(), password: $('nuPw').value, role: $('nuRole').value}, {raw: true});
  $('nuName').value = $('nuPw').value = '';
}, 'User added — they set up 2FA at first sign-in');

// ---------- audit ----------
let auRows = [];
async function refreshAudit(more) {
  const q = new URLSearchParams({limit: 200});
  if ($('auBot').value) q.set('bot', $('auBot').value);
  if ($('auUser').value.trim()) q.set('user_name', $('auUser').value.trim());
  if (more && auRows.length) q.set('before', auRows[auRows.length - 1].id);
  const rows = await api('/api/audit?' + q, undefined, {raw: true});
  auRows = more ? auRows.concat(rows) : rows;
  $('auMore').hidden = rows.length < 200;
  $('auTbl').innerHTML = '<tr><th>When</th><th>User</th><th>From</th><th>Bot</th><th>Action</th><th>Result</th><th>Details</th></tr>' + (auRows.map(a =>
    `<tr><td>${dt(a.ts)}</td><td>${esc(a.user)} <span class="muted small">${esc(a.role || '')}</span></td><td class="mono small">${esc(a.ip)}</td><td>${esc(BOTS[a.bot] || a.bot)}</td>
     <td class="mono small">${esc(a.action)}</td><td>${a.status === 'ok' ? '<span class="pill win">ok</span>' : `<span class="pill loss">${esc(a.status)}</span>`}</td>
     <td class="mono tiny wrap">${a.details ? esc(JSON.stringify(a.details)).slice(0, 300) : ''}</td></tr>`).join('') || '<tr><td colspan="7" class="muted">Nothing yet</td></tr>');
}
$('auGo').onclick = () => refreshAudit(false); $('auMore').onclick = () => refreshAudit(true);

// ---------- loop ----------
let viewBusy = false;
async function refreshView() {
  if (viewBusy) return; viewBusy = true;
  try {
    if (VIEW === 'overview') await refreshOverview();
    else if (VIEW === 'alerts') await refreshAlerts();
    else if (VIEW === 'system') await refreshSystem();
    else if (VIEW === 'users') await refreshUsers();
    else if (VIEW === 'audit' && !auRows.length) await refreshAudit(false);
  } catch (e) { if (e.message !== 'logged out') toast(e.message, true); }
  viewBusy = false;
}
async function tick() {
  if (VIEW === 'bot') await refresh(); else await refreshView();
}
async function dotsLoop() {  // keep the nav's status dots fresh whatever page is open
  if (VIEW !== 'overview') try { dots(await api('/api/hub/overview', undefined, {raw: true})); } catch (e) {}
  setTimeout(dotsLoop, 60000);
}
(async function start() {
  try { await loadMe(); } catch (e) { return; }
  if (gateShown) await new Promise(res => { gateDone = res; });  // nothing loads until 2FA is set up
  notifyState();
  let v = location.hash.slice(1);
  if (!v) try { v = localStorage.getItem('hub.view') || ''; } catch (e) {}
  const ok = ['overview', 'hub', 'cptb', 'pcbp', 'alerts'].concat(isAdmin() ? ['system', 'users', 'audit'] : []);
  showView(ok.includes(v) ? v : 'overview');
  pollAlerts(); setInterval(pollAlerts, 15000);
  setTimeout(dotsLoop, 60000);
  (async function loop() {
    await tick();
    const fast = VIEW === 'bot' && $('botStatus').classList.contains('busy');
    setTimeout(loop, fast ? 3000 : VIEW === 'audit' || VIEW === 'users' ? 30000 : 10000);
  })();
})();
