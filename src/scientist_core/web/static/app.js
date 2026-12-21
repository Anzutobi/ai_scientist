/* AI Scientist local console. No build step, no external dependencies. */
'use strict';

const STAGES = ['LIT', 'PLAN', 'EXP', 'DIAG', 'WRITE', 'EVOLVE', 'MEM'];
const STAGE_LABELS = {
  LIT: '文献',
  PLAN: '方案',
  EXP: '实验',
  DIAG: '分析',
  WRITE: '写作',
  EVOLVE: '迭代',
  MEM: '记忆',
};
const STATUS_META = {
  RUNNING: { label: '运行中', cls: 'running' },
  WAITING_HUMAN: { label: '等待人工', cls: 'warn' },
  BLOCKED: { label: '阻塞', cls: 'fail' },
  DONE: { label: '已完成', cls: 'ok' },
  ABORTED: { label: '已中止', cls: 'fail' },
};
const DEFAULT_TASK_YAML = `task_id: my-research-task
question: 在这里写一个可以被实验验证的研究问题。
domain: machine-learning
deliverables:
  - plan
  - raw_runs
budget:
  max_llm_calls: 40
  max_wall_minutes: 60
  max_cost_usd: 0
  max_papers: 15
  max_reading_rounds: 1
  max_deep_reads: 2
  max_deep_read_rounds: 1
`;

const state = {
  runs: [],
  selectedId: null,
  detail: null,
  tasks: [],
  config: null,
  skills: null,
  tab: 'overview',
  filePath: null,
  fileData: null,
  fileLoading: false,
  offline: false,
  search: '',
  detailSignature: '',
  runsSignature: '',
  polling: null,
  creating: false,
};

const ICONS = {
  plus: '<path d="M12 5v14M5 12h14"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7"/>',
  play: '<path d="M8 5l11 7-11 7z" fill="currentColor" stroke="none"/>',
  check: '<path d="M20 6L9 17l-5-5"/>',
  alert: '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9L2.8 17a2 2 0 0 0 1.7 3h15a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
  shield: '<path d="M12 3l7 3v5c0 4.4-2.8 8.3-7 10-4.2-1.7-7-5.6-7-10V6z"/><path d="M9 12l2 2 4-4"/>',
  folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
  file: '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v5h5"/>',
  chevron: '<path d="M9 6l6 6-6 6"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>',
  copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>',
  download: '<path d="M12 3v12M7 10l5 5 5-5M5 21h14"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="M20 20l-4-4"/>',
  spark: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8z"/>',
  terminal: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3M13 15h4"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
  layers: '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 12l9 5 9-5M3 16l9 5 9-5"/>',
};

function icon(name, cls = '') {
  const body = ICONS[name] || ICONS.info;
  return `<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
}

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[ch]));
}

function asArray(value) {
  return Array.isArray(value) ? value : [];
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(2)} MB`;
}

function formatDate(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString('zh-CN', {
    month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}

function relativeTime(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const diff = Math.max(0, (Date.now() - date.getTime()) / 1000);
  if (diff < 45) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

function statusMeta(status) {
  return STATUS_META[status] || { label: status || '未知', cls: '' };
}

function statusDotClass(status) {
  const cls = statusMeta(status).cls;
  if (cls === 'ok') return 'done';
  if (cls === 'warn') return 'waiting';
  if (cls === 'fail') return 'fail';
  if (cls === 'running') return 'running';
  return '';
}

function verdictClass(verdict) {
  const text = String(verdict || '').toUpperCase();
  if (text === 'PASS') return 'pass';
  if (text === 'WARN') return 'warn';
  if (text === 'FAIL') return 'fail';
  return 'pending';
}

function verdictIcon(verdict) {
  const cls = verdictClass(verdict);
  if (cls === 'pass') return icon('check');
  if (cls === 'warn') return icon('alert');
  if (cls === 'fail') return icon('x');
  return '·';
}

function showToast(message, kind = 'info') {
  const root = $('#toast-root');
  if (!root) return;
  const el = document.createElement('div');
  el.className = `toast ${kind}`;
  el.innerHTML = `<span class="toast-dot"></span><div>${esc(message)}</div>`;
  root.appendChild(el);
  window.setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity .2s';
    window.setTimeout(() => el.remove(), 220);
  }, 4200);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  let data = {};
  try {
    data = await response.json();
  } catch (_) {
    data = {};
  }
  if (!response.ok) {
    const detail = data.detail ? `：${typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)}` : '';
    throw new Error((data.error || `HTTP ${response.status}`) + detail);
  }
  return data;
}

/* ------------------------------------------------------------------ shell */

function renderShell() {
  $('#app').innerHTML = `
    <div class="shell">
      <aside class="sidebar">
        <div class="brand">
          <div class="brand-mark">${icon('spark')}</div>
          <div>
            <div class="brand-title">AI Scientist</div>
            <div class="brand-sub">local research runtime</div>
          </div>
        </div>
        <div class="sidebar-body">
          <div class="sidebar-actions">
            <button class="btn primary" data-action="new-run">${icon('plus')} 新建运行</button>
            <button class="icon-btn" data-action="refresh" title="刷新列表">${icon('refresh')}</button>
          </div>
          <label class="search">
            ${icon('search')}
            <input id="run-search" type="search" placeholder="搜索 run / 问题…" autocomplete="off" value="${esc(state.search)}">
          </label>
          <div class="run-list" id="run-list"></div>
        </div>
        <div class="sidebar-footer" id="config-footer"></div>
      </aside>
      <main class="main"><div id="main-content"></div></main>
    </div>`;
}

function renderSidebar() {
  const list = $('#run-list');
  const footer = $('#config-footer');
  if (!list || !footer) return;

  const query = state.search.trim().toLowerCase();
  const runs = state.runs.filter((run) => {
    if (!query) return true;
    return `${run.run_id} ${run.task_id || ''} ${run.question || ''}`.toLowerCase().includes(query);
  });

  if (!state.runs.length) {
    list.innerHTML = `<div class="hint">还没有运行记录。点击“新建运行”，用模板或粘贴 task.yaml 开始。</div>`;
  } else if (!runs.length) {
    list.innerHTML = `<div class="hint">没有匹配的运行。</div>`;
  } else {
    list.innerHTML = runs.map((run) => {
      const status = statusMeta(run.status);
      const question = run.question || run.task_id || '未命名任务';
      const job = run.job;
      return `
        <div class="run-item ${run.run_id === state.selectedId ? 'active' : ''}"
                role="button" tabindex="0"
                data-action="select-run" data-id="${esc(run.run_id)}"
                data-search="${esc(`${run.run_id} ${run.task_id || ''} ${run.question || ''}`.toLowerCase())}">
          <div class="run-item-top">
            <span class="dot ${statusDotClass(run.status)}"></span>
            <span class="run-id">${esc(run.run_id)}</span>
            <span class="run-stage">${esc(run.stage || '—')}</span>
          </div>
          <div class="run-question">${esc(question)}</div>
          <div class="run-meta">
            <span>${esc(status.label)}</span>
            ${run.workflow === 'research' ? '<span>· research</span>' : ''}
            ${job ? `<span>· ${esc(job.mode === 'resume' ? 'resume' : 'run')}</span>` : ''}
            <span>· ${esc(relativeTime(run.updated_at || run.created_at))}</span>
            ${gateStrip(run.gate_verdicts || {})}
            <button class="run-delete" data-action="delete-run" data-id="${esc(run.run_id)}"
                    title="删除运行记录">${icon('x')}</button>
          </div>
        </div>`;
    }).join('');
  }

  const config = state.config || {};
  footer.innerHTML = `
    <div class="backend-row">
      <span class="backend-pill">workflow <b>research</b></span>
      <span class="backend-pill">LLM <b>${config.llm_configured ? 'on' : 'off'}</b></span>
      ${config.model ? `<span class="backend-pill">模型 <b>${esc(config.model)}</b></span>` : ''}
    </div>
    <div class="footer-links">
      <button class="btn ghost" data-action="show-skills">${icon('layers')} 技能 ${state.skills ? state.skills.length : ''}</button>
      <button class="btn ghost" data-action="show-config">${icon('shield')} 配置</button>
    </div>`;
}

function gateStrip(verdicts) {
  return `<span class="mini-gates">${STAGES.map((stage) => {
    const verdict = verdicts[stage];
    return `<span class="gate-mini ${verdict ? verdictClass(verdict) : ''}" title="${esc(stage)} ${esc(verdict || '未运行')}"></span>`;
  }).join('')}</span>`;
}

function applyRunFilter() {
  const query = state.search.trim().toLowerCase();
  $$('.run-item').forEach((item) => {
    const text = item.dataset.search || '';
    item.classList.toggle('hidden', Boolean(query) && !text.includes(query));
  });
}

/* ------------------------------------------------------------------ data */

async function boot() {
  bindEvents();
  renderShell();
  try {
    const [config, tasks, skills] = await Promise.all([
      api('/api/config'),
      api('/api/tasks'),
      api('/api/skills'),
    ]);
    state.config = config;
    state.tasks = tasks.tasks || [];
    state.skills = skills.skills || [];
  } catch (error) {
    showToast(`加载配置失败：${error.message}`, 'error');
  }
  await refreshRuns();
  const saved = localStorage.getItem('scientist.selected');
  const target = state.runs.find((run) => run.run_id === saved) || state.runs[0];
  const hashTab = (window.location.hash || '').replace('#', '');
  if (target) {
    await selectRun(target.run_id, {
      silent: true,
      tab: hashTab && hashTab !== 'settings' ? hashTab : undefined,
    });
  } else {
    renderSidebar();
    renderMain();
  }
  if (hashTab === 'settings') showConfigModal();
  startPolling();
}

async function refreshRuns() {
  try {
    const data = await api('/api/runs');
    state.runs = data.runs || [];
    if (state.selectedId && !state.runs.some((run) => run.run_id === state.selectedId)) {
      state.selectedId = null;
      state.detail = null;
    }
    const signature = JSON.stringify(state.runs);
    if (signature !== state.runsSignature) {
      state.runsSignature = signature;
      renderSidebar();
      if (!state.selectedId) renderMain();
    }
  } catch (error) {
    showToast(`刷新运行列表失败：${error.message}`, 'error');
  }
}

async function selectRun(runId, options = {}) {
  state.selectedId = runId;
  state.tab = options.tab || 'overview';
  state.filePath = null;
  state.fileData = null;
  state.fileLoading = false;
  state.detail = null;
  state.detailSignature = '';
  localStorage.setItem('scientist.selected', runId);
  renderSidebar();
  renderMain({ resetScroll: true });
  await loadDetail(runId, { quiet: Boolean(options.silent) });
}

async function loadDetail(runId, options = {}) {
  try {
    const data = await api(`/api/runs/${encodeURIComponent(runId)}`);
    if (state.selectedId !== runId) return;
    const previousJob = state.detail && state.detail.job;
    const signature = JSON.stringify(data);
    if (signature === state.detailSignature) return;
    state.detailSignature = signature;
    state.detail = data;
    renderSidebar();
    renderMain();
    if (!options.quiet && previousJob && previousJob.status === 'running' && data.job && data.job.status !== 'running') {
      if (data.job.status === 'error') {
        showToast(`运行出错：${data.job.error || '未知错误'}`, 'error');
      } else {
        showToast(`运行结束：${statusMeta(data.state && data.state.status).label}`, 'ok');
      }
    }
  } catch (error) {
    if (state.selectedId === runId && !options.quiet) {
      showToast(`读取 run 详情失败：${error.message}`, 'error');
    }
  }
}

function startPolling() {
  if (state.polling) window.clearInterval(state.polling);
  state.polling = window.setInterval(async () => {
    await refreshRuns();
    const job = state.detail && state.detail.job;
    if (state.selectedId && job && job.status === 'running') {
      await loadDetail(state.selectedId, { quiet: true });
    }
  }, 1800);
}

/* ------------------------------------------------------------------ main */

function renderMain(options = {}) {
  const root = $('#main-content');
  if (!root) return;
  const content = $('.content', root);
  const scrollTop = options.resetScroll ? 0 : (content ? content.scrollTop : 0);

  if (!state.selectedId) {
    root.innerHTML = emptyMain();
    return;
  }
  if (!state.detail) {
    root.innerHTML = loadingMain();
    return;
  }

  const detail = state.detail;
  const runState = detail.state || {};
  const task = detail.task || {};
  const status = statusMeta(runState.status);
  const job = detail.job;
  const question = cleanText(task.question || '') || `运行 ${detail.run_id}`;
  const runDisabled = !canRun(runState, job);
  const resumeVisible = runState.status === 'WAITING_HUMAN' && !(job && job.status === 'running');
  const human = detail.human_review || {};
  const resumeLabel = human.type === 'protocol_review'
    ? '填写协议复核'
    : human.type === 'dataset_clarification'
      ? '确认数据源'
      : human.type === 'research_decision'
        ? '决定研究路线'
        : human.type === 'budget'
          ? '确认追加预算'
          : human.type === 'supervision_review'
            ? '确认 Supervisor 复核'
            : '人工确认后继续';

  root.innerHTML = `
    <div class="topbar">
      <div class="topbar-title">
        <div class="eyebrow">RUN / ${esc(detail.run_id)}</div>
        <h1>${esc(question)}</h1>
        <div class="badges">
          <span class="badge ${status.cls}">${esc(status.label)}</span>
          <span class="badge">stage <b>${esc(runState.stage || '—')}</b></span>
          ${task.task_id ? `<span class="badge">task <b>${esc(task.task_id)}</b></span>` : ''}
          ${job && job.status === 'running' ? `<span class="badge running">任务 <b>运行中</b></span>` : ''}
          ${job && job.status === 'error' ? `<span class="badge fail">任务 <b>失败</b></span>` : ''}
        </div>
      </div>
      <div class="topbar-actions">
        <label class="switch" title="离线模式只跑空阶段，用于验证状态机">
          <input id="offline-toggle" type="checkbox" ${state.offline ? 'checked' : ''}> 离线
        </label>
        <button class="icon-btn" data-action="refresh" title="刷新">${icon('refresh')}</button>
        <button class="icon-btn" data-action="delete-run" data-id="${esc(detail.run_id)}" title="删除当前运行">${icon('trash')}</button>
        <button class="btn" data-action="validate">${icon('shield')} 校验</button>
        ${resumeVisible ? `<button class="btn primary" data-action="resume">${icon('play')} ${esc(resumeLabel)}</button>` : ''}
        <button class="btn ${resumeVisible ? '' : 'primary'}" data-action="run" ${runDisabled ? 'disabled' : ''}>
          ${icon('play')} ${job && job.status === 'running' ? '运行中…' : (runState.status === 'DONE' ? '已完成' : '运行')}
        </button>
      </div>
    </div>
    <nav class="tabs">
      ${tabButton('overview', '概览')}
      ${tabButton('analysis', '分析', analysisCount(detail) || undefined)}
      ${tabButton('files', `文件`, countFiles(detail.files))}
      ${tabButton('task', '任务')}
      ${tabButton('logs', '日志', asArray(job && job.events).length || undefined)}
    </nav>
    <div class="content">${tabContent(detail)}</div>`;

  if (options.resetScroll) {
    const next = $('.content', root);
    if (next) next.scrollTop = 0;
  } else if (scrollTop) {
    const next = $('.content', root);
    if (next) next.scrollTop = scrollTop;
  }
}

function canRun(runState, job) {
  if (job && job.status === 'running') return false;
  if (runState.status === 'WAITING_HUMAN') return false;
  if (runState.status === 'DONE' || runState.status === 'BLOCKED' || runState.status === 'ABORTED') return false;
  return true;
}

function tabButton(id, label, count) {
  return `<button class="tab ${state.tab === id ? 'active' : ''}" data-action="tab" data-tab="${id}">
    ${esc(label)}${count !== undefined ? `<span class="count">${esc(count)}</span>` : ''}
  </button>`;
}

function tabContent(detail) {
  if (state.tab === 'analysis') return analysisTab(detail);
  if (state.tab === 'files') return filesTab(detail);
  if (state.tab === 'task') return taskTab(detail);
  if (state.tab === 'logs') return logsTab(detail);
  return overviewTab(detail);
}

function analysisCount(detail) {
  const analysis = (detail && detail.analysis) || {};
  return asArray(analysis.cases).length + asArray(analysis.factors).length
    + asArray(analysis.issues).length + asArray(analysis.findings).length;
}

function emptyMain() {
  const hasRuns = state.runs.length > 0;
  return `<div class="empty-wrap"><div class="empty-state">
    <div class="empty-orb"></div>
    <div class="empty-title">${hasRuns ? '选择一个运行' : '还没有运行'}</div>
    <div class="empty-sub">
      ${hasRuns
        ? '从左侧选择一次运行，查看阶段门禁、历史记录和 experiment/ 产物。'
        : '从一个 task.yaml 开始：用模板创建，或把任务配置直接粘贴进新建面板。'}
    </div>
    <div class="empty-actions">
      <button class="btn primary" data-action="new-run">${icon('plus')} 新建运行</button>
      <button class="btn" data-action="refresh">${icon('refresh')} 刷新列表</button>
    </div>
  </div></div>`;
}

function loadingMain() {
  return `<div class="content">
    <div class="skeleton" style="height:104px;margin-bottom:18px"></div>
    <div class="skeleton" style="height:84px;margin-bottom:18px"></div>
    <div class="skeleton" style="height:300px"></div>
  </div>`;
}

/* ------------------------------------------------------------------ overview */

function overviewTab(detail) {
  const runState = detail.state || {};
  const metrics = detail.metrics || {};
  const gates = asArray(detail.gates);
  const history = asArray(runState.history);
  return `
    ${renderHumanReviewCard(detail)}
    ${renderStepper(detail)}
    <section class="section">
      <div class="stat-grid">
        ${statCard('当前阶段', runState.stage || '—', `attempts ${JSON.stringify(runState.attempts || {})}`, true)}
        ${statCard('证据条数', metrics.evidence ?? 0, `候选 ${metrics.candidates ?? 0} 篇`)}
        ${statCard('门禁', `${metrics.gate_pass || 0} / ${gates.length}`, `warn ${metrics.gate_warn || 0} · fail ${metrics.gate_fail || 0}`)}
        ${statCard('产物文件', metrics.files ?? 0, `issues ${metrics.issues ?? 0} 条`)}
      </div>
    </section>
    <div class="grid-2">
      <div class="stack">
        <section class="section">
          <div class="section-head">
            <div>
              <div class="section-title">门禁</div>
              <div class="section-sub">阶段结束后写入 gates/，verdict 由编排层计算</div>
            </div>
            <span class="section-sub">${gates.length} / ${STAGES.length}</span>
          </div>
          <div class="gate-list">${gates.length ? gates.map(renderGate).join('') : emptyCard('尚未产生门禁记录。运行一次流水线后，这里会显示每个阶段的检查项。')}</div>
        </section>
      </div>
      <div class="stack">
        <section class="section">
          <div class="section-head">
            <div>
              <div class="section-title">历史</div>
              <div class="section-sub">state.json / history</div>
            </div>
          </div>
          <div class="card timeline">${history.length ? history.slice().reverse().map(renderHistory).join('') : '<div class="hint" style="margin:10px 12px">还没有历史记录。</div>'}</div>
        </section>
        ${detail.job ? renderJobCard(detail.job) : ''}
      </div>
    </div>`;
}

function renderHumanReviewCard(detail) {
  const human = detail.human_review || {};
  if (!human.required) return '';
  const checks = asArray(human.checks);
  const details = checks.map((check) => `<li><b class="mono">${esc(check.id || 'CHECK')}</b> ${esc(check.detail || '')}</li>`).join('');
  const summary = humanSummary(human);
  return `<section class="section">
    <div class="card human-card">
      <div class="section-head" style="margin-bottom:10px">
        <div>
          <div class="section-title">需要人工确认</div>
          <div class="human-title">${esc(human.title || '等待人工处理')}</div>
        </div>
        <span class="badge warn">WAITING_HUMAN</span>
      </div>
      ${human.reason ? `<div class="human-reason">${esc(human.reason)}</div>` : ''}
      <div class="human-summary">${summary}</div>
      ${details ? `<ul class="human-checks">${details}</ul>` : ''}
      <div style="margin-top:12px">
        <button class="btn primary" data-action="resume">${icon('play')} ${esc(humanActionLabel(human))}</button>
      </div>
    </div>
  </section>`;
}

function humanActionLabel(human) {
  const labels = {
    protocol_review: '填写协议复核表单',
    scientific_feedback: '提交科学协议意见',
    dataset_clarification: '确认数据源',
    research_decision: '决定研究路线',
    budget: '确认追加预算',
    supervision_review: '确认 Supervisor 复核',
  };
  return labels[human.type] || '继续运行';
}

function humanSummary(human) {
  const type = human.type || 'generic';
  if (type === 'protocol_review') {
    const candidates = asArray(human.protocol_review && human.protocol_review.candidates);
    const questionCount = candidates.reduce((sum, candidate) => sum + asArray(candidate.questions).length, 0);
    return `需要对 <b>${candidates.length}</b> 个候选的 <b>${questionCount}</b> 个协议问题逐项填写意见，或终止候选。`;
  }
  if (type === 'scientific_feedback') {
    return `需要提交一段科学协议修订意见（绑定当前协议版本）。`;
  }
  if (type === 'dataset_clarification') {
    const clarification = human.dataset_clarification || {};
    return `请回答：${esc(clarification.question || human.reason || '')}`;
  }
  if (type === 'research_decision') {
    const decision = human.research_decision || {};
    return `建议动作：<b>${esc(decision.proposed_action || '—')}</b>`;
  }
  if (type === 'budget') {
    const budget = human.budget || {};
    return `建议追加：<b>${esc(budget.add_minutes ?? 0)}</b> 分钟，
      <b>${esc(budget.add_cost_usd ?? 0)}</b> 美元，
      <b>${esc(budget.add_cells ?? 0)}</b> 个实验单元。`;
  }
  if (type === 'supervision_review') {
    return '确认已复核 Supervisor/Protocol 阻断原因后，可声明继续。';
  }
  return '当前阶段等待人工处理后继续；点击按钮直接恢复运行。';
}

function analysisTab(detail) {
  const analysis = detail.analysis || {};
  if (!analysis.available) {
    return `<section class="section">
      <div class="section-head">
        <div>
          <div class="section-title">误差分析</div>
          <div class="section-sub">DIAG 的 issues / cases / factors</div>
        </div>
      </div>
      ${emptyCard('还没有分析产物。运行到 DIAG 阶段后，这里会显示坏例/好例、因子与反馈。')}
    </section>`;
  }
  const experiments = asArray(analysis.experiments);
  if (experiments.length) return researchAnalysisTab(detail, experiments);

  const stats = analysis.stats || {};
  const hypotheses = asArray(stats.hypotheses);
  const cases = asArray(analysis.cases);
  const factors = asArray(analysis.factors);
  const issues = asArray(analysis.issues);
  const bad = cases.filter((item) => item.kind === 'bad').length;
  const good = cases.filter((item) => item.kind === 'good').length;
  const exploratory = factors.filter((item) => item.status === 'exploratory').length;

  return `
    <section class="section">
      <div class="stat-grid">
        ${statCard('主指标', stats.primary_metric || '—', `${hypotheses.length} 个假设`, true)}
        ${statCard('坏例 / 好例', `${bad} / ${good}`, `共 ${cases.length} 条案例`)}
        ${statCard('因子', factors.length, `exploratory ${exploratory}`)}
        ${statCard('问题', issues.length, `scientific ${issues.filter((item) => item.root_cause === 'scientific').length}`)}
      </div>
    </section>
    ${hypotheses.length ? `<section class="section">
      <div class="section-head">
        <div><div class="section-title">主检验</div><div class="section-sub">stats.json / hypotheses</div></div>
      </div>
      <div class="table-wrap"><table class="analysis-table">
        <thead><tr><th>H</th><th>metric</th><th>mean diff</th><th>95% CI</th><th>p</th><th>adjusted p</th><th>outcome</th></tr></thead>
        <tbody>${hypotheses.map((h) => {
          const ci = asArray(h.ci95);
          return `<tr>
            <td class="mono">${esc(h.id)}</td>
            <td>${esc(h.metric)}</td>
            <td class="mono">${fmtNumber(h.mean_diff)}</td>
            <td class="mono">${ci.length === 2 ? `[${fmtNumber(ci[0])}, ${fmtNumber(ci[1])}]` : '—'}</td>
            <td class="mono">${fmtNumber(h.p_value)}</td>
            <td class="mono">${fmtNumber(h.p_adjusted)}</td>
            <td><span class="tag ${h.outcome === 'supported' ? 'ok' : h.outcome === 'not_supported' ? 'fail' : 'warn'}">${esc(h.outcome)}</span></td>
          </tr>`;
        }).join('')}</tbody>
      </table></div>
    </section>` : ''}
    ${cases.length ? `<section class="section">
      <div class="section-head">
        <div><div class="section-title">坏例 / 好例</div><div class="section-sub">cases.jsonl · 证据级，不是结论</div></div>
        <span class="section-sub">bad ${bad} · good ${good}</span>
      </div>
      <div class="table-wrap"><table class="analysis-table">
        <thead><tr><th>case</th><th>kind</th><th>source</th><th>observation</th><th>gap</th><th>证据</th></tr></thead>
        <tbody>${cases.map((item) => {
          const source = item.source || {};
          return `<tr>
            <td class="mono">${esc(item.case_id)}</td>
            <td><span class="tag ${item.kind === 'bad' ? 'fail' : 'ok'}">${esc(item.kind)}</span></td>
            <td class="mono">${esc(source.cell_id)}${source.seed !== undefined ? ` · seed ${esc(source.seed)}` : ''}</td>
            <td>${esc(item.observation)}</td>
            <td class="muted">${esc(item.gap)}</td>
            <td class="mono small">${asArray(item.evidence).map((path) => esc(path)).join('<br>')}</td>
          </tr>`;
        }).join('')}</tbody>
      </table></div>
    </section>` : ''}
    ${factors.length ? `<section class="section">
      <div class="section-head">
        <div><div class="section-title">因子与反馈</div><div class="section-sub">factors.jsonl · 因子是解释，反馈只提议</div></div>
      </div>
      <div class="factor-grid">${factors.map(renderFactor).join('')}</div>
    </section>` : ''}
    ${issues.length ? `<section class="section">
      <div class="section-head">
        <div><div class="section-title">问题</div><div class="section-sub">issues.jsonl</div></div>
      </div>
      <div class="table-wrap"><table class="analysis-table">
        <thead><tr><th>issue</th><th>root_cause</th><th>severity</th><th>impact</th><th>action</th></tr></thead>
        <tbody>${issues.map((item) => `<tr>
          <td class="mono">${esc(item.issue_id)}</td>
          <td><span class="tag">${esc(item.root_cause)}</span></td>
          <td><span class="tag ${item.severity === 'blocker' ? 'fail' : item.severity === 'major' ? 'warn' : ''}">${esc(item.severity)}</span></td>
          <td>${esc(item.impact)}</td>
          <td>${esc(item.action)}</td>
        </tr>`).join('')}</tbody>
      </table></div>
    </section>` : ''}
    ${analysis.report ? `<section class="section">
      <details class="card report-card">
        <summary>report.md</summary>
        <pre class="report-pre">${esc(analysis.report)}</pre>
      </details>
    </section>` : ''}`;
}

function researchAnalysisTab(detail, experiments) {
  const analysis = detail.analysis || {};
  const cases = asArray(analysis.cases);
  const factors = asArray(analysis.factors);
  const findings = asArray(analysis.findings);
  const sections = experiments.map((exp) => {
    const metrics = Object.entries(exp.metrics || {});
    const plan = exp.analysis_plan || {};
    const metricRows = metrics.map(([name, metric]) => {
      const baseline = metric.baseline || {};
      const candidate = metric.candidate || {};
      const delta = metric.paired_delta || {};
      const ci = asArray(metric.ci95 || metric.confidence_interval);
      const p = metric.p_adjusted ?? metric.p_value ?? (metric.test || {}).p_value;
      const consistency = metric.direction_consistency;
      return `<tr>
        <td class="mono">${esc(name)}</td>
        <td class="mono">${fmtNumber(baseline.mean)}</td>
        <td class="mono">${fmtNumber(candidate.mean)}</td>
        <td class="mono">${fmtNumber(delta.mean)}</td>
        <td class="mono">${ci.length === 2 ? `[${fmtNumber(ci[0])}, ${fmtNumber(ci[1])}]` : '—'}</td>
        <td class="mono">${fmtNumber(p)}</td>
        <td class="mono">${consistency === null || consistency === undefined ? '—' : `${Math.round(Number(consistency) * 100)}%`}</td>
      </tr>`;
    }).join('');
    const findingRows = asArray(exp.findings).map((item) => `<tr>
      <td class="mono">${esc(item.finding_id || item.issue_id || '—')}</td>
      <td><span class="tag">${esc(item.category || '—')}</span></td>
      <td><span class="tag ${item.severity === 'major' || item.severity === 'critical' ? 'fail' : item.severity === 'minor' ? 'warn' : ''}">${esc(item.severity || '—')}</span></td>
      <td>${esc(item.description || item.reason || '')}</td>
      <td class="mono small">${asArray(item.evidence_refs || item.evidence).map((ref) => esc(ref)).join('<br>')}</td>
    </tr>`).join('');
    const expCases = asArray(exp.cases);
    const expFactors = asArray(exp.factors);
    return `<section class="section">
      <div class="section-head">
        <div>
          <div class="section-title">${esc(exp.experiment_id || exp.run_id || 'experiment')}</div>
          <div class="section-sub">${esc(exp.hypothesis_id || '—')} · ${esc(exp.experiment_kind || '—')} · run ${esc(exp.run_id || '—')}</div>
        </div>
        <div class="badges" style="margin-top:0">
          <span class="badge">seeds <b>${esc(exp.seed_count ?? '—')}</b></span>
          <span class="badge">metrics <b>${metrics.length}</b></span>
          <span class="badge">findings <b>${asArray(exp.findings).length}</b></span>
        </div>
      </div>
      <div class="stack">
        <div class="card" style="padding:14px 16px">
          <div class="badges" style="margin-top:0">
            <span class="badge">primary <b>${esc(exp.primary_metric || plan.primary_metric || '—')}</b></span>
            ${plan.analysis_unit ? `<span class="badge">unit <b>${esc(plan.analysis_unit)}</b></span>` : ''}
            ${plan.test ? `<span class="badge">test <b>${esc(plan.test)}</b></span>` : ''}
            ${plan.multiplicity_correction ? `<span class="badge">multiplicity <b>${esc(plan.multiplicity_correction)}</b></span>` : ''}
          </div>
          ${metrics.length ? `<div class="table-wrap" style="margin-top:14px"><table class="analysis-table">
            <thead><tr><th>metric</th><th>baseline</th><th>candidate</th><th>paired Δ</th><th>CI</th><th>adjusted p</th><th>direction</th></tr></thead>
            <tbody>${metricRows}</tbody>
          </table></div>` : emptyCard('该实验没有可展示的指标统计。')}
        </div>
        ${findingRows ? `<div class="card" style="padding:14px 16px">
          <div class="section-title" style="margin-bottom:10px">Findings</div>
          <div class="table-wrap"><table class="analysis-table">
            <thead><tr><th>finding</th><th>category</th><th>severity</th><th>description</th><th>evidence</th></tr></thead>
            <tbody>${findingRows}</tbody>
          </table></div>
        </div>` : ''}
        ${expCases.length ? `<details class="card report-card"><summary>Cases (${expCases.length})</summary>
          <div class="table-wrap"><table class="analysis-table">
            <thead><tr><th>case</th><th>kind</th><th>observation</th><th>gap</th></tr></thead>
            <tbody>${expCases.map((item) => `<tr>
              <td class="mono">${esc(item.case_id)}</td>
              <td><span class="tag ${item.kind === 'bad' ? 'fail' : 'ok'}">${esc(item.kind || '—')}</span></td>
              <td>${esc(item.observation || '')}</td>
              <td class="muted">${esc(item.gap || '')}</td>
            </tr>`).join('')}</tbody>
          </table></div>
        </details>` : ''}
        ${expFactors.length ? `<details class="card report-card"><summary>Factors (${expFactors.length})</summary>
          <div class="factor-grid" style="padding:14px">${expFactors.map(renderFactor).join('')}</div>
        </details>` : ''}
        ${exp.report ? `<details class="card report-card"><summary>analysis report</summary>
          <div class="result-body" style="padding:14px">${renderMarkdown(exp.report)}</div>
        </details>` : ''}
      </div>
    </section>`;
  }).join('');
  return `
    <section class="section">
      <div class="stat-grid">
        ${statCard('实验分析', experiments.length, `findings ${findings.length}`, true)}
        ${statCard('案例', cases.length, `cases.jsonl · 聚合`)}
        ${statCard('因子', factors.length, `factors.jsonl · 聚合`)}
        ${statCard('主指标', (experiments[experiments.length - 1] || {}).primary_metric || '—', '来自 stats.json')}
      </div>
    </section>
    ${sections}`;
}

function renderFactor(factor) {
  const feedback = factor.feedback || {};
  return `<div class="card factor-card">
    <div class="factor-top">
      <span class="mono factor-id">${esc(factor.factor_id)}</span>
      <span class="tag ${factor.status === 'confirmatory' ? 'ok' : 'warn'}">${esc(factor.status)}</span>
      <span class="tag">${esc(factor.level)}</span>
      <span class="tag">confidence ${esc(factor.confidence)}</span>
    </div>
    <div class="factor-statement">${esc(factor.statement)}</div>
    <div class="factor-meta"><b>机制</b> ${esc(factor.mechanism)}</div>
    <div class="factor-meta"><b>supports</b> ${chipList(factor.supports)}</div>
    <div class="factor-meta"><b>controls</b> ${chipList(factor.controls)}</div>
    <div class="factor-meta"><b>可证伪</b> ${esc(factor.falsification)}</div>
    <div class="feedback-box">
      <div class="feedback-head">
        反馈
        <span class="tag ${feedback.status === 'proposed' ? 'warn' : 'ok'}">${esc(feedback.status || '—')}</span>
        ${feedback.requires_plan_revision ? '<span class="tag fail">需改协议</span>' : ''}
      </div>
      <div>${esc(feedback.action || '—')}</div>
      <div class="muted mono small">target: ${esc(feedback.target || '—')}</div>
      <div class="muted small">verification: ${esc(feedback.verification || '—')}</div>
    </div>
  </div>`;
}

function chipList(values) {
  const items = asArray(values);
  if (!items.length) return '<span class="muted">—</span>';
  return items.map((value) => `<span class="tag mono">${esc(value)}</span>`).join(' ');
}

function fmtNumber(value) {
  if (value === null || value === undefined) return '—';
  const number = Number(value);
  if (!Number.isFinite(number)) return esc(value);
  if (number !== 0 && Math.abs(number) < 0.001) return number.toExponential(2);
  return number.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
}

function statCard(label, value, sub, small = false) {
  return `<div class="stat-card">
    <div class="stat-label">${esc(label)}</div>
    <div class="stat-value ${small ? 'small' : ''}">${esc(value)}</div>
    <div class="stat-sub">${esc(sub)}</div>
  </div>`;
}

function renderStepper(detail) {
  const runState = detail.state || {};
  const gates = Object.fromEntries(asArray(detail.gates).map((gate) => [gate.stage, gate]));
  const current = runState.stage;
  return `<section class="section"><div class="card stepper-card">
    <div class="stepper">
      ${STAGES.map((stage) => {
        const gate = gates[stage];
        const cls = gate ? verdictClass(gate.verdict) : 'pending';
        const running = current === stage && runState.status === 'RUNNING';
        return `<div class="stage ${cls} ${running ? 'running current' : ''} ${current === stage ? 'current' : ''}">
          <div class="stage-dot">${gate ? verdictIcon(gate.verdict) : STAGES.indexOf(stage) + 1}</div>
          <div class="stage-name">${esc(stage)}</div>
          <div class="stage-verdict">${gate ? esc(gate.verdict || '—') : esc(STAGE_LABELS[stage])}</div>
        </div>`;
      }).join('')}
    </div>
    <div class="badges" style="margin-top:20px">
      <span class="badge">created <b>${esc(formatDate(runState.created_at))}</b></span>
      <span class="badge">updated <b>${esc(formatDate(runState.updated_at))}</b></span>
      <span class="badge">supplement <b>${esc(runState.supplement_round ?? 0)}</b></span>
      <span class="badge">deep read <b>${esc(runState.deep_read_round ?? 0)}</b></span>
    </div>
  </div></section>`;
}

function renderGate(gate, index = 0) {
  const cls = verdictClass(gate.verdict);
  const checks = asArray(gate.checks);
  const artifacts = asArray(gate.artifacts);
  const files = collectFiles(state.detail && state.detail.files);
  return `<div class="gate-card card ${index < 2 ? 'open' : ''}" data-gate="${esc(gate.stage)}">
    <div class="gate-head">
      <span class="verdict ${cls}">${esc(gate.verdict || '—')}</span>
      <span class="gate-id">${esc(gate.stage)}</span>
      <span class="gate-time">${esc(formatDate(gate.at))}</span>
      <button class="gate-toggle" data-action="toggle-gate" data-stage="${esc(gate.stage)}" title="展开/收起">${icon('chevron')}</button>
    </div>
    <div class="gate-body">
      ${checks.length ? checks.map(renderCheck).join('') : '<div class="check"><span class="check-icon">·</span><div class="check-main"><div class="check-detail">空阶段，无检查项。</div></div></div>'}
      ${artifacts.length ? `<div class="artifact-row">${artifacts.map((path) => {
        const exists = files.has(path);
        return exists
          ? `<button class="artifact" data-action="open-artifact" data-path="${esc(path)}">${icon('file')} ${esc(path)}</button>`
          : `<span class="artifact">${icon('file')} ${esc(path)}</span>`;
      }).join('')}</div>` : ''}
    </div>
  </div>`;
}

function renderCheck(check) {
  const ok = Boolean(check.ok);
  const severity = String(check.severity || 'fail');
  const cls = ok ? 'ok' : (severity === 'warn' ? 'warn' : 'bad');
  return `<div class="check ${cls}">
    <span class="check-icon">${ok ? '✓' : (severity === 'warn' ? '!' : '×')}</span>
    <div class="check-main">
      <div class="check-id">${esc(check.id || '—')}</div>
      ${check.detail ? `<div class="check-detail">${esc(check.detail)}</div>` : ''}
    </div>
  </div>`;
}

function renderHistory(entry) {
  const event = String(entry.event || '');
  const cls = event === 'PASS' ? 'pass' : event === 'WARN' ? 'warn' : event === 'FAIL' ? 'fail' : '';
  return `<div class="timeline-item">
    <span class="timeline-dot ${cls}"></span>
    <div>
      <div class="timeline-line">
        <span class="timeline-stage">${esc(entry.stage || '—')}</span>
        <span class="timeline-event">${esc(event || '—')}</span>
        <span class="timeline-time">${esc(formatDate(entry.at))}</span>
      </div>
      ${entry.detail ? `<div class="timeline-detail">${esc(entry.detail)}</div>` : ''}
      ${asArray(entry.issue_ids).length ? `<div class="timeline-detail">issues: ${esc(entry.issue_ids.join(', '))}</div>` : ''}
    </div>
  </div>`;
}

function renderJobCard(job) {
  const events = asArray(job.events);
  const cls = job.status === 'error' ? 'fail' : job.status === 'running' ? 'running' : 'ok';
  return `<section class="section">
    <div class="section-head">
      <div>
        <div class="section-title">当前任务</div>
        <div class="section-sub">后台线程 / 自动刷新</div>
      </div>
      <span class="badge ${cls}">${esc(job.status || '—')}</span>
    </div>
    <div class="card" style="padding:14px 16px">
      <div class="badges" style="margin-top:0">
        <span class="badge">mode <b>${esc(job.mode || 'run')}</b></span>
        <span class="badge">events <b>${events.length}</b></span>
        <span class="badge">started <b>${esc(formatDate(job.started_at))}</b></span>
      </div>
      ${job.error ? `<div class="check bad" style="margin-top:10px"><span class="check-icon">×</span><div class="check-main"><div class="check-detail">${esc(job.error)}</div></div></div>` : ''}
      <div style="margin-top:12px"><button class="btn ghost" data-action="tab" data-tab="logs">${icon('terminal')} 查看日志</button></div>
    </div>
  </section>`;
}

function emptyCard(message) {
  return `<div class="card" style="padding:22px;color:var(--muted);font-size:12px;line-height:1.6">${esc(message)}</div>`;
}

/* ------------------------------------------------------------------ files */

function filesTab(detail) {
  const children = asArray(detail.files && detail.files.children);
  return `<div class="files-layout">
    <section class="card tree-panel">
      ${children.length ? renderTree(children, 0) : '<div class="hint" style="margin:4px">run 目录还是空的。</div>'}
    </section>
    <section class="card file-viewer">${renderFileViewer()}</section>
  </div>`;
}

function renderTree(nodes, depth) {
  return nodes.map((node) => {
    if (node.type === 'dir') {
      const count = countFiles(node);
      return `<details class="tree-dir" ${depth < 2 || containsSelected(node) ? 'open' : ''}>
        <summary>${icon('chevron', 'chev')}${icon('folder')}<span>${esc(node.name || 'run')}</span><span class="file-count">${count}</span></summary>
        <div class="tree-children">${renderTree(asArray(node.children), depth + 1)}</div>
      </details>`;
    }
    const active = state.filePath === node.path ? 'active' : '';
    return `<button class="tree-file ${active}" data-action="open-file" data-path="${esc(node.path)}">
      ${icon('file')}<span>${esc(node.name)}</span><span class="size">${formatBytes(node.size)}</span>
    </button>`;
  }).join('');
}

function containsSelected(node) {
  if (node.type === 'file') return node.path === state.filePath;
  return asArray(node.children).some(containsSelected);
}

function renderFileViewer() {
  if (state.fileLoading) {
    return `<div class="file-head"><div class="file-path">读取中…</div></div><div class="code-view"><div class="gutter"></div><pre class="code"> </pre></div>`;
  }
  if (!state.fileData) {
    return `<div class="empty-wrap" style="min-height:360px"><div class="empty-state">
      <div class="empty-orb" style="width:62px;height:62px;margin-bottom:16px"></div>
      <div class="empty-title" style="font-size:16px">选择一个文件</div>
      <div class="empty-sub">左侧是 run 目录的完整快照。点击 JSON / JSONL / Markdown / 日志查看内容。</div>
    </div></div>`;
  }
  const data = state.fileData;
  const runId = encodeURIComponent(state.selectedId);
  const filePath = encodeURIComponent(data.path);
  let content = data.content || '';
  if (!data.truncated && data.path.endsWith('.json')) {
    try {
      content = JSON.stringify(JSON.parse(content), null, 2);
    } catch (_) {
      // keep raw JSON if it is incomplete or invalid
    }
  }
  return `<div class="file-head">
    <div style="min-width:0">
      <div class="file-path">${esc(data.path)}</div>
      <div class="file-sub">${formatBytes(data.size)} · ${data.lines ?? '—'} lines · ${esc(data.mime || '')}</div>
    </div>
    <div class="file-actions">
      <button class="icon-btn" data-action="refresh-file" title="重新读取">${icon('refresh')}</button>
      <button class="icon-btn" data-action="copy-file" title="复制内容">${icon('copy')}</button>
      <a class="icon-btn" href="/api/runs/${runId}/file?path=${filePath}&download=1" title="下载">${icon('download')}</a>
    </div>
  </div>
  ${data.truncated ? `<div class="truncate-note">文件超过 2 MB，只显示前 2 MB。完整内容请下载。</div>` : ''}
  ${data.binary
    ? `<div class="empty-wrap" style="min-height:320px"><div class="empty-state"><div class="empty-title" style="font-size:16px">二进制文件</div><div class="empty-sub">浏览器控制台不预览 ${esc(data.mime || 'binary')}，请使用下载。</div></div></div>`
    : renderCode(content)}`;
}

function renderCode(text) {
  const lines = text.split('\n');
  if (lines.length <= 2000) {
    const gutter = lines.map((_, index) => index + 1).join('\n');
    return `<div class="code-view"><pre class="gutter">${gutter}</pre><pre class="code">${esc(text)}</pre></div>`;
  }
  return `<div class="code-view"><pre class="code">${esc(text)}</pre></div>`;
}

function collectFiles(node, set = new Set()) {
  if (!node) return set;
  if (node.type === 'file') {
    set.add(node.path);
  } else {
    asArray(node.children).forEach((child) => collectFiles(child, set));
  }
  return set;
}

function countFiles(node) {
  if (!node) return 0;
  if (node.type === 'file') return 1;
  return asArray(node.children).reduce((total, child) => total + countFiles(child), 0);
}

async function openFile(path) {
  if (!state.selectedId) return;
  const runId = state.selectedId;
  state.tab = 'files';
  state.filePath = path;
  state.fileData = null;
  state.fileLoading = true;
  renderMain();
  try {
    const data = await api(`/api/runs/${encodeURIComponent(runId)}/file?path=${encodeURIComponent(path)}`);
    if (state.selectedId === runId && state.filePath === path) state.fileData = data;
  } catch (error) {
    showToast(`读取文件失败：${error.message}`, 'error');
  } finally {
    if (state.selectedId === runId) {
      state.fileLoading = false;
      renderMain();
    }
  }
}

function refreshFile() {
  if (state.filePath) openFile(state.filePath);
}

/* ------------------------------------------------------------------ task */

function taskTab(detail) {
  const task = detail.task || {};
  const runState = detail.state || {};
  const budgetInfo = detail.budget || {};
  const budget = budgetInfo.effective || task.budget || {};
  const used = budgetInfo.used || runState.budget_used || {};
  const amendments = budgetInfo.amendments;
  const leg = budgetInfo.ledger || {};
  return `<div class="stack">
    <section class="section">
      <div class="section-head">
        <div><div class="section-title">任务</div><div class="section-sub">task.yaml · 创建后冻结</div></div>
      </div>
      <div class="card">
        <div class="task-question">${esc(cleanText(task.question || '（没有 question 字段）'))}</div>
        <div class="kv-grid">
          ${kvCell('task_id', task.task_id)}
          ${kvCell('domain', task.domain)}
          ${kvCell('created_at', formatDate(runState.created_at))}
          ${kvCell('run_id', detail.run_id)}
          ${kvCell('status', statusMeta(runState.status).label)}
          ${kvCell('deliverables', asArray(task.deliverables).join(' · ') || '—')}
        </div>
      </div>
    </section>
    <section class="section">
      <div class="section-head">
        <div><div class="section-title">预算</div><div class="section-sub">有效上限（含追加修订） / 实际用量</div></div>
        ${amendments ? `<span class="tag warn">已追加 ${esc(amendments.additional_wall_minutes || 0)} 分钟 · $${esc(amendments.additional_cost_usd || 0)}</span>` : ''}
      </div>
      <div class="card budget-list">
        ${budgetRow('LLM 调用', used.llm_calls ?? leg.calls ?? 0, budget.max_llm_calls)}
        ${budgetRow('工具调用', used.tool_calls, budget.max_tool_calls)}
        ${budgetRow('墙钟分钟', fmtNumber(used.wall_minutes), budget.max_wall_minutes)}
        ${budgetRow('成本 USD', fmtNumber(used.cost_usd), budget.max_cost_usd)}
        ${budgetRow('实验单元', used.experiment_cells ?? 0, budget.max_experiment_cells)}
        ${budgetRow('论文数', '—', budget.max_papers)}
      </div>
      ${amendments ? `<div class="hint" style="margin-top:10px">预算修订记录来自 research/budget_amendments.json：墙钟 +${esc(amendments.additional_wall_minutes || 0)} 分钟，费用 +$${esc(amendments.additional_cost_usd || 0)}，实验单元 +${esc(amendments.additional_experiment_cells || 0)}。</div>` : ''}
    </section>
    ${task.background || task.notes ? `<section class="section">
      <div class="section-head"><div><div class="section-title">背景与备注</div></div></div>
      <div class="card" style="padding:18px 20px;line-height:1.7;color:var(--muted)">${esc(cleanText(task.background || ''))}${task.notes ? `<div style="margin-top:10px">${esc(cleanText(task.notes))}</div>` : ''}</div>
    </section>` : ''}
    <section class="section">
      <div class="section-head"><div><div class="section-title">原始 YAML</div></div></div>
      <div class="card">${renderCode(detail.task_yaml || '# task.yaml not found')}</div>
    </section>
  </div>`;
}

function kvCell(key, value) {
  return `<div class="kv-cell"><div class="kv-key">${esc(key)}</div><div class="kv-value">${esc(value ?? '—')}</div></div>`;
}

function budgetRow(label, used, max) {
  const hasMax = Number.isFinite(Number(max)) && max !== undefined && max !== null;
  const usedNumber = Number(used);
  const pct = hasMax && Number(max) > 0 && Number.isFinite(usedNumber)
    ? Math.max(0, Math.min(100, (usedNumber / Number(max)) * 100))
    : 0;
  return `<div class="budget-row">
    <div class="budget-top"><span class="budget-name">${esc(label)}</span><span class="budget-num">${esc(used ?? '—')} / ${esc(max ?? '—')}</span></div>
    <div class="budget-bar"><div class="budget-fill" style="width:${pct}%"></div></div>
  </div>`;
}

/* ------------------------------------------------------------------ logs */

function logsTab(detail) {
  const job = detail.job;
  const events = asArray(job && job.events);
  const history = asArray(detail.state && detail.state.history);
  return `<div class="grid-2">
    <section class="section">
      <div class="section-head">
        <div><div class="section-title">运行日志</div><div class="section-sub">本次后台任务的实时事件</div></div>
        ${job ? `<span class="badge ${job.status === 'error' ? 'fail' : job.status === 'running' ? 'running' : 'ok'}">${esc(job.status || '—')}</span>` : ''}
      </div>
      <div class="card log-list">
        ${events.length ? events.map(renderJobEvent).join('') : `<div class="hint" style="margin:8px 0">${job && job.status === 'running' ? '已提交，等待第一个阶段完成…' : '还没有本次后台任务日志。点击右上角“运行”开始。'}</div>`}
        ${job && job.error ? `<div class="log-row"><span class="log-time">—</span><span class="log-kind abort">ERROR</span><span class="log-msg">${esc(job.error)}</span></div>` : ''}
      </div>
    </section>
    <section class="section">
      <div class="section-head"><div><div class="section-title">状态历史</div><div class="section-sub">state.json / history</div></div></div>
      <div class="card timeline" style="padding:10px 14px">${history.length ? history.slice().reverse().map(renderHistory).join('') : '<div class="hint" style="margin:8px 0">还没有状态历史。</div>'}</div>
    </section>
  </div>`;
}

function renderJobEvent(event) {
  const type = event.type || 'event';
  const kind = type === 'stage' ? (event.stage || 'stage') : type;
  let message = '';
  if (type === 'stage') {
    message = `${event.stage} ${event.verdict || ''}`;
    if (event.attempt) message += ` · attempt ${event.attempt}/${event.max_attempts || '?'}`;
    if (event.status === 'WAITING_HUMAN') message += ' · 等待人工';
  } else if (type === 'supplement') {
    message = `证据不足，触发定向补充检索 round ${event.round ?? '?'}`;
  } else if (type === 'deep_read') {
    message = `触发深度阅读 round ${event.round ?? '?'}`;
  } else if (type === 'abort') {
    message = `运行中止：${event.reason || 'unknown'}`;
  } else {
    message = JSON.stringify(event);
  }
  return `<div class="log-row">
    <span class="log-time">${esc(formatDate(event.at).split(' ').pop())}</span>
    <span class="log-kind ${esc(type)}">${esc(kind)}</span>
    <span class="log-msg">${esc(message)}</span>
  </div>`;
}

/* ------------------------------------------------------------------ modals */

function openModal(html) {
  $('#modal-root').innerHTML = `<div class="modal-layer"><div class="modal-backdrop" data-action="close-modal"></div><div class="modal">${html}</div></div>`;
}

function closeModal() {
  $('#modal-root').innerHTML = '';
}

function modalShell({ eyebrow = '', title, subtitle = '', body, footer }) {
  return `<div class="modal-head">
    <div><div class="eyebrow">${esc(eyebrow)}</div><h2>${esc(title)}</h2>${subtitle ? `<p>${esc(subtitle)}</p>` : ''}</div>
    <button class="icon-btn" data-action="close-modal" title="关闭">${icon('x')}</button>
  </div>
  <div class="modal-body">${body}</div>
  <div class="modal-foot">${footer || '<button class="btn" data-action="close-modal">关闭</button>'}</div>`;
}

async function openNewRunModal() {
  if (!state.tasks.length) {
    try {
      const data = await api('/api/tasks');
      state.tasks = data.tasks || [];
    } catch (error) {
      showToast(`读取任务模板失败：${error.message}`, 'error');
    }
  }
  const templates = state.tasks;
  const config = state.config || {};
  const body = `<div>
    <div class="segmented">
      <label><input type="radio" name="new-run-mode" value="template" checked><span>从模板</span></label>
      <label><input type="radio" name="new-run-mode" value="yaml"><span>粘贴 YAML</span></label>
    </div>
    <div id="new-run-template-pane">
      ${templates.length ? `<div class="template-list">${templates.map((task, index) => `
        <label class="template-card ${task.error ? 'invalid' : ''}">
          <input type="radio" name="new-run-template" value="${esc(task.path)}" ${index === 0 ? 'checked' : ''}>
          <span class="template-main">
            <span class="template-id">${esc(task.task_id || task.path)}</span>
            <span class="template-q">${esc(task.question || task.error || '（无法解析任务）')}</span>
            <span class="template-path">${esc(task.path)}</span>
          </span>
        </label>`).join('')}</div>` : '<div class="hint">没有找到 configs/ 或 evals/tasks/ 下的任务模板。</div>'}
    </div>
    <div id="new-run-yaml-pane" hidden>
      <textarea class="input-area" id="new-run-yaml" spellcheck="false">${esc(DEFAULT_TASK_YAML)}</textarea>
    </div>
    <div class="form-row" style="margin-top:14px">
      <label class="inline-check"><input type="checkbox" id="new-run-research" checked> 研究模式（workflow=research，启用 LIT/PLAN/EXP 研究阶段）</label>
    </div>
    <label class="field" style="margin-top:12px">
      <span>本地数据快照路径（可选，项目内相对路径）</span>
      <input type="text" id="new-run-dataset" placeholder="例如 datasets/sms_spam_collection.csv">
    </label>
    <div class="hint">创建后会复制 task.yaml 到 <b>runs/&lt;run_id&gt;/</b>；如任务声明 dataset_input，可在此提供项目内数据文件作为 inputs/dataset 快照。运行采用当前研究流水线。</div>
  </div>`;
  openModal(modalShell({
    eyebrow: 'new run',
    title: '新建运行',
    subtitle: '从现有模板开始，或直接粘贴一份 task.yaml。',
    body,
    footer: `<span class="spacer">task.yaml 会先过 task schema 校验</span>
      <button class="btn" data-action="close-modal">取消</button>
      <button class="btn primary" data-action="create-run">${icon('plus')} 创建</button>`,
  }));
}

async function createRun() {
  if (state.creating) return;
  const mode = ($('input[name="new-run-mode"]:checked') || {}).value || 'template';
  const body = {
    research: Boolean(($('#new-run-research') || {}).checked),
  };
  const datasetPath = (($('#new-run-dataset') || {}).value || '').trim();
  if (datasetPath) body.dataset_path = datasetPath;
  if (mode === 'template') {
    const selected = $('input[name="new-run-template"]:checked');
    if (!selected) {
      showToast('请选择一个任务模板', 'warn');
      return;
    }
    body.task_path = selected.value;
  } else {
    const yaml = ($('#new-run-yaml') || {}).value || '';
    if (!yaml.trim()) {
      showToast('请粘贴 task.yaml', 'warn');
      return;
    }
    body.task_yaml = yaml;
  }
  state.creating = true;
  const button = $('[data-action="create-run"]');
  if (button) button.disabled = true;
  try {
    const result = await api('/api/runs', { method: 'POST', body: JSON.stringify(body) });
    closeModal();
    showToast(`已创建 ${result.run_id}`, 'ok');
    await refreshRuns();
    await selectRun(result.run_id, { silent: true });
  } catch (error) {
    showToast(`创建失败：${error.message}`, 'error');
  } finally {
    state.creating = false;
    const next = $('[data-action="create-run"]');
    if (next) next.disabled = false;
  }
}

async function showConfigModal() {
  let data;
  try {
    data = await api('/api/settings');
  } catch (error) {
    showToast(`读取设置失败：${error.message}`, 'error');
    return;
  }
  const specs = data.specs || {};
  const values = data.settings || {};
  const secrets = data.secrets || {};
  const fields = Object.entries(specs).map(([key, spec]) => renderSettingField(key, spec, values[key], secrets[key])).join('');
  const body = `<div class="settings-form">${fields}</div>
    <div class="hint">保存后立即生效，并写入 <b>${esc(data.path || '')}</b>（已 gitignore，仅本机）。
    API key 只写不读；留空表示保持不变，勾选「清除」才会删除。默认只监听 127.0.0.1。</div>`;
  openModal(modalShell({
    eyebrow: 'runtime',
    title: '运行设置',
    subtitle: '切换 PLAN/EXP/DIAG 后端与 LLM/OpenCode 参数。',
    body,
    footer: `<span class="spacer">改动会应用到下一次运行</span>
      <button class="btn" data-action="close-modal">取消</button>
      <button class="btn primary" data-action="save-settings">${icon('check')} 保存设置</button>`,
  }));
}

function renderSettingField(key, spec, value, secretSet) {
  const label = esc(spec.label || key);
  const current = value === undefined || value === null ? '' : String(value);
  if (spec.secret) {
    return `<label class="field">
      <span>${label} ${secretSet ? '<span class="tag ok">已设置</span>' : '<span class="tag">未设置</span>'}</span>
      <input type="password" data-setting="${esc(key)}" data-secret="1" autocomplete="new-password"
             placeholder="${secretSet ? '留空保持不变' : '输入新值'}">
      <span class="inline-check"><input type="checkbox" id="clear-${esc(key)}"> 清除</span>
    </label>`;
  }
  if (spec.choices) {
    const options = spec.choices.map((choice) => `<option value="${esc(choice)}" ${choice === current ? 'selected' : ''}>${esc(choice)}</option>`).join('');
    return `<label class="field"><span>${label}</span><select data-setting="${esc(key)}">${options}</select></label>`;
  }
  if (spec.type === 'bool') {
    const checked = current.toLowerCase() === 'true' || current === '1';
    return `<label class="field"><span>${label}</span>
      <span class="inline-check"><input type="checkbox" data-setting="${esc(key)}" ${checked ? 'checked' : ''}> 启用</span>
    </label>`;
  }
  const type = spec.type === 'int' || spec.type === 'float' ? 'number' : 'text';
  const step = spec.type === 'float' ? 'any' : '1';
  const min = spec.min !== null && spec.min !== undefined ? `min="${spec.min}"` : '';
  const max = spec.max !== null && spec.max !== undefined ? `max="${spec.max}"` : '';
  return `<label class="field"><span>${label}</span>
    <input type="${type}" data-setting="${esc(key)}" value="${esc(current)}" ${min} ${max} step="${step}">
  </label>`;
}

async function saveSettings() {
  const settings = {};
  $$('[data-setting]').forEach((el) => {
    const key = el.dataset.setting;
    if (el.dataset.secret) {
      const clear = $(`#clear-${key}`);
      if (clear && clear.checked) {
        settings[key] = '';
      } else if (el.value.trim()) {
        settings[key] = el.value.trim();
      }
      return;
    }
    if (el.type === 'checkbox') {
      settings[key] = el.checked ? 'true' : 'false';
    } else {
      settings[key] = el.value;
    }
  });
  try {
    await api('/api/settings', { method: 'POST', body: JSON.stringify({ settings }) });
    state.config = await api('/api/config');
    closeModal();
    renderSidebar();
    showToast('设置已保存，下一次运行生效', 'ok');
  } catch (error) {
    showToast(`保存失败：${error.message}`, 'error');
  }
}

async function showSkillsModal() {
  let skills = state.skills;
  try {
    const data = await api('/api/skills');
    skills = data.skills || [];
    state.skills = skills;
    renderSidebar();
  } catch (error) {
    showToast(`读取技能失败：${error.message}`, 'error');
    return;
  }
  const body = skills.length ? skills.map((skill) => `
    <div class="skill-card">
      <h4>${esc(skill.name)}</h4>
      <p>${esc(skill.description || '')}</p>
      <details><summary>查看 SKILL.md</summary><pre>${esc(skill.body || '')}</pre></details>
    </div>`).join('') : '<div class="hint">没有找到 skills/ 下的技能。</div>';
  openModal(modalShell({ eyebrow: 'skills', title: '已加载技能', subtitle: '运行时会按阶段注入到对应 LLM 调用。', body }));
}

function showResultModal(title, text) {
  openModal(modalShell({
    eyebrow: 'validate',
    title,
    body: `<pre class="input-area" style="min-height:180px;margin-top:0;white-space:pre-wrap">${esc(text)}</pre>`,
  }));
}

/* ------------------------------------------------------------------ actions */

function formatHumanValue(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch (_) {
    return String(value);
  }
}

function humanReviewFormHtml(human) {
  const type = human.type || 'generic';
  if (type === 'protocol_review') return protocolReviewFormHtml(human);
  if (type === 'scientific_feedback') return scientificFeedbackFormHtml(human);
  if (type === 'dataset_clarification') return datasetClarificationFormHtml(human);
  if (type === 'research_decision') return researchDecisionFormHtml(human);
  if (type === 'budget') return budgetFormHtml(human);
  if (type === 'supervision_review') {
    return `<div class="hint">请确认已经复核 Supervisor / Protocol 阻断原因，并选择接受复核结果继续。</div>`;
  }
  return `<div class="hint">${esc(human.reason || '当前阶段等待人工处理后继续。')}</div>`;
}

function protocolReviewFormHtml(human) {
  const review = human.protocol_review || {};
  if (review.error) {
    return `<div class="hint">读取协议复核表单失败：${esc(review.error)}</div>`;
  }
  const candidates = asArray(review.candidates);
  if (!candidates.length) {
    return `<div class="hint">当前没有可填写的协议复核候选。</div>`;
  }
  const saved = review.answers || {};
  return candidates.map((candidate, candidateIndex) => {
    const hypothesisId = candidate.hypothesis_id;
    const savedAnswer = saved[hypothesisId] || {};
    const decision = savedAnswer.decision || 'continue';
    const savedFields = savedAnswer.fields || {};
    const questions = asArray(candidate.questions);
    const questionHtml = questions.map((question, questionIndex) => {
      const issueId = question.issue_id;
      const savedValue = (savedFields[issueId] || {}).value || '';
      const current = formatHumanValue(question.current_value);
      const recommendation = question.recommended_value === null || question.recommended_value === undefined
        ? ''
        : String(question.recommended_value);
      return `<div class="protocol-question">
        <div class="question-head">
          <b class="mono">${esc(issueId)}</b>
          <span class="tag">${esc(question.field || '')}</span>
          ${question.required ? '<span class="tag fail">必填</span>' : '<span class="tag">可选</span>'}
        </div>
        <div class="question-text"><b>问题：</b>${esc(question.question || question.reason || '')}</div>
        ${question.description ? `<div class="question-desc">${esc(question.description)}</div>` : ''}
        ${current ? `<details class="question-current"><summary>当前值</summary><pre>${esc(current)}</pre></details>` : ''}
        ${recommendation ? `<details class="question-recommended" open><summary>推荐值</summary><pre>${esc(recommendation)}</pre>
          <button type="button" class="btn ghost small" data-action="use-recommended" data-candidate-index="${candidateIndex}" data-question-index="${questionIndex}">采用推荐值</button>
        </details>` : ''}
        <textarea class="input-area compact" data-question-value data-candidate-index="${candidateIndex}" data-question-index="${questionIndex}"
          placeholder="${question.required ? '必填，请输入你的意见' : '可留空：留空将使用推荐值'}">${esc(savedValue)}</textarea>
      </div>`;
    }).join('');
    return `<div class="protocol-candidate">
      <div class="human-subhead">
        <span class="mono">${esc(hypothesisId)}</span>
        <span class="tag">${esc(candidate.kind || 'protocol')}</span>
        <span class="tag">${questions.length} 项</span>
      </div>
      <div class="human-reason">${esc(candidate.reason || '')}</div>
      <div class="protocol-claim">${esc(candidate.claim || '')}</div>
      <div class="form-row protocol-decision">
        <label class="inline-check"><input type="radio" name="protocol-decision-${candidateIndex}" value="continue" ${decision === 'continue' ? 'checked' : ''}> 继续修订并复审</label>
        <label class="inline-check"><input type="radio" name="protocol-decision-${candidateIndex}" value="stop" ${decision === 'stop' ? 'checked' : ''}> 终止该候选</label>
      </div>
      <div class="protocol-questions">${questionHtml}</div>
    </div>`;
  }).join('');
}

function scientificFeedbackFormHtml(human) {
  const feedback = human.scientific_feedback || {};
  const issues = asArray(feedback.issues).map((issue) => `<li><b class="mono">${esc(issue.issue_id || '')}</b> ${esc(issue.reason || '')}</li>`).join('');
  return `<div class="stack">
    <div class="hint">
      协议：<b class="mono">${esc(feedback.record_path || '')}</b><br>
      候选：<b class="mono">${esc(feedback.hypothesis_id || '')}</b><br>
      审核版本摘要：<b class="mono">${esc(feedback.record_sha256 || '')}</b>
    </div>
    ${issues ? `<ul>${issues}</ul>` : ''}
    <div class="hint">当前状态：${esc(feedback.verdict || '待人工复核')} · ${esc(feedback.review_reason || '')}</div>
    <label class="field"><span>人工修订意见（必填）</span>
      <textarea class="input-area" id="human-scientific-feedback" placeholder="请明确研究者希望如何修改科学设计、组别、测量、统计判据或执行映射">${esc(state.detail?.human_review?.scientific_feedback?.feedback || '')}</textarea>
    </label>
    <input type="hidden" id="human-scientific-hypothesis" value="${esc(feedback.hypothesis_id || '')}">
    <input type="hidden" id="human-scientific-record" value="${esc(feedback.record_sha256 || '')}">
  </div>`;
}

function datasetClarificationFormHtml(human) {
  const clarification = human.dataset_clarification || {};
  const recommended = clarification.recommended || null;
  return `<div class="stack">
    <div class="human-reason">${esc(clarification.question || human.reason || '')}</div>
    ${clarification.reason ? `<div class="hint">原因：${esc(clarification.reason)}</div>` : ''}
    ${recommended ? `<div class="hint">推荐数据源：<b>${esc(recommended.label || recommended.ref || recommended.source || '')}</b>${recommended.source ? `<br>来源：<span class="mono">${esc(recommended.source)}</span>` : ''}</div>` : ''}
    <label class="field"><span>你的决定</span>
      <textarea class="input-area compact" id="human-dataset-answer" placeholder="输入 y 使用推荐；输入 n 放弃确定数据源；或输入数据集名称 / UCI / OpenML ID / URL"></textarea>
    </label>
    <div class="hint">支持直接输入数据集名称、ID 或 URL；留空时仅在有推荐数据源时等同于 y。</div>
  </div>`;
}

function researchDecisionFormHtml(human) {
  const decision = human.research_decision || {};
  return `<div class="stack">
    <div class="human-reason">${esc(decision.reason || human.reason || '')}</div>
    <div class="hint">建议动作：<b class="mono">${esc(decision.proposed_action || '—')}</b></div>
    <div class="form-row">
      <label class="inline-check"><input type="radio" name="human-research-decision" value="approve" checked> 批准建议路线</label>
      <label class="inline-check"><input type="radio" name="human-research-decision" value="stop"> 停止当前研究</label>
    </div>
  </div>`;
}

function budgetFormHtml(human) {
  const budget = human.budget || {};
  return `<div class="stack">
    <div class="human-reason">${esc(human.reason || '')}</div>
    <div class="settings-form">
      <label class="field"><span>追加墙钟分钟</span><input type="number" id="human-add-minutes" min="0" step="any" value="${esc(budget.add_minutes ?? 0)}"></label>
      <label class="field"><span>追加费用（USD）</span><input type="number" id="human-add-cost" min="0" step="any" value="${esc(budget.add_cost_usd ?? 0)}"></label>
      <label class="field"><span>追加实验单元</span><input type="number" id="human-add-cells" min="0" step="1" value="${esc(budget.add_cells ?? 0)}"></label>
    </div>
    <div class="hint">追加预算只写入本次运行的预算修订记录，不修改冻结的任务快照。</div>
  </div>`;
}

function openHumanReviewModal() {
  const human = (state.detail && state.detail.human_review) || {};
  if (!human.required) {
    startJob('resume');
    return;
  }
  const body = humanReviewFormHtml(human);
  openModal(modalShell({
    eyebrow: 'human confirmation',
    title: human.title || '需要人工确认',
    subtitle: human.reason || '提交后恢复运行并在后台继续。',
    body,
    footer: `<span class="spacer">提交后会恢复运行并写入检查点</span>
      <button class="btn" data-action="close-modal">取消</button>
      <button class="btn primary" data-action="submit-human-review">${icon('check')} ${esc(humanActionLabel(human))}</button>`,
  }));
}

function collectHumanPayload(human) {
  const type = human.type || 'generic';
  if (type === 'protocol_review') {
    const candidates = asArray(human.protocol_review && human.protocol_review.candidates);
    const answers = {};
    candidates.forEach((candidate, candidateIndex) => {
      const checked = document.querySelector(`input[name="protocol-decision-${candidateIndex}"]:checked`);
      const decision = checked ? checked.value : 'continue';
      const fields = {};
      if (decision === 'continue') {
        asArray(candidate.questions).forEach((question, questionIndex) => {
          const el = document.querySelector(`[data-question-value][data-candidate-index="${candidateIndex}"][data-question-index="${questionIndex}"]`);
          let value = String((el && el.value) || '').trim();
          let source = 'user';
          if (!value) {
            const recommendation = question.recommended_value;
            if (!question.required && recommendation !== null && recommendation !== undefined) {
              value = String(recommendation);
              source = 'recommended';
            } else {
              throw new Error(`${candidate.hypothesis_id} · ${question.field || question.issue_id} 必须填写`);
            }
          }
          fields[question.issue_id] = { value, source };
        });
      }
      answers[candidate.hypothesis_id] = { decision, fields };
    });
    return { protocol_answers: answers };
  }
  if (type === 'scientific_feedback') {
    const feedback = String(($('#human-scientific-feedback') || {}).value || '').trim();
    if (!feedback) throw new Error('请填写科学协议人工修订意见');
    return {
      scientific_feedback: {
        hypothesis_id: ($('#human-scientific-hypothesis') || {}).value || '',
        record_sha256: ($('#human-scientific-record') || {}).value || '',
        feedback,
      },
    };
  }
  if (type === 'dataset_clarification') {
    const answer = String(($('#human-dataset-answer') || {}).value || '').trim();
    return { dataset_answer: answer };
  }
  if (type === 'research_decision') {
    const checked = document.querySelector('input[name="human-research-decision"]:checked');
    if (!checked) throw new Error('请选择批准建议路线或停止研究');
    return { decision: checked.value };
  }
  if (type === 'supervision_review') {
    return { decision: 'supervision-reviewed' };
  }
  if (type === 'budget') {
    const minutes = Number(($('#human-add-minutes') || {}).value || 0);
    const cost = Number(($('#human-add-cost') || {}).value || 0);
    const cells = Number(($('#human-add-cells') || {}).value || 0);
    if (![minutes, cost, cells].every((value) => Number.isFinite(value) && value >= 0)) {
      throw new Error('追加预算必须是非负数');
    }
    if (!Number.isInteger(cells)) throw new Error('追加实验单元必须是整数');
    if (!minutes && !cost && !cells) throw new Error('请至少追加一项预算后继续');
    return { add_minutes: minutes, add_cost_usd: cost, add_cells: cells };
  }
  return {};
}

async function submitHumanReview() {
  const human = (state.detail && state.detail.human_review) || {};
  let payload;
  try {
    payload = collectHumanPayload(human);
  } catch (error) {
    showToast(error.message, 'warn');
    return;
  }
  const ok = await startJob('resume', payload);
  if (ok) closeModal();
}

async function startJob(mode, extraBody = {}) {
  if (!state.selectedId) return false;
  const button = $(`[data-action="${mode}"]`);
  if (button) button.disabled = true;
  try {
    const body = { offline: state.offline, max_steps: 100, ...extraBody };
    const result = await api(`/api/runs/${encodeURIComponent(state.selectedId)}/${mode}`, {
      method: 'POST',
      body: JSON.stringify(body),
    });
    state.detail = { ...(state.detail || {}), job: result.job };
    state.detailSignature = '';
    renderMain();
    showToast(mode === 'resume' ? '已恢复运行' : '已提交运行，后台开始推进', 'ok');
    await loadDetail(state.selectedId, { quiet: true });
    return true;
  } catch (error) {
    showToast(`启动失败：${error.message}`, 'error');
    if (button) button.disabled = false;
    return false;
  }
}

function confirmDeleteRun(runId) {
  openModal(modalShell({
    eyebrow: 'delete run',
    title: '删除运行记录？',
    subtitle: '会永久删除该 run 的 state、gates、experiment 与 analysis。',
    body: `<div class="hint">目标：<b class="mono">${esc(runId)}</b><br>删除后无法从控制台恢复；如果还在运行，会先被拒绝。</div>`,
    footer: `<button class="btn" data-action="close-modal">取消</button>
      <button class="btn danger" data-action="confirm-delete-run" data-id="${esc(runId)}">${icon('x')} 删除</button>`,
  }));
}

async function deleteRun(runId) {
  try {
    await api(`/api/runs/${encodeURIComponent(runId)}`, { method: 'DELETE' });
    closeModal();
    showToast(`已删除 ${runId}`, 'ok');
    if (state.selectedId === runId) {
      state.selectedId = null;
      state.detail = null;
      state.detailSignature = '';
      localStorage.removeItem('scientist.selected');
    }
    await refreshRuns();
    if (state.selectedId) {
      await loadDetail(state.selectedId, { quiet: true });
    } else {
      renderSidebar();
      renderMain();
    }
  } catch (error) {
    showToast(`删除失败：${error.message}`, 'error');
  }
}

async function validateRun() {
  if (!state.selectedId) return;
  try {
    const result = await api(`/api/runs/${encodeURIComponent(state.selectedId)}/validate`, { method: 'POST', body: '{}' });
    const counts = result.counts || {};
    const lines = Object.keys(counts).length
      ? Object.entries(counts).sort().map(([name, count]) => `${name.padEnd(10)} ${count} item(s)`).join('\n')
      : '没有可校验的产物。';
    showResultModal('产物校验通过', `${lines}\n\nschema validation: OK`);
  } catch (error) {
    showResultModal('产物校验失败', error.message);
  }
}

function toggleGate(stage) {
  const card = $$('.gate-card').find((item) => item.dataset.gate === stage);
  if (card) card.classList.toggle('open');
}

async function copyCurrentFile() {
  if (!state.fileData || state.fileData.content == null) return;
  try {
    await navigator.clipboard.writeText(state.fileData.content);
    showToast('已复制到剪贴板', 'ok');
  } catch (_) {
    showToast('浏览器拒绝了剪贴板访问', 'warn');
  }
}

function cleanText(text) {
  return String(text || '').replace(/\s+/g, ' ').trim();
}

function bindEvents() {
  document.addEventListener('click', async (event) => {
    const target = event.target.closest('[data-action]');
    if (!target || target.disabled || target.getAttribute('aria-disabled') === 'true') return;
    const action = target.dataset.action;
    if (action !== 'download') event.preventDefault();

    if (action === 'select-run') {
      await selectRun(target.dataset.id);
    } else if (action === 'new-run') {
      openNewRunModal();
    } else if (action === 'close-modal') {
      closeModal();
    } else if (action === 'create-run') {
      createRun();
    } else if (action === 'refresh') {
      await refreshRuns();
      if (state.selectedId) await loadDetail(state.selectedId);
      showToast('已刷新', 'ok');
    } else if (action === 'run') {
      await startJob('run');
    } else if (action === 'resume') {
      openHumanReviewModal();
    } else if (action === 'open-human-review') {
      openHumanReviewModal();
    } else if (action === 'submit-human-review') {
      await submitHumanReview();
    } else if (action === 'use-recommended') {
      const candidateIndex = Number(target.dataset.candidateIndex);
      const questionIndex = Number(target.dataset.questionIndex);
      const human = (state.detail && state.detail.human_review) || {};
      const candidate = asArray(human.protocol_review && human.protocol_review.candidates)[candidateIndex] || {};
      const question = asArray(candidate.questions)[questionIndex] || {};
      const field = document.querySelector(`[data-question-value][data-candidate-index="${candidateIndex}"][data-question-index="${questionIndex}"]`);
      if (field) {
        field.value = String(question.recommended_value ?? '');
        field.focus();
      }
    } else if (action === 'validate') {
      validateRun();
    } else if (action === 'delete-run') {
      confirmDeleteRun(target.dataset.id);
    } else if (action === 'confirm-delete-run') {
      deleteRun(target.dataset.id);
    } else if (action === 'save-settings') {
      saveSettings();
    } else if (action === 'tab') {
      state.tab = target.dataset.tab;
      renderMain({ resetScroll: true });
    } else if (action === 'open-file') {
      openFile(target.dataset.path);
    } else if (action === 'open-artifact') {
      openFile(target.dataset.path);
    } else if (action === 'refresh-file') {
      refreshFile();
    } else if (action === 'copy-file') {
      copyCurrentFile();
    } else if (action === 'toggle-gate') {
      toggleGate(target.dataset.stage);
    } else if (action === 'show-config') {
      showConfigModal();
    } else if (action === 'show-skills') {
      showSkillsModal();
    }
  });

  document.addEventListener('input', (event) => {
    if (event.target.id === 'run-search') {
      state.search = event.target.value;
      applyRunFilter();
    }
  });

  document.addEventListener('change', (event) => {
    if (event.target.id === 'offline-toggle') {
      state.offline = event.target.checked;
    }
    if (event.target.name === 'new-run-mode') {
      const mode = event.target.value;
      const templatePane = $('#new-run-template-pane');
      const yamlPane = $('#new-run-yaml-pane');
      if (templatePane) templatePane.hidden = mode !== 'template';
      if (yamlPane) yamlPane.hidden = mode !== 'yaml';
    }
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeModal();
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'r' && state.selectedId) {
      event.preventDefault();
      loadDetail(state.selectedId);
    }
  });

  window.addEventListener('hashchange', () => {
    const tab = (window.location.hash || '').replace('#', '');
    if (!tab) return;
    if (tab === 'settings') {
      showConfigModal();
      return;
    }
    state.tab = tab;
    renderMain({ resetScroll: true });
  });
}

boot();
