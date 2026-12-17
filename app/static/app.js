// ---------- helpers ----------
const $ = (id) => document.getElementById(id);
const BASE = document.querySelector('meta[name="base-path"]')?.content || '';  // e.g. "/cptb" behind the hub
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const usd = (v, d = 2) => v == null ? '—' : (v < 0 ? '-$' : '$') + Math.abs(v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
const pct = (v, d = 1) => v == null ? '—' : (v * 100).toFixed(d) + '%';
const px = (v) => v == null ? '—' : v >= 100 ? v.toLocaleString(undefined, {maximumFractionDigits: 2}) : v.toPrecision(5);
const cls = (v) => v > 0 ? 'pos' : v < 0 ? 'neg' : '';
const ago = (ts) => { if (!ts) return '—'; const s = Date.now() / 1000 - ts; if (s < 0) return 'in ' + dur(-s); return dur(s) + ' ago'; };
const dur = (s) => s < 90 ? Math.round(s) + 's' : s < 5400 ? Math.round(s / 60) + 'm' : s < 172800 ? (s / 3600).toFixed(1) + 'h' : (s / 86400).toFixed(1) + 'd';
const dt = (ts) => ts ? new Date(ts * 1000).toLocaleString([], {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'}) : '—';

// The bot workspace (Overview…Logs tabs) is shared by the Predictions Bot and CPTB: same code, same API.
// WS = 'hub' calls this server's /api/x; WS = 'cptb' or 'pcbp' goes through the hub's connector /api/bot/<bot>/x.
let WS = 'hub', GEN = 0;  // GEN changes on every workspace switch: late answers for the old bot are dropped
const GLOBAL_API = ['/api/me', '/api/alerts', '/api/hub/', '/api/users', '/api/audit', '/api/backups', '/api/logout',
  '/api/password', '/api/bot/'];
async function api(path, body, {raw = false} = {}) {
  const ws = !raw && !GLOBAL_API.some(g => path.startsWith(g)), gen = GEN;
  if (ws && WS !== 'hub') path = '/api/bot/' + WS + '/' + path.slice(5);
  const opt = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'dashboard'}, body: JSON.stringify(body)};
  let r = await fetch(BASE + path, opt).catch(() => null);
  // a proxy hiccup (Cloudflare/Traefik 502-504, or the connection dropping) on a read: try once more before showing it
  if (body === undefined && (!r || ([502, 503, 504].includes(r.status) && !(r.headers.get('content-type') || '').includes('json')))) {
    await new Promise(res => setTimeout(res, 1500));
    r = await fetch(BASE + path, opt).catch(() => null);
  }
  if (!r) { const e = new Error('No connection to the server (network or proxy)'); e.status = 0; throw e; }
  if (r.status === 401) { location.href = BASE + '/login'; throw new Error('logged out'); }
  const txt = await r.text().catch(() => '');
  let j = {}; try { j = txt ? JSON.parse(txt) : {}; } catch { j = {}; }
  if (ws && gen !== GEN) throw new Error('stale');
  if (r.status === 403 && j.detail === '2FA_SETUP_REQUIRED') { if (window.show2faGate) show2faGate(); throw new Error('Set up 2FA first'); }
  if (!r.ok) {
    const why = typeof j.detail === 'string' ? j.detail : j.detail ? JSON.stringify(j.detail) : '';
    const e = new Error(why || `HTTP ${r.status}${r.statusText ? ' ' + r.statusText : ''}${txt && !txt.startsWith('{') ? ': ' + txt.replace(/<[^>]+>/g, ' ').trim().slice(0, 160) : ''}`);
    e.status = r.status; throw e;
  }
  return j;
}
function toast(msg, err) { const t = $('toast'); t.textContent = msg; t.className = 'show' + (err ? ' err' : ''); clearTimeout(t._h); t._h = setTimeout(() => t.className = '', 3500); }
async function act(fn, ok) { try { await fn(); if (ok) toast(ok); refresh(); } catch (e) { toast(e.message, true); } }

// ---------- tabs ----------
let currentTab = 'overview';
$('nav').onclick = (e) => {
  const b = e.target.closest('button'); if (!b) return;
  document.querySelectorAll('nav button').forEach(x => x.classList.toggle('active', x === b));
  document.querySelectorAll('.tab').forEach(x => x.classList.toggle('active', x.id === 'tab-' + b.dataset.tab));
  currentTab = b.dataset.tab; refresh();
};

// ---------- charts ----------
Chart.defaults.color = '#8590a2'; Chart.defaults.borderColor = '#222a37'; Chart.defaults.font.family = 'Inter, system-ui, sans-serif';
const eqChart = new Chart($('eqChart'), {type: 'line', data: {labels: [], datasets: [{data: [], borderColor: '#4cc2ff', backgroundColor: 'rgba(76,194,255,.08)', fill: true, pointRadius: 0, tension: .25, borderWidth: 2}]},
  options: {maintainAspectRatio: false, animation: false, plugins: {legend: {display: false}, tooltip: {callbacks: {label: (c) => usd(c.parsed.y)}}},
    scales: {x: {ticks: {maxTicksLimit: 6}}, y: {ticks: {callback: (v) => usd(v, 0)}}}}});
const calChart = new Chart($('calChart'), {type: 'scatter', data: {datasets: [
    {label: 'Perfect', data: [{x: .3, y: .3}, {x: .8, y: .8}], showLine: true, borderColor: '#344055', pointRadius: 0, borderDash: [4, 4]},
    {label: 'Actual', data: [], backgroundColor: '#2fd18b', pointRadius: 5}]},
  options: {maintainAspectRatio: false, animation: false, plugins: {legend: {display: false}, tooltip: {callbacks: {label: (c) => `predicted ${pct(c.parsed.x)} → actual ${pct(c.parsed.y)} (n=${c.raw.n ?? ''})`}}},
    scales: {x: {min: .25, max: .85, title: {display: true, text: 'Predicted probability'}, ticks: {callback: (v) => pct(v, 0)}},
             y: {min: 0, max: 1, title: {display: true, text: 'Actual win rate'}, ticks: {callback: (v) => pct(v, 0)}}}}});

// ---------- neural network learning charts ----------
// validated categorical steps for the dark surface (dataviz palette, dark column)
const C = {train: '#338ced', val: '#e76624', auc: '#00a888', neural: '#9887ef', gbm: '#d28e05', blend: '#e24d8b'};
const bestEpochLine = {  // dashed marker at the epoch whose weights the network kept
  id: 'bestEpoch',
  afterDatasetsDraw(chart, _a, opts) {
    if (!opts || !opts.epoch) return;
    const x = chart.scales.x.getPixelForValue(opts.epoch), {top, bottom} = chart.chartArea, ctx = chart.ctx;
    ctx.save(); ctx.strokeStyle = '#8590a2'; ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke();
    ctx.setLineDash([]); ctx.fillStyle = '#8590a2'; ctx.font = '11px Inter, system-ui, sans-serif';
    ctx.fillText('kept: epoch ' + opts.epoch, Math.min(x + 4, chart.chartArea.right - 80), top + 12); ctx.restore();
  }
};
const lineDs = (label, color) => ({label, data: [], borderColor: color, backgroundColor: color, borderWidth: 2, pointRadius: 0,
  pointHoverRadius: 4, pointHitRadius: 10, tension: 0.2});
const epochOpts = (yfmt) => ({maintainAspectRatio: false, animation: false, parsing: false,
  interaction: {mode: 'index', intersect: false},
  plugins: {legend: {display: false}, tooltip: {callbacks: {title: (it) => 'Epoch ' + it[0].parsed.x, label: (c) => `${c.dataset.label}: ${yfmt(c.parsed.y)}`}}, bestEpoch: {}},
  scales: {x: {type: 'linear', title: {display: true, text: 'Epoch'}, ticks: {precision: 0}}, y: {ticks: {callback: yfmt}}}});
const nnLossChart = new Chart($('nnLossChart'), {type: 'line', data: {datasets: [lineDs('Training loss', C.train), lineDs('Validation loss', C.val)]},
  options: (() => { const o = epochOpts(v => (+v).toFixed(3)); o.plugins.legend = {display: true, position: 'top', align: 'end', labels: {boxWidth: 12, boxHeight: 2}}; return o; })(), plugins: [bestEpochLine]});
const nnAucChart = new Chart($('nnAucChart'), {type: 'line', data: {datasets: [lineDs('Validation AUC', C.auc)]}, options: epochOpts(v => (+v).toFixed(3)), plugins: [bestEpochLine]});
const histChart = new Chart($('histChart'), {type: 'line', data: {datasets: [
    Object.assign(lineDs('Neural network', C.neural), {pointRadius: 4}), Object.assign(lineDs('Gradient-boosted trees', C.gbm), {pointRadius: 4}),
    Object.assign(lineDs('Blend (used for trading)', C.blend), {pointRadius: 4})]},
  options: {maintainAspectRatio: false, animation: false, parsing: false, interaction: {mode: 'index', intersect: false},
    plugins: {legend: {display: true, position: 'top', align: 'end', labels: {boxWidth: 12, boxHeight: 2}},
      tooltip: {callbacks: {title: (it) => 'Model v' + it[0].parsed.x, label: (c) => `${c.dataset.label}: ${c.parsed.y.toFixed(3)}`}}},
    scales: {x: {type: 'linear', title: {display: true, text: 'Model version'}, ticks: {precision: 0, callback: v => 'v' + v}},
             y: {suggestedMin: 0.5, ticks: {callback: v => (+v).toFixed(3)}}}}});

function renderNN(s) {
  const m = s.model, live = m.training && (m.meta?.nn_curve || []).length;
  const curve = live ? m.meta.nn_curve : (m.metrics?.nn_curve || []);
  const best = live ? null : m.metrics?.nn_best_epoch;
  const pts = (k) => curve.filter(r => r[k] != null).map(r => ({x: r.epoch, y: r[k]}));
  nnLossChart.data.datasets[0].data = pts('train_loss'); nnLossChart.data.datasets[1].data = pts('val_loss');
  nnAucChart.data.datasets[0].data = pts('val_auc');
  [nnLossChart, nnAucChart].forEach(c => { c.options.plugins.bestEpoch = {epoch: best}; c.update(); });
  const mt = s.settings.model_type;
  if (!curve.length) {
    $('nnCaption').textContent = mt === 'gbm' ? 'Model is set to gbm — no neural network in use' : 'Curve appears during the next training run';
    $('nnSummary').textContent = '';
    return;
  }
  const last = curve[curve.length - 1], bestRow = curve.find(r => r.epoch === best) || last;
  $('nnCaption').innerHTML = live ? `<span class="pill">training live · epoch ${last.epoch}</span>` : `model v${m.version} · ${mt}`;
  const comp = m.metrics?.components_auc || {};
  $('nnSummary').textContent = live ? `Epoch ${last.epoch}: training loss ${last.train_loss.toFixed(4)}, validation loss ${last.val_loss?.toFixed(4)}, validation AUC ${last.val_auc?.toFixed(3)}. Stops when validation loss hasn't improved for 20 epochs.`
    : `Trained ${curve.length} epochs and kept epoch ${best} (lowest validation loss ${bestRow.val_loss?.toFixed(4)}, AUC ${bestRow.val_auc?.toFixed(3)}). ` +
      `When training loss keeps falling but validation loss rises, the network is memorising — that's where it stops. ` +
      (comp.neural != null ? `On unseen recent data: neural ${comp.neural.toFixed(3)}` + (comp.gbm != null ? ` · trees ${comp.gbm.toFixed(3)}` : '') + (comp.blend != null ? ` · blend ${comp.blend.toFixed(3)} (${Math.round(m.metrics.blend_w_nn * 100)}% neural)` : '') + '.' : '');
}

// ---------- settings form schema ----------
const FIELDS = [
  ['symbols', 'Coins (comma separated)', 'text', 'Must be tradable on Alpaca — see the list below'],
  ['model_type', 'Model', ['ensemble', 'neural', 'gbm'], 'ensemble = neural network + gradient-boosted trees, blend learned from data'],
  ['timeframe', 'Timeframe', ['1h', '4h'], 'Candle size the model trades on'],
  ['advisor_mode', 'Learn from CPTB & PCBP', ['auto', 'always', 'off'], 'auto = use their opinions only while they help on unseen data (re-tested every training run)'],
  ['learn_from_teacher_trades', 'Learn from the teachers\' real trades', 'bool', 'CPTB\'s and PCBP\'s closed trades on their own Alpaca accounts become training examples'],
  ['use_cptb', 'Read CPTB', 'bool', 'Its predictions, track record and current model (read-only)'],
  ['use_pcbp', 'Read PCBP', 'bool', 'Its predictions and models (read-only)'],
  ['advisor_lookback', 'Track record window (predictions)', 'number', 'Graded predictions used to judge how each bot is doing lately'],
  ['horizon_hours', 'Prediction horizon', 'horizon', 'How far ahead it predicts — also the longest it holds a trade. See the horizon check below'],
  ['entry_threshold', 'Entry confidence', 'number', 'Min calibrated probability to buy'],
  ['auto_threshold', 'Auto-tune entry confidence', 'bool', 'Learns the best threshold from its graded predictions'],
  ['exit_threshold', 'Exit if confidence drops below', 'number', ''],
  ['max_position_pct', 'Max position size (fraction of Alpaca equity)', 'number', 'Scaled down when less confident'],
  ['max_open_positions', 'Max open positions', 'number', 'Bot-managed positions at once (1–20)'],
  ['stop_atr_mult', 'Stop loss (× ATR)', 'number', ''],
  ['tp_atr_mult', 'Take profit (× ATR)', 'number', ''],
  ['trailing_stop', 'Trailing stop', 'bool', 'Stop follows price up'],
  ['max_daily_loss_pct', 'Daily loss kill switch (fraction)', 'number', 'vs Alpaca equity at previous close. 0.05 = -5%'],
  ['use_meta_filter', 'Learn from own trades (meta filter)', 'bool', 'Vetoes setups that keep losing'],
  ['lock_trading_until_proven', 'No trading until predictions prove accurate', 'bool', 'No buying at all, paper or live, until the checks below pass'],
  ['trade_learning_gate', 'Predictions first, then trade data', 'bool', 'Trades only teach once graded predictions prove good (thresholds below)'],
  ['trade_learning_min_graded', 'Graded predictions before trade data', 'number', ''],
  ['trade_learning_min_auc', 'Skill needed before trade data (AUC)', 'number', '0.5 = coin flip; on unseen data'],
  ['max_data_age_hours', 'Check: max data age (hours)', 'number', 'Newest Alpaca candle older than this → abstain'],
  ['max_gap_hours', 'Check: max missing hours (of last 48)', 'number', ''],
  ['bad_tick_sigma', 'Check: suspect-candle size (× typical move)', 'number', ''],
  ['max_quote_deviation', 'Check: max quote vs candle gap', 'number', '0.03 = 3%; also blocks orders when the price ran away'],
  ['ood_max_features', 'Check: out-of-range features to abstain', 'number', 'Market unlike anything in training'],
  ['max_model_disagreement', 'Check: max network vs trees gap', 'number', '0.25 = 25 points of probability'],
  ['overconfidence_pause_live', 'Pause live entries when overconfident', 'bool', 'Recent results far below stated confidence → pause until a retrained model passes'],
  ['min_trades_for_meta', 'Trades before meta filter kicks in', 'number', ''],
  ['retrain_hours', 'Retrain every (hours)', 'number', ''],
  ['auto_pick_coins', 'Auto-pick coins weekly', 'bool', 'Re-runs the coin picker and switches to the top coins'],
  ['auto_pick_count', 'Coins to auto-pick', 'number', ''],
  ['auto_delete_retired', 'Auto-delete old models', 'bool', 'After each training run, remove retired models beyond the number below'],
  ['keep_retired_models', 'Retired models to keep', 'number', 'Newest ones kept for rollback'],
  ['history_days', 'History to learn from (days)', 'number', '0 = every bar Alpaca has (recommended); newer data still counts more'],
  ['minute_history_days', '1-minute history (days)', 'number', '0 = everything Alpaca has. 1m, 5m and 15m candles are built from it for the multi-timeframe view'],
  ['recency_half_life_days', 'Recency half-life (days)', 'number', 'Newer data counts more'],
  ['min_edge', 'Min edge over costs (fraction)', 'number', 'Extra move needed to count as a win. 0.006 = 0.6%'],
];
let formBuilt = false, S = null;
const formFields = () => FIELDS.filter(([k]) => S && k in S);  // CPTB has no advisor settings
function buildForm(st) {
  $('setForm').innerHTML = formFields().map(([k, label, type, help]) => {
    let input;
    if (type === 'horizon') input = `<select id="f_${k}">${[1, 2, 4, 6, 8, 12, 24, 48, 72, 96, 120, 168].map(h =>
      `<option value="${h}">${h < 24 ? h + ' hours' : h % 24 ? h + ' hours' : (h / 24) + (h === 24 ? ' day' : ' days') + ` (${h}h)`}</option>`).join('')}</select>`;
    else if (type === 'bool') input = `<select id="f_${k}"><option value="true">On</option><option value="false">Off</option></select>`;
    else if (Array.isArray(type)) input = `<select id="f_${k}">${type.map(o => `<option>${o}</option>`).join('')}</select>`;
    else input = `<input id="f_${k}" type="${type === 'number' ? 'number' : 'text'}" step="any">`;
    return `<div class="field"><label>${esc(label)}</label>${input}${help ? `<small>${esc(help)}</small>` : ''}</div>`;
  }).join('');
  fillForm(st); formBuilt = true;
}
function fillForm(st) {
  for (const [k, , type] of formFields()) {
    const el = $('f_' + k); if (!el || document.activeElement === el) continue;
    el.value = k === 'symbols' ? st[k].join(', ') : String(st[k]);
  }
}
$('saveBtn').onclick = () => act(async () => {
  const body = {};
  for (const [k, , type] of formFields()) {
    const v = $('f_' + k).value;
    body[k] = k === 'symbols' ? v.split(',').map(s => s.trim()).filter(Boolean) : type === 'bool' ? v === 'true' : (type === 'number' || type === 'horizon') ? Number(v) : v;
    if (JSON.stringify(body[k]) === JSON.stringify(S[k])) delete body[k];
  }
  const r = await api('/api/settings', body);
  toast(Object.keys(r.changed).length ? 'Saved: ' + Object.keys(r.changed).join(', ') : 'Nothing changed');
});

// ---------- bot status strip + alerts ----------
let lastTrainTs = null, lastTradeTs = null;
function notify(title, body) { toast(`${title} — ${body}`); }  // desktop pop-ups come from the hub's alerts (hub.js)
function setStrip(kind, html) { $('botStatus').className = 'status-strip ' + kind; $('bsText').innerHTML = html; }
function noModelReason(s) {  // why there's no model yet, in plain words (status strip + Learning tab)
  const e = s.engine, m = s.model, b = e.backfill, ms = m.meta || {}, lr = ms.last_result;
  if (b && b.done < b.total) return `downloading price history from Alpaca (${b.done}/${b.total} coins), then it trains`;
  if (m.training) return `training the first model now (${esc(ms.train_stage || 'starting')})`;
  if (e.data_note) return `${esc(e.data_note)}; it trains as soon as that history is in`;
  if (lr && !lr.ok) return `the last training attempt didn't finish: ${esc(lr.msg)}`;
  return 'preparing the first training run';
}
function renderStatusStrip(s) {
  const e = s.engine, m = s.model, b = e.backfill, ms = m.meta || {};
  if (s.account && s.account.error) return setStrip('warn', `Alpaca account unavailable: ${esc(s.account.error)}`);
  if (b && b.done < b.total) {
    return setStrip('busy', `Downloading price history from Alpaca — ${b.done}/${b.total} coins (now ${esc(b.symbol)})
      <span class="progress"><i style="width:${(100 * b.done / b.total).toFixed(0)}%"></i></span>`);
  }
  if (m.training) {
    const el = ms.train_started ? dur(Date.now() / 1000 - ms.train_started) : '';
    return setStrip('busy', `Training model${ms.train_reason ? ' (' + esc(ms.train_reason) + ')' : ''} — ${esc(ms.train_stage || 'starting')} · ${el}`);
  }
  if (e.data_note && !m.version) return setStrip('warn', esc(e.data_note) + ' — will train as soon as history is in.');
  const lr = ms.last_result;
  if (!m.version) return setStrip(lr && !lr.ok ? 'warn' : 'busy', 'No model yet: ' + noModelReason(s));
  const res = lr && lr.ok ? (lr.promoted ? ` · last training ${ago(lr.ts)}: new model v${lr.version} promoted (${lr.seconds}s)`
                                         : ` · last training ${ago(lr.ts)}: challenger rejected, kept v${m.version}`)
            : lr && !lr.ok ? ` · last training ${ago(lr.ts)}: ${esc(lr.msg)}` : '';
  const locked = e.trading_locked && S.lock_trading_until_proven !== false;
  const trading = S.kill_switch ? 'kill switch ON' : !S.trading_enabled ? 'trading paused'
    : locked ? 'trading locked until predictions prove accurate (Learning tab)' : 'trading ON';
  const mins = Object.values(e.minutes || {}), mDone = mins.length && mins.every(c => c.done);
  const mtxt = !mins.length || mDone ? '' : ` · downloading 1-minute history ${Math.round(mins.reduce((t, c) => t + (c.pct || 0), 0) / mins.length)}%`;
  setStrip(lr && !lr.ok ? 'warn' : 'ready', `Ready — model v${m.version} · ${trading} · next candle ${ago(e.next_bar_close)}${mtxt}${res}`);
}
function checkAlerts(s) {
  const lr = (s.model.meta || {}).last_result;
  if (lr && lastTrainTs !== null && lr.ts > lastTrainTs) {
    notify('Training finished', lr.ok ? (lr.promoted ? `Model v${lr.version} is now live (${lr.seconds}s)` : 'New model was worse — kept the current one') : lr.msg);
  }
  if (lr) lastTrainTs = Math.max(lastTrainTs ?? 0, lr.ts); else if (lastTrainTs === null) lastTrainTs = 0;
}
// ---------- coin picker ----------
let coinsLoaded = 0, coinResults = [];
async function refreshCoins(force) {
  const r = await api('/api/coins');
  const st = r.state;
  $('coinScan').disabled = st.running;
  if (st.running) {
    $('coinTbl').innerHTML = `<tr><td class="muted">Scanning ${st.done}/${st.total}${st.symbol ? ' — ' + esc(st.symbol) : ''}… (downloads about a year of candles per coin the first time)</td></tr>`;
    $('botStatus').classList.add('busy');
    return;
  }
  if (!force && Date.now() - coinsLoaded < 30000 && coinResults.length === r.results.length) return;
  coinsLoaded = Date.now(); coinResults = r.results;
  if (!r.results.length) { $('coinTbl').innerHTML = '<tr><td class="muted">No scan yet — click "Scan all Alpaca coins".</td></tr>'; return; }
  const sp = (x) => x == null ? '—' : pct(x * 2, 2);
  $('coinTbl').innerHTML = `<tr><th>#</th><th>Coin</th><th>History</th><th>Spread (round trip)</th><th>Traded/day</th><th>Costs eat</th><th>Model picks: avg net</th><th>Win</th><th>Signals</th><th>Skill (AUC)</th><th>Verdict</th><th></th></tr>` + r.results.map(x =>
    `<tr style="${x.eligible ? '' : 'opacity:.6'}"><td class="num">${x.rank ?? ''}</td><td>${esc(x.symbol)}${x.in_use ? ' <span class="pill">in use</span>' : ''}</td>
     <td class="num">${x.history_days != null ? x.history_days + 'd' : '—'}</td><td class="num">${sp(x.half_spread)}</td>
     <td class="num">${x.usd_per_day != null ? usd(x.usd_per_day, 0) : '—'}</td><td class="num">${x.cost_share != null ? pct(Math.min(x.cost_share, 9.99), 0) : '—'}</td>
     <td class="num ${cls(x.signal_avg_net)}">${x.signal_avg_net != null ? pct(x.signal_avg_net, 2) : '—'}</td><td class="num">${x.signal_win_rate != null ? pct(x.signal_win_rate, 0) : '—'}</td>
     <td class="num">${x.signals ?? '—'}</td><td class="num">${x.auc != null ? x.auc.toFixed(3) : '—'}</td>
     <td style="white-space:normal;min-width:200px">${x.eligible ? '<span class="pill win">recommended</span> ' : ''}<span class="muted" style="font-size:12px">${esc(x.reason || '')}${x.skill_source ? ' · ' + esc(x.skill_source) : ''}</span></td>
     <td>${x.in_use ? `<button class="btn" data-coinrm="${esc(x.symbol)}">Remove</button>` : `<button class="btn" data-coinadd="${esc(x.symbol)}">Add</button>`}</td></tr>`).join('');
  $('coinNote').textContent = `Last scan ${ago(r.last_scan)}: ${r.results.filter(x => x.eligible).length} of ${r.results.length} Alpaca coins recommended. ` +
    'Ranked by the net result of the model\'s own picks on data it never trained on, then by skill.';
}
$('coinScan').onclick = () => act(async () => { await api('/api/coins/scan', {}); refreshCoins(true); }, 'Coin scan started — this takes a few minutes');
$('coinUseTop').onclick = () => {
  const n = Math.max(2, parseInt($('pickN').value || '6', 10));
  const picks = coinResults.filter(x => x.eligible).slice(0, n).map(x => x.symbol);
  if (picks.length < 2) return toast('Fewer than 2 coins are recommended — keep your current list or scan again later', true);
  if (confirm(`Trade ${picks.join(', ')}? The model retrains for the new coins.`))
    act(async () => { await api('/api/settings', {symbols: picks}); coinsLoaded = 0; refreshCoins(true); }, 'Coins updated — retraining');
};
$('coinTbl').onclick = (e) => {
  const add = e.target.dataset.coinadd, rm = e.target.dataset.coinrm;
  if (!add && !rm) return;
  const next = add ? [...S.symbols, add] : S.symbols.filter(x => x !== rm);
  if (!next.length) return toast('Keep at least one coin', true);
  act(async () => { await api('/api/settings', {symbols: next}); coinsLoaded = 0; refreshCoins(true); }, add ? `${add} added — retraining` : `${rm} removed — retraining`);
};

// ---------- spending limits ----------
let limitsTouched = false;
function renderLimits(sp) {
  if (limitsTouched || currentTab !== 'settings') return;
  $('lim_total').value = S.max_total_invested_usd; $('lim_coin').value = S.max_per_coin_usd;
  $('lim_trade').value = S.max_per_trade_usd; $('lim_daily').value = S.max_daily_spend_usd;
  const over = S.coin_limits || {};
  $('coinLimTbl').innerHTML = '<tr><th>Coin</th><th>Invested now</th><th>Limit ($)</th><th>Room left</th></tr>' + Object.keys(sp.coin_limit).map(sym => {
    const lim = sp.coin_limit[sym], inv = sp.per_coin[sym] || 0;
    return `<tr><td>${esc(sym)}</td><td class="num">${usd(inv)}</td>
      <td><input data-climit="${esc(sym)}" type="number" min="0" step="any" value="${over[sym] ?? ''}" placeholder="default ${S.max_per_coin_usd || 'none'}"
        style="width:130px;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 8px"></td>
      <td class="num">${lim > 0 ? usd(Math.max(0, lim - inv)) : 'no limit'}</td></tr>`;
  }).join('');
  $('limNow').textContent = `Now: ${usd(sp.invested)} invested · ${usd(sp.spent_24h)} bought in the last 24h`;
}
['lim_total', 'lim_coin', 'lim_trade', 'lim_daily'].forEach(id => $(id).addEventListener('input', () => limitsTouched = true));
$('coinLimTbl').addEventListener('input', () => limitsTouched = true);
$('limSave').onclick = () => act(async () => {
  const coin_limits = {};
  document.querySelectorAll('[data-climit]').forEach(el => { if (el.value !== '') coin_limits[el.dataset.climit] = Number(el.value); });
  await api('/api/settings', {max_total_invested_usd: Number($('lim_total').value || 0), max_per_coin_usd: Number($('lim_coin').value || 0),
    max_per_trade_usd: Number($('lim_trade').value || 0), max_daily_spend_usd: Number($('lim_daily').value || 0), coin_limits});
  limitsTouched = false;
}, 'Spending limits saved');

// ---------- reality checks (hallucination control) ----------
// ---------- advisors (CPTB + PCBP) ----------
const advChart = new Chart($('advChart'), {type: 'line', data: {datasets: [
    Object.assign(lineDs('With CPTB + PCBP', C.auc), {pointRadius: 4}), Object.assign(lineDs('Without them', C.gbm), {pointRadius: 4})]},
  options: {maintainAspectRatio: false, animation: false, parsing: false, interaction: {mode: 'index', intersect: false},
    scales: {x: {type: 'linear', title: {display: true, text: 'model version'}, ticks: {precision: 0, stepSize: 1}},
             y: {title: {display: true, text: 'AUC on unseen data'}, ticks: {callback: v => (+v).toFixed(3)}}},
    plugins: {legend: {position: 'bottom'}, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y.toFixed(3)}`}}}}});
const examChart = new Chart($('examChart'), {type: 'line', data: {datasets: [
    Object.assign(lineDs('Master on its own', C.blend), {pointRadius: 4}), Object.assign(lineDs('Master with teachers', C.auc), {pointRadius: 4}),
    Object.assign(lineDs('CPTB alone', C.gbm), {pointRadius: 4, borderDash: [5, 4]}), Object.assign(lineDs('PCBP alone', C.neural), {pointRadius: 4, borderDash: [5, 4]})]},
  options: {maintainAspectRatio: false, animation: false, parsing: false, interaction: {mode: 'index', intersect: false},
    scales: {x: {type: 'linear', title: {display: true, text: 'model version'}, ticks: {precision: 0, stepSize: 1}},
             y: {ticks: {callback: v => (+v).toFixed(3)}}},
    plugins: {legend: {position: 'bottom'}, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y.toFixed(3)}`}}}}});
function renderMaster(a) {
  const ex = (a.exams || []).filter(e => !e.error), g = a.graduation || {};
  $('gradBadge').innerHTML = g.graduated ? '<span class="pill win">graduated: beats both teachers on its own</span>'
    : `<span class="pill">${g.streak || 0} of ${g.needed || 3} exams passed in a row</span>`;
  const asc = ex.slice().reverse(), pt = (f) => asc.filter(e => f(e) != null).map(e => ({x: e.version, y: f(e)}));
  examChart.data.datasets[0].data = pt(e => e.master_alone); examChart.data.datasets[1].data = pt(e => e.master_with_teachers);
  examChart.data.datasets[2].data = pt(e => e.teachers?.cptb?.teacher); examChart.data.datasets[3].data = pt(e => e.teachers?.pcbp?.teacher);
  examChart.update();
  const L = ex[0], f3 = (v) => v == null ? '—' : (+v).toFixed(3);
  $('examTbl').innerHTML = !L ? '<tr><td class="muted">The first exam runs at the next training run.</td></tr>'
    : `<tr><th>Latest exam (v${L.version})</th><th>Teacher alone</th><th>Master alone</th><th>Master + teachers</th><th></th></tr>` +
      ['cptb', 'pcbp'].map(k => { const t = L.teachers?.[k] || {};
        return `<tr><td>${k === 'cptb' ? 'CPTB' : 'PCBP'} hours <span class="muted small">(${t.rows || 0})</span></td><td class="num">${f3(t.teacher)}</td>
          <td class="num">${f3(t.master_alone)}</td><td class="num">${f3(t.master_with_teachers)}</td>
          <td>${t.master_beats_teacher == null ? `<span class="muted small">${esc(t.note || '')}</span>` : t.master_beats_teacher ? '<span class="pill win">master ahead</span>' : '<span class="pill loss">teacher ahead</span>'}</td></tr>`; }).join('') +
      `<tr><td>All unseen hours <span class="muted small">(${L.rows})</span></td><td></td><td class="num">${f3(L.master_alone)}</td><td class="num">${f3(L.master_with_teachers)}</td><td class="muted small">deployed model: ${f3(L.master)}</td></tr>`;
  $('examNote').textContent = g.rule ? `Graduation rule: ${g.rule}.` : '';
  const R = (a.results || {}).bots || {}, nm = {hub: 'Predictions Bot (master)', cptb: 'CPTB', pcbp: 'PCBP'};
  $('resTbl').innerHTML = '<tr><th>Bot</th><th>Closed trades</th><th>Win rate</th><th>Avg net per trade</th><th>Total P&amp;L</th><th>Avg hold</th></tr>' +
    ['hub', 'cptb', 'pcbp'].map(k => { const r = R[k] || {};
      return `<tr><td>${nm[k]}</td><td class="num">${r.n ?? 0}</td><td class="num">${r.n ? pct(r.win_rate) : '—'}</td>
        <td class="num ${cls(r.avg_net)}">${r.n ? pct(r.avg_net, 2) : '—'}</td><td class="num ${cls(r.total_pnl)}">${r.n ? usd(r.total_pnl) : '—'}</td>
        <td class="num">${r.n ? r.avg_hold_h + 'h' : '—'}</td></tr>`; }).join('');
  const tt = a.teacher_trades || {}, sb = a.samples_by_source || {};
  const n = (k) => (sb[k] || 0).toLocaleString();
  const tsum = (b) => (+(sb[`teacher_${b}_paper`] || 0) + +(sb[`teacher_${b}_live`] || 0)).toLocaleString();
  $('sampleNote').textContent = tt.waiting_for_predictions ? "The teachers' real trades start teaching once this bot's own predictions have proven good (Learning tab → Trade data in learning). Until then it learns from price history, its graded predictions and the teachers' opinions." : a.samples_by_source ? `Current model learned from ${n('candle')} candles, ${(+(sb.trade_paper || 0) + +(sb.trade_live || 0)).toLocaleString()} of its own trades, ` +
    `${tsum('cptb')} of CPTB's real trades (of ${tt.cptb_trades_seen ?? 0} closed) and ${tsum('pcbp')} of PCBP's (of ${tt.pcbp_trades_seen ?? 0}).` : '';
}
const yesNo = (ok, good, bad) => ok ? `<span class="pill win">${good}</span>` : `<span class="pill loss">${bad}</span>`;
async function refreshAdvisors() {
  const a = await api('/api/advisors');
  renderMaster(a);
  const v = a.value || {};
  const verdict = v.helps == null ? (v.note ? 'not enough data yet' : '—') : v.helps ? 'yes, they help' : 'not yet';
  const live = Object.values(a.coins).reduce((n, c) => n + c.live_signals, 0);
  $('advKpis').innerHTML = [
    ['CPTB', a.cptb.enabled ? (a.cptb.ok ? 'connected' : 'not readable') : 'off', a.cptb.ok ? `${(a.cptb.predictions || 0).toLocaleString()} predictions · model v${a.cptb.champion?.version ?? '—'}` : (a.cptb.error || 'turned off in Settings')],
    ['PCBP', a.pcbp.enabled ? (a.pcbp.ok ? 'connected' : 'not readable') : 'off', a.pcbp.ok ? `${(a.pcbp.predictions || 0).toLocaleString()} predictions · model v${a.pcbp.champion?.version ?? '—'}` : (a.pcbp.error || 'turned off in Settings')],
    ['Do they help?', verdict, v.covered_auc_with != null ? `AUC ${v.covered_auc_with.toFixed(3)} with vs ${v.covered_auc_without.toFixed(3)} without` : (v.note || 'trains once data is in')],
    ['Current model', v.used == null ? '—' : v.used ? 'uses them' : 'without them', `${v.mode ? `trained in ${v.mode} mode` : ''}${v.mode && v.mode !== a.mode ? ` (now ${a.mode})` : ''} · ${live.toLocaleString()} live signals recorded`],
  ].map(([t, b, d]) => `<div class="card kpi"><h3>${t}</h3><div class="v">${esc(b)}</div><div class="s">${esc(d)}</div></div>`).join('');
  const hist = (a.value_history || []).filter(h => h.covered_auc_with != null);
  advChart.data.datasets[0].data = hist.map(h => ({x: h.version, y: h.covered_auc_with}));
  advChart.data.datasets[1].data = hist.map(h => ({x: h.version, y: h.covered_auc_without}));
  advChart.update();
  $('advVerdict').innerHTML = hist.length ? `Rows learned from: ${(v.rows_with_cptb || 0).toLocaleString()} with a CPTB opinion, ${(v.rows_with_pcbp || 0).toLocaleString()} with PCBP's, ${(v.rows_with_ctx || 0).toLocaleString()} with live market context${v.context_auc_with != null ? ` (context alone: AUC ${v.context_auc_without} without, ${v.context_auc_with} with)` : ''}. Each opinion is a prediction the bot really made at the time, read from its database.`
    : esc(v.note || 'Appears after the first training run with advisor data.');
  const sym = (s) => esc(s);
  const says = (L, c, b) => L[`${b}_p`] == null ? `<span class="muted">${!c[`${b}_follows`] ? `not followed by ${b.toUpperCase()}` : c.latest ? 'no recent call' : 'from the next candle'}</span>`
    : `${pct(L[`${b}_p`], 0)} win <span class="muted">· ${(+L[`${b}_age_h`]).toFixed(1)}h old${L.sources?.[b] === `${b}_model` ? ' · asked its model' : ''}</span>`;
  $('advCoins').innerHTML = '<tr><th>Coin</th><th>CPTB says</th><th>PCBP says</th><th>Agree?</th><th>Recorded</th></tr>' + Object.entries(a.coins).map(([s, c]) => {
    const L = (c.latest && c.latest.v === 2) ? c.latest : {...(c.latest || {}), pcbp_p: null};
    const ag = L.agree > 0 ? '<span class="pill win">agree</span>' : L.agree < 0 ? '<span class="pill loss">disagree</span>' : '<span class="muted">—</span>';
    return `<tr><td>${sym(s)}</td><td>${says(L, c, 'cptb')}</td><td>${says(L, c, 'pcbp')}</td><td>${ag}</td><td class="muted">${L.ts ? dt(L.ts) : 'next candle'} · ${c.live_signals.toLocaleString()} saved</td></tr>`;
  }).join('');
  const teacherCard = (T, name) => { const ch = T.champion || {};
    return !T.enabled ? '<p class="muted">Turned off in Settings.</p>' : !T.ok
      ? `<p class="neg" style="font-size:13px">${esc(T.error || 'not readable')}</p><p class="muted" style="font-size:12px">Mount ${name}'s data volume read-only at <code>${esc(T.path)}</code> (see the deploy guide). This bot keeps working without it.</p>`
      : `<div class="kv"><span>Folder</span><b><code>${esc(T.path)}</code></b><span>Champion model</span><b>v${esc(ch.version)} · ${esc(ch.model_type || 'trees (older model)')} · ${esc(ch.timeframe)} candles, ${esc(ch.horizon)} ahead</b>
         <span>Its unseen-data AUC</span><b>${ch.holdout_auc ? (+ch.holdout_auc).toFixed(3) : '—'}</b><span>Predictions read</span><b>${(T.predictions || 0).toLocaleString()} (${(T.graded || 0).toLocaleString()} graded) · ${dt(T.first_prediction)} → ${dt(T.last_prediction)}</b>
         <span>Coins it follows</span><b>${esc((T.symbols || []).join(', '))}</b></div>${T.model_error ? `<p class="muted" style="font-size:12px">Couldn't use its model file (${esc(T.model_error)}); its database is used instead.</p>` : ''}`; };
  $('advCptb').innerHTML = teacherCard(a.cptb, 'CPTB');
  $('advPcbp').innerHTML = teacherCard(a.pcbp, 'PCBP');
}

async function refreshChecks() {
  const c = await api('/api/checks');
  const g = $('guardBanner');
  g.hidden = !c.guard_pause;
  if (c.guard_pause) g.innerHTML = 'Live entries are paused by the reality check: recent signals made money far less often than the bot said they would. It has recalibrated, raised the threshold and is retraining; entries resume when a retrained model passes the edge check. <button class="btn" id="guardResume" style="margin-left:8px">Resume now anyway</button>';
  const cf = c.confidence;
  $('checkKpis').innerHTML = [
    ['Confidence check', cf.n ? `${pct(cf.stated, 0)} said → ${pct(cf.actual, 0)} real` : '—', cf.n ? `last ${cf.n} signals${cf.overconfident ? ' · OVERCONFIDENT' : cf.n < 30 ? ' · needs 30 to judge' : ' · in line'}` : 'needs graded signals'],
    ['Abstentions', c.abstained, c.abstained_graded ? `${pct(c.abstained_would_have_won, 0)} of graded ones would have won` : 'none graded yet'],
    ['Out of range (48h)', c.ood_rate_48h == null ? '—' : pct(c.ood_rate_48h, 0), c.model_has_ranges ? 'of predictions' : 'retrain to enable this check'],
    ['Excluded from learning', `${c.excluded_predictions} / ${c.excluded_trades}`, 'predictions / trades'],
  ].map(([a, b, d]) => `<div class="card kpi"><h3>${a}</h3><div class="v">${b}</div><div class="s">${esc(d)}</div></div>`).join('');
  $('coinChecks').innerHTML = '<tr><th>Coin</th><th>Newest candle</th><th>Status</th><th>Out-of-range features</th><th>Network / trees</th><th></th></tr>' + c.coins.map(x =>
    `<tr><td>${esc(x.symbol)}</td><td>${x.age_hours == null ? '—' : x.age_hours + 'h ago'}</td>
     <td style="white-space:normal">${x.paused ? '<span class="pill">paused</span> ' : ''}${x.ok == null ? '<span class="muted">next candle</span>' : x.ok ? '<span class="pill win">passed</span>' : x.problems.map(p => `<div class="neg" style="font-size:12px">${esc(p)}</div>`).join('')}</td>
     <td class="muted" style="white-space:normal;font-size:12px">${esc((x.ood_features || []).join(', ')) || '—'}</td>
     <td class="num">${x.components ? `${pct(x.components.neural, 0)} / ${pct(x.components.gbm, 0)}` : '—'}</td>
     <td>${x.symbol === 'BTC/USD' && !S.symbols.includes('BTC/USD') ? '' : `<button class="btn" data-pause="${esc(x.symbol)}">${x.paused ? 'Resume' : 'Pause'}</button>`}</td></tr>`).join('');
  const sel = $('brSym'); if (!sel.options.length) sel.innerHTML = c.coins.map(x => `<option>${esc(x.symbol)}</option>`).join('');
  $('brTbl').innerHTML = c.bad_ranges.length ? '<tr><th>Coin</th><th>From</th><th>To</th><th>Note</th><th></th></tr>' + c.bad_ranges.map(r =>
    `<tr><td>${esc(r.symbol)}</td><td>${dt(r.start)}</td><td>${dt(r.end)}</td><td class="muted" style="white-space:normal">${esc(r.note)}${r.refetched ? ' · re-downloaded' : ''}</td><td><button class="btn" data-brdel="${r.id}">Remove</button></td></tr>`).join('')
    : '<tr><td class="muted">No bad data marked</td></tr>';
  $('corrSummary').innerHTML = `<table><tr><td>Predictions excluded</td><td class="num">${c.excluded_predictions}</td></tr><tr><td>Trades excluded</td><td class="num">${c.excluded_trades}</td></tr>
    <tr><td>Bad data ranges</td><td class="num">${c.bad_ranges.length}</td></tr><tr><td>Paused coins</td><td>${esc((S.paused_symbols || []).join(', ') || 'none')}</td></tr></table>`;
  $('checkLog').innerHTML = '<tr><th>When</th><th>Coin</th><th>Check</th><th>What it saw</th><th>What it did</th></tr>' + (c.events.length ? c.events.map(e =>
    `<tr><td>${dt(e.ts)}</td><td>${esc(e.symbol || '—')}</td><td>${esc(e.kind)}</td><td class="muted" style="white-space:normal">${esc(e.detail)}</td><td>${esc(e.action)}</td></tr>`).join('')
    : '<tr><td colspan="5" class="muted">No checks have fired</td></tr>');
}
document.addEventListener('click', (e) => {
  const t = e.target;
  if (t.id === 'guardResume' && confirm('Resume live entries before a retrained model has proven itself?')) act(() => api('/api/guard/resume', {}), 'Live entries resumed');
  if (t.dataset.pflag) {
    const ex = t.dataset.ex === '1', note = ex ? prompt('Why exclude this prediction from learning? (optional)') : '';
    if (note !== null) act(() => api(`/api/predictions/${t.dataset.pflag}/flag`, {excluded: ex, note}), ex ? 'Prediction excluded from learning' : 'Prediction back in learning');
  }
  if (t.dataset.tflag) {
    const ex = t.dataset.ex === '1', note = ex ? prompt('Why exclude this trade from learning? (optional)') : '';
    if (note !== null) act(() => api(`/api/trades/${t.dataset.tflag}/flag`, {excluded: ex, note}), ex ? 'Trade excluded from learning' : 'Trade back in learning');
  }
  if (t.dataset.pause) {
    const cur = S.paused_symbols || [], sym = t.dataset.pause;
    const next = cur.includes(sym) ? cur.filter(x => x !== sym) : [...cur, sym];
    act(() => api('/api/settings', {paused_symbols: next}), cur.includes(sym) ? `${sym} resumed` : `${sym} paused`);
  }
  if (t.dataset.brdel && confirm('Remove this bad-data mark? Its candles and predictions are learned from again.')) act(() => api(`/api/badranges/${t.dataset.brdel}/delete`, {}), 'Bad-data mark removed');
});
$('brAdd').onclick = () => {
  const start = $('brStart').value, end = $('brEnd').value;
  if (!start || !end) return toast('Pick a from and to time', true);
  const toTs = (v) => Math.floor(new Date(v).getTime() / 1000);
  act(async () => {
    const r = await api('/api/badranges', {symbol: $('brSym').value, start: toTs(start), end: toTs(end), note: $('brNote').value, refetch: $('brRefetch').checked});
    toast(`Marked. ${r.refetch || ''} · ${r.excluded_predictions} predictions excluded`);
  });
};
$('corrRetrain').onclick = () => act(() => api('/api/retrain', {}), 'Retraining with your corrections');

// ---------- horizon check ----------
let horizonLoaded = 0;
async function refreshHorizons(force) {
  if (!force && Date.now() - horizonLoaded < 600000) return;
  horizonLoaded = Date.now();
  $('horizonTbl').innerHTML = '<tr><td class="muted">Working it out from your Alpaca price history…</td></tr>';
  try {
    const r = await api('/api/horizons');
    if (!r.rows.length) { horizonLoaded = 0; $('horizonTbl').innerHTML = '<tr><td class="muted">Needs price history first — try again after the download finishes.</td></tr>'; return; }
    if (r.coins < r.coins_total) horizonLoaded = 0;  // some coins still downloading: re-check next visit
    $('horizonNote').textContent = `Last ${r.days} days of your Alpaca data on ${r.timeframe} candles (${r.coins} of ${r.coins_total} coins have enough history). Round-trip cost (fees + spread, from Alpaca) is ${pct(r.rows[0].cost, 2)}. ` +
      `Recommended: the shortest horizon where costs eat at most a quarter of a typical move.`;
    $('horizonTbl').innerHTML = '<tr><th>Horizon</th><th>Typical move</th><th>Costs eat</th><th>Random entry wins</th><th>Random entry avg net</th><th></th></tr>' + r.rows.map(x => {
      const lab = x.hours < 24 || x.hours % 24 ? x.hours + 'h' : (x.hours / 24) + (x.hours === 24 ? ' day' : ' days');
      const tags = (x.hours === r.recommended ? ' <span class="pill win">recommended</span>' : '') + (x.hours === r.current ? ' <span class="pill">current</span>' : '');
      return `<tr><td>${lab}${tags}</td><td class="num">${pct(x.median_move, 2)}</td><td class="num">${x.cost_share == null ? '—' : pct(Math.min(x.cost_share, 9.99), 0)}</td>
        <td class="num">${pct(x.random_win_rate)}</td><td class="num ${cls(x.random_avg_net)}">${pct(x.random_avg_net, 2)}</td>
        <td>${x.hours === r.current ? '' : `<button class="btn" data-horizon="${x.hours}">Use</button>`}</td></tr>`;
    }).join('');
  } catch (e) { $('horizonTbl').innerHTML = `<tr><td class="neg">${esc(e.message)}</td></tr>`; }
}
$('horizonTbl').onclick = (e) => {
  const h = e.target.dataset.horizon;
  if (h && confirm(`Switch the prediction horizon to ${h} hours? The model retrains for it.`))
    act(async () => { await api('/api/settings', {horizon_hours: Number(h)}); horizonLoaded = 0; refreshHorizons(true); }, `Horizon set to ${h}h — retraining`);
};
$('horizonRefresh').onclick = () => refreshHorizons(true);

// ---------- render ----------
async function refreshStatus() {
  const s = await api('/api/status'); S = s.settings;
  const live = S.mode === 'live';
  $('modeBadge').textContent = live ? 'LIVE' : 'PAPER'; $('modeBadge').className = 'badge ' + (live ? 'live' : 'paper');
  $('killBadge').hidden = !S.kill_switch;
  $('engDot').classList.toggle('on', s.engine.running && !s.engine.last_error);
  $('tradeBtn').textContent = S.trading_enabled ? 'Pause trading' : 'Start trading';
  $('tradeBtn').className = 'btn ' + (S.trading_enabled ? '' : 'go');
  $('modeNow').textContent = S.mode.toUpperCase();
  $('liveInfo').textContent = s.data_source === 'synthetic' ? 'Demo mode: trades go to a local simulator, not Alpaca.'
    : `Alpaca keys in .env — paper: ${s.keys.paper ? 'yes' : 'MISSING'} · live: ${s.keys.live ? 'yes' : 'not set (needed only to go live)'}.`;
  if (!formBuilt) buildForm(S); else if (currentTab !== 'settings') fillForm(S);

  const A = s.account || {};
  if (A.error) {
    ['kEquity', 'kCash'].forEach(id => $(id).textContent = '—');
    $('kEquityS').textContent = 'Alpaca account unavailable'; $('acctLine').textContent = '⚠ ' + A.error;
  } else {
    const day = A.last_equity ? A.equity - A.last_equity : null;
    $('kEquity').textContent = usd(A.equity);
    $('kEquityS').innerHTML = day == null ? 'Alpaca equity' : `<span class="${cls(day)}">${usd(day)} (${pct(day / A.last_equity, 2)})</span> since prev close`;
    $('kCash').textContent = usd(A.buying_power); $('kCashS').textContent = `crypto buying power · cash ${usd(A.cash)}`;
    $('acctLine').textContent = `Alpaca ${A.env === 'sim' ? 'simulator' : A.env + ' account ' + (A.account || '')} · ${A.status}` +
      ` · crypto ${A.crypto_status ?? '—'} · fee tier ${A.crypto_tier ?? '—'} (taker ${pct(A.taker_fee, 2)}, maker ${pct(A.maker_fee, 2)})` +
      ` · measured half-spread ${pct(S.slippage, 3)}`;
  }
  const openPnl = s.positions.reduce((a, p) => a + (p.unrealized_pl || 0), 0);
  const managed = s.positions.filter(p => p.managed).length;
  $('kOpen').textContent = usd(openPnl); $('kOpen').className = 'v ' + cls(openPnl);
  $('kOpenS').textContent = s.positions.length ? `${s.positions.length} Alpaca positions · ${managed}/${S.max_open_positions} bot` : 'flat';
  const sp = s.spending;
  if (sp) {
    $('kSpend').textContent = sp.max_total > 0 ? `${usd(sp.invested, 0)} / ${usd(sp.max_total, 0)}` : usd(sp.invested, 0);
    $('kSpendS').textContent = `invested${sp.max_total > 0 ? ' of limit' : ''} · ${usd(sp.spent_24h, 0)}${sp.max_daily > 0 ? ' / ' + usd(sp.max_daily, 0) : ''} bought today`;
    renderLimits(sp);
  }
  const e = s.engine;
  $('engInfo').textContent = `${e.running ? 'Engine ' + e.phase : 'Engine stopped'} · tick ${ago(e.last_tick)} · next bar ${ago(e.next_bar_close)}` +
    ` · data: ${s.data_source}${e.last_error ? ' · ERROR: ' + e.last_error : ''}`;

  const thr = S.entry_threshold;
  const sig = Object.entries(e.latest || {}).sort((a, b) => b[1].prob - a[1].prob);
  $('sigTbl').innerHTML = '<tr><th>Coin</th><th>Price</th><th>Up prob.</th><th></th></tr>' + (sig.length ? sig.map(([k, v]) =>
    `<tr><td>${esc(k)}</td><td class="num">${px(v.price)}</td><td class="num"><span class="bar"><i style="width:${(v.prob * 100).toFixed(0)}%;background:${v.prob >= thr ? 'var(--green)' : 'var(--accent)'}"></i></span> ${pct(v.prob)}</td>
     <td>${v.abstain ? `<span class="pill loss" title="${esc(v.abstain)}">ABSTAIN</span>` : `<span class="pill ${v.prob >= thr ? 'buy' : 'hold'}">${v.prob >= thr ? 'BUY' : 'WAIT'}</span>`}</td></tr>`).join('')
    : `<tr><td colspan="4" class="muted">${s.model.version ? 'Waiting for the next candle close…' : 'Training first model…'}</td></tr>`) +
    `<tr><td colspan="4" class="muted" style="border:0">Entry threshold ${pct(thr)}${S.auto_threshold ? ' (auto)' : ''}</td></tr>`;

  $('posTbl').innerHTML = '<tr><th>Coin</th><th>Owner</th><th>Qty</th><th>Avg entry</th><th>Now</th><th>Value</th><th>Unrealized P&amp;L</th><th>Stop</th><th>Target</th><th>Exit due</th><th>Conf.</th><th></th></tr>' +
    (s.positions.length ? s.positions.map(p => `<tr><td>${esc(p.symbol)}</td><td>${p.managed ? '<span class="pill buy">bot</span>' : '<span class="pill">you</span>'}</td>
      <td class="num">${(+p.qty).toPrecision(6)}</td><td class="num">${px(p.avg_entry_price)}</td><td class="num">${px(p.price)}</td><td class="num">${usd(p.market_value)}</td>
      <td class="num ${cls(p.unrealized_pl)}">${p.unrealized_pl == null ? '—' : `${usd(p.unrealized_pl)} (${pct(p.unrealized_plpc, 2)})`}</td>
      <td class="num">${p.stop != null && p.stop < 1e17 ? px(p.stop) : p.stop ? 'exiting' : '—'}</td><td class="num">${px(p.take_profit)}</td><td>${p.managed ? ago(p.exit_due_ts) : '—'}</td>
      <td class="num">${p.prob != null ? pct(p.prob) : '—'}${p.meta_prob != null ? ' / ' + pct(p.meta_prob) : ''}</td>
      <td>${p.managed ? `<button class="btn" data-close="${p.id}">Close</button>` : ''}</td></tr>`).join('')
      : '<tr><td colspan="12" class="muted">No open positions on Alpaca</td></tr>');
  $('costInfo').textContent = `From Alpaca: fee per side ${pct(S.fee_rate, 2)} (your account's crypto fee tier, taker) · slippage ${pct(S.slippage, 3)} (median half bid/ask spread from live quotes). The model's "win" label requires beating ${pct(2 * (S.fee_rate + S.slippage) + S.min_edge, 2)} round trip.`;
  if (s.engine.tradable) $('tradableHint').textContent = 'Tradable on Alpaca: ' + s.engine.tradable.join(', ');

  const m = s.model, h = m.metrics?.holdout;
  const after = '<span class="muted">after the first training</span>';
  $('loops').innerHTML = `
    ${m.version ? '' : `<div class="note" style="margin:0 0 10px">No model yet: ${noModelReason(s)}. These fill in once it has trained.</div>`}
    <table class="kvt">
      <tr><td>Market model</td><td>${m.version ? 'v' + m.version : after} ${m.training ? '<span class="pill">training…</span>' : ''}</td></tr>
      <tr><td>Holdout AUC</td><td class="num">${h ? h.auc.toFixed(3) : after}</td></tr>
      <tr><td>Holdout sim trades</td><td class="num">${h ? `${h.trades_at_threshold} · avg net ${pct(h.avg_net_ret_at_threshold, 2)}` : after}</td></tr>
      <tr><td>Edge check (gates live trading)</td><td>${m.edge_ok ? '<span class="pill win">passed</span>' : m.version ? '<span class="pill loss">no proven edge — live trading blocked</span>' : '<span class="pill">not checked yet — live trading blocked</span>'}</td></tr>
      <tr><td>Last trained</td><td>${m.last_train_ts ? ago(m.last_train_ts) : 'never'}</td></tr>
      <tr><td>Next retrain</td><td>${m.last_train_ts ? ago(m.last_train_ts + S.retrain_hours * 3600) : 'as soon as history is in'}</td></tr>
      <tr><td>Calibration from live record</td><td>${m.calibrated ? '<span class="pill win">active</span>' : '<span class="pill">needs ~60 graded predictions</span>'}</td></tr>
      <tr><td>Entry threshold</td><td class="num">${pct(thr)} ${S.auto_threshold ? '(self-tuning)' : '(manual)'}</td></tr>
      <tr><td>Alpaca trades learned from</td><td class="num">${(() => { const t = (m.meta || {}).trades_by_mode || {}; return Object.keys(t).length ? Object.entries(t).map(([k, v]) => `${k} ${v}`).join(' · ') + ' (live counts 2×)' : 'none yet'; })()}</td></tr>
      <tr><td>Training examples</td><td class="num">${m.metrics?.candle_samples != null ? `${m.metrics.candle_samples.toLocaleString()} from price history · ${m.metrics.trade_samples} from own trades` : after}</td></tr>
      <tr><td>Grading</td><td>realistic trade: ${S.horizon_hours}h max hold, fees + spread, stop ${S.stop_atr_mult}×ATR / target ${S.tp_atr_mult}×ATR${S.trailing_stop ? ', trailing' : ''}</td></tr>
      <tr><td>Real fill slippage (Alpaca)</td><td class="num">${s.engine.fill_slippage ? `${pct(s.engine.fill_slippage.median, 3)} median of ${s.engine.fill_slippage.n} fills → used in costs` : 'needs 10+ fills'}</td></tr>
      <tr><td>Trade data in learning</td><td>${(() => { const g = (m.meta || {}).trade_gate; if (!g) return after;
        if (!g.enabled) return '<span class="pill">gate off: trades count from the first one</span>';
        return g.ok ? '<span class="pill win">on: predictions proved good</span>' : '<span class="pill">waiting for predictions to prove good</span> <span class="muted small">' +
          g.checks.filter(c => !c.ok).map(c => esc(c.name + ': ' + c.detail)).join(' · ') + '</span>'; })()}</td></tr>
      <tr><td>Trade meta-model</td><td>${m.meta_active ? `<span class="pill win">active</span> ${m.meta.meta_trades} trades` : `<span class="pill">needs ${S.min_trades_for_meta} closed trades</span>`}</td></tr>
    </table>`;
  $('retrainBtn').disabled = m.training;

  const note = $('pwNote');
  if (s.data_source === 'synthetic') { note.hidden = false; note.textContent = 'DEMO MODE: running on synthetic prices (DATA_SOURCE=synthetic). Set DATA_SOURCE=alpaca in .env to paper trade on Alpaca with real prices.'; }
  else if (!s.keys.paper && !live) { note.hidden = false; note.textContent = 'Add ALPACA_PAPER_KEY and ALPACA_PAPER_SECRET to .env (free at alpaca.markets) and restart.'; }
  else if (live) { note.hidden = false; note.textContent = 'LIVE MODE — real orders on your Alpaca account.'; } else note.hidden = true;
  return s;
}

async function refreshPerf() {
  const p = await api('/api/performance?mode=' + (S?.mode || 'paper'));
  const t = p.trades, pr = p.predictions;
  $('kReal').textContent = t.n ? usd(t.total_pnl) : '—'; $('kReal').className = 'v ' + cls(t.total_pnl);
  $('kRealS').textContent = t.n ? `${t.n} trades · fees ${usd(t.fees)}` : 'no closed trades yet';
  $('kWin').textContent = t.n ? pct(t.win_rate) : '—'; $('kWinS').textContent = t.profit_factor ? `profit factor ${t.profit_factor.toFixed(2)}` : '';
  $('kHit').textContent = pr.signal_hit_rate != null ? pct(pr.signal_hit_rate) : '—';
  $('kHitS').textContent = pr.graded ? `${pr.signal_count} signals of ${pr.graded} graded` : 'nothing graded yet';
  return p;
}

// ---------- master model (Predictions Bot overview) ----------
const MC = {master: '#338ced', with: '#00a888', cptb: '#e76624', pcbp: '#9887ef', stated: '#d28e05', actual: '#00a888'};
const aucOpts = {maintainAspectRatio: false, animation: false, parsing: false, interaction: {mode: 'index', intersect: false},
  scales: {x: {type: 'linear', title: {display: true, text: 'model version'}, ticks: {precision: 0, stepSize: 1}},
           y: {title: {display: true, text: 'AUC on unseen data'}, ticks: {callback: v => (+v).toFixed(2)}}},
  plugins: {legend: {position: 'bottom'}, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y.toFixed(3)}`}}}};
const mExamChart = new Chart($('mExamChart'), {type: 'line', data: {datasets: [
    Object.assign(lineDs('Master on its own', MC.master), {pointRadius: 3}), Object.assign(lineDs('Master with teachers', MC.with), {pointRadius: 3}),
    Object.assign(lineDs('CPTB alone', MC.cptb), {pointRadius: 3, borderDash: [5, 4]}), Object.assign(lineDs('PCBP alone', MC.pcbp), {pointRadius: 3, borderDash: [5, 4]})]},
  options: aucOpts});
const mHonestChart = new Chart($('mHonestChart'), {type: 'line', data: {labels: [], datasets: [
    Object.assign(lineDs('What it said (avg probability)', MC.stated), {pointRadius: 2}), Object.assign(lineDs('What happened (win rate)', MC.actual), {pointRadius: 2})]},
  options: {maintainAspectRatio: false, animation: false, interaction: {mode: 'index', intersect: false},
    scales: {x: {ticks: {maxTicksLimit: 8}}, y: {suggestedMin: 0, suggestedMax: 1, ticks: {callback: v => pct(v, 0)}}},
    plugins: {legend: {position: 'bottom'}, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${pct(c.parsed.y)}`}}}}});
const mDailyChart = new Chart($('mDailyChart'), {type: 'bar', data: {labels: [], datasets: [
    {label: 'Trade signals', data: [], backgroundColor: MC.master, stack: 'n', borderRadius: 3},
    {label: 'Other predictions', data: [], backgroundColor: 'rgba(51,140,237,.35)', stack: 'n', borderRadius: 3}]},
  options: {maintainAspectRatio: false, animation: false, scales: {x: {stacked: true, ticks: {maxTicksLimit: 8}}, y: {stacked: true, ticks: {precision: 0}}},
    plugins: {legend: {position: 'bottom'}}}});
const dayLbl = (ts) => new Date(ts * 1000).toLocaleDateString([], {month: 'short', day: 'numeric'});
async function refreshMaster() {
  const box = $('masterBox');
  box.hidden = WS !== 'hub';
  if (box.hidden) return;
  const r = await api('/api/master');
  const m = r.model, g = r.graduation || {}, gate = r.gate || {}, ex = r.latest_exam || {}, f3 = v => v == null ? '—' : (+v).toFixed(3);
  $('mGrad').innerHTML = g.graduated ? '<span class="pill win">graduated: beats both teachers on its own</span>'
    : `<span class="pill">graduation: ${g.streak || 0} of ${g.needed || 3} exams won in a row</span>`;
  const sb = m.samples_by_source || {}, tot = Object.values(sb).reduce((a, b) => a + b, 0);
  const tch = (sb.teacher_cptb_paper || 0) + (sb.teacher_cptb_live || 0), own = (sb.trade_paper || 0) + (sb.trade_live || 0);
  const kp = [
    ['Model', m.version ? `v${m.version}` : (m.training ? 'training…' : 'none yet'), m.version ? `${esc(m.model_type || '')} · trained ${ago(m.last_train_ts)}` : 'first training not finished'],
    ['AUC on unseen data', f3(m.auc), m.auc == null ? '0.5 = coin flip' : m.auc >= 0.55 ? 'real skill (0.5 = coin flip)' : 'not yet better than 0.55'],
    ['Network share of the blend', m.blend_weight == null ? '—' : pct(m.blend_weight, 0), m.components_auc ? `network ${f3(m.components_auc.neural)} · trees ${f3(m.components_auc.gbm)}` : 'neural network + trees'],
    ['Latest exam', ex.master_alone != null ? f3(ex.master_alone) : '—', ex.master_alone != null ? `with teachers ${f3(ex.master_with_teachers)} · CPTB ${f3(ex.teachers?.cptb?.teacher)} · PCBP ${f3(ex.teachers?.pcbp?.teacher)}` : 'runs at each training'],
    ['Learned from', tot ? tot.toLocaleString() : '—', tot ? `${(sb.candle || 0).toLocaleString()} candles · ${own} own trades · ${tch} CPTB trades` : 'examples in the current model'],
    ['Trading', gate.ok ? 'unlocked' : 'locked', gate.ok ? 'predictions proved accurate' : 'until predictions prove accurate'],
  ];
  $('mKpis').innerHTML = kp.map(([t, v, d]) => `<div class="card kpi"><h3>${t}</h3><div class="v">${v}</div><div class="s">${d}</div></div>`).join('');
  const V = r.versions || [], pt = f => V.filter(v => f(v) != null).map(v => ({x: v.version, y: f(v)}));
  mExamChart.data.datasets[0].data = pt(v => v.master_alone ?? v.auc); mExamChart.data.datasets[1].data = pt(v => v.master_with_teachers);
  mExamChart.data.datasets[2].data = pt(v => v.cptb); mExamChart.data.datasets[3].data = pt(v => v.pcbp);
  mExamChart.update();
  $('mExamNote').textContent = V.length ? '0.5 = coin flip. Each training run scores them all on the same recent hours none trained on (before the first exam, the master line is its own holdout AUC).'
    : 'Fills in after the first training run.';
  const D = r.daily || [];
  mHonestChart.data.labels = D.map(d => dayLbl(d.ts));
  mHonestChart.data.datasets[0].data = D.map(d => d.stated); mHonestChart.data.datasets[1].data = D.map(d => d.actual);
  mHonestChart.update();
  const n = D.reduce((a, d) => a + d.n, 0);
  $('mHonestNote').textContent = n ? `${n.toLocaleString()} graded predictions in the last 60 days. The closer the two lines, the more its confidence can be trusted.`
    : 'No graded predictions yet: each one is graded once its horizon has passed.';
  mDailyChart.data.labels = D.map(d => dayLbl(d.ts));
  mDailyChart.data.datasets[0].data = D.map(d => d.signals); mDailyChart.data.datasets[1].data = D.map(d => d.n - d.signals);
  mDailyChart.update();
  $('mGate').innerHTML = (gate.checks || []).map(c => {
    let w = c.ok ? 100 : 0;
    if (c.value != null && c.need) w = c.floor != null ? Math.max(0, Math.min(100, 100 * (c.value - c.floor) / (c.need - c.floor))) : Math.min(100, 100 * c.value / c.need);
    return `<div class="gate-row"><span><span class="light ${c.ok ? 'ok' : 'fail'}"></span>${esc(c.name)}</span><span class="muted small">${esc(c.detail)}</span>
      <span class="progress"><i style="width:${w.toFixed(0)}%;${c.ok ? 'background:var(--green)' : ''}"></i></span></div>`;
  }).join('') + `<p class="muted small" style="margin:8px 0 0">${gate.ok ? 'All passed: it may buy, and closed trades (its own and CPTB\'s) teach it.' : 'Until all three pass it buys nothing and trades don\'t teach it; it keeps predicting and learning from price history and its teachers.'}</p>`;
  const O = r.opinions || {};
  $('mOpin').innerHTML = '<tr><th>Coin</th><th>Master: trade wins</th><th>CPTB: trade wins</th><th>PCBP: trade wins</th><th>Agree?</th></tr>' +
    Object.entries(O).map(([k, o]) => { const t = o.teachers || {};
      const mp = o.master, cp = t.has_cptb ? t.cptb_p : null, pp = t.v === 2 && t.has_pcbp ? t.pcbp_p : null;
      const votes = [mp != null ? mp >= 0.5 : null, cp != null ? cp >= 0.5 : null, pp != null ? pp >= 0.5 : null].filter(v => v != null);
      const agree = votes.length < 2 ? '—' : votes.every(v => v === votes[0]) ? `<span class="pill win">all ${votes[0] ? 'up' : 'down'}</span>` : '<span class="pill">mixed</span>';
      return `<tr><td>${esc(k)}</td><td class="num">${o.abstain ? '<span class="pill loss" title="' + esc(o.abstain) + '">abstained</span>' : mp == null ? '—' : pct(mp)}</td>
        <td class="num">${cp == null ? '—' : pct(cp)}</td><td class="num">${pp == null ? '—' : pct(pp)}</td><td>${agree}</td></tr>`; }).join('');
}

async function refreshEquity() {
  const rows = await api('/api/equity?days=30');
  eqChart.data.labels = rows.map(r => dt(r.ts)); eqChart.data.datasets[0].data = rows.map(r => r.equity); eqChart.data.datasets[0].pointRadius = rows.length < 3 ? 3 : 0; eqChart.update();
}

async function refreshTrades() {
  const [rows, p, orders] = await Promise.all([api('/api/trades?limit=200&mode=' + S.mode), api('/api/performance?mode=' + S.mode), api('/api/alpaca/orders?limit=100').catch(() => [])]);
  $('ordTbl').innerHTML = '<tr><th>Submitted</th><th>Coin</th><th>Side</th><th>Status</th><th>Qty</th><th>Filled</th><th>Avg price</th><th>By</th></tr>' + (orders.length ? orders.map(o =>
    `<tr><td>${dt(Date.parse(o.submitted_at) / 1000)}</td><td>${esc(o.symbol)}</td><td>${esc(o.side)}</td><td>${esc(o.status)}</td><td class="num">${esc(o.qty ?? o.notional ?? '')}</td>
     <td class="num">${esc(o.filled_qty)}</td><td class="num">${o.filled_avg_price ? px(+o.filled_avg_price) : '—'}</td><td>${o.by_bot ? 'bot' : 'you'}</td></tr>`).join('')
    : '<tr><td colspan="8" class="muted">No orders on this Alpaca account yet</td></tr>');
  const t = p.trades;
  $('tradeKpis').innerHTML = [['Trades', t.n ?? 0], ['Total P&L', usd(t.total_pnl)], ['Win rate', pct(t.win_rate)], ['Avg win', usd(t.avg_win)], ['Avg loss', usd(t.avg_loss)], ['Fees paid', usd(t.fees)]]
    .map(([a, b]) => `<div class="card kpi"><h3>${a}</h3><div class="v">${b}</div></div>`).join('');
  $('tradeTbl').innerHTML = '<tr><th>Closed</th><th>Coin</th><th>Entry</th><th>Exit</th><th>P&amp;L</th><th>Reason</th><th>Conf.</th><th>Held</th><th>Learning</th></tr>' + (rows.length ? rows.map(r =>
    `<tr style="${r.excluded ? 'opacity:.55' : ''}"><td>${dt(r.exit_ts)}</td><td>${esc(r.symbol)}</td><td class="num">${px(r.entry_price)}</td><td class="num">${px(r.exit_price)}</td>
     <td class="num ${cls(r.pnl)}">${usd(r.pnl)} (${pct(r.pnl_pct, 2)})</td><td>${esc(r.reason)}</td><td class="num">${pct(r.prob)}</td><td>${dur(r.exit_ts - r.entry_ts)}</td>
     <td><button class="btn" data-tflag="${r.id}" data-ex="${r.excluded ? 0 : 1}" title="${esc(r.note || '')}">${r.excluded ? 'Include' : 'Exclude'}</button></td></tr>`).join('')
    : '<tr><td colspan="9" class="muted">No trades yet</td></tr>');
  $('symTbl').innerHTML = '<tr><th>Coin</th><th>Trades</th><th>Win</th><th>P&amp;L</th></tr>' + Object.entries(t.by_symbol || {}).map(([k, v]) =>
    `<tr><td>${esc(k)}</td><td class="num">${v.n}</td><td class="num">${pct(v.wins / v.n)}</td><td class="num ${cls(v.pnl)}">${usd(v.pnl)}</td></tr>`).join('');
  $('reasonTbl').innerHTML = '<tr><th>Reason</th><th>Trades</th><th>P&amp;L</th></tr>' + Object.entries(t.by_reason || {}).map(([k, v]) =>
    `<tr><td>${esc(k)}</td><td class="num">${v.n}</td><td class="num ${cls(v.pnl)}">${usd(v.pnl)}</td></tr>`).join('');
}

async function refreshPreds() {
  const [rows, p] = await Promise.all([api('/api/predictions?limit=200'), api('/api/performance')]);
  const pr = p.predictions;
  $('predKpis').innerHTML = [['Graded', pr.graded], ['Signal win rate (net)', pct(pr.signal_hit_rate)], ['Avg net result of signals', pct(pr.signal_avg_move, 2)],
    ['Win rate when ≥50% sure', pct(pr.direction_accuracy)], ['Win rate of every prediction', pct(pr.base_rate)], ['Brier score', pr.brier?.toFixed(3) ?? '—']]
    .map(([a, b]) => `<div class="card kpi"><h3>${a}</h3><div class="v">${b ?? '—'}</div></div>`).join('');
  $('predTbl').innerHTML = '<tr><th>Made</th><th>Coin</th><th>Price</th><th>Up prob.</th><th>Model</th><th>Graded as a trade</th><th>Net result</th><th>Exit</th><th>Raw move</th><th>Checks</th><th></th></tr>' + rows.map(r =>
    `<tr style="${r.excluded ? 'opacity:.55' : ''}"><td>${dt(r.ts)}</td><td>${esc(r.symbol)}</td><td class="num">${px(r.price)}</td><td class="num">${pct(r.prob)}</td><td>v${r.model_version ?? '?'}</td>
     <td>${r.resolved ? (r.outcome == null ? '<span class="pill">no data</span>' : r.outcome ? '<span class="pill win">profit after costs</span>' : '<span class="pill loss">loss after costs</span>') : `<span class="pill">grades ${ago(r.resolve_ts)}</span>`}</td>
     <td class="num ${cls(r.net_return)}">${r.net_return == null ? '' : pct(r.net_return, 2)}</td><td class="muted">${esc(r.exit_reason || '')}</td>
     <td class="num muted">${r.fwd_return == null ? '' : pct(r.fwd_return, 2)}</td>
     <td>${r.abstain_reason ? `<span class="pill loss" title="${esc(r.abstain_reason)}">abstained</span>` : '<span class="pill win">passed</span>'}${r.excluded ? ` <span class="pill" title="${esc(r.note || '')}">excluded</span>` : ''}</td>
     <td><button class="btn" data-pflag="${r.id}" data-ex="${r.excluded ? 0 : 1}">${r.excluded ? 'Unflag' : 'Flag'}</button></td></tr>`).join('');
}

async function refreshLearning() {
  const [mres, p] = await Promise.all([api('/api/models'), api('/api/performance')]);
  const models = mres.models;
  const stored = models.filter(m => m.status !== 'champion' && (m.file_exists || m.status === 'rejected')).length;
  $('modelDisk').textContent = `${mres.total} versions · ${(mres.disk_bytes / 1e6).toFixed(1)} MB of model files on disk · ${stored} retired/rejected can be removed`;
  calChart.data.datasets[1].data = (p.predictions.calibration || []).map(b => ({x: b.predicted, y: b.actual, n: b.n})); calChart.update();
  const hist = models.slice().reverse().filter(m => m.metrics?.holdout);
  const series = (k) => hist.filter(m => (m.metrics.components_auc || {})[k] != null).map(m => ({x: m.id, y: m.metrics.components_auc[k]}));
  histChart.data.datasets[0].data = series('neural'); histChart.data.datasets[1].data = series('gbm');
  histChart.data.datasets[2].data = hist.map(m => ({x: m.id, y: (m.metrics.components_auc || {}).blend ?? m.metrics.holdout.auc}));
  histChart.update();
  const mb = (b) => b ? (b / 1e6).toFixed(1) + ' MB' : '—';
  $('modelTbl').innerHTML = '<tr><th>Ver</th><th>When</th><th>Status</th><th>Type</th><th>Rows</th><th>AUC</th><th>Sim trades</th><th>Avg net</th><th>Size</th><th>Decision</th><th></th></tr>' + models.map(m => {
    const h = m.metrics?.holdout || {};
    const fits = m.timeframe === S.timeframe && m.horizon === S.horizon_bars;
    const actions = m.status === 'champion' ? '<span class="muted">live</span>'
      : `${m.file_exists ? `<button class="btn" data-activate="${m.id}" ${fits ? '' : `disabled title="Trained for ${m.timeframe} / ${m.horizon} bars — current settings differ"`}>Use</button> ` : ''}<button class="btn danger" data-delete="${m.id}">Delete</button>`;
    return `<tr><td>v${m.id}</td><td>${dt(m.created_at)}</td><td><span class="pill ${m.status === 'champion' ? 'win' : m.status === 'rejected' ? 'loss' : ''}">${m.status}</span></td>
      <td>${esc(m.model_type)}</td><td class="num">${(m.n_samples || 0).toLocaleString()}</td><td class="num">${h.auc?.toFixed(3) ?? '—'}</td><td class="num">${h.trades_at_threshold ?? '—'}</td>
      <td class="num ${cls(h.avg_net_ret_at_threshold)}">${pct(h.avg_net_ret_at_threshold, 2)}</td><td class="num">${mb(m.size_bytes)}</td>
      <td class="muted" style="white-space:normal;min-width:200px">${esc(m.notes)}</td><td style="white-space:nowrap">${actions}</td></tr>`;
  }).join('');
}

$('modelTbl').onclick = (e) => {
  const del = e.target.dataset.delete, use = e.target.dataset.activate;
  if (del && confirm(`Delete model v${del}? Its file is removed from disk; this can't be undone.`))
    act(async () => { const r = await api(`/api/models/${del}/delete`, {}); toast(`Deleted v${del} (${(r.freed_bytes / 1e6).toFixed(1)} MB freed)`); });
  if (use && confirm(`Make model v${use} the live model? The current one becomes retired (you can switch back).`))
    act(() => api(`/api/models/${use}/activate`, {}), `Model v${use} is now live`);
};
$('pruneBtn').onclick = () => {
  const keep = Math.max(0, parseInt($('pruneKeep').value || '0', 10));
  if (!confirm(keep ? `Delete all retired/rejected models except the newest ${keep}?` : 'Delete ALL retired and rejected models? The live model is kept.')) return;
  act(async () => { const r = await api('/api/models/cleanup', {keep}); toast(`Removed ${r.deleted} model(s)${r.orphans ? ` + ${r.orphans} orphaned file(s)` : ''}, ${(r.freed_bytes / 1e6).toFixed(1)} MB freed`); });
};

async function refreshLogs() {
  const rows = await api('/api/events?limit=300' + ($('logLevel').value ? '&level=' + $('logLevel').value : ''));
  $('log').innerHTML = rows.map(r => `<div class="${esc(r.level)}">${dt(r.ts)}  ${esc(r.message)}</div>`).join('');
}

let busy = false;
async function refresh() {
  if (typeof VIEW !== 'undefined' && VIEW !== 'bot') return refreshView();
  if (busy) return; busy = true;
  try {
    const st = await refreshStatus();
    renderStatusStrip(st); checkAlerts(st);
    const jobs = [refreshPerf()];
    if (currentTab === 'overview') { jobs.push(refreshEquity()); jobs.push(refreshMaster()); }
    if (currentTab === 'trades') jobs.push(refreshTrades());
    if (currentTab === 'predictions') jobs.push(refreshPreds());
    if (currentTab === 'learning') { renderNN(st); jobs.push(refreshLearning()); }
    if (currentTab === 'logs') jobs.push(refreshLogs());
    if (currentTab === 'settings') { jobs.push(refreshHorizons()); jobs.push(refreshCoins()); }
    if (currentTab === 'checks') jobs.push(refreshChecks());
    if (currentTab === 'advisors') jobs.push(refreshAdvisors());
    await Promise.all(jobs);
    if (window.wsUp) wsUp(true);
  } catch (e) {
    if (e.message !== 'logged out' && e.message !== 'stale') { console.error(e); if (window.wsUp && (e.status === 502 || e.status === 503)) wsUp(false, e.message); }
  }
  busy = false;
}

// ---------- actions ----------
$('tradeBtn').onclick = () => act(() => api('/api/trading', {enabled: !S.trading_enabled}), S?.trading_enabled ? 'Trading paused' : 'Trading started');
$('killBtn').onclick = () => S.kill_switch ? act(() => api('/api/kill', {on: false}), 'Kill switch reset') : $('killModal').classList.add('open');
$('killCancel').onclick = () => $('killModal').classList.remove('open');
$('killOnly').onclick = () => { $('killModal').classList.remove('open'); act(() => api('/api/kill', {on: true}), 'Kill switch ON'); };
$('killClose').onclick = () => { $('killModal').classList.remove('open'); act(() => api('/api/kill', {on: true, close_all: true}), 'Kill switch ON, positions closed'); };
$('closeAllBtn').onclick = () => confirm('Sell every open position now?') && act(() => api('/api/close_all', {}), 'All positions closed');
$('posTbl').onclick = (e) => { const id = e.target.dataset.close; if (id && confirm('Close this position?')) act(() => api(`/api/positions/${id}/close`, {}), 'Position closed'); };
$('retrainBtn').onclick = () => act(() => api('/api/retrain', {}), 'Retraining started — takes a minute');
$('toPaperBtn').onclick = () => act(() => api('/api/mode', {mode: 'paper'}), 'Paper mode');
$('toLiveBtn').onclick = () => { $('liveErr').textContent = ''; $('liveWho').textContent = WS === 'hub' ? 'The Predictions Bot' : WS.toUpperCase(); $('liveModal').classList.add('open'); };
$('liveCancel').onclick = () => $('liveModal').classList.remove('open');
$('liveGo').onclick = async () => {
  try { await api('/api/mode', {mode: 'live', password: $('livePw').value, code: $('liveCode').value.replace(/\s/g, ''), confirm: $('liveConfirm').value});
    $('liveModal').classList.remove('open'); $('livePw').value = $('liveConfirm').value = $('liveCode').value = ''; toast('LIVE mode — trading is paused until you start it'); refresh(); }
  catch (e) { $('liveErr').textContent = e.message; }
};
const liveOut = (lines, bad) => { $('liveResult').innerHTML = lines.map(l => `<div class="${bad ? 'error' : ''}">${esc(l)}</div>`).join(''); };
async function testAccount(env) {
  liveOut([`Checking Alpaca ${env} account…`]);
  try {
    const r = await api('/api/account/test', {env});
    liveOut([`${env.toUpperCase()} account ${r.account || ''} · status ${r.status} · crypto ${r.crypto_status ?? '—'}`,
      `Equity ${usd(r.equity)} · crypto buying power ${usd(r.buying_power)} · ${r.positions} crypto positions`,
      `Fee tier ${r.crypto_tier ?? '—'}: taker ${pct(r.taker_fee, 2)} · maker ${pct(r.maker_fee, 2)}`,
      ...(r.problems.length ? r.problems.map(p => '⚠ ' + p) : ['✓ Ready to trade crypto'])], !r.ok);
  } catch (e) { liveOut([e.message], true); }
}
$('testPaperBtn').onclick = () => testAccount('paper');
$('selfTestBtn').onclick = async () => {
  $('selfTestBtn').disabled = true;
  liveOut(['Running paper trade test on Alpaca — buys ~$15 of BTC and sells it back…']);
  try {
    const r = await api('/api/alpaca/selftest', {});
    $('liveResult').innerHTML = r.steps.map(x => `<div class="${x.ok ? '' : 'error'}">${x.ok ? '✓' : '✗'} ${esc(x.step)} — ${esc(x.detail)} <span class="muted">(${x.ms} ms)</span></div>`).join('') +
      `<div class="${r.ok ? 'trade' : 'error'}" style="margin-top:6px">${r.ok ? 'Alpaca trading works end to end.' : 'Trade test failed — see the step above.'}</div>`;
  } catch (e) { liveOut([e.message], true); }
  $('selfTestBtn').disabled = false;
};
$('testLiveBtn').onclick = () => testAccount('live');
$('logRefresh').onclick = refreshLogs; $('logLevel').onchange = refreshLogs;

// reset everything that belongs to one bot when switching between the Predictions Bot and CPTB
function resetWorkspace() {
  GEN++; busy = false;
  $('masterBox').hidden = true;  // the master-model section belongs to the Predictions Bot only
  formBuilt = false; S = null; coinsLoaded = 0; coinResults = []; horizonLoaded = 0; limitsTouched = false; lastTrainTs = null;
  $('setForm').innerHTML = ''; $('brSym').innerHTML = '';
  ['sigTbl', 'posTbl', 'tradeTbl', 'symTbl', 'reasonTbl', 'ordTbl', 'predTbl', 'modelTbl', 'coinTbl', 'coinLimTbl', 'horizonTbl',
   'coinChecks', 'brTbl', 'checkLog', 'tradeKpis', 'predKpis', 'checkKpis', 'loops', 'log'].forEach(id => { const el = $(id); if (el) el.innerHTML = ''; });
  for (const c of [eqChart, calChart, nnLossChart, nnAucChart, histChart, examChart]) {
    c.data.labels = []; c.data.datasets.forEach((d, i) => { if (!(c === calChart && i === 0)) d.data = []; }); c.update();
  }
  ['kEquity', 'kCash', 'kOpen', 'kReal', 'kWin', 'kSpend', 'kHit'].forEach(id => $(id).textContent = '—');
  setStrip('', 'Connecting…');
}
