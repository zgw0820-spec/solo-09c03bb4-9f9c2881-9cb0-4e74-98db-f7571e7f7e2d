'use strict';

/* ============================================================
 * PoE 换电源演练台 —— 前端交互（原生 JS，无外部依赖）
 * 所有业务判定以服务端 /api 为准；前端只做即时预估与状态渲染。
 * ============================================================ */

const $ = (sel) => document.querySelector(sel);

const STATUS_META = {
  powered:   { label: '供电中',           cls: 'st-powered' },
  shutting:  { label: '断电延迟中',        cls: 'st-shutting' },
  off:       { label: '已确认断电',        cls: 'st-off' },
  error:     { label: '断电失败·仍供电',   cls: 'st-error' },
  restoring: { label: '恢复供电中',        cls: 'st-restoring' },
};

const PHASE_META = {
  idle:          { badge: ['空闲 · 待方案', 'badge-idle'],  icon: '🧭', title: '待命' },
  resetting:     { badge: ['重置中',         'badge-warn'],  icon: '🧹', title: '正在取消在途作业并恢复全部端口供电…' },
  executing:     { badge: ['断电执行中',     'badge-run'],   icon: '⚡', title: '正在按协商功率逐口断电…' },
  ready_remove:  { badge: ['可以拆卸电源',   'badge-ok'],    icon: '✅', title: '所选端口全部确认断电 —— 可以拆卸 PSU1' },
  rolling_back:  { badge: ['失败回滚中',     'badge-err'],   icon: '⚠️', title: '断电失败，正在整体回滚恢复…' },
  restored:      { badge: ['已恢复 · 可重试', 'badge-warn'], icon: '↩️', title: '回滚完成，全部端口已恢复供电' },
};

const SCENARIOS = {
  success:   { budget: 75, ids: ['Gi1/0/3'],                                    fault: '',        mode: 'timeout',  dmin: 0.3, dmax: 1.0, rd: 0.5, run: true },
  overbudget:{ budget: 40, ids: ['Gi1/0/6', 'Gi1/0/7', 'Gi1/0/8', 'Gi1/0/9', 'Gi1/0/10'], fault: '', mode: 'timeout', run: false },
  critical:  { budget: 90, ids: ['Gi1/0/1'],                                     fault: '',        mode: 'timeout', run: false },
  fault:     { budget: 75, ids: ['Gi1/0/3', 'Gi1/0/4', 'Gi1/0/5'],             fault: 'Gi1/0/5', mode: 'timeout', dmin: 0.25, dmax: 0.9, rd: 0.4, run: true },
};

let snap = null;
let built = false;
const selected = new Set(['Gi1/0/3']); // 默认勾选建议方案：大厅球机（18W）
let lastReport = null;
let approvedSig = null;
let logClearMark = 0;

/* ---------------- 工具 ---------------- */

function fmtW(v) {
  const n = Number(v) || 0;
  return n.toFixed(2);
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON 响应 */ }
  if (!res.ok) {
    const err = new Error(`HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function currentForm() {
  const budget = parseFloat($('#budgetInput').value);
  return {
    budget_w: Number.isFinite(budget) ? budget : 0,
    port_ids: [...selected],
    delay_min: parseFloat($('#delayMin').value) || 0,
    delay_max: parseFloat($('#delayMax').value) || 0,
    restore_delay: parseFloat($('#restoreDelay').value) || 0,
    fault_port_id: $('#faultPort').value || null,
    fault_mode: $('#faultMode').value,
  };
}

function signature() {
  const f = currentForm();
  return JSON.stringify([
    f.budget_w, [...f.port_ids].sort(),
    f.delay_min, f.delay_max, f.restore_delay,
    f.fault_port_id, f.fault_mode,
  ]);
}

function invalidateApproval() {
  approvedSig = null;
  updateExecuteButton();
}

/* ---------------- 首次构建端口 UI ---------------- */

function buildPortUI(ports) {
  const list = $('#portList');
  const grid = $('#statusGrid');
  const faultSelect = $('#faultPort');

  for (const p of ports) {
    // 左：勾选行
    const row = document.createElement('label');
    row.className = 'port-row' + (p.critical ? ' is-critical' : '');
    row.dataset.id = p.id;
    row.innerHTML = `
      <input type="checkbox" data-id="${escapeHtml(p.id)}" ${selected.has(p.id) ? 'checked' : ''}
             aria-label="选择端口 ${escapeHtml(p.id)}">
      <span class="p-id">${escapeHtml(p.id)}</span>
      <span class="p-name">${escapeHtml(p.name)}<small>${escapeHtml(p.location)} · ${escapeHtml(p.device_type)} · 协商 ${fmtW(p.negotiated_w)}W / ${escapeHtml(p.poe_class)}</small></span>
      <span class="p-w">${fmtW(p.negotiated_w)}W</span>
      ${p.critical ? '<span class="tag tag-critical" title="' + escapeHtml(p.critical_note) + '">关键·禁断</span>' : '<span class="tag" style="visibility:hidden">·</span>'}
      <span class="p-status st-powered" data-role="status">供电中</span>`;
    const checkbox = row.querySelector('input');
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) selected.add(p.id); else selected.delete(p.id);
      row.classList.toggle('is-checked', checkbox.checked);
      lastReport = null;
      $('#verdict').innerHTML = '';
      invalidateApproval();
      localCalc();
    });
    list.appendChild(row);

    // 右：实际状态卡片
    const card = document.createElement('div');
    card.className = 'status-card st-powered' + (p.critical ? ' is-critical' : '');
    card.dataset.id = p.id;
    card.title = p.critical ? p.critical_note : p.device_type;
    card.innerHTML = `
      <div class="sc-top">
        <span class="sc-id">${escapeHtml(p.id)}</span>
        ${p.critical ? '<span class="tag tag-critical">关键</span>' : ''}
      </div>
      <div class="sc-name">${escapeHtml(p.name)}</div>
      <div class="sc-w">协商功率 ${fmtW(p.negotiated_w)} W</div>
      <div class="sc-state">供电中</div>
      <div class="sc-msg">${escapeHtml(p.message)}</div>`;
    grid.appendChild(card);

    // 故障注入下拉
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = `${p.id} · ${p.name}`;
    faultSelect.appendChild(opt);
  }
  built = true;
}

function syncRowCheckedClasses() {
  document.querySelectorAll('.port-row').forEach((row) => {
    row.classList.toggle('is-checked', selected.has(row.dataset.id));
    const cb = row.querySelector('input[type=checkbox]');
    if (cb) cb.checked = selected.has(row.dataset.id);
  });
}

/* ---------------- 本地即时核算（以后端为准） ---------------- */

function localCalc() {
  if (!snap) return;
  const map = new Map(snap.ports.map((p) => [p.id, p]));
  const total = snap.totals.total_negotiated_w;
  let sel = 0;
  for (const id of selected) {
    const p = map.get(id);
    if (p) sel += p.negotiated_w;
  }
  const after = Math.round((total - sel) * 100) / 100;
  const budget = currentForm().budget_w;

  $('#totalLoad').textContent = `${fmtW(total)} W`;
  $('#selectedLoad').textContent = `${fmtW(sel)} W`;
  $('#afterLoad').textContent = `${fmtW(after)} W`;

  const afterMetric = $('#afterLoad').closest('.metric');
  afterMetric.classList.toggle('is-over', budget > 0 && after > budget + 1e-9);
  afterMetric.classList.toggle('is-ok', budget > 0 && after <= budget);

  const pct = budget > 0 ? Math.max(0, Math.min(100, (after / budget) * 100)) : 0;
  const fill = $('#budgetBarFill');
  fill.style.width = `${pct}%`;
  fill.classList.toggle('is-over', after > budget + 1e-9);
  $('#budgetBarLabel').textContent = budget > 0
    ? `断电后剩余 ${fmtW(after)}W / 预算 ${fmtW(budget)}W · 余量 ${fmtW(budget - after)}W`
    : '请填写剩余电源预算';

  document.querySelectorAll('#budgetChips .chip').forEach((c) => {
    c.classList.toggle('is-active', parseFloat(c.dataset.budget) === budget);
  });
}

/* ---------------- 判定结果 ---------------- */

function renderVerdict(report) {
  const box = $('#verdict');
  lastReport = report;
  if (!report) { box.innerHTML = ''; return; }
  if (report.ok) {
    box.innerHTML = `
      <div class="verdict-box verdict-ok">
        <h4>✅ 方案校验通过</h4>
        <p class="v-summary">${escapeHtml(report.summary)}</p>
        ${report.warnings.length ? `<ul>${report.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : ''}
      </div>`;
  } else {
    box.innerHTML = `
      <div class="verdict-box verdict-err">
        <h4>⛔ 方案被退回 —— 未改动任何供电状态</h4>
        <ul>${report.reasons.map((r) => `<li>${escapeHtml(r)}</li>`).join('')}</ul>
        ${report.warnings.length ? `<ul>${report.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : ''}
      </div>`;
  }
  updateExecuteButton();
}

function renderErrorVerdict(err) {
  const box = $('#verdict');
  let html;
  if (err.status === 400 && err.data?.detail?.report) {
    renderVerdict(err.data.detail.report);
    return;
  }
  if (err.status === 409) {
    const code = err.data?.detail?.code;
    if (code === 'RESET_IN_PROGRESS') {
      html = `<div class="verdict-box verdict-warn"><h4>🧹 重置尚未完成，本次执行未受理</h4>
        <p>${escapeHtml(err.data?.detail?.message || '请等待重置完成后再执行。')}</p></div>`;
      return void ($('#verdict').innerHTML = html);
    }
    html = `<div class="verdict-box verdict-warn"><h4>⏳ 操作被服务端拒绝</h4>
      <p>${escapeHtml(err.data?.detail?.message || '当前演练尚未结束')}</p></div>`;
  } else if (err.status) {
    html = `<div class="verdict-box verdict-err"><h4>❌ 请求失败（HTTP ${err.status}）</h4>
      <p>${escapeHtml(String(err.data?.detail?.message || err.message || '未知错误'))}</p></div>`;
  } else {
    html = `<div class="verdict-box verdict-err"><h4>❌ 无法连接后端服务</h4><p>请确认 FastAPI 已启动（Docker Compose 或 uvicorn）。</p></div>`;
  }
  box.innerHTML = html;
}

/* ---------------- 阶段横幅 ---------------- */

function renderBanner(s) {
  const meta = PHASE_META[s.phase] || PHASE_META.idle;
  $('#bannerIcon').textContent = meta.icon;
  $('#bannerTitle').textContent = meta.title;
  const banner = $('#phaseBanner');
  banner.className = `banner banner-${s.phase === 'idle' ? 'idle' : s.phase === 'resetting' ? 'warn' : s.phase}`;

  const run = s.run;
  let text = '';
  let actions = '';

  if (s.phase === 'idle') {
    text = '填写预算、勾选端口后点击“校验方案”。校验通过才可执行断电；页面每 0.5 秒刷新交换机实际供电状态。';
  } else if (s.phase === 'resetting') {
    text = '正在取消在途作业并把全部端口恢复初始供电。此间收到的执行请求会等重置完成后再下发；请稍候。';
  } else if (s.phase === 'executing' && run) {
    const done = run.off_confirmed.length;
    text = `<span class="spinner"></span>已确认断电 <b>${done}/${run.port_ids.length}</b> 个端口；
      各端口按模拟延迟陆续生效。实际在供负载 <b>${fmtW(s.totals.active_load_w)}W</b>。`;
    actions = '<button type="button" class="btn btn-mini btn-danger banner-btn" data-action="reset">中止并重置</button>';
  } else if (s.phase === 'ready_remove' && run) {
    text = `所选 ${run.port_ids.length} 个端口（${escapeHtml(run.port_ids.join('、'))}）均已确认断电，
      断电负载 ${fmtW(s.totals.off_load_w)}W，当前实际在供 ${fmtW(s.totals.active_load_w)}W ≤ 预算 ${fmtW(run.budget_w)}W。
      <b style="color:#0f6b3a">现在可以拆卸故障电源 PSU1</b>；更换完成后重置演练即可开始下一轮。`;
    actions = '<button type="button" class="btn btn-success banner-btn" data-action="reset">已完成换电 · 重置演练</button>';
  } else if (s.phase === 'rolling_back' && run) {
    const fail = run.failures.map((f) => `${f.port_id}（${f.detail}）`).join('；');
    text = `<b>失败端口：</b>${escapeHtml(fail || '未知')}<br>
      正在恢复全部已断电/晚断端口（已恢复 ${run.restored_ports.length} 个）……回滚完成前重试已锁定。`;
    actions = '<button type="button" class="btn btn-mini btn-danger banner-btn" data-action="reset">强制重置</button>';
  } else if (s.phase === 'restored' && run) {
    text = `回滚已完成：${run.restored_ports.length} 个断电端口全部恢复供电，当前实际在供负载
      <b>${fmtW(s.totals.active_load_w)}W</b>（回到演练前水平）。${run.failure_summary ? `上次失败：${escapeHtml(run.failure_summary)}。` : ''}
      现在可以重试——建议把“故障注入端口”改为“无故障”后再执行。`;
    actions = `
      <button type="button" class="btn btn-primary banner-btn" data-action="retry">以当前参数重新校验并执行</button>
      <button type="button" class="btn btn-ghost banner-btn" data-action="reset">重置演练</button>`;
  }
  $('#bannerText').innerHTML = text;
  $('#bannerActions').innerHTML = actions;
}

/* ---------------- 日志 ---------------- */

const LEVEL_TEXT = { info: 'INFO', success: 'OK', warn: 'WARN', error: 'FAIL' };

function renderLog(logs) {
  const box = $('#logBox');
  const visible = logs.filter((l) => l.id > logClearMark);
  const wasNearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
  box.innerHTML = visible
    .map((e) => `<div class="log-line lv-${e.level}">
      <span class="log-time">${escapeHtml(e.time)}</span>
      <span class="log-level">${LEVEL_TEXT[e.level] || 'LOG'}</span>
      <span class="log-msg">${escapeHtml(e.msg)}</span></div>`)
    .join('');
  if (wasNearBottom) box.scrollTop = box.scrollHeight;
}

/* ---------------- 按钮状态 ---------------- */

function updateExecuteButton() {
  const busy = snap && (snap.phase === 'executing' || snap.phase === 'rolling_back' || snap.phase === 'resetting');
  const phaseAllows = !snap || snap.phase === 'idle' || snap.phase === 'restored';
  const match = lastReport && lastReport.ok && approvedSig === signature();
  $('#executeBtn').disabled = !!(busy || !phaseAllows || !match || selected.size === 0);
}

function updateControlsBusy(busy) {
  const selector = '#budgetInput,#delayMin,#delayMax,#restoreDelay,#faultPort,#faultMode,' +
    '.port-row input[type=checkbox],#selectSafeBtn,#clearSelBtn,#budgetChips .chip,.scenario';
  document.querySelectorAll(selector).forEach((el) => { el.disabled = busy; });
  $('#validateBtn').disabled = busy;
}

function renderState(s) {
  snap = s;
  if (!built) buildPortUI(s.ports);

  $('#healthDot').className = 'dot dot-ok';
  $('#healthText').textContent = '服务正常 · 实时刷新';

  const meta = PHASE_META[s.phase] || PHASE_META.idle;
  const badge = $('#phaseBadge');
  badge.textContent = meta.badge[0];
  badge.className = `badge ${meta.badge[1]}`;

  for (const p of s.ports) {
    const row = document.querySelector(`.port-row[data-id="${p.id}"]`);
    if (row) {
      const st = row.querySelector('[data-role="status"]');
      st.textContent = STATUS_META[p.status].label;
      st.className = `p-status ${STATUS_META[p.status].cls}`;
      row.classList.toggle('is-checked', selected.has(p.id));
      row.classList.toggle('is-off', p.status === 'off');
      row.classList.toggle('is-error', p.status === 'error');
    }
    const card = document.querySelector(`.status-card[data-id="${p.id}"]`);
    if (card) {
      card.className = `status-card ${STATUS_META[p.status].cls}${p.critical ? ' is-critical' : ''}`;
      card.querySelector('.sc-state').textContent = STATUS_META[p.status].label;
      card.querySelector('.sc-msg').textContent = p.message;
    }
  }

  const t = s.totals;
  $('#summaryStrip').innerHTML = `
    <span class="summary-pill">交换机 <b>${escapeHtml(s.switch.name)}</b></span>
    <span class="summary-pill">协商总负载 <b>${fmtW(t.total_negotiated_w)}W</b></span>
    <span class="summary-pill">实际在供 <b>${fmtW(t.active_load_w)}W</b></span>
    <span class="summary-pill pill-off">已断电 <b>${t.off_count}</b> 口 / ${fmtW(t.off_load_w)}W</span>
    ${t.busy_count ? `<span class="summary-pill pill-busy">过渡中 <b>${t.busy_count}</b> 口</span>` : ''}
    ${t.error_count ? `<span class="summary-pill pill-err">失败 <b>${t.error_count}</b> 口</span>` : ''}`;

  renderBanner(s);
  renderLog(s.logs);
  localCalc();

  const busy = s.phase === 'executing' || s.phase === 'rolling_back' || s.phase === 'resetting';
  updateControlsBusy(busy);
  updateExecuteButton();
}

async function refresh() {
  try {
    const s = await fetch('/api/state').then((r) => {
      if (!r.ok) throw new Error(`state HTTP ${r.status}`);
      return r.json();
    });
    renderState(s);
  } catch (_) {
    $('#healthDot').className = 'dot dot-bad';
    $('#healthText').textContent = '连接中断 · 重试中';
  }
}

/* ---------------- 动作 ---------------- */

async function doValidate({ autoExecute = false } = {}) {
  const f = currentForm();
  if (!f.budget_w || f.budget_w <= 0) {
    $('#verdict').innerHTML = '<div class="verdict-box verdict-err"><h4>❌ 请先填写有效的功率预算</h4></div>';
    return false;
  }
  const btn = $('#validateBtn');
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '校验中…';
  try {
    const report = await postJSON('/api/plan/validate', {
      budget_w: f.budget_w,
      port_ids: f.port_ids,
    });
    renderVerdict(report);
    approvedSig = report.ok ? signature() : null;
    updateExecuteButton();
    if (autoExecute && report.ok) return await doExecute();
    return report.ok;
  } catch (err) {
    renderErrorVerdict(err);
    return false;
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
    updateExecuteButton();
  }
}

async function doExecute() {
  const f = currentForm();
  const btn = $('#executeBtn');
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '已下发…';
  try {
    const res = await postJSON('/api/execute', f);
    // 以服务端回执为准：记录本次演练号，便于排查实际进度。
    if (res && res.run_id) $('#verdict').dataset.runId = res.run_id;
    approvedSig = signature();
    await refresh();
    return true;
  } catch (err) {
    renderErrorVerdict(err);
    await refresh();
    return false;
  } finally {
    btn.textContent = oldText;
    updateExecuteButton();
  }
}

async function doReset() {
  const btn = $('#resetBtn');
  btn.disabled = true;
  try {
    await postJSON('/api/reset', {});
    lastReport = null;
    approvedSig = null;
    $('#verdict').innerHTML = '';
    delete $('#verdict').dataset.runId;
    logClearMark = 0;
    await refresh();
  } catch (err) {
    renderErrorVerdict(err);
  } finally {
    btn.disabled = false;
    updateExecuteButton();
  }
}

function applyScenario(name) {
  const sc = SCENARIOS[name];
  if (!sc) return;
  $('#budgetInput').value = sc.budget;
  selected.clear();
  sc.ids.forEach((id) => selected.add(id));
  if (sc.dmin != null) $('#delayMin').value = sc.dmin;
  if (sc.dmax != null) $('#delayMax').value = sc.dmax;
  if (sc.rd != null) $('#restoreDelay').value = sc.rd;
  $('#faultPort').value = sc.fault || '';
  $('#faultMode').value = sc.mode || 'timeout';
  syncRowCheckedClasses();
  localCalc();
  lastReport = null;
  approvedSig = null;
  $('#verdict').innerHTML = '';
  doValidate({ autoExecute: !!sc.run });
}

/* ---------------- 事件绑定 ---------------- */

$('#validateBtn').addEventListener('click', () => doValidate());
$('#executeBtn').addEventListener('click', () => doExecute());
$('#resetBtn').addEventListener('click', doReset);

$('#budgetInput').addEventListener('input', () => {
  invalidateApproval();
  localCalc();
});
['delayMin', 'delayMax', 'restoreDelay', 'faultPort', 'faultMode'].forEach((id) => {
  $('#' + id).addEventListener('change', () => {
    invalidateApproval();
  });
});

$('#budgetChips').addEventListener('click', (e) => {
  const chip = e.target.closest('.chip');
  if (!chip) return;
  $('#budgetInput').value = chip.dataset.budget;
  invalidateApproval();
  localCalc();
});

$('#selectSafeBtn').addEventListener('click', () => {
  selected.clear();
  selected.add('Gi1/0/3');
  selected.add('Gi1/0/5');
  syncRowCheckedClasses();
  lastReport = null;
  $('#verdict').innerHTML = '';
  invalidateApproval();
  localCalc();
});

$('#clearSelBtn').addEventListener('click', () => {
  selected.clear();
  syncRowCheckedClasses();
  lastReport = null;
  $('#verdict').innerHTML = '';
  invalidateApproval();
  localCalc();
});

document.querySelectorAll('.scenario').forEach((btn) => {
  btn.addEventListener('click', () => applyScenario(btn.dataset.scenario));
});

$('#phaseBanner').addEventListener('click', (e) => {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  if (btn.dataset.action === 'reset') doReset();
  if (btn.dataset.action === 'retry') doValidate({ autoExecute: true });
});

$('#logClearBtn').addEventListener('click', () => {
  logClearMark = snap ? Math.max(...snap.logs.map((l) => l.id)) : 0;
  $('#logBox').innerHTML = '';
});

/* ---------------- 启动轮询 ---------------- */
refresh();
setInterval(refresh, 500);
