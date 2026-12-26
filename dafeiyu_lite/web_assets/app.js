/**
 * 大肥鱼 Lite 控制台前端交互逻辑
 * - 双池订阅配额（Gemini + Claude & GPT）同屏监控与切换预览联动
 * - 可视化模型家族/档位矩阵（彻底剔除 Orchestrator）
 * - 抽屉式表情包管理、内联记忆编辑、自定义确认框与 Sonner 风格 Toast 栈
 */

const TAB_TITLES = {
  overview: '运行总览',
  models: '模型与接口',
  cognition: '认知与印象',
  persona: '极简人设工坊',
  stickers: '表情包库',
  memories: '记忆与上下文',
  integrations: '拓展功能与连接',
  guardrails: '合规与护栏',
  sandbox: '网页试聊沙箱',
  changelog: '版本更新记录',
};

const COVER_COPY = {
  overview: ['Overview', '运行总览', '查看引擎、订阅余量与两地时间。'],
  models: ['Engine', '模型与接口', '切换推理引擎，管理路由、审核与接口凭据。'],
  cognition: ['Profile', '认知与印象', '看看她眼中的你，调整陪伴方式。'],
  persona: ['Persona', '人设工坊', '写下大肥鱼的性格、语气和故事。'],
  stickers: ['Stickers', '表情收藏', '整理表情、情绪标签和适用场景。'],
  memories: ['Memory', '记忆与上下文', '回顾对话，整理值得记住的事。'],
  integrations: ['Extensions', '拓展中心', '为大肥鱼接入音乐、游戏、天气与更多日常。'],
  sandbox: ['Playground', '试聊沙箱', '在这里测试新设定，不会向 QQ 发消息。'],
  guardrails: ['Safety', '合规与护栏', '管理访问边界、请求频率和回复策略。'],
  changelog: ['Changelog', '更新日志', '从第一篇手账开始，回顾每一次变化。'],
};

const state = {
  activeTab: 'overview',
  modelsSubtab: 'dispatch',
  status: null,
  lastGuardrails: null,
  lastCredentials: null,
  selectedBackend: '',
  selectedModel: '',
  personaSavedText: '',
  stickers: [],
  stickerFilter: 'all',
  drawerMode: null, // 'upload' | 'edit'
  editingStickerId: null,
  uploadFile: null,
  selectedScope: '',
  memorySource: 'all',
  editingMemoryId: null,
  sandboxFile: null,
  sandboxPreview: '',
  dispatchDraft: null,
  dispatchDirty: false,
  pickerSlot: null,
  pickerReturnFocus: null,
  personaSaving: false,
  statusRequest: 0,
  confirmResolve: null,
  changelogLoaded: false,
  historyBeforeId: null,
  historyHasMore: false,
  historyItems: [],
  historyLoading: false,
  historyRequestId: 0,
  intCatalog: null,
  intCatalogFilter: 'available',
  intRawData: null,
  intHostLocation: '',
  intRegionDefs: {},
  cascaderCache: {},
  intItems: [],
  activeIntDrawerId: null,
  activeIntDrawerTab: 'config',
  qrSessions: new Map(),
  cognitionSnap: null,
};

const SANDBOX_IMAGE_EXT = { 'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif' };
const $ = (id) => document.getElementById(id);
const petReact = (eventName, payload = {}) => window.DafeiyuPet?.react?.(eventName, payload);

/* ==================== AI 品牌精准本地 Logo 系统（严格同源，零外链） ==================== */
const ASSET_VER_QUERY = (() => {
  const href = document.querySelector('link[rel="stylesheet"]')?.getAttribute('href') || '';
  return href.includes('?') ? '?' + href.split('?')[1] : '';
})();

const BRAND_ICON_SRC = {
  claude: `/assets/icon_claude.png${ASSET_VER_QUERY}`,
  gpt: `/assets/icon_openai.png${ASSET_VER_QUERY}`,
  gemini: `/assets/icon_gemini.png${ASSET_VER_QUERY}`,
};

function getModelBrand(modelId, backendKey = '') {
  const low = String(modelId || '').toLowerCase();
  const bk = String(backendKey || '').toLowerCase();
  if (bk === 'codex_app_server' || low.includes('gpt') || low.includes('codex') || /^o[134](-|$)/.test(low)) {
    return 'gpt';
  }
  if (low.includes('claude')) {
    return 'claude';
  }
  return 'gemini';
}

function brandIconHtml(brand, extraClass = '') {
  const key = BRAND_ICON_SRC[brand] ? brand : 'gemini';
  const cls = ['brand-icon', key, extraClass].filter(Boolean).join(' ');
  return `<img class="${cls}" src="${BRAND_ICON_SRC[key]}" alt="" aria-hidden="true" draggable="false" />`;
}

function brandPairHtml(brands, extraClass = '') {
  return `<span class="brand-icon-pair">${brands.map((b) => brandIconHtml(b, extraClass)).join('')}</span>`;
}

function formatEpoch(epochSec) {
  const ts = Number(epochSec);
  if (!Number.isFinite(ts) || ts <= 0) return '';
  const dt = new Date(ts * 1000);
  const tz = state.status?.spacetime?.user_timezone || 'Asia/Shanghai';
  try {
    const parts = new Intl.DateTimeFormat('zh-CN', {
      timeZone: tz,
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(dt);
    const map = {};
    parts.forEach((p) => { map[p.type] = p.value; });
    return `${map.month}-${map.day} ${map.hour}:${map.minute}`;
  } catch {
    return dt.toLocaleString('zh-CN', { hour12: false }).slice(5, 16);
  }
}

function esc(str) {
  return String(str ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

/* ==================== Sonner 风格堆叠 Toast ==================== */
function showToast(message, type = 'info') {
  const stack = $('toast-stack');
  while (stack.children.length >= 3) {
    stack.firstElementChild.remove();
  }
  const el = document.createElement('div');
  el.className = `toast-item ${type === 'err' ? 'err' : type === 'ok' ? 'ok' : ''}`;
  const dotClass = type === 'err' ? 'warn' : 'ok';
  el.innerHTML = `<span class="dot ${dotClass}"></span><span>${esc(message)}</span>`;
  stack.appendChild(el);
  requestAnimationFrame(() => el.classList.add('show'));
  const remove = () => {
    el.classList.remove('show');
    setTimeout(() => el.remove(), 220);
  };
  const timer = setTimeout(remove, type === 'err' ? 4200 : 3000);
  el.addEventListener('click', () => {
    clearTimeout(timer);
    remove();
  });
}

/* ==================== 自定义确认弹窗 ==================== */
function askConfirm({ title, desc, okText = '确认', danger = true }) {
  return new Promise((resolve) => {
    state.confirmResolve = resolve;
    state.confirmOpener = document.activeElement;
    $('confirm-title').textContent = title;
    $('confirm-desc').textContent = desc;
    const okBtn = $('btn-confirm-ok');
    okBtn.textContent = okText;
    okBtn.className = `btn ${danger ? 'btn-danger' : 'btn-primary'}`;
    $('backdrop').classList.add('open');
    const modal = $('confirm-modal');
    modal.inert = false;
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    $('btn-confirm-cancel').focus();
  });
}

function closeConfirm(result) {
  const modal = $('confirm-modal');
  state.confirmOpener?.focus();
  modal.inert = true;
  modal.classList.remove('open');
  modal.setAttribute('aria-hidden', 'true');
  if (!$('sticker-drawer').classList.contains('open') && !$('sidebar').classList.contains('open')) {
    $('backdrop').classList.remove('open');
  }
  window.DafeiyuPet?.onBackdropChange?.();
  if (state.confirmResolve) {
    const fn = state.confirmResolve;
    state.confirmResolve = null;
    fn(result);
  }
}

/* ==================== 统一请求封装（含 401 自动登录跳转） ==================== */
async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  if (res.status === 401) {
    showToast('登录会话已过期，正在跳转到登录页…', 'err');
    setTimeout(() => { window.location.href = '/_login'; }, 800);
    throw new Error('登录状态已失效');
  }
  const ct = res.headers.get('content-type') || '';
  if (!ct.includes('application/json')) {
    const txt = await res.text();
    throw new Error(txt.slice(0, 120) || `HTTP ${res.status}`);
  }
  const data = await res.json();
  if (!res.ok || data.ok === false) {
    throw new Error(data.error || data.detail || `HTTP ${res.status}`);
  }
  return data;
}

/* ==================== 导航与移动端抽屉 ==================== */
function setMobileSidebar(open) {
  const sidebar = $('sidebar');
  const mobile = window.matchMedia('(max-width: 900px)').matches;
  const host = mobile ? document.body : $('nav-slot');
  if (sidebar.parentElement !== host) host.append(sidebar);
  if (!open && mobile && sidebar.contains(document.activeElement)) $('btn-mobile-menu').focus();
  sidebar.classList.toggle('open', open);
  sidebar.inert = mobile && !open;
  $('btn-mobile-menu').setAttribute('aria-expanded', String(open));
  if (open) sidebar.querySelector('.nav-item.active').focus();
  document.querySelector('.app-shell').inert = mobile && open;
  if (open) {
    $('backdrop').classList.add('open');
  } else if (!document.querySelector('.drawer.open, .modal-wrap.open')) {
    $('backdrop').classList.remove('open');
  }
  window.DafeiyuPet?.onBackdropChange?.();
}

function switchModelsSubtab(subtab) {
  const valid = ['dispatch', 'review', 'credentials'].includes(subtab) ? subtab : 'dispatch';
  state.modelsSubtab = valid;
  document.querySelectorAll('#models-subtabs .seg-tab').forEach((btn) => {
    const active = btn.dataset.modelsSub === valid;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', String(active));
  });
  ['dispatch', 'review', 'credentials'].forEach((key) => {
    const panel = $(`models-sub-${key}`);
    if (!panel) return;
    const active = key === valid;
    panel.hidden = !active;
    panel.classList.toggle('active', active);
  });
}

function switchTab(tabName, { updateHash = true, subtab = '' } = {}) {
  if (!Object.prototype.hasOwnProperty.call(TAB_TITLES, tabName)) tabName = 'overview';
  state.activeTab = tabName;
  document.querySelectorAll('.tab-panel').forEach((el) => el.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach((el) => {
    el.classList.toggle('active', el.dataset.tab === tabName);
    if (el.dataset.tab === tabName) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
  $(`tab-${tabName}`).classList.add('active');
  const [code, title, deck] = COVER_COPY[tabName];
  document.body.dataset.page = tabName;
  const direct = document.querySelector(`[data-jump-tab="${tabName}"]`);
  for (const btn of $('phone-dock').children) {
    if (btn === (direct || $('btn-mobile-menu'))) btn.setAttribute('aria-current', 'page');
    else btn.removeAttribute('aria-current');
  }
  $('console-controls').open = false;
  $('page-number').textContent = String(Object.keys(COVER_COPY).indexOf(tabName) + 1).padStart(2, '0');
  $('page-code').textContent = code;
  $('page-title').textContent = title;
  $('page-deck').textContent = deck;
  const cover = document.querySelector('.cover-copy');
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    cover.animate([{opacity: 0, transform: 'translateY(6px)'}, {opacity: 1, transform: 'none'}],
                  {duration: 200, easing: 'ease-out'});
  }
  document.title = title + ' · 大肥鱼 Lite';
  if (updateHash && window.location.hash !== `#${tabName}`) {
    history.pushState(null, '', `#${tabName}`);
  }
  setMobileSidebar(false);

  window.scrollTo(0, 0);
  window.DafeiyuPet?.onTabChange?.(tabName);
  if (tabName === 'models') {
    if (subtab) switchModelsSubtab(subtab);
    else switchModelsSubtab(state.modelsSubtab);
    loadModelsConfig();
  }
  if (tabName === 'cognition') loadCognition();
  if (tabName === 'persona' && $('persona-editor').value === state.personaSavedText) loadPersona();
  if (tabName === 'stickers') loadStickers();
  if (tabName === 'memories') loadScopeData();
  if (tabName !== 'integrations' && state.activeIntDrawerId) closeIntegrationDrawer();
  if (tabName === 'integrations') {
    loadIntegrations();
    loadIntegrationCatalog(false);
  }
  if (tabName === 'guardrails') loadGuardrails();
  if (tabName === 'changelog') loadChangelog();
}

/* ==================== 配额时间格式化与双池渲染 ==================== */
function formatResetTime(isoStr) {
  if (!isoStr) return '暂无重置时间';
  const target = Date.parse(isoStr);
  if (Number.isNaN(target) || target <= 0) return '暂无重置时间';
  const diffSec = Math.floor((target - Date.now()) / 1000);
  if (diffSec <= 0) return '即将刷新';
  const days = Math.floor(diffSec / 86400);
  const hours = Math.floor((diffSec % 86400) / 3600);
  const mins = Math.floor((diffSec % 3600) / 60);
  const parts = [];
  if (days > 0) parts.push(`${days}天`);
  if (hours > 0) parts.push(`${hours}小时`);
  if (days === 0 && mins > 0) parts.push(`${mins}分钟`);
  return `${parts.join('') || '1分钟内'}后重置`;
}

function getPoolKeyForModel(modelId) {
  const low = String(modelId || '').toLowerCase();
  return (low.startsWith('claude-') || low.startsWith('gpt-')) ? 'claude' : 'gemini';
}

function quotaPercent(value) {
  return typeof value === 'number' && Number.isFinite(value)
    ? Math.max(0, Math.min(100, value)) : null;
}

function quotaWindow(label, percent, reset) {
  const available = percent !== null;
  const value = percent > 0 && percent < 0.1 ? '&lt;0.1' : percent?.toFixed(1).replace(/\.0$/, '');
  const tone = !available ? 'pending' : percent === 0 ? 'empty' : percent < 35 ? 'low' : '';
  const resetText = !available ? '等待配额数据' : reset ? formatResetTime(reset) : '暂无重置时间';
  return `<div class="pool-metric ${tone}">
    <div class="pool-metric-label">${label}</div>
    <strong class="tabular">${available ? value + '<small>%</small>' : '—'}</strong>
    <div class="progress-track" aria-hidden="true"><div class="progress-fill" style="width:${percent ?? 0}%"></div></div>
    <div class="pool-reset">${esc(resetText)}</div>
  </div>`;
}

function renderQuota(quota) {
  const s = state.status;
  const liveKey = s?.backend === 'codex_app_server' ? 'claude' : quota?.active_pool || getPoolKeyForModel(s?.model);
  const previewKey = state.selectedModel && (state.selectedBackend === 'codex_app_server' ? 'claude' : getPoolKeyForModel(state.selectedModel));
  const pools = quota?.pools?.length ? quota.pools : quota ? [{ ...quota, key: liveKey }] : [];
  window.DafeiyuPet?.syncQuota?.(quota, { min5h: 0, minWk: 0, liveKey });
  $('quota-pools').innerHTML = ['gemini', 'claude'].map((key) => {
    const data = pools.find((p) => p.key === key);
    const five = quotaPercent(data?.five_hour_remaining_pct);
    const week = quotaPercent(data?.weekly_remaining_pct);
    const live = !!s && liveKey === key;
    const preview = previewKey === key && (state.selectedBackend !== s?.backend || !live);
    const status = preview ? '目标池' : !data ? '待同步' : live ? '当前生效' : '备用池';
    const name = key === 'gemini' ? 'Gemini' : 'Claude &amp; GPT';
    const poolLogo = key === 'gemini' ? brandIconHtml('gemini') : brandPairHtml(['claude', 'gpt']);
    return `<article class="pool-card ${key} ${preview ? 'preview-pool' : ''}">
      <div class="pool-head">
        <h3 class="pool-title-line">${poolLogo}<span>${name}</span></h3>
        <span class="pool-state ${live && data && !preview ? 'live' : ''}">${status}</span>
      </div>
      <div class="pool-windows">
        ${quotaWindow('5 小时剩余', five, data?.five_hour_reset_at)}
        ${quotaWindow('本周剩余', week, data?.weekly_reset_at)}
      </div>
    </article>`;
  }).join('');
}

/* ==================== 模式驱动模型调度工作台 & 统一模型选择器 ==================== */
const DISPATCH_MODE_LABELS = {
  fixed: '固定单模型',
  dual: '双模型分工',
  auto: '全权智能调度',
};

// 能力标签展示（排序顺序直接尊重后端按版本代数与 Antigravity 服务端下发的新旧序）
const MODEL_FAMILY_BADGE_RULES = [
  { prefix: 'gemini-neon', badge: '旗舰推理' },
  { prefix: 'gemini-carbon', badge: '前沿重型' },
  { prefix: 'gemini-argon', badge: '企业旗舰' },
  { prefix: 'gemini-helium', badge: '高能效主力' },
  { prefix: 'gemini-hydrogen', badge: '已迭代旧版' },
  { prefix: 'claude-opus', badge: '旗舰推理' },
  { prefix: 'claude-sonnet', badge: '均衡主力' },
];

function getModelBadgeText(modelId) {
  const norm = String(modelId || '').toLowerCase().replace(/^gemini-\d+(?:[.-]\d+)?-/, 'gemini-');
  for (const item of MODEL_FAMILY_BADGE_RULES) {
    if (norm.startsWith(item.prefix)) return item.badge;
  }
  return '';
}

function isLegacyGeminiFamily(modelId, allModels) {
  const low = String(modelId || '').toLowerCase();
  const norm = low.replace(/^gemini-\d+(?:[.-]\d+)?-/, 'gemini-');
  if (norm.startsWith('gemini-hydrogen')) {
    return allModels.some((m) => !String(m).toLowerCase().replace(/^gemini-\d+(?:[.-]\d+)?-/, 'gemini-').startsWith('gemini-hydrogen'));
  }
  const m = low.match(/^gemini-(\d+)(?:[.-](\d+))?-/);
  if (m && Number(m[1]) <= 3) {
    return allModels.some((o) => {
      const om = String(o).toLowerCase().match(/^gemini-(\d+)(?:[.-](\d+))?-/);
      return om && Number(om[1]) > Number(m[1]);
    });
  }
  return false;
}

function resolveAutoBalancedPreviewJs(s, effort = 'medium') {
  const agy = getBackendCatalog(s, 'agy_acp');
  const serverResolved = s?.routing?.dynamic?.auto_resolved;
  if (serverResolved && serverResolved.casual?.model && serverResolved.standard?.model && serverResolved.deep?.model) {
    return {
      casual: resolveEffortVariantJs(serverResolved.casual.model, effort, agy.models),
      standard: resolveEffortVariantJs(serverResolved.standard.model, effort, agy.models),
      deep: resolveEffortVariantJs(serverResolved.deep.model, effort, agy.models),
    };
  }
  const geminiModels = agy.models.filter((m) => getPoolKeyForModel(m) === 'gemini');
  const poolModels = geminiModels.length ? geminiModels : agy.models;
  const fams = [];
  const seen = new Set();
  for (const mid of poolModels) {
    const [fam] = splitModelEffortId(mid);
    const key = fam.toLowerCase();
    if (!seen.has(key)) {
      seen.add(key);
      fams.push(mid);
    }
  }
  const active = fams.filter((mid) => !isLegacyGeminiFamily(mid, fams));
  const list = active.length ? active : fams;
  if (!list.length) return { casual: '', standard: '', deep: '' };
  const deepRep = list[0];
  const casualRep = list[list.length - 1];
  const standardRep = list.length >= 3 ? list[Math.floor(list.length / 2)] : list[list.length - 1];
  return {
    casual: resolveEffortVariantJs(casualRep, effort, agy.models),
    standard: resolveEffortVariantJs(standardRep, effort, agy.models),
    deep: resolveEffortVariantJs(deepRep, effort, agy.models),
  };
}

const DISPATCH_EFFORT_LABELS = {
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'XHigh',
  keep: '保持原档',
};

function parseModelFamily(modelId, label) {
  const cleanLabel = label || modelId || '';
  const m = cleanLabel.match(/^(.+?)\s*\(([^)]+)\)\s*$/);
  const family = m ? m[1].trim() : cleanLabel;
  const tier = m ? m[2].trim() : (modelId || '');
  const low = String(modelId || '').toLowerCase();
  const group = (low.startsWith('claude-') || low.startsWith('gpt-')) ? 'claude' : 'gemini';
  return { id: modelId, label: cleanLabel, family, tier, group };
}

function getBackendCatalog(s, backendKey) {
  const info = s?.available_backends?.[backendKey] || {};
  const labels = info.model_labels || {};
  const models = (info.models || []).filter((mid) => {
    const lbl = labels[mid] || mid;
    return !mid.toLowerCase().includes('orchestrator') && !lbl.toLowerCase().includes('orchestrator');
  });
  return { info, models, labels };
}

function splitModelEffortId(modelId) {
  const clean = String(modelId || '').trim();
  const low = clean.toLowerCase();
  for (const suf of ['xhigh', 'medium', 'high', 'low']) {
    if (low.endsWith(`-${suf}`) && clean.length > suf.length + 1) {
      return [clean.slice(0, -(suf.length + 1)), suf];
    }
  }
  return [clean, ''];
}

function resolveEffortVariantJs(modelId, effort, models) {
  const clean = String(modelId || '').trim();
  const eff = String(effort || 'keep').toLowerCase();
  if (!clean || !eff || eff === 'keep' || !models.length) return clean;
  const [family] = splitModelEffortId(clean);
  const exact = `${family}-${eff}`;
  if (models.includes(exact)) return exact;
  const fallbacks = {
    low: ['medium', 'high'],
    medium: ['low', 'high'],
    high: ['xhigh', 'medium', 'low'],
    xhigh: ['high', 'medium', 'low'],
  }[eff] || [];
  for (const cand of fallbacks) {
    const alt = `${family}-${cand}`;
    if (models.includes(alt)) return alt;
  }
  return clean;
}

function buildServerDispatchSnapshot(s) {
  const rt = s?.routing || {};
  const dyn = rt.dynamic || {};
  const backend = s?.backend || 'agy_acp';
  const bInfo = s?.available_backends?.[backend] || {};
  const primaryModel = bInfo.current_model || s?.model || '';
  const mode = dyn.mode || 'fixed';
  return {
    backend,
    primaryModel,
    mode,
    effortEnabled: mode === 'auto' ? true : dyn.effort_enabled !== false,
    deepModel: dyn.deep_model || '',
    deepThreshold: Number(dyn.deep_threshold ?? 0.68),
    casualEffort: dyn.casual_effort || 'low',
    standardEffort: dyn.standard_effort || 'medium',
    deepEffort: dyn.deep_effort || 'high',
    boostOnMediaSearch: dyn.boost_on_media_search !== false,
    saverEnabled: !!dyn.quota_saver_enabled,
    saverThresholdPct: Number(dyn.quota_saver_threshold_pct ?? 20),
    saverCrossPool: dyn.quota_saver_cross_pool !== false,
    saverModel: dyn.quota_saver_model || '',
    rtEnabled: rt.enabled !== false,
    fallback1: rt.fallback_1 || '',
    fallback2: rt.fallback_2 || '',
  };
}

function getModelDisplayLabel(s, modelId, backendKey = 'agy_acp') {
  if (!modelId) return '';
  const labels = s?.available_backends?.[backendKey]?.model_labels
    || s?.available_backends?.agy_acp?.model_labels
    || {};
  return labels[modelId] || modelId;
}

function computeDispatchDiff(draft, live, s) {
  if (!draft || !live) {
    return { hasBackendChange: false, hasRoutingChange: false, hasAnyChange: false, items: [] };
  }
  const items = [];
  const hasBackendChange = draft.backend !== live.backend || draft.primaryModel !== live.primaryModel;
  if (draft.backend !== live.backend) {
    const bLabel = draft.backend === 'agy_acp' ? 'Google AI Plan' : 'OpenAI GPT Plan';
    items.push(`协议 → ${bLabel}`);
  }
  if (draft.primaryModel !== live.primaryModel) {
    items.push(`主模型 → ${getModelDisplayLabel(s, draft.primaryModel, draft.backend)}`);
  }

  let hasRoutingChange = false;
  if (draft.mode !== live.mode) {
    hasRoutingChange = true;
    items.push(`模式 → ${DISPATCH_MODE_LABELS[draft.mode] || draft.mode}`);
  }
  if (draft.deepModel !== live.deepModel) {
    hasRoutingChange = true;
    items.push(`强模型 → ${draft.deepModel ? getModelDisplayLabel(s, draft.deepModel) : '自动择优'}`);
  }
  const effDraft = draft.mode === 'auto' ? true : !!draft.effortEnabled;
  const effLive = live.mode === 'auto' ? true : !!live.effortEnabled;
  if (effDraft !== effLive) {
    hasRoutingChange = true;
    items.push(`动态思考 → ${effDraft ? '开启（默认 Medium）' : '关闭（固定档位）'}`);
  }
  if (
    Math.abs(Number(draft.deepThreshold) - Number(live.deepThreshold)) > 1e-4
    || draft.casualEffort !== live.casualEffort
    || draft.standardEffort !== live.standardEffort
    || draft.deepEffort !== live.deepEffort
    || draft.boostOnMediaSearch !== live.boostOnMediaSearch
  ) {
    hasRoutingChange = true;
    items.push('高级参数已调优');
  }
  if (
    draft.saverEnabled !== live.saverEnabled
    || Number(draft.saverThresholdPct) !== Number(live.saverThresholdPct)
    || draft.saverCrossPool !== live.saverCrossPool
    || draft.saverModel !== live.saverModel
  ) {
    hasRoutingChange = true;
    items.push(draft.saverEnabled ? `低额度省电 → ≤${draft.saverThresholdPct}%` : '低额度省电 → 关闭');
  }
  if (draft.rtEnabled !== live.rtEnabled || draft.fallback1 !== live.fallback1 || draft.fallback2 !== live.fallback2) {
    hasRoutingChange = true;
    items.push(draft.rtEnabled ? '容灾路由链已调整' : '容灾路由 → 关闭');
  }
  return {
    hasBackendChange,
    hasRoutingChange,
    hasAnyChange: hasBackendChange || hasRoutingChange,
    items,
  };
}

function shortFamilyName(s, modelId, backendKey = 'agy_acp') {
  if (!modelId) return '';
  const lbl = getModelDisplayLabel(s, modelId, backendKey);
  const parsed = parseModelFamily(modelId, lbl);
  return parsed.family.replace(/^Gemini\s+/i, '').replace(/^Claude\s+/i, '');
}

function formatActiveEngineDisplay(s) {
  const backendKey = s?.backend || 'agy_acp';
  const backendLabel = s?.available_backends?.[backendKey]?.label || backendKey;
  const rawModel = /orchestrator/i.test(`${s?.model} ${s?.model_display}`) ? '调度模型' : (s?.model_display || s?.model || '—');
  const dyn = s?.routing?.dynamic || {};
  const mode = backendKey === 'agy_acp' ? (dyn.mode || 'fixed') : 'fixed';
  const effOn = mode === 'auto' ? true : (backendKey === 'agy_acp' && dyn.effort_enabled !== false);
  const baseParsed = parseModelFamily(s?.model || '', rawModel);

  if (mode === 'auto') {
    const tiers = resolveAutoBalancedPreviewJs(s, dyn.standard_effort || 'medium');
    const names = [...new Set([tiers.casual, tiers.standard, tiers.deep].filter(Boolean).map((m) => shortFamilyName(s, m)))];
    const chainStr = names.length ? names.join(' / ') : '实时目录均衡';
    return {
      brand: 'gemini',
      backendTag: `${backendKey} · 智能调度`,
      sideText: `全权智能调度 · ${chainStr}`,
      kpiText: '全权智能调度',
      kpiSub: `${chainStr} · 动态思考`,
      summaryText: `全权智能调度（${chainStr}）`,
      tooltip: `全权智能调度（均衡自适应）：${chainStr}，动态思考常开`,
    };
  }

  if (mode === 'dual') {
    const chatName = effOn ? shortFamilyName(s, s?.model) : rawModel;
    const autoTiers = resolveAutoBalancedPreviewJs(s, dyn.standard_effort || 'medium');
    const deepId = dyn.deep_model || autoTiers.deep;
    const deepName = deepId
      ? (effOn ? shortFamilyName(s, deepId) : getModelDisplayLabel(s, deepId))
      : '自动旗舰';
    const pairText = `${chatName || '主模型'} ⇄ ${deepName}`;
    return {
      brand: getModelBrand(s?.model, backendKey),
      backendTag: `${backendKey} · 双模型`,
      sideText: `双模型：${pairText}`,
      kpiText: `双模型 · ${pairText}`,
      kpiSub: effOn ? `${backendLabel} · 动态思考` : `${backendLabel} · 固定思考档位`,
      summaryText: `双模型 · ${pairText}`,
      tooltip: `双模型分工：日常 ${chatName} ⇄ 正经任务 ${deepName}${effOn ? '（开启动态思考）' : ''}`,
    };
  }

  // 固定单模型
  const liveBrand = getModelBrand(s?.model, backendKey);
  if (effOn) {
    return {
      brand: liveBrand,
      backendTag: backendKey,
      sideText: `${baseParsed.family} · 动态思考`,
      kpiText: baseParsed.family,
      kpiSub: `${backendLabel} · 动态思考（默认 Medium）`,
      summaryText: `${baseParsed.family} · 动态思考`,
      tooltip: `固定单模型家族：${baseParsed.family}（动态思考开启，默认 Medium 自动升降）`,
    };
  }
  return {
    brand: liveBrand,
    backendTag: backendKey,
    sideText: rawModel,
    kpiText: rawModel,
    kpiSub: backendLabel,
    summaryText: rawModel,
    tooltip: rawModel,
  };
}

function renderSlotCardHtml({
  slotKey,
  roleTag,
  roleHint,
  modelId,
  backendKey = 'agy_acp',
  autoPreviewId = '',
  autoLabel = '',
  isLive = false,
  isModified = false,
  effortTag = '',
  hideTierTag = false,
  compact = false,
  disabled = false,
  readonly = false,
  actionLabel = '更换',
}) {
  const s = state.status;
  const effectiveId = modelId || autoPreviewId;
  const label = effectiveId ? getModelDisplayLabel(s, effectiveId, backendKey) : '';
  const parsed = effectiveId ? parseModelFamily(effectiveId, label) : null;
  const brand = effectiveId ? getModelBrand(effectiveId, backendKey) : 'gemini';
  const poolCls = parsed ? parsed.group : '';
  const poolText = parsed ? (parsed.group === 'claude' ? 'Claude & GPT 池' : 'Gemini 池') : '';

  const badges = [];
  if (isModified) badges.push('<span class="slot-pill changed">待保存</span>');
  else if (isLive) badges.push('<span class="slot-pill live">运行中</span>');
  if (effortTag) badges.push(`<span class="slot-pill effort">${esc(effortTag)}</span>`);
  if (!modelId && autoLabel) badges.push('<span class="slot-pill auto">自动择优</span>');

  const tierPill = (!hideTierTag && parsed?.tier && parsed.tier !== parsed.family)
    ? `<span class="slot-tier-tag ${poolCls}">${esc(parsed.tier)}</span>`
    : '';
  const previewText = hideTierTag && parsed ? parsed.family : label;

  const mainTitle = modelId
    ? `${brandIconHtml(brand, compact ? 'xs' : 'sm')}<strong class="slot-model-name">${esc(parsed.family)}</strong>${tierPill}`
    : (autoPreviewId
      ? `${brandIconHtml(brand, compact ? 'xs' : 'sm')}<strong class="slot-model-name">${esc(autoLabel || '自动择优')}</strong><span class="slot-tier-tag ${poolCls}">预览：${esc(previewText)}</span>`
      : `<strong class="slot-model-name is-empty">${esc(autoLabel || '未指定')}</strong>`);

  const tagName = readonly ? 'div' : 'button';
  const btnAttrs = readonly
    ? ''
    : `type="button" data-pick-slot="${esc(slotKey)}" ${disabled ? 'disabled' : ''}`;

  return `
    <${tagName} class="model-slot-card ${compact ? 'compact' : ''} ${poolCls} ${isModified ? 'is-modified' : ''} ${readonly ? 'is-readonly' : ''} ${disabled ? 'is-disabled' : ''}" ${btnAttrs}>
      <div class="slot-card-top">
        <span class="slot-role-tag">${esc(roleTag)}</span>
        <div class="slot-badges">${badges.join('')}</div>
      </div>
      <div class="slot-model-line">${mainTitle}</div>
      <div class="slot-card-foot">
        <span class="slot-hint">${esc(roleHint)}${poolText ? ` · ${poolText}` : ''}</span>
        ${readonly ? '' : `<span class="slot-action">${esc(actionLabel)} ›</span>`}
      </div>
    </${tagName}>
  `;
}

function renderDispatchWorkbench(s, { syncFromServer = false } = {}) {
  if (!s) return;
  const live = buildServerDispatchSnapshot(s);
  if (syncFromServer || !state.dispatchDraft || !state.dispatchDirty) {
    state.dispatchDraft = { ...live };
    state.dispatchDirty = false;
  }
  const draft = state.dispatchDraft;
  const isAgy = draft.backend === 'agy_acp';
  const { info: curBackendInfo, models: curModels } = getBackendCatalog(s, draft.backend);
  if (curModels.length && !curModels.includes(draft.primaryModel)) {
    draft.primaryModel = curModels.includes(curBackendInfo.current_model) ? curBackendInfo.current_model : curModels[0];
  }
  state.selectedBackend = draft.backend;
  state.selectedModel = draft.primaryModel;

  // 1. 顶部协议胶囊
  const backends = s.available_backends || {};
  const pills = $('backend-pills');
  if (pills) {
    pills.innerHTML = Object.entries(backends).map(([key, info]) => {
      const isSel = key === draft.backend;
      const isLive = key === s.backend;
      const shortTitle = key === 'agy_acp' ? 'Google AI Plan' : 'OpenAI GPT Plan';
      const brand = key === 'codex_app_server' ? 'gpt' : 'gemini';
      return `
        <button type="button" class="backend-pill compact ${isSel ? 'selected' : ''} ${info.available ? '' : 'unavailable'}" data-backend="${esc(key)}" title="${esc(info.label || shortTitle)}">
          <span class="dot ${info.available ? (isLive ? 'ok' : 'warn') : 'off'}"></span>
          ${brandIconHtml(brand, 'xs')}
          <span>${esc(shortTitle)}</span>
        </button>
      `;
    }).join('');
  }

  // 2. 顶部状态徽章 & 模式单选状态
  const effectiveMode = isAgy ? draft.mode : 'fixed';
  const badge = $('dyn-status-badge');
  if (badge) {
    const liveMode = live.mode || 'fixed';
    const effPart = (liveMode === 'auto' || live.effortEnabled) ? ' · 动态思考' : '';
    const saverPart = live.saverEnabled ? ` · 省电≤${live.saverThresholdPct}%` : '';
    badge.textContent = `${DISPATCH_MODE_LABELS[liveMode] || liveMode}${effPart}${saverPart}`;
    badge.className = `badge tabular ${liveMode !== 'fixed' || live.effortEnabled || live.saverEnabled ? 'ok' : ''}`;
  }
  ['fixed', 'dual', 'auto'].forEach((m) => {
    const radio = $(`dyn-mode-${m}`);
    if (!radio) return;
    radio.checked = effectiveMode === m;
    radio.disabled = !isAgy && m !== 'fixed';
    const card = radio.closest('.dyn-mode-card');
    if (card) card.classList.toggle('is-disabled', radio.disabled);
  });

  // 模式说明条（仅在非 agy_acp 或未配 Decision Key 时提示）
  const modeNote = $('dispatch-mode-note');
  if (modeNote) {
    const decisionConfigured = !!(state.lastGuardrails?.gemini_api_key_configured ?? s.guardrails?.gemini_api_key_configured);
    if (!isAgy) {
      modeNote.hidden = false;
      modeNote.textContent = '当前所选 OpenAI GPT Plan（codex app-server）为单协议通道，固定使用下方所选模型；双模型分工、全权智能调度与动态思考请切回 Google AI Plan（agy acp）。';
    } else if ((effectiveMode !== 'fixed' || draft.effortEnabled) && !decisionConfigured) {
      modeNote.hidden = false;
      modeNote.textContent = '未检测到 Gemini Decision 2 凭据：动态模型调度与动态思考仍可正常运作，将自动使用 0ms 本地规则识别闲聊与深度任务。';
    } else {
      modeNote.hidden = true;
      modeNote.textContent = '';
    }
  }

  // 3. 模式专属槽位画布
  const stage = $('dispatch-stage');
  const agyCatalog = getBackendCatalog(s, 'agy_acp');
  const lowEffLabel = DISPATCH_EFFORT_LABELS[draft.casualEffort] || 'Low';
  const midEffLabel = DISPATCH_EFFORT_LABELS[draft.standardEffort] || 'Medium';
  const highEffLabel = DISPATCH_EFFORT_LABELS[draft.deepEffort] || 'High';

  if (stage) {
    if (!curBackendInfo.available && !curModels.length) {
      stage.innerHTML = `<div class="empty-state"><strong>${esc(curBackendInfo.label || draft.backend)}</strong> 尚未在当前服务器安装或登录，无法切换。</div>`;
    } else if (effectiveMode === 'fixed') {
      const primaryChanged = draft.backend !== live.backend || draft.primaryModel !== live.primaryModel;
      const effOn = isAgy && draft.effortEnabled;
      const fixedDisplayId = effOn
        ? resolveEffortVariantJs(draft.primaryModel, draft.standardEffort, curModels)
        : draft.primaryModel;
      stage.innerHTML = `
        <div class="dispatch-stage-grid single">
          ${renderSlotCardHtml({
            slotKey: 'primary',
            roleTag: effOn ? '单模型家族 · 动态思考中枢' : '全场景固定主力模型',
            roleHint: effOn
              ? `锁定同一模型家族（100% 保留热窗）：默认 ${midEffLabel}，闲聊自动降 ${lowEffLabel}，难题自动升 ${highEffLabel}`
              : '所有日常闲聊与正经问答严格锁死使用此模型与固定思考档位',
            modelId: fixedDisplayId || draft.primaryModel,
            backendKey: draft.backend,
            isLive: !primaryChanged && live.mode === 'fixed',
            isModified: primaryChanged,
            effortTag: effOn ? `动态 ${lowEffLabel}⇄${midEffLabel}⇄${highEffLabel}` : '固定思考档位',
            hideTierTag: effOn,
            actionLabel: effOn ? '更换模型家族' : '更换模型',
          })}
        </div>
      `;
    } else if (effectiveMode === 'dual') {
      const primaryChanged = draft.backend !== live.backend || draft.primaryModel !== live.primaryModel;
      const deepChanged = draft.deepModel !== live.deepModel;
      const effOn = draft.effortEnabled;
      const autoBalanced = resolveAutoBalancedPreviewJs(s, effOn ? draft.standardEffort : 'medium');
      const autoDeepPreview = autoBalanced.deep || draft.primaryModel;
      const primaryDisplayId = effOn
        ? resolveEffortVariantJs(draft.primaryModel, draft.standardEffort, agyCatalog.models)
        : draft.primaryModel;
      const deepDisplayId = draft.deepModel
        ? (effOn ? resolveEffortVariantJs(draft.deepModel, draft.standardEffort, agyCatalog.models) : draft.deepModel)
        : '';
      const dynRangeTag = `动态 ${lowEffLabel}⇄${midEffLabel}⇄${highEffLabel}`;
      stage.innerHTML = `
        <div class="dispatch-stage-grid dual">
          ${renderSlotCardHtml({
            slotKey: 'primary',
            roleTag: '日常闲聊主模型',
            roleHint: effOn
              ? `路由到此模型后默认 ${midEffLabel}，按难度自动调低/调高`
              : '闲聊陪伴与常规对话固定走此模型与档位',
            modelId: primaryDisplayId || draft.primaryModel,
            backendKey: draft.backend,
            isLive: !primaryChanged && live.mode === 'dual',
            isModified: primaryChanged,
            effortTag: effOn ? dynRangeTag : '固定思考档位',
            hideTierTag: effOn,
            actionLabel: '更换闲聊模型',
          })}
          ${renderSlotCardHtml({
            slotKey: 'deep',
            roleTag: '正经任务强模型',
            roleHint: effOn
              ? `重活升舱后默认 ${midEffLabel}，高难自动调高至 ${highEffLabel}`
              : '遇到正经重活自动升舱至此模型',
            modelId: deepDisplayId,
            backendKey: 'agy_acp',
            autoPreviewId: autoDeepPreview,
            autoLabel: '自动择优旗舰',
            isLive: !deepChanged && live.mode === 'dual' && !!draft.deepModel,
            isModified: deepChanged,
            effortTag: effOn ? dynRangeTag : '固定思考档位',
            hideTierTag: effOn,
            actionLabel: '更换任务模型',
          })}
        </div>
      `;
    } else {
      // 全权智能调度（均衡）：完全由账号实时目录自动分级，新模型上架/下架自动跟进，动态思考常开不可关闭
      const autoTiers = resolveAutoBalancedPreviewJs(s, draft.standardEffort || 'medium');
      const dynTag = `动态 ${lowEffLabel}⇄${midEffLabel}⇄${highEffLabel}`;
      stage.innerHTML = `
        <div class="auto-live-banner">
          <span class="auto-live-pill">实时目录自适应 · 均衡排班</span>
          <span>系统每 6 小时及遇目录变动时自动同步账号最新模型（新模型上线自动上位、旧模型下架自动淘汰，已自动跳过旧版 Hydrogen）</span>
        </div>
        <div class="dispatch-stage-grid triple">
          ${renderSlotCardHtml({
            slotKey: 'auto-casual',
            roleTag: '① 日常闲聊档',
            roleHint: `自动选用最新高速主力；选定后默认 ${midEffLabel}，极简互动自动调低至 ${lowEffLabel}`,
            modelId: autoTiers.casual,
            backendKey: 'agy_acp',
            readonly: true,
            hideTierTag: true,
            effortTag: dynTag,
          })}
          ${renderSlotCardHtml({
            slotKey: 'auto-standard',
            roleTag: '② 常规问答档',
            roleHint: `自动选用均衡主力；选定后默认 ${midEffLabel}，按具体难度动态调低或调高`,
            modelId: autoTiers.standard,
            backendKey: 'agy_acp',
            readonly: true,
            hideTierTag: true,
            effortTag: dynTag,
          })}
          ${renderSlotCardHtml({
            slotKey: 'auto-deep',
            roleTag: '③ 深度任务档',
            roleHint: `自动选用当前目录最高旗舰；选定后默认 ${midEffLabel}，高难推理拉高至 ${highEffLabel}`,
            modelId: autoTiers.deep,
            backendKey: 'agy_acp',
            readonly: true,
            hideTierTag: true,
            effortTag: dynTag,
          })}
        </div>
      `;
    }
  }

  // 4. 动态思考滑动开关 & 高级参数折叠区（自动模式下强制常开、不可关闭）
  const showEffortControls = isAgy;
  const isAutoLocked = isAgy && effectiveMode === 'auto';
  const effActive = isAutoLocked ? true : !!draft.effortEnabled;
  if ($('dispatch-effort-strip')) {
    $('dispatch-effort-strip').hidden = !showEffortControls;
    $('dispatch-effort-strip').classList.toggle('is-locked', isAutoLocked);
  }
  if ($('dispatch-advanced-fold')) $('dispatch-advanced-fold').hidden = !showEffortControls;
  if ($('dyn-effort-enabled')) {
    $('dyn-effort-enabled').checked = effActive;
    $('dyn-effort-enabled').disabled = isAutoLocked;
  }
  if ($('dispatch-effort-badge')) {
    $('dispatch-effort-badge').textContent = isAutoLocked
      ? '自动模式常开 · 不可关闭'
      : (effActive ? `已开启 · 默认 ${midEffLabel}` : '已关闭 · 手动固定档位');
    $('dispatch-effort-badge').className = `badge ${effActive ? 'ok' : ''}`;
  }
  if ($('dispatch-effort-title')) {
    $('dispatch-effort-title').textContent = '动态思考强度';
  }
  if ($('dispatch-effort-desc')) {
    $('dispatch-effort-desc').textContent = isAutoLocked
      ? '自动模式下强制常开：先按实时目录选定模型家族，再按每条消息难度自动调低（Low）或调高（High / XHigh）'
      : (effActive
        ? '已开启：更换模型时只需选择模型家族，系统会以中度（Medium）为基准按难度自动调低或调高；关闭后可手动固定思考档位'
        : '已关闭：更换模型时可手动选择具体思考档位（Low / Medium / High / XHigh）并严格锁死');
  }
  if ($('dyn-effort-casual')) $('dyn-effort-casual').value = draft.casualEffort || 'low';
  if ($('dyn-effort-standard')) $('dyn-effort-standard').value = draft.standardEffort || 'medium';
  if ($('dyn-effort-deep')) $('dyn-effort-deep').value = draft.deepEffort || 'high';
  if ($('dyn-deep-threshold')) $('dyn-deep-threshold').value = String(draft.deepThreshold ?? 0.68);
  if ($('dyn-boost-media-search')) $('dyn-boost-media-search').checked = !!draft.boostOnMediaSearch;

  // 5. 低额度自动省电护栏（关闭时紧凑折叠为 1 行）
  if ($('dyn-saver-enabled')) $('dyn-saver-enabled').checked = !!draft.saverEnabled;
  if ($('dyn-saver-threshold')) $('dyn-saver-threshold').value = String(draft.saverThresholdPct ?? 20);
  if ($('dyn-saver-cross-pool')) $('dyn-saver-cross-pool').checked = !!draft.saverCrossPool;
  const saverBadge = $('dispatch-saver-badge');
  if (saverBadge) {
    saverBadge.textContent = draft.saverEnabled ? `≤ ${draft.saverThresholdPct}% 触发` : '未开启';
    saverBadge.className = `badge tabular ${draft.saverEnabled ? 'ok' : ''}`;
  }
  if ($('dispatch-saver-body')) $('dispatch-saver-body').hidden = !draft.saverEnabled;
  const saverSlotEl = $('dispatch-saver-slot');
  if (saverSlotEl) {
    saverSlotEl.innerHTML = renderSlotCardHtml({
      slotKey: 'saver',
      roleTag: '省电降档模型',
      roleHint: draft.saverCrossPool ? '池余量偏低时优先切往此模型或借道富余池' : '已关闭跨池切模型，仅压低当前模型思考档至 Low',
      modelId: draft.saverModel,
      backendKey: 'agy_acp',
      autoLabel: '自动压低档位 / 借道富余池',
      isModified: draft.saverModel !== live.saverModel,
      compact: true,
      disabled: !draft.saverEnabled || !draft.saverCrossPool,
      actionLabel: '选择',
    });
  }

  // 6. 容灾路由拓扑、冷却条与备选槽位卡
  renderFailoverSection(s, draft, live);

  // 7. 整页统一保存条 & 配额池预览联动
  renderDispatchSaveBar(draft, live, s);
  renderQuota(s.quota);
}

function renderFailoverSection(s, draft, live) {
  const rt = s?.routing || {};
  if ($('rt-enabled')) $('rt-enabled').checked = !!draft.rtEnabled;
  const badge = $('rt-status-badge');
  if (badge) {
    badge.textContent = draft.rtEnabled ? `已开启 · 短熔断 ${rt.cooldown_sec ?? 120}s` : '已关闭';
    badge.className = `badge tabular ${draft.rtEnabled ? 'ok' : ''}`;
  }

  // 根据当前草稿实时预览容灾链路（让用户改完主模型或备选后立刻看到新拓扑）
  const chainBox = $('rt-chain-visual');
  if (chainBox) {
    if (!draft.rtEnabled) {
      chainBox.innerHTML = '<span class="muted">自动容灾路由已关闭，仅使用当前调度选中的模型。</span>';
    } else {
      const previewNodes = [];
      const pushNode = (mid, role) => {
        if (!mid || previewNodes.some((n) => n.model === mid)) return;
        previewNodes.push({
          model: mid,
          role,
          label: getModelDisplayLabel(s, mid, draft.backend),
          pool: getPoolKeyForModel(mid),
        });
      };
      const autoPrev = resolveAutoBalancedPreviewJs(s, draft.standardEffort || 'medium');
      const headModel = (draft.backend === 'agy_acp' && draft.mode === 'auto')
        ? (autoPrev.standard || draft.primaryModel)
        : draft.primaryModel;
      const headRole = draft.mode === 'auto'
        ? '智能均衡主档'
        : draft.mode === 'dual' ? '日常主模型' : '主模型';
      pushNode(headModel, headRole);
      pushNode(draft.fallback1, '一级备选');
      pushNode(draft.fallback2, '二级保底');
      if (!previewNodes.length) {
        chainBox.innerHTML = '<span class="muted">暂无可用模型节点。</span>';
      } else {
        chainBox.innerHTML = previewNodes.map((node, idx) => {
          const theme = node.pool === 'claude' ? 'claude' : 'gemini';
          const brand = getModelBrand(node.model, draft.backend);
          const poolText = theme === 'claude' ? 'Claude/GPT 池' : 'Gemini 池';
          const arrow = idx > 0 ? '<span class="routing-arrow" aria-hidden="true">›</span>' : '';
          return `
            ${arrow}
            <div class="route-node ${theme}">
              <div class="route-node-top">
                <span class="route-step"><i>${idx + 1}</i>${esc(node.role)}</span>
                <span class="route-pool-tag ${theme}">${poolText}</span>
              </div>
              <div class="route-model-line">${brandIconHtml(brand, 'xs')}<strong>${esc(node.label)}</strong></div>
            </div>
          `;
        }).join('');
      }
    }
  }

  const cdBar = $('rt-cooldown-bar');
  const cds = rt.active_cooldowns || [];
  if (cdBar) {
    if (cds.length) {
      const summary = cds.map((c) => `${c.label}（剩余 ${c.remaining_sec}s）`).join(' · ');
      cdBar.style.display = 'flex';
      cdBar.innerHTML = `
        <span class="tabular">短熔断冷却中：${esc(summary)}</span>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-clear-cooldown">立即恢复探活</button>
      `;
      $('btn-clear-cooldown').addEventListener('click', clearRoutingCooldown);
    } else {
      cdBar.style.display = 'none';
      cdBar.innerHTML = '';
    }
  }

  const fbWrap = $('dispatch-fallback-slots');
  if (fbWrap) {
    fbWrap.innerHTML = [
      renderSlotCardHtml({
        slotKey: 'fallback1',
        roleTag: '一级备选（跨池首选）',
        roleHint: '主模型失败或 0% 耗尽时优先接管',
        modelId: draft.fallback1,
        backendKey: 'agy_acp',
        autoLabel: '不启用一级备选',
        isModified: draft.fallback1 !== live.fallback1,
        compact: true,
        disabled: !draft.rtEnabled,
        actionLabel: '选择',
      }),
      renderSlotCardHtml({
        slotKey: 'fallback2',
        roleTag: '二级保底模型',
        roleHint: '一级备选也不可用时的最后兜底',
        modelId: draft.fallback2,
        backendKey: 'agy_acp',
        autoLabel: '不启用二级保底',
        isModified: draft.fallback2 !== live.fallback2,
        compact: true,
        disabled: !draft.rtEnabled,
        actionLabel: '选择',
      }),
    ].join('');
  }
}

function renderDispatchSaveBar(draft, live, s) {
  const bar = $('dispatch-save-bar');
  const summary = $('dispatch-save-summary');
  const applyBtn = $('btn-dispatch-apply');
  const discardBtn = $('btn-dispatch-discard');
  if (!bar || !summary || !applyBtn || !discardBtn) return;

  const { info } = getBackendCatalog(s, draft.backend);
  const diff = computeDispatchDiff(draft, live, s);
  state.dispatchDirty = diff.hasAnyChange;

  if (!info.available && diff.hasBackendChange) {
    bar.classList.add('has-changes');
    summary.innerHTML = `<strong>${esc(info.label || draft.backend)}</strong> 尚未在当前服务器安装或登录，无法切换。`;
    applyBtn.disabled = true;
    applyBtn.textContent = 'CLI 未就绪';
    discardBtn.hidden = false;
    return;
  }

  bar.classList.toggle('has-changes', diff.hasAnyChange);
  discardBtn.hidden = !diff.hasAnyChange;
  if (!diff.hasAnyChange) {
    const modeName = DISPATCH_MODE_LABELS[live.mode] || live.mode;
    const effSuffix = (live.mode === 'auto' || live.effortEnabled) ? ' · 动态思考(默认 Medium)' : '';
    if (live.mode === 'auto') {
      summary.innerHTML = `当前已生效：<strong>${esc(modeName)}</strong>（均衡自适应）${esc(effSuffix)}`;
    } else {
      const liveLabel = getModelDisplayLabel(s, live.primaryModel, live.backend);
      summary.innerHTML = `当前已生效：<strong>${esc(modeName)}</strong> · 主模型 <strong>${esc(liveLabel || '—')}</strong>${esc(effSuffix)}`;
    }
    applyBtn.disabled = true;
    applyBtn.textContent = '已是当前配置';
  } else {
    const preview = diff.items.slice(0, 3).join(' · ') + (diff.items.length > 3 ? ` 等 ${diff.items.length} 项` : '');
    summary.innerHTML = `有未保存修改：<strong>${esc(preview)}</strong>`;
    applyBtn.disabled = false;
    applyBtn.textContent = '一键应用并保存';
  }
}

/* ==================== 统一模型选择器弹窗（桌面居中 / 手机底部抽屉） ==================== */
const PICKER_SLOT_META = {
  primary: {
    title: '选择主力模型',
    desc: '在「固定单模型」中承担全场景对话；在「双模型分工」中作为日常闲聊主模型；在「智能调度」中作为常规问答基准锚点。',
    allowEmpty: false,
  },
  deep: {
    title: '选择正经任务强模型',
    desc: '遇到写代码、长文分析、复杂推演时自动升舱至此模型；留空则由系统自动挑选旗舰模型。',
    allowEmpty: true,
    emptyTitle: '自动择优旗舰模型（推荐）',
    emptyDesc: '按账号目录自动挑选最强推理旗舰（或同主模型 High 档）',
  },
  saver: {
    title: '选择低额度省电模型',
    desc: '当当前池剩余额度低于省电阈值且允许跨池切换时，优先切往此模型以延长续航。',
    allowEmpty: true,
    emptyTitle: '自动压低档位 / 借道富余池（推荐）',
    emptyDesc: '不强制锁死某个省电模型，优先压低思考档至 Low 或借道另一余量充裕的模型池',
  },
  fallback1: {
    title: '选择一级容灾备选模型',
    desc: '建议选择与主模型不同配额池的模型，以便在主池耗尽或接口超时时无缝跨池接管。',
    allowEmpty: true,
    emptyTitle: '不启用一级备选',
    emptyDesc: '清空该级容灾槽位',
  },
  fallback2: {
    title: '选择二级容灾保底模型',
    desc: '主模型与一级备选均短暂冷却或异常时的最后保底通道。',
    allowEmpty: true,
    emptyTitle: '不启用二级保底',
    emptyDesc: '清空该级容灾槽位',
  },
};

function getPickerSlotValue(slotKey) {
  const d = state.dispatchDraft;
  if (!d) return '';
  if (slotKey === 'primary') return d.primaryModel;
  if (slotKey === 'deep') return d.deepModel;
  if (slotKey === 'saver') return d.saverModel;
  if (slotKey === 'fallback1') return d.fallback1;
  if (slotKey === 'fallback2') return d.fallback2;
  return '';
}

function setPickerSlotValue(slotKey, modelId) {
  const d = state.dispatchDraft;
  if (!d) return;
  if (slotKey === 'primary') d.primaryModel = modelId;
  else if (slotKey === 'deep') d.deepModel = modelId;
  else if (slotKey === 'saver') d.saverModel = modelId;
  else if (slotKey === 'fallback1') d.fallback1 = modelId;
  else if (slotKey === 'fallback2') d.fallback2 = modelId;
  state.dispatchDirty = true;
}

function renderPickerQuotaStrip(quota) {
  const el = $('model-picker-pools');
  if (!el) return;
  const pools = quota?.pools || [];
  if (!pools.length) {
    el.innerHTML = '';
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.innerHTML = ['gemini', 'claude'].map((key) => {
    const p = pools.find((x) => x.key === key);
    const five = quotaPercent(p?.five_hour_remaining_pct);
    const week = quotaPercent(p?.weekly_remaining_pct);
    const name = key === 'gemini' ? 'Gemini 池' : 'Claude & GPT 池';
    const logo = key === 'gemini' ? brandIconHtml('gemini', 'xs') : brandPairHtml(['claude', 'gpt'], 'xs');
    const txt = (five === null && week === null)
      ? '待同步'
      : `5h ${five ?? '—'}% · 周 ${week ?? '—'}%`;
    const low = (five !== null && five <= 20) || (week !== null && week <= 20);
    return `
      <span class="picker-pool-pill ${key} ${low ? 'is-low' : ''}">
        ${logo}<strong>${name}</strong><span class="tabular">${txt}</span>
      </span>
    `;
  }).join('');
}

function openModelPicker(slotKey, triggerEl = null) {
  if (!state.status || !state.dispatchDraft) return;
  const meta = PICKER_SLOT_META[slotKey];
  if (!meta) return;
  state.pickerSlot = slotKey;
  state.pickerReturnFocus = triggerEl || document.activeElement;

  const backendKey = slotKey === 'primary' ? state.dispatchDraft.backend : 'agy_acp';
  const { info, models, labels } = getBackendCatalog(state.status, backendKey);
  const currentVal = getPickerSlotValue(slotKey);
  const livePrimary = state.status.available_backends?.[state.status.backend]?.current_model || state.status.model;

  // 根据当前模式与动态思考开关：开启时直接选模型家族（不显示 Low/Medium/High/XHigh），关闭时再提供思考档位切换
  const familyOnlyMode = backendKey === 'agy_acp'
    && (slotKey === 'primary' || slotKey === 'deep')
    && !!state.dispatchDraft.effortEnabled;
  let titleText = meta.title;
  let descText = meta.desc;
  if (slotKey === 'primary') {
    if (state.dispatchDraft.mode === 'dual' && backendKey === 'agy_acp') titleText = familyOnlyMode ? '选择日常闲聊模型家族' : '选择日常闲聊主模型';
    else if (familyOnlyMode) titleText = '选择主力模型家族';
  } else if (slotKey === 'deep' && familyOnlyMode) {
    titleText = '选择正经任务模型家族';
  }
  if (familyOnlyMode) {
    descText = '动态思考强度已开启：只需选择模型家族，思考档位将默认以 Medium 为中枢自动升降（关闭动态思考后可手动固定档位）。';
  }
  $('model-picker-title').textContent = titleText;
  $('model-picker-desc').textContent = descText;
  renderPickerQuotaStrip(backendKey === 'agy_acp' ? state.status.quota : null);

  const parts = [];
  if (meta.allowEmpty) {
    const isSel = !currentVal;
    parts.push(`
      <button type="button" class="picker-auto-option ${isSel ? 'selected' : ''}" data-pick-model="">
        <div>
          <strong>${esc(meta.emptyTitle)}</strong>
          <span>${esc(meta.emptyDesc)}</span>
        </div>
        <span class="picker-check">${isSel ? '✓ 已选' : '选择'}</span>
      </button>
    `);
  }

  if (!models.length) {
    parts.push(`<div class="empty-state">当前协议（${esc(info.label || backendKey)}）暂无可选模型目录。</div>`);
  } else if (backendKey === 'agy_acp') {
    const parsed = models.map((mid) => parseModelFamily(mid, labels[mid] || mid));
    const sections = [
      { key: 'gemini', title: 'Gemini 系列', badgeClass: 'gemini', items: parsed.filter((x) => x.group === 'gemini') },
      { key: 'claude', title: 'Claude 与 GPT 系列', badgeClass: 'claude', items: parsed.filter((x) => x.group === 'claude') },
    ].filter((sec) => sec.items.length > 0);

    sections.forEach((sec) => {
      const byFamily = new Map();
      sec.items.forEach((item) => {
        if (!byFamily.has(item.family)) byFamily.set(item.family, []);
        byFamily.get(item.family).push(item);
      });
      // 保持后端按版本代数与能力层级排好的从高到低顺序，新模型自动靠前
      const [curFamilyKey] = splitModelEffortId(currentVal);
      const [liveFamilyKey] = splitModelEffortId(livePrimary);
      const rowsHtml = Array.from(byFamily.entries()).map(([familyName, variants]) => {
        const repId = variants[0]?.id || '';
        const [famIdKey] = splitModelEffortId(repId);
        const famBrand = getModelBrand(repId, 'agy_acp');
        const tierBadge = getModelBadgeText(repId);

        if (familyOnlyMode) {
          // 动态思考开启时：只选模型家族，隐藏所有 Low/Medium/High/XHigh 思考档位按钮，点击默认落到 Medium 基准
          const isSel = !!curFamilyKey && curFamilyKey.toLowerCase() === famIdKey.toLowerCase();
          const isLive = state.status.backend === 'agy_acp' && !!liveFamilyKey && liveFamilyKey.toLowerCase() === famIdKey.toLowerCase();
          const pickTarget = resolveEffortVariantJs(repId, 'medium', models) || repId;
          return `
            <button type="button"
              class="picker-family-card ${sec.key === 'claude' ? 'claude-family' : ''} ${isSel ? 'selected' : ''}"
              data-pick-model="${esc(pickTarget)}">
              <div class="picker-family-left">
                <span class="family-name">${brandIconHtml(famBrand, 'sm')}<span>${esc(familyName)}</span>${tierBadge ? `<span class="family-tier-pill">${esc(tierBadge)}</span>` : ''}</span>
              </div>
              <div class="picker-family-right">
                ${isLive && !isSel ? '<span class="slot-pill live">当前</span>' : ''}
                <span class="picker-check">${isSel ? '✓ 已选' : '选用 ›'}</span>
              </div>
            </button>
          `;
        }

        const hasSel = variants.some((v) => v.id === currentVal);
        const chipsHtml = variants.map((v) => {
          const isSel = v.id === currentVal;
          const isLive = state.status.backend === 'agy_acp' && v.id === livePrimary;
          return `
            <button type="button"
              class="tier-chip ${sec.key === 'claude' ? 'claude' : ''} ${isSel ? 'selected' : ''} ${isLive ? 'live' : ''}"
              data-pick-model="${esc(v.id)}"
              title="${esc(v.label)}${isLive ? '（当前运行主力）' : ''}">
              ${esc(v.tier)}${isLive && !isSel ? ' · 当前' : ''}
            </button>
          `;
        }).join('');
        return `
          <div class="family-row ${sec.key === 'claude' ? 'claude-family' : ''} ${hasSel ? 'active-family' : ''}">
            <div class="family-info">
              <span class="family-name">${brandIconHtml(famBrand, 'sm')}<span>${esc(familyName)}</span>${tierBadge ? `<span class="family-tier-pill">${esc(tierBadge)}</span>` : ''}</span>
            </div>
            <div class="tier-group">${chipsHtml}</div>
          </div>
        `;
      }).join('');
      const secLogo = sec.key === 'claude' ? brandPairHtml(['claude', 'gpt'], 'sm') : brandIconHtml('gemini', 'sm');
      parts.push(`
        <div class="model-section">
          <div class="model-section-head">
            <span class="model-with-icon">${secLogo}<span>${sec.title}</span></span>
            <span class="badge ${sec.badgeClass}">${sec.key === 'claude' ? '消耗 Claude & GPT 池' : '消耗 Gemini 池'}</span>
          </div>
          <div class="family-list">${rowsHtml}</div>
        </div>
      `);
    });
  } else {
    const cliBrand = getModelBrand(currentVal, backendKey);
    const chipsHtml = models.map((mid) => {
      const lbl = labels[mid] || mid;
      const isSel = mid === currentVal;
      const isLive = state.status.backend === backendKey && mid === livePrimary;
      return `
        <button type="button" class="tier-chip ${isSel ? 'selected' : ''} ${isLive ? 'live' : ''}" data-pick-model="${esc(mid)}">
          ${esc(lbl)}${isLive && !isSel ? ' · 当前' : ''}
        </button>
      `;
    }).join('');
    parts.push(`
      <div class="model-section">
        <div class="model-section-head">
          <span>可选档位 / 模型</span>
          <span class="muted">${info.available ? 'CLI 已就绪' : '该服务器未安装此 CLI'}</span>
        </div>
        <div class="family-row active-family">
          <div class="family-info"><span class="family-name">${brandIconHtml(cliBrand, 'sm')}<span>${esc(info.label || backendKey)}</span></span></div>
          <div class="tier-group">${chipsHtml}</div>
        </div>
      </div>
    `);
  }

  $('model-picker-body').innerHTML = parts.join('');
  const modal = $('model-picker-modal');
  modal.removeAttribute('inert');
  modal.classList.add('open');
  modal.setAttribute('aria-hidden', 'false');
  $('btn-close-model-picker')?.focus();
}

function closeModelPicker() {
  const modal = $('model-picker-modal');
  if (!modal) return;
  modal.classList.remove('open');
  modal.setAttribute('aria-hidden', 'true');
  modal.setAttribute('inert', '');
  state.pickerSlot = null;
  if (state.pickerReturnFocus && typeof state.pickerReturnFocus.focus === 'function') {
    state.pickerReturnFocus.focus();
  }
  state.pickerReturnFocus = null;
}

function resetDynamicRoutingDefaults() {
  if (!state.dispatchDraft) return;
  state.dispatchDraft.effortEnabled = true;
  state.dispatchDraft.casualEffort = 'low';
  state.dispatchDraft.standardEffort = 'medium';
  state.dispatchDraft.deepEffort = 'high';
  state.dispatchDraft.deepThreshold = 0.68;
  state.dispatchDraft.boostOnMediaSearch = true;
  state.dispatchDraft.saverThresholdPct = 20;
  state.dispatchDraft.saverCrossPool = true;
  state.dispatchDirty = true;
  renderDispatchWorkbench(state.status);
  showToast('已填入推荐默认值（默认 Medium 中枢），点击底部「一键应用并保存」生效', 'ok');
}

function discardDispatchDraft() {
  if (!state.status) return;
  state.dispatchDirty = false;
  renderDispatchWorkbench(state.status, { syncFromServer: true });
  showToast('已撤销未保存的模型调度修改', 'info');
}

async function applyDispatchConfig() {
  const s = state.status;
  const draft = state.dispatchDraft;
  if (!s || !draft) return;
  const live = buildServerDispatchSnapshot(s);
  const diff = computeDispatchDiff(draft, live, s);
  if (!diff.hasAnyChange) return;

  const btn = $('btn-dispatch-apply');
  const discardBtn = $('btn-dispatch-discard');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在应用并保存…';
  }
  if (discardBtn) discardBtn.disabled = true;
  petReact('model_switching', { targetEl: btn });

  try {
    if (diff.hasBackendChange) {
      await api('/api/backend', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ backend: draft.backend, model: draft.primaryModel }),
      });
    }
    if (diff.hasRoutingChange) {
      await api('/api/routing', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: !!draft.rtEnabled,
          fallback_1: draft.fallback1 || '',
          fallback_2: draft.fallback2 || '',
          dynamic: {
            mode: draft.mode || 'fixed',
            effort_enabled: draft.mode === 'auto' ? true : !!draft.effortEnabled,
            deep_model: draft.deepModel || '',
            deep_threshold: Number(draft.deepThreshold || 0.68),
            casual_effort: draft.casualEffort || 'low',
            standard_effort: draft.standardEffort || 'medium',
            deep_effort: draft.deepEffort || 'high',
            boost_on_media_search: !!draft.boostOnMediaSearch,
            quota_saver_enabled: !!draft.saverEnabled,
            quota_saver_threshold_pct: Number(draft.saverThresholdPct || 20),
            quota_saver_cross_pool: !!draft.saverCrossPool,
            quota_saver_model: draft.saverModel || '',
          },
        }),
      });
    }
    state.dispatchDirty = false;
    showToast(`模型调度配置已生效（${DISPATCH_MODE_LABELS[draft.mode] || draft.mode}）`, 'ok');
    await refreshAll({ silent: true });
    petReact(diff.hasBackendChange ? 'model_switched' : 'routing_saved', { targetEl: btn });
  } catch (e) {
    showToast(`保存失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn, text: `模型调度保存失败：${e.message}` });
    renderDispatchWorkbench(state.status);
  } finally {
    if (discardBtn) discardBtn.disabled = false;
  }
}

/* ==================== 双地时空同步 ==================== */
const WEEKDAY_CN = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

function formatLiveZoneClock(tzName, fallbackClock) {
  try {
    const now = new Date();
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: tzName,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      weekday: 'short',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(now);
    const map = {};
    parts.forEach((p) => { map[p.type] = p.value; });
    const wdMap = { Sun: '周日', Mon: '周一', Tue: '周二', Wed: '周三', Thu: '周四', Fri: '周五', Sat: '周六' };
    const wd = wdMap[map.weekday] || WEEKDAY_CN[now.getDay()];
    return {
      clock: `${map.hour}:${map.minute}:${map.second}`,
      date: `${map.year}-${map.month}-${map.day} ${wd}`,
    };
  } catch {
    const raw = String(fallbackClock || '');
    const m = raw.match(/^(\d{4}-\d{2}-\d{2}\s+\S+)\s+(\d{2}:\d{2})$/);
    if (m) return { clock: `${m[2]}:00`, date: m[1] };
    return { clock: '--:--:--', date: raw || '等待同步' };
  }
}

function tickSpacetimeClocks() {
  const st = state.status?.spacetime;
  if (!st) return;
  const bot = formatLiveZoneClock(st.bot_timezone, st.bot_time);
  const usr = formatLiveZoneClock(st.user_timezone, st.user_time);
  $('st-bot-clock').textContent = bot.clock;
  $('st-bot-date').textContent = bot.date;
  $('st-user-clock').textContent = usr.clock;
  $('st-user-date').textContent = usr.date;
}

function renderSpacetime(st) {
  if (!st) return;
  $('st-bot-offset').textContent = st.bot_offset || 'UTC-8';
  $('st-bot-loc').textContent = st.bot_location || '—';
  $('st-bot-loc').title = `${st.bot_location || ''} (${st.bot_timezone || ''})`;
  $('st-user-offset').textContent = st.user_offset || 'UTC+8';
  $('st-user-label').textContent = st.user_time_label || '当地时间';
  $('st-user-loc').textContent = st.user_location || '—';
  $('st-user-loc').title = `${st.user_location || ''} (${st.user_timezone || ''})`;
  $('st-diff-badge').textContent = `相差 ${st.diff_hours ?? '--'} 小时`;
  const spRow = $('st-today-special');
  if (spRow) {
    const parts = [];
    if (st.user_lunar) parts.push(`<span class="badge">${esc(st.user_lunar)}</span>`);
    (st.today_special_days || []).forEach((d) => {
      parts.push(`<span class="badge ok">${esc(d.name)}</span>`);
    });
    spRow.innerHTML = parts.join('');
  }
  if ($('gr-spacetime-preview')) {
    $('gr-spacetime-preview').textContent = st.note || '等待同步…';
  }
  tickSpacetimeClocks();
}

/* ==================== 状态刷新与动作 ==================== */
async function refreshAll({ silent = false } = {}) {
  const request = ++state.statusRequest;
  $('btn-refresh-all').disabled = true;
  document.querySelector('.topbar').setAttribute('aria-busy', 'true');
  const refreshBtn = $('btn-refresh-all');
  const svg = refreshBtn.querySelector('svg');
  svg?.classList.add('spin');
  try {
    const s = await api('/api/status');
    if (request !== state.statusRequest) return;
    const previous = state.status;
    const prevBackend = previous?.backend;
    const prevModel = state.status?.model;
    state.status = s;

    // 若服务端实际运行配置发生了变化，同步选中项
    if (!state.selectedBackend || prevBackend !== s.backend || prevModel !== s.model) {
      state.selectedBackend = s.backend;
      state.selectedModel = s.available_backends?.[s.backend]?.current_model || s.model;
    }

    $('hdr-version').textContent = `v${s.version}`;
    if ($('nav-changelog-ver')) $('nav-changelog-ver').textContent = `v${s.version}`;
    $('console-controls').dataset.gateway = s.qq_ready ? 'online' : 'local';
    $('console-controls').querySelector('summary').title = s.qq_ready ? 'QQ 网关在线 · 工作台设置' : '仅 WebUI 模式 · 工作台设置';
    const qqEl = $('hdr-qq');
    qqEl.innerHTML = `<span class="dot ${s.qq_ready ? 'ok' : 'warn'}"></span>${s.qq_ready ? 'QQ 网关在线' : '仅 WebUI 模式'}`;
    qqEl.className = `badge ${s.qq_ready ? 'ok' : 'warn'}`;

    const tosEl = $('hdr-tos');
    tosEl.innerHTML = `<span class="dot ${s.strict_tos_mode ? 'ok' : 'warn'}"></span>${s.strict_tos_mode ? '单人合规保护中' : '群聊已放开群友 @'}`;
    tosEl.className = `badge ${s.strict_tos_mode ? 'ok' : 'warn'}`;

    const eng = formatActiveEngineDisplay(s);
    $('side-backend-tag').textContent = eng.backendTag;
    $('side-model-name').innerHTML = `${brandIconHtml(eng.brand, 'xs')}<span>${esc(eng.sideText)}</span>`;
    $('side-model-name').title = eng.tooltip;
    $('nav-stk-cnt').textContent = `${s.stickers_enabled}/${s.stickers_total}`;
    if ($('nav-integrations-cnt') && typeof s.integrations_enabled === 'number') {
      if (typeof s.integrations_installed === 'number') {
        $('nav-integrations-cnt').textContent = s.integrations_installed ? `${s.integrations_enabled}/${s.integrations_installed}` : '0';
      } else {
        $('nav-integrations-cnt').textContent = String(s.integrations_enabled);
      }
    }
    if ($('nav-cognition-badge') && s.cognition_mood) {
      $('nav-cognition-badge').textContent = s.cognition_mood.slice(0, 6);
    }

    // KPI 卡片
    $('kpi-model').innerHTML = `${brandIconHtml(eng.brand, 'sm')}<span class="kpi-model-text">${esc(eng.kpiText)}</span>`;
    $('kpi-model').title = eng.tooltip;
    $('kpi-backend').textContent = eng.kpiSub;
    $('kpi-p50').textContent = s.p50_latency_ms > 0 ? `${s.p50_latency_ms ?? '—'} ms` : '—';
    $('kpi-hour').textContent = s.guardrails.current_hour_requests;
    $('kpi-hour-sub').textContent = `每小时上限 ${s.guardrails.max_requests_per_hour} 次`;
    $('kpi-stickers').textContent = `${s.stickers_enabled} / ${s.stickers_total}`;

    renderDispatchWorkbench(s, { syncFromServer: !state.dispatchDirty });
    renderDutySummary(s);
    renderSpacetime(s.spacetime);
    $('sync-time').textContent = new Date().toLocaleTimeString('zh-CN', {hour12: false}) + ' 更新';
    renderRoutingHealth(s.recent_metrics || []);
    renderMetrics(s.recent_metrics || []);
    const oldScope = state.selectedScope;
    renderScopes(s.scopes || []);
    renderSandboxSelectors(s);
    if (state.activeTab === 'memories' && oldScope !== state.selectedScope) loadScopeData();
    renderModelsSummary();

    if (!silent) showToast('控制台状态已同步', 'ok');
  } catch (e) {
    if (request === state.statusRequest) {
      $('console-controls').dataset.gateway = 'error';
      $('sync-time').textContent = state.status ? '同步失败，显示上次数据' : '未能连接服务';
      showToast(`状态加载失败：${e.message}`, 'err');
    }
  } finally {
    if (request === state.statusRequest) {
      refreshBtn.disabled = false;
      document.querySelector('.topbar').removeAttribute('aria-busy');
      svg?.classList.remove('spin');
    }
  }
}

async function refreshQuota() {
  const btn = $('btn-refresh-quota');
  const svg = btn.querySelector('svg');
  btn.disabled = true;
  svg?.classList.add('spin');
  petReact('quota_refresh', { targetEl: btn });
  try {
    const d = await api('/api/quota/refresh', { method: 'POST' });
    if (state.status) state.status.quota = d.quota;
    renderQuota(d.quota);
    showToast(`配额已刷新：${d.quota.raw_summary}`, 'ok');
    petReact('quota_done', { targetEl: $('quota-pools'), quota: d.quota });
  } catch (e) {
    showToast(`刷新额度失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn, text: `刷新配额失败啦：${e.message}` });
  } finally {
    btn.disabled = false;
    svg?.classList.remove('spin');
  }
}

async function resetSessions() {
  const ok = await askConfirm({
    title: '重置全部后端对话 Session？',
    desc: '将重建常驻 CLI 会话上下文（不会删除 SQLite 里的历史记忆与对话记录）。',
    okText: '立即重置',
    danger: false,
  });
  if (!ok) return;
  try {
    await api('/api/sessions/reset', { method: 'POST', body: '{}' });
    showToast('已重置全部后端对话 Session', 'ok');
  } catch (e) {
    showToast(`重置失败：${e.message}`, 'err');
  }
}

async function clearRoutingCooldown() {
  try {
    await api('/api/routing/clear-cooldown', { method: 'POST', body: '{}' });
    showToast('已清除模型短熔断冷却状态', 'ok');
    await refreshAll({ silent: true });
    petReact('routing_saved', { targetEl: $('rt-chain-visual'), text: '短熔断已清空，主模型重新上岗啦！' });
  } catch (e) {
    showToast(`操作失败：${e.message}`, 'err');
  }
}

/* ==================== 执勤手账摘要（填充总览右侧平衡卡片） ==================== */
function renderDutySummary(s) {
  const tosEl = $('duty-tos');
  const cdEl = $('duty-cooldown');
  const memEl = $('duty-memories');
  const stkEl = $('duty-stickers');
  if (!tosEl || !cdEl || !memEl || !stkEl || !s) return;

  tosEl.textContent = s.strict_tos_mode ? '单人合规保护中' : '白名单群友已放开';
  tosEl.className = `duty-v ${s.strict_tos_mode ? 'ok' : 'warn'}`;

  const cds = s.routing?.active_cooldowns || [];
  if (cds.length) {
    cdEl.textContent = `${cds.length} 个模型冷却中`;
    cdEl.className = 'duty-v warn tabular';
  } else if (s.routing?.enabled) {
    cdEl.textContent = `就绪 · 冷却 ${s.routing.cooldown_sec}s`;
    cdEl.className = 'duty-v ok tabular';
  } else {
    cdEl.textContent = '容灾路由未开启';
    cdEl.className = 'duty-v tabular';
  }

  const scopes = s.scopes || [];
  const totalMem = scopes.reduce((acc, sc) => acc + Number(sc.memories || 0), 0);
  const learnedMem = scopes.reduce((acc, sc) => acc + Number(sc.learned_memories || 0), 0);
  memEl.textContent = `共 ${totalMem} 条（自主学习 ${learnedMem} 条）`;

  const gap = s.guardrails?.sticker_min_gap_turns ?? 2;
  const maxCand = s.guardrails?.max_sticker_candidates ?? 12;
  stkEl.textContent = `软冷却 ${gap} 轮 · 候选 ${maxCand} 张`;
}

/* ==================== 链路执勤脉搏（基于 recent_metrics，零新增接口） ==================== */
function formatLatencySec(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return '0s';
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`;
}

function renderRoutingHealth(metrics) {
  const rateEl = $('rt-health-rate');
  const fallbackEl = $('rt-health-fallback');
  const latencyEl = $('rt-health-latency');
  const stripEl = $('rt-heartbeat-strip');
  if (!rateEl || !fallbackEl || !latencyEl || !stripEl) return;

  const list = Array.isArray(metrics) ? metrics : [];
  const total = list.length;
  const okCount = list.filter((m) => !!m.ok).length;
  const routedCount = list.filter((m) => !!m.ok && typeof m.note === 'string' && m.note.startsWith('已路由')).length;
  const validLatencies = list
    .filter((m) => !!m.ok && Number(m.latency_ms) > 0)
    .map((m) => Number(m.latency_ms));

  if (!total) {
    rateEl.textContent = '待采样';
    rateEl.className = 'rh-v tabular';
    fallbackEl.textContent = '0 次回退';
    fallbackEl.className = 'rh-v tabular';
    latencyEl.textContent = '—';
  } else {
    const pct = ((okCount / total) * 100).toFixed(1);
    rateEl.textContent = `${pct}% · ${okCount}/${total}`;
    rateEl.className = `rh-v tabular ${okCount === total ? 'ok' : okCount / total >= 0.85 ? 'warn' : 'err'}`;
    fallbackEl.textContent = routedCount > 0 ? `${routedCount} 次自动接管` : '0 次回退';
    fallbackEl.className = `rh-v tabular ${routedCount > 0 ? 'warn' : 'ok'}`;
    if (validLatencies.length) {
      const avg = validLatencies.reduce((a, b) => a + b, 0) / validLatencies.length;
      const peak = Math.max(...validLatencies);
      latencyEl.textContent = `均值 ${formatLatencySec(avg)} · 峰值 ${formatLatencySec(peak)}`;
    } else {
      latencyEl.textContent = '—';
    }
  }

  // recent_metrics 为倒序（索引 0 最新），此处反转为从左到右：较早 -> 最新
  const slotsCount = 24;
  const recentChrono = list.slice(0, slotsCount).reverse();
  const emptyCount = Math.max(0, slotsCount - recentChrono.length);
  const parts = [];
  for (let i = 0; i < emptyCount; i += 1) {
    parts.push('<span class="hb-slot empty" role="listitem" title="暂无历史样本"></span>');
  }
  for (const m of recentChrono) {
    const isRouted = !!m.ok && typeof m.note === 'string' && m.note.startsWith('已路由');
    const cls = !m.ok ? 'err' : isRouted ? 'routed' : 'ok';
    const stateText = !m.ok ? `异常（${m.note || '失败'}）` : isRouted ? `接管（${m.note}）` : '直出成功';
    const msText = Number(m.latency_ms) > 0 ? `${Math.round(Number(m.latency_ms))}ms` : '-';
    const activePlugins = (Array.isArray(m.integrations_trace) ? m.integrations_trace : [])
      .filter((t) => t && (t.kind === 'action' || t.kind === 'enriched'))
      .map((t) => `${t.short_name || t.service}${t.label ? `·${t.label}` : ''}`);
    const pluginTip = activePlugins.length ? ` · 插件：${activePlugins.join('、')}` : '';
    const tip = `${m.ts || ''} · ${m.model || ''} · ${msText} · ${stateText}${pluginTip}`;
    parts.push(`<span class="hb-slot ${cls}" role="listitem" title="${esc(tip)}"></span>`);
  }
  stripEl.innerHTML = parts.join('');
}

function renderPluginTraceBadges(trace, { showUnused = true } = {}) {
  const list = Array.isArray(trace) ? trace.filter(Boolean) : [];
  if (!list.length) {
    return showUnused
      ? '<span class="muted" title="本轮仅由模型或原生联网完成，未触发拓展插件">未使用</span>'
      : '';
  }
  const active = list.filter((t) => t.kind === 'action' || t.kind === 'enriched');
  const ambient = list.filter((t) => t.kind === 'ambient');
  const badges = [];
  for (const t of active) {
    const ok = t.ok !== false;
    const cls = ok ? 'plugin-active' : 'danger';
    const baseName = t.short_name || t.display_name || t.service || '插件';
    const actLbl = t.label || (t.kind === 'enriched' ? '链接预解析' : '调用');
    const mediaPart = t.has_media ? '+配图' : '';
    const failPart = ok ? '' : '· 未执行';
    const text = `${baseName} · ${actLbl}${mediaPart}${failPart}`;
    const tipParts = [t.display_name || baseName, t.detail || '', t.error ? `原因: ${t.error}` : ''].filter(Boolean);
    badges.push(`<span class="badge ${cls}" title="${esc(tipParts.join(' — '))}">${esc(text)}</span>`);
  }
  for (const t of ambient) {
    const baseName = t.short_name || t.display_name || t.service || '环境';
    const tipParts = [`静默环境背景注入（未主动调用动作）`, t.display_name || baseName, t.detail || ''].filter(Boolean);
    badges.push(`<span class="badge plugin-ambient" title="${esc(tipParts.join(' · '))}">背景：${esc(baseName)}</span>`);
  }
  return badges.join('');
}

function renderMetrics(list) {
  const tbody = $('metrics-body');
  if (!list.length) {
    tbody.innerHTML = '<tr><td colspan="8" class="empty-state">暂无推理调用记录</td></tr>';
    return;
  }
  tbody.innerHTML = list.map((m) => {
    const isRouted = m.ok && m.note && m.note.startsWith('已路由');
    const memTag = m.memory_op ? `<span class="badge learned">${esc(m.memory_op)}</span>` : '';
    const revStr = m.review_status || '';
    const revCls = (revStr.startsWith('自修') || revStr.startsWith('重答'))
      ? 'claude'
      : revStr.startsWith('放行(D2')
        ? 'ok'
        : revStr.startsWith('放行')
          ? 'danger'
          : 'gemini';
    const revTag = revStr ? `<span class="badge ${revCls}" title="审校与决策：${esc(revStr)}">${esc(revStr)}</span>` : '';
    let statusHtml = `<div class="row" style="gap:6px;"><span class="badge ok">成功</span>${revTag}${memTag}</div>`;
    if (isRouted) {
      statusHtml = `
        <div class="metric-status-cell">
          <div class="row" style="gap:6px;"><span class="badge warn" title="${esc(m.note)}">成功 · 已路由</span>${revTag}${memTag}</div>
          <div class="metric-note" title="${esc(m.note)}">${esc(m.note)}</div>
        </div>
      `;
    } else if (!m.ok) {
      const errText = m.note || '未知失败';
      statusHtml = `
        <div class="metric-status-cell">
          <span class="badge danger">失败</span>
          <div class="metric-note metric-note-err" title="${esc(errText)}">${esc(errText)}</div>
        </div>
      `;
    }
    const ms = Number(m.latency_ms) || 0;
    const pct = ms > 0 ? Math.max(8, Math.min(100, Math.round((ms / 30000) * 100))) : 8;
    const barCls = !m.ok ? 'fail' : ms > 15000 ? 'slow' : '';
    const mBrand = getModelBrand(m.model, m.backend);
    const pluginsHtml = renderPluginTraceBadges(m.integrations_trace, { showUnused: true });
    return `
      <tr>
        <td class="tabular">${esc(m.ts)}</td>
        <td><span class="badge">${esc(m.channel)}</span></td>
        <td class="muted">${esc(m.scope_key)}</td>
        <td><span class="model-with-icon">${brandIconHtml(mBrand, 'xs')}<span>${esc(m.model)}</span></span></td>
        <td class="tabular">
          <div class="latency-cell">
            <span class="latency-bar" aria-hidden="true"><i class="latency-bar-fill ${barCls}" style="width:${pct}%"></i></span>
            <span>${ms} ms</span>
          </div>
        </td>
        <td>${m.sticker ? `<span class="badge gemini">${esc(m.sticker)}</span>` : '<span class="muted">-</span>'}</td>
        <td><div class="metric-plugins-cell">${pluginsHtml}</div></td>
        <td>${statusHtml}</td>
      </tr>
    `;
  }).join('');
}

/* ==================== 极简人设工坊 ==================== */
async function loadPersona() {
  try {
    const d = await api('/api/persona');
    if ($('persona-editor').value !== state.personaSavedText || state.personaSaving) return;
    state.personaSavedText = d.text;
    $('persona-editor').value = d.text;
    updatePersonaStats();
    renderPersonaBackups(d.backups || []);
  } catch (e) {
    showToast(`人设加载失败：${e.message}`, 'err');
  }
}

function updatePersonaStats() {
  const txt = $('persona-editor').value;
  const bytes = new Blob([txt]).size;
  const stats = $('persona-stats');
  stats.textContent = `${Array.from(txt).length} 字符 / ${bytes} B`;
  stats.className = `badge tabular ${bytes <= 1500 ? 'ok' : 'warn'}`;
  const dirty = txt !== state.personaSavedText;
  $('persona-dirty').style.display = dirty ? 'inline-flex' : 'none';
  $('btn-persona-discard').disabled = !dirty;
}

function renderPersonaBackups(backups) {
  const box = $('persona-backups');
  if (!backups.length) {
    box.innerHTML = '<div class="empty-state">暂无历史备份快照</div>';
    return;
  }
  box.innerHTML = backups.map((b) => `
    <div class="backup-item">
      <div>
        <div class="backup-time tabular">${esc(b.mtime)}</div>
        <div class="backup-meta tabular">${esc(b.name)} · ${b.bytes} B</div>
      </div>
      <button type="button" class="btn btn-secondary btn-sm" data-rollback="${esc(b.name)}">回滚</button>
    </div>
  `).join('');
}

async function savePersona() {
  if (state.personaSaving || $('persona-editor').value === state.personaSavedText) return;
  state.personaSaving = true;
  const text = $('persona-editor').value;
  try {
    const d = await api('/api/persona', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    });
    state.personaSavedText = text.trim() + '\n';
    if ($('persona-editor').value === text) $('persona-editor').value = state.personaSavedText;
    updatePersonaStats();
    renderPersonaBackups(d.backups || []);
    showToast(`人设已热生效，并自动备份为 ${d.backup}`, 'ok');
    petReact('persona_saved', { targetEl: $('btn-persona-save') });
  } catch (e) {
    showToast(`保存失败：${e.message}`, 'err');
    petReact('error', { targetEl: $('btn-persona-save') });
  } finally {
    state.personaSaving = false;
  }
}

async function rollbackPersona(backupName) {
  const ok = await askConfirm({
    title: '回滚人设到历史快照？',
    desc: `即将恢复备份 ${backupName}，当前版本也会自动留存一份备份。`,
    okText: '确认回滚',
    danger: false,
  });
  if (!ok) return;
  try {
    const d = await api('/api/persona/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ backup: backupName }),
    });
    state.personaSavedText = d.text;
    $('persona-editor').value = d.text;
    updatePersonaStats();
    renderPersonaBackups(d.backups || []);
    showToast('已回滚人设并热生效', 'ok');
    petReact('persona_rollback', { targetEl: $('persona-backups') });
  } catch (e) {
    showToast(`回滚失败：${e.message}`, 'err');
  }
}

/* ==================== 表情包库与侧滑抽屉 ==================== */
async function loadStickers() {
  try {
    const q = $('stk-search').value.trim();
    const d = await api(`/api/stickers?q=${encodeURIComponent(q)}`);
    if (q !== $('stk-search').value.trim()) return;
    state.stickers = d.items || [];
    renderStickers();
  } catch (e) {
    showToast(`表情包加载失败：${e.message}`, 'err');
  }
}

function renderStickers() {
  const grid = $('sticker-grid');
  const filtered = state.stickers.filter((s) => {
    if (state.stickerFilter === 'enabled') return s.enabled;
    if (state.stickerFilter === 'disabled') return !s.enabled;
    return true;
  });

  if (!filtered.length) {
    grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1;">没有符合条件的表情包</div>';
    return;
  }

  grid.innerHTML = filtered.map((s) => {
    const tags = (s.tags || '').split(/[\/、,，\s]+/).filter(Boolean).slice(0, 4);
    return `
      <div class="sticker-card ${s.enabled ? '' : 'disabled'}" data-sid="${s.id}">
        <div class="sticker-stage">
          <span class="sticker-fmt">${esc(s.fmt)}</span>
          <span class="sticker-use tabular">用过 ${s.usage_count} 次</span>
          <img class="sticker-thumb" src="/stickers/${encodeURIComponent(s.file_name)}" alt="${esc(s.alias)}" loading="lazy" decoding="async" />
        </div>
        <div class="sticker-body">
          <div class="row-between">
            <span class="sticker-alias">${esc(s.alias)}</span>
            <span class="badge ${s.enabled ? 'ok' : ''}">${s.enabled ? '启用' : '已停用'}</span>
          </div>
          <div class="sticker-tags">
            ${tags.length ? tags.map((t) => `<span class="tag-chip">${esc(t)}</span>`).join('') : '<span class="muted">无情绪标签</span>'}
          </div>
          <div class="sticker-scene">${esc(s.scene || '未填写适用场景')}</div>
          <div class="sticker-actions">
            <button type="button" class="btn btn-secondary btn-sm" data-stk-action="edit" data-sid="${s.id}">编辑详情</button>
            <button type="button" class="btn btn-ghost btn-sm" data-stk-action="toggle" data-sid="${s.id}">${s.enabled ? '禁用' : '启用'}</button>
          </div>
        </div>
      </div>
    `;
  }).join('');
}

function openStickerDrawer(mode, sticker = null) {
  state.drawerOpener = document.activeElement;
  state.drawerMode = mode;
  state.editingStickerId = sticker ? sticker.id : null;
  const isUpload = mode === 'upload';

  $('drawer-title').textContent = isUpload ? '上传新表情包' : `编辑表情包 · ${sticker.alias}`;
  $('drawer-upload-area').style.display = isUpload ? 'block' : 'none';
  $('drawer-edit-preview').style.display = isUpload ? 'none' : 'grid';
  $('drawer-enabled-wrap').style.display = isUpload ? 'none' : 'flex';
  $('btn-drawer-delete').style.display = isUpload ? 'none' : 'inline-flex';
  $('btn-drawer-submit').textContent = isUpload ? '上传并启用' : '保存修改';

  if (isUpload) {
    state.uploadFile = null;
    $('stk-upload-file').value = '';
    $('stk-upload-preview').style.display = 'none';
    $('stk-upload-preview').removeAttribute('src');
    $('stk-dropzone-text').textContent = '点击或拖拽图片到这里（jpg / png / gif / webp，上限 10MB）';
    $('drawer-alias').value = '';
    $('drawer-tags').value = '';
    $('drawer-scene').value = '';
  } else {
    $('drawer-edit-img').src = `/stickers/${encodeURIComponent(sticker.file_name)}`;
    $('drawer-alias').value = sticker.alias || '';
    $('drawer-tags').value = sticker.tags || '';
    $('drawer-scene').value = sticker.scene || '';
    $('drawer-enabled').checked = !!sticker.enabled;
  }

  $('backdrop').classList.add('open');
  const drawer = $('sticker-drawer');
  drawer.inert = false;
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
  $('btn-close-drawer').focus();
  window.DafeiyuPet?.onBackdropChange?.();
  petReact('sticker_drawer', { targetEl: drawer });
}

function closeStickerDrawer() {
  const drawer = $('sticker-drawer');
  state.drawerOpener?.focus();
  drawer.inert = true;
  state.uploadFile = null;
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  state.drawerMode = null;
  state.editingStickerId = null;
  if (!$('confirm-modal').classList.contains('open') && !$('sidebar').classList.contains('open')) {
    $('backdrop').classList.remove('open');
  }
  window.DafeiyuPet?.onBackdropChange?.();
  if (window.DafeiyuPet?.isEnabled?.()) {
    window.DafeiyuPet?.returnToStool?.({ silent: true });
  }
}

function readPreview(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('读取图片失败，请重新选择'));
    reader.readAsDataURL(file);
  });
}

async function previewUploadFile(file) {
  const img = $('stk-upload-preview');
  state.uploadFile = file || null;
  img.removeAttribute('src');
  img.style.display = 'none';
  if (!file) return;
  if (file.size > 10 * 1024 * 1024 || !file.size) {
    state.uploadFile = null;
    $('stk-upload-file').value = '';
    $('stk-dropzone-text').textContent = '请重新选择 10 MB 以内的图片';
    showToast('图片大小必须在 1 B 至 10 MB 之间', 'err');
    return;
  }
  $('stk-dropzone-text').textContent = `${file.name || '已选图片'} · ${(file.size / 1024).toFixed(1)} KB`;
  try {
    const url = await readPreview(file);
    if (state.uploadFile !== file) return;
    img.src = url;
    img.style.display = 'block';
  } catch (e) {
    if (state.uploadFile === file) showToast(e.message, 'err');
  }
}

async function submitStickerDrawer() {
  const btn = $('btn-drawer-submit');
  const origText = btn.textContent;
  btn.disabled = true;
  btn.textContent = state.drawerMode === 'upload' ? '上传中...' : '保存中...';
  try {
    if (state.drawerMode === 'upload') {
      const file = state.uploadFile || $('stk-upload-file').files?.[0];
      if (!file) {
        showToast('请先选择或拖拽一张图片', 'err');
        return;
      }
      const fd = new FormData();
      fd.append('file', file, file.name || 'upload.jpg');
      fd.append('alias', $('drawer-alias').value.trim());
      fd.append('tags', $('drawer-tags').value.trim());
      fd.append('scene', $('drawer-scene').value.trim());
      await api('/api/stickers', { method: 'POST', body: fd });
      showToast('表情包上传成功并已启用', 'ok');
    } else if (state.drawerMode === 'edit' && state.editingStickerId != null) {
      await api(`/api/stickers/${state.editingStickerId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          alias: $('drawer-alias').value.trim(),
          tags: $('drawer-tags').value.trim(),
          scene: $('drawer-scene').value.trim(),
          enabled: $('drawer-enabled').checked,
        }),
      });
      showToast('表情包信息已更新', 'ok');
    }
    closeStickerDrawer();
    await loadStickers();
    await refreshAll({ silent: true });
    petReact('sticker_saved', { targetEl: $('btn-open-upload') });
  } catch (e) {
    showToast(`操作失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn });
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

async function toggleStickerQuick(sid) {
  const rec = state.stickers.find((s) => s.id === sid);
  if (!rec) return;
  try {
    await api(`/api/stickers/${sid}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: !rec.enabled }),
    });
    showToast(rec.enabled ? `已禁用「${rec.alias}」` : `已启用「${rec.alias}」`, 'ok');
    await loadStickers();
    await refreshAll({ silent: true });
    petReact('sticker_toggled', { targetEl: $('sticker-grid') });
  } catch (e) {
    showToast(e.message, 'err');
  }
}

async function deleteEditingSticker() {
  const rec = state.stickers.find((s) => s.id === state.editingStickerId);
  if (!rec) return;
  const ok = await askConfirm({
    title: `删除表情包「${rec.alias}」？`,
    desc: '将同时从数据库和磁盘移除该图片文件，操作不可撤销。',
    okText: '永久删除',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/stickers/${rec.id}`, { method: 'DELETE' });
    showToast(`已删除「${rec.alias}」`, 'ok');
    closeStickerDrawer();
    await loadStickers();
    await refreshAll({ silent: true });
    petReact('sticker_deleted', { targetEl: $('sticker-grid') });
  } catch (e) {
    showToast(`删除失败：${e.message}`, 'err');
  }
}

/* ==================== 记忆与上下文（来源筛选 + 倒序高亮 + 内联编辑） ==================== */
const MEMORY_SOURCE_META = {
  learned: { label: '自主学习', cls: 'learned' },
  manual: { label: '手动添加', cls: 'manual' },
  consolidated: { label: '整理归纳', cls: 'gemini' },
  legacy: { label: '历史导入', cls: '' },
};

function renderScopes(scopes) {
  const list = scopes.length ? scopes : [{ scope_key: 'group:default', memories: 0, learned_memories: 0, turns: 0 }];
  if (!state.selectedScope || !list.some((s) => s.scope_key === state.selectedScope)) {
    state.selectedScope = list[0].scope_key;
  }
  const box = $('scope-pills');
  box.innerHTML = list.map((s) => {
    const isPriv = s.scope_key.startsWith('private:');
    const label = isPriv ? `私聊 · ${s.scope_key.slice(-8)}` : `群聊 · ${s.scope_key.slice(-8)}`;
    const learnedPart = s.learned_memories ? `（含 ${s.learned_memories} 新学）` : '';
    return `
      <button type="button" class="scope-pill ${s.scope_key === state.selectedScope ? 'active' : ''}" data-scope="${esc(s.scope_key)}" title="${esc(s.scope_key)}">
        <span>${esc(label)}</span>
        <span class="badge tabular">${s.memories} 记忆${learnedPart} / ${s.turns} 轮</span>
      </button>
    `;
  }).join('');
}

function renderSandboxSelectors(status) {
  const ownerName = String(status?.owner_name || '').trim();
  const ownerOpt = $('sb-owner-opt');
  if (ownerOpt) {
    ownerOpt.textContent = (ownerName && ownerName !== '主人') ? `身份：主人（${ownerName}）` : '身份：主人';
  }
  const sel = $('sb-scope');
  if (!sel) return;
  const prevVal = sel.value || 'sandbox:group';
  const groupName = String(status?.group_name || '').trim() || '真实群聊';
  const realGroups = (status?.scopes || []).filter((it) => String(it?.scope_key || '').startsWith('group:'));
  const opts = [
    { value: 'sandbox:group', label: '独立试聊群（不污染主群记忆）' },
  ];
  for (const g of realGroups) {
    const sk = String(g.scope_key);
    const shortId = sk.slice(-8);
    const label = realGroups.length === 1
      ? `${groupName}（只读预览）`
      : `群聊 · ${shortId}（只读预览）`;
    opts.push({ value: sk, label });
  }
  opts.push({ value: 'private:sandbox', label: '独立私聊试聊' });
  sel.innerHTML = opts.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('');
  if (opts.some((o) => o.value === prevVal)) sel.value = prevVal;
  updateSandboxPersistence();
}

function updateSandboxPersistence() {
  const readOnly = $('sb-scope').value.startsWith('group:');
  const check = $('sb-persist');
  if (readOnly && !check.disabled) {
    check.dataset.saved = String(check.checked);
    check.checked = false;
  } else if (!readOnly && check.disabled) {
    check.checked = check.dataset.saved === 'true';
  }
  check.disabled = readOnly;
  $('sb-persist-label').textContent = readOnly ? '仅查看上下文，不写入真实群' : '保留沙箱多轮上下文';
}

async function loadScopeData() {
  if (!state.selectedScope) return;
  await Promise.all([loadMemories(), loadTurns(), loadMemoryLifecycle(), loadMemoryBackups()]);
}

function renderMemoryLifecycle(data) {
  if (!data) return;
  const w = data.window || {};
  const sm = data.summary || {};
  const vol = data.volume || {};
  const logs = Array.isArray(data.logs) ? data.logs : [];
  if ($('mem-window-badge')) {
    const stateText = w.warm ? `热窗 · ${w.turns_in_window || 0}/${w.max_turns || 25}轮 · ${w.tokens || 0}tok` : `冷窗 · 待压缩 ${sm.pending_turns || 0} 轮`;
    $('mem-window-badge').textContent = stateText;
    $('mem-window-badge').className = `badge tabular ${w.warm ? 'ok' : 'gemini'}`;
  }
  if ($('mem-volume-badge')) {
    const over = vol.count >= vol.min_memories || vol.total_chars >= vol.min_chars;
    $('mem-volume-badge').textContent = `非置顶 ${vol.count ?? 0}/${vol.min_memories ?? 100} 条 · ${vol.total_chars ?? 0}/${vol.min_chars ?? 8000} 字`;
    $('mem-volume-badge').className = `badge tabular ${over ? 'warn' : ''}`;
  }
  const tc = data.tier_classification || {};
  if ($('mem-classify-badge')) {
    const intervalH = tc.interval_hours || 72;
    const mythosInfo = `Mythos ${tc.mythos_count ?? 0}/${tc.mythos_cap ?? 12}`;
    if (!tc.last_classified_at) {
      $('mem-classify-badge').textContent = `自动分级：待首次巡检 · ${mythosInfo}`;
      $('mem-classify-badge').className = 'badge tabular warn';
    } else if ((tc.next_due_in_sec || 0) <= 0) {
      $('mem-classify-badge').textContent = `自动分级：即将闲时巡检 · ${mythosInfo}`;
      $('mem-classify-badge').className = 'badge tabular gemini';
    } else {
      const remH = Math.max(1, Math.ceil((tc.next_due_in_sec || 0) / 3600));
      $('mem-classify-badge').textContent = `自动分级：${intervalH}h周期 · 约${remH}h后巡检 · ${mythosInfo}`;
      $('mem-classify-badge').className = 'badge tabular ok';
    }
  }
  if ($('mem-rolling-summary')) {
    if (sm.text) {
      const coolTag = sm.cooled ? '（已降温归档，新窗不再常驻注入）' : `（已压缩 ${sm.turns_compacted || 0} 轮，待压缩 ${sm.pending_turns || 0} 轮）`;
      $('mem-rolling-summary').textContent = `${sm.text} ${coolTag}`;
    } else {
      $('mem-rolling-summary').textContent = `暂无滚动压缩摘要（当前待压缩 ${sm.pending_turns || 0} 轮）`;
    }
  }
  if ($('mem-logs-count')) $('mem-logs-count').textContent = logs.length;
  const box = $('consolidation-logs-list');
  if (!box) return;
  if (!logs.length) {
    box.innerHTML = '<div class="empty-state">暂无整理记录</div>';
    return;
  }
  box.innerHTML = logs.map((lg) => {
    const actText = lg.action === 'merge' ? `合并 ${lg.source_ids.map((id) => `#${id}`).join(',')} → #${lg.new_memory_id}` : `归档 ${lg.source_ids.map((id) => `#${id}`).join(',')}`;
    const btnHtml = lg.reverted
      ? '<span class="badge">已撤销</span>'
      : `<button type="button" class="btn btn-secondary btn-sm" data-log-revert="${lg.id}">撤销还原</button>`;
    return `
      <div class="backup-item">
        <div>
          <div class="backup-time tabular">${esc(actText)}</div>
          <div class="backup-meta tabular">${esc(formatEpoch(lg.created_at))} · ${esc(lg.reason || '定期整理')}</div>
        </div>
        ${btnHtml}
      </div>
    `;
  }).join('');

  renderMemoryGraphAndDossiers(data.graph_and_dossiers || {});
}

function renderMemoryGraphAndDossiers(gd) {
  const edgesCnt = Number(gd.edges_count || 0);
  const indexedCnt = Number(gd.indexed_memories || 0);
  const entitiesCnt = Number(gd.unique_entities || 0);
  const dossiers = Array.isArray(gd.dossiers) ? gd.dossiers : [];
  const readyGroups = Array.isArray(gd.ready_groups) ? gd.ready_groups : [];
  const topEntities = Array.isArray(gd.top_entities) ? gd.top_entities : [];
  const budgetChars = Number(gd.budget_chars || 480);

  if ($('mem-graph-edges')) $('mem-graph-edges').textContent = String(edgesCnt);
  if ($('mem-graph-entities')) $('mem-graph-entities').textContent = String(entitiesCnt);
  if ($('mem-graph-dossiers')) $('mem-graph-dossiers').textContent = String(dossiers.length);
  if ($('mem-graph-ready')) $('mem-graph-ready').textContent = String(readyGroups.length);
  if ($('mem-graph-indexed-meta')) $('mem-graph-indexed-meta').textContent = `已入图 ${indexedCnt} 条活跃记忆`;
  if ($('mem-graph-budget-meta')) $('mem-graph-budget-meta').textContent = `O(1) 动态预算 ≤ ${budgetChars} 字`;
  if ($('mem-graph-summary-badge')) {
    $('mem-graph-summary-badge').textContent = `${edgesCnt} 边 · ${entitiesCnt} 实体 · ${dossiers.length} 张实体卡`;
    $('mem-graph-summary-badge').className = `badge tabular ${edgesCnt > 0 ? 'ok' : 'gemini'}`;
  }
  const distillBtn = $('btn-mem-distill-dossiers');
  if (distillBtn && !distillBtn.disabled) {
    distillBtn.textContent = readyGroups.length > 0 ? `一键蒸馏实体卡（${readyGroups.length} 组就绪）` : '一键蒸馏实体卡';
  }

  const chipsEl = $('mem-graph-top-entities');
  if (chipsEl) {
    if (!topEntities.length) {
      chipsEl.innerHTML = '<span class="muted">当前作用域暂无图谱实体节点，可点击「重建图谱边」或新增记忆自动建图</span>';
    } else {
      chipsEl.innerHTML = topEntities.map((item) => `
        <button type="button" class="mem-graph-chip" data-graph-entity="${esc(item.entity)}" title="点击按此实体检索关联记忆">
          <span>${esc(item.entity)}</span>
          <span class="mem-graph-chip-cnt tabular">${item.count}</span>
        </button>
      `).join('');
    }
  }

  const listEl = $('mem-dossiers-list');
  if (!listEl) return;
  const blocks = [];
  if (readyGroups.length) {
    blocks.push(
      ...readyGroups.map((g) => `
        <div class="backup-item">
          <div>
            <div class="row" style="gap:6px; flex-wrap:wrap;">
              <span class="badge warn">待蒸馏主题</span>
              <strong>${esc(g.subject)}</strong>
            </div>
            <div class="backup-meta tabular">已积累 ${g.count} 条碎片（共 ${g.chars} 字），可蒸馏浓缩为 1 张高密度实体档案卡</div>
          </div>
        </div>
      `)
    );
  }
  if (dossiers.length) {
    blocks.push(
      ...dossiers.map((d) => `
        <div class="mem-dossier-item">
          <div class="row-between" style="gap:8px; flex-wrap:wrap;">
            <div class="row" style="gap:6px; flex-wrap:wrap;">
              <span class="badge dossier-badge">实体卡${d.subject ? `·${esc(d.subject)}` : ''}</span>
              <span class="badge tabular">#${d.id}</span>
            </div>
            <span class="muted tabular" style="font-size:11.5px;">${esc(formatEpoch(d.updated_at))}</span>
          </div>
          <div class="mem-dossier-content">${esc(d.content)}</div>
          ${d.trigger_tags ? `<div class="muted" style="font-size:11.5px;">锚点词：${esc(d.trigger_tags)}</div>` : ''}
        </div>
      `)
    );
  }
  if (!blocks.length) {
    listEl.innerHTML = '<div class="empty-state">暂无实体档案卡或待蒸馏主题组（同一主体积累 4 条及以上碎片后将自动进入待蒸馏队列）</div>';
  } else {
    listEl.innerHTML = blocks.join('');
  }
}

function formatCompactBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function renderMemoryBackups(data) {
  if (!data || typeof data !== 'object') return;
  const items = Array.isArray(data.items) ? data.items : [];
  const enabled = data.auto_enabled !== false;
  const keep = Number(data.auto_keep || 2);
  if ($('mem-auto-bak-enabled')) $('mem-auto-bak-enabled').checked = enabled;
  if ($('mem-auto-bak-keep')) $('mem-auto-bak-keep').value = String(Math.max(1, Math.min(3, keep)));
  if ($('mem-bak-summary-badge')) {
    $('mem-bak-summary-badge').textContent = enabled
      ? `每日自动备份 · 保留 ${keep} 份 · 共 ${items.length} 份 (${formatCompactBytes(data.total_bytes)})`
      : `自动备份已暂停 · 共 ${items.length} 份 (${formatCompactBytes(data.total_bytes)})`;
    $('mem-bak-summary-badge').className = `badge tabular ${enabled ? 'ok' : ''}`;
  }
  if ($('mem-bak-count-badge')) $('mem-bak-count-badge').textContent = `${items.length} 份`;

  const listEl = $('mem-backups-list');
  if (!listEl) return;
  if (!items.length) {
    listEl.innerHTML = '<div class="empty-state">暂无服务端快照，点击「立即拍服务端快照」或等待每日自动备份</div>';
    return;
  }
  const kindMeta = {
    auto: { label: '每日自动', cls: 'ok' },
    manual: { label: '手动快照', cls: 'gemini' },
    pre_restore: { label: '还原前保护', cls: 'warn' },
  };
  listEl.innerHTML = items.map((it) => {
    const km = kindMeta[it.kind] || kindMeta.manual;
    const c = it.counts || {};
    const scopeTxt = it.scope_filter && it.scope_filter !== 'all' ? `作用域:${it.scope_filter.slice(-10)}` : '全部作用域';
    const detail = `${c.active_memories ?? c.memories ?? 0} 条活跃记忆 · ${c.special_days ?? 0} 特殊日子 · ${scopeTxt} · ${formatCompactBytes(it.size_bytes)}`;
    const dlUrl = `/api/memories/backups/${encodeURIComponent(it.name)}/download`;
    return `
      <div class="backup-item mem-bak-item">
        <div class="mem-bak-item-info">
          <div class="row" style="gap:6px; flex-wrap:wrap; align-items:center;">
            <span class="badge ${km.cls}">${esc(km.label)}</span>
            <strong class="tabular" style="font-size:12.5px;">${esc(it.mtime || it.name)}</strong>
          </div>
          <div class="muted tabular" style="font-size:11.5px;">${esc(detail)}</div>
        </div>
        <div class="row" style="gap:6px; flex-wrap:wrap;">
          <a class="btn btn-secondary btn-sm" href="${dlUrl}" download="${esc(it.name)}">下载</a>
          <button class="btn btn-secondary btn-sm" type="button" data-bak-act="merge" data-bak-name="${esc(it.name)}">合并还原</button>
          <button class="btn btn-secondary btn-sm" type="button" data-bak-act="replace" data-bak-name="${esc(it.name)}">覆盖还原</button>
          <button class="btn btn-danger btn-sm" type="button" data-bak-act="delete" data-bak-name="${esc(it.name)}">删除</button>
        </div>
      </div>
    `;
  }).join('');
}

async function loadMemoryBackups() {
  try {
    const d = await api('/api/memories/backups');
    renderMemoryBackups(d);
  } catch {
    if ($('mem-bak-summary-badge')) $('mem-bak-summary-badge').textContent = '备份列表加载失败';
  }
}

function getSelectedBackupScope() {
  const mode = $('mem-bak-scope')?.value || 'all';
  return mode === 'current' ? (state.selectedScope || 'all') : 'all';
}

function triggerMemoryExport(fmt) {
  const scope = getSelectedBackupScope();
  if (fmt === 'sqlite' && $('mem-bak-scope')?.value === 'current') {
    showToast('SQLite 包含所有会话。请先选择全部范围，或用 JSON 导出本会话。', 'warn');
    return;
  }
  const incTurns = $('mem-bak-include-turns')?.checked ? '1' : '0';
  const url = `/api/memories/export?format=${encodeURIComponent(fmt)}&scope=${encodeURIComponent(scope)}&include_turns=${incTurns}`;
  window.location.assign(url);
  const labels = { json: 'JSON 完整备份', md: 'Markdown 手账', sqlite: 'SQLite 整库热备' };
  showToast(`正在下载 ${labels[fmt] || fmt}…`, 'ok');
}

async function createMemoryBackupNow() {
  const btn = $('btn-mem-bak-create');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/memories/backups', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scope_key: getSelectedBackupScope() === 'all' ? '' : getSelectedBackupScope(),
        include_turns: !!$('mem-bak-include-turns')?.checked,
      }),
    });
    renderMemoryBackups(res);
    showToast(`已创建紧凑快照：${res.snapshot?.name || '成功'}`, 'ok');
  } catch (e) {
    showToast(`创建快照失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveMemoryBackupSettings() {
  const btn = $('btn-mem-bak-save-cfg');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/memories/backups/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        auto_enabled: !!$('mem-auto-bak-enabled')?.checked,
        auto_keep: Number($('mem-auto-bak-keep')?.value || 2),
      }),
    });
    renderMemoryBackups(res);
    showToast('记忆自动备份策略已保存', 'ok');
  } catch (e) {
    showToast(`保存策略失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function importMemoryBackupFile(file) {
  if (!file) return;
  if (file.size > 12 * 1024 * 1024) {
    showToast('文件超过 12 MiB。请分会话导入或上传压缩备份。', 'err');
    return;
  }
  const mode = $('mem-import-mode')?.value || 'merge';
  const scope = getSelectedBackupScope();
  const scopeArg = scope === 'all' ? '' : scope;
  const restoreTurns = !!$('mem-bak-restore-turns')?.checked;
  if (mode === 'replace') {
    const ok = await askConfirm({
      title: '覆盖还原记忆',
      desc: '用「' + file.name + '」覆盖' + (scopeArg ? '当前会话' : '文件中包含的会话') +
        (restoreTurns ? '，包括文件内的聊天记录。' : '，保留聊天记录。') + '系统会先保留应急快照。',
      okText: '确认覆盖',
    });
    if (!ok) return;
  }
  const btn = $('btn-mem-import');
  if (btn) btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('mode', mode);
    fd.append('target_scope', scopeArg);
    fd.append('restore_turns', restoreTurns ? '1' : '0');
    const res = await api('/api/memories/import', { method: 'POST', body: fd });
    renderMemoryBackups(res);
    const r = res.result || {};
    showToast(
      `导入完成：新增 ${r.memories_imported || 0} 条记忆（跳过重复 ${r.memories_skipped || 0}），特殊日子 +${r.special_days_imported || 0}（已自动应急备份）`,
      'ok',
    );
    await refreshAll({ silent: true });
    await loadScopeData();
  } catch (e) {
    showToast(`导入失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
    if ($('mem-import-file')) $('mem-import-file').value = '';
  }
}

async function handleMemoryBackupAction(act, name) {
  if (!name) return;
  if (act === 'delete') {
    const ok = await askConfirm({ title: '删除服务端快照', desc: '确定删除快照「' + name + '」吗？', okText: '删除' });
    if (!ok) return;
    try {
      const res = await api(`/api/memories/backups/${encodeURIComponent(name)}`, { method: 'DELETE' });
      renderMemoryBackups(res);
      showToast('快照已删除', 'ok');
    } catch (e) {
      showToast(`删除失败：${e.message}`, 'err');
    }
    return;
  }
  const mode = act === 'replace' ? 'replace' : 'merge';
  const ok = await askConfirm({
    title: mode === 'replace' ? '覆盖还原记忆快照' : '合并还原记忆快照',
    desc: '使用快照「' + name + '」' + (mode === 'replace' ? '覆盖' : '合并到') +
      (getSelectedBackupScope() === 'all' ? '快照内涉及的全部会话' : '当前会话') +
      ($('mem-bak-restore-turns')?.checked ? '，包含快照内的聊天记录。' : '，保留聊天记录。') +
      '系统会先保留应急快照。',
    okText: mode === 'replace' ? '确认覆盖' : '合并',
    danger: mode === 'replace',
  });
  if (!ok) return;
  try {
    const scope = getSelectedBackupScope();
    const res = await api(`/api/memories/backups/${encodeURIComponent(name)}/restore`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mode,
        target_scope: scope === 'all' ? '' : scope,
        restore_turns: !!$('mem-bak-restore-turns')?.checked,
      }),
    });
    renderMemoryBackups(res);
    const r = res.result || {};
    showToast(`还原完成：恢复 ${r.memories_imported || 0} 条记忆（跳过 ${r.memories_skipped || 0}），已自动补算向量`, 'ok');
    await refreshAll({ silent: true });
    await loadScopeData();
  } catch (e) {
    showToast(`还原失败：${e.message}`, 'err');
  }
}

async function loadMemoryLifecycle() {
  const scope = state.selectedScope;
  if (!scope) return;
  try {
    const d = await api(`/api/memory/lifecycle?scope=${encodeURIComponent(scope)}`);
    if (state.selectedScope !== scope) return;
    renderMemoryLifecycle(d);
  } catch {
    if ($('mem-window-badge')) $('mem-window-badge').textContent = '窗口：读取失败';
  }
}

async function triggerCompactScope() {
  const scope = state.selectedScope;
  const btn = $('btn-mem-compact');
  if (!scope || !btn) return;
  btn.disabled = true;
  btn.textContent = '正在压缩…';
  try {
    const res = await api('/api/memory/compact', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    if (res.skipped) {
      showToast(`已跳过压缩：${res.reason || '无新对话'}`, 'ok');
    } else {
      showToast(`压缩完成：${res.turns_compacted || 0} 轮 → ${res.summary_chars || 0} 字（新学 ${res.memories_added || 0} · 更新 ${res.memories_updated || 0} · 去重 ${res.memories_deduped || 0}）`, 'ok');
      await loadMemories();
    }
  } catch (e) {
    showToast(`压缩失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '立即压缩窗口';
  }
}

async function triggerDistillDossiers() {
  const scope = state.selectedScope;
  const btn = $('btn-mem-distill-dossiers');
  if (!scope || !btn) return;
  btn.disabled = true;
  btn.textContent = '正在蒸馏实体卡…';
  try {
    const res = await api('/api/memory/dossiers/distill', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    if (res.skipped || !res.dossiers) {
      showToast(res.reason || '当前暂无达到阈值的可蒸馏实体分组', 'ok');
    } else {
      showToast(`蒸馏完成：生成 ${res.dossiers} 张实体档案卡（浓缩 ${res.absorbed || 0} 条碎片，可在整理留痕中一键撤销）`, 'ok');
      await loadMemories();
    }
  } catch (e) {
    showToast(`蒸馏失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
    await loadMemoryLifecycle();
  }
}

async function triggerBackfillMemoryGraph() {
  const scope = state.selectedScope;
  const btn = $('btn-mem-graph-backfill');
  if (!scope || !btn) return;
  btn.disabled = true;
  btn.textContent = '正在重建…';
  try {
    const res = await api('/api/memory/graph/backfill', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    showToast(res.rebuilt > 0 ? `图谱重建完成：补齐 ${res.rebuilt} 条记忆的实体边` : '图谱边已是最新状态', 'ok');
  } catch (e) {
    showToast(`图谱重建失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '重建图谱边';
  }
}

async function triggerConsolidateScope() {
  const scope = state.selectedScope;
  const btn = $('btn-mem-consolidate');
  if (!scope || !btn) return;
  btn.disabled = true;
  btn.textContent = '正在整理…';
  try {
    const res = await api('/api/memory/consolidate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    if (res.skipped) {
      showToast(`已跳过整理：${res.reason || '数量不足'}`, 'ok');
    } else {
      showToast(`整理完成：合并 ${res.merges || 0} 组 · 归档 ${res.archives || 0} 条（可在下方随时撤销）`, 'ok');
      await loadMemories();
    }
  } catch (e) {
    showToast(`整理失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '立即整理归纳';
  }
}

async function revertConsolidationLog(logId) {
  const scope = state.selectedScope;
  if (!scope || !logId) return;
  try {
    const res = await api(`/api/memory/consolidation-logs/${logId}/revert`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    showToast(res.ok ? `已撤销整理记录 #${logId} 并还原原记忆` : '未找到可撤销记录', res.ok ? 'ok' : 'err');
    if (res.ok) await loadMemories();
  } catch (e) {
    showToast(`撤销失败：${e.message}`, 'err');
  }
}

async function triggerClassifyScopeTiers() {
  const scope = state.selectedScope;
  const btn = $('btn-mem-classify');
  if (!scope || !btn) return;
  btn.disabled = true;
  btn.textContent = '正在重算分级…';
  try {
    const res = await api('/api/memory/classify-tiers', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ scope_key: scope }),
    });
    if (res.lifecycle) renderMemoryLifecycle(res.lifecycle);
    if (res.skipped) {
      showToast(`已跳过重算：${res.reason || '暂无可分级记忆'}`, 'ok');
    } else {
      const ov = res.mythos_overflow || 0;
      const ovHint = ov > 0 ? ` · ${ov} 条超12槽转候补` : '';
      const lkHint = res.skipped_locked ? `（保留 ${res.skipped_locked} 条手动锁定）` : '';
      showToast(`自动分级完成：更新 ${res.updated || 0} 条（Mythos ${res.mythos || 0} · Opus ${res.opus || 0} · Sonnet ${res.sonnet || 0}${ovHint}）${lkHint}`, 'ok');
      await loadMemories();
    }
  } catch (e) {
    showToast(`分级重算失败：${e.message}`, 'err');
  } finally {
    btn.disabled = false;
    btn.textContent = '立即重算分级';
  }
}

const MEMORY_TIER_META = {
  1: { name: 'mythos', label: 'Mythos', badgeCls: 'tier-badge-mythos', itemCls: 'tier-mythos' },
  2: { name: 'opus', label: 'Opus', badgeCls: 'tier-badge-opus', itemCls: 'tier-opus' },
  3: { name: 'sonnet', label: 'Sonnet', badgeCls: 'tier-badge-sonnet', itemCls: 'tier-sonnet' },
};

function updateMemorySourceCounts(counts, pinnedCount, tierCounts) {
  if (!counts) return;
  $('mem-src-cnt-all').textContent = counts.all ?? 0;
  $('mem-src-cnt-learned').textContent = counts.learned ?? 0;
  $('mem-src-cnt-manual').textContent = counts.manual ?? 0;
  $('mem-src-cnt-legacy').textContent = counts.legacy ?? 0;
  const tc = tierCounts || {};
  if ($('mem-tier-cnt-mythos')) $('mem-tier-cnt-mythos').textContent = tc.mythos ?? pinnedCount ?? 0;
  if ($('mem-tier-cnt-opus')) $('mem-tier-cnt-opus').textContent = tc.opus ?? 0;
  if ($('mem-tier-cnt-sonnet')) $('mem-tier-cnt-sonnet').textContent = tc.sonnet ?? 0;
  const pendingCnt = tc.pending_mythos ?? 0;
  if ($('mem-tier-cnt-pending')) $('mem-tier-cnt-pending').textContent = pendingCnt;
  const pendingPill = $('pill-mem-pending-mythos');
  if (pendingPill) {
    pendingPill.hidden = pendingCnt <= 0 && state.memorySource !== 'pending_mythos';
  }
}

async function loadMemories() {
  const scope = state.selectedScope;
  const q = $('mem-search').value.trim();
  const src = state.memorySource || 'all';
  try {
    const srcQuery = src !== 'all' ? `&source=${encodeURIComponent(src)}` : '';
    const d = await api(`/api/memories?scope=${encodeURIComponent(scope)}&q=${encodeURIComponent(q)}${srcQuery}`);
    if (state.selectedScope !== scope || q !== $('mem-search').value.trim() || src !== state.memorySource) return;
    const items = d.items || [];
    $('mem-count-badge').textContent = items.length;
    updateMemorySourceCounts(d.counts, d.pinned_count, d.tier_counts);
    const box = $('memory-list');
    if (!items.length) {
      box.innerHTML = '<div class="empty-state">当前筛选条件下暂无记忆条目</div>';
      return;
    }
    const nowSec = Date.now() / 1000;
    box.innerHTML = items.map((m) => {
      const meta = MEMORY_SOURCE_META[m.source] || { label: m.source || '其他', cls: '' };
      const tierNum = m.tier === 1 || m.tier === 2 || m.tier === 3 ? m.tier : (m.pinned ? 1 : 2);
      const tMeta = MEMORY_TIER_META[tierNum] || MEMORY_TIER_META[2];
      const imp = Number.isFinite(Number(m.importance)) ? Number(m.importance) : (tierNum === 1 ? 9 : tierNum === 3 ? 2 : 5);
      const subject = (m.subject || '').trim();
      const recallCount = Number(m.recall_count) || 0;
      const pendingMythos = !!m.pending_mythos && tierNum !== 1;
      const tierLocked = !!m.tier_locked;
      const tsSec = m.updated_at || m.created_at || 0;
      const isFresh = tsSec > 0 && (nowSec - tsSec) < 86400;
      const timeStr = formatEpoch(tsSec);
      const isPinned = tierNum === 1 || !!m.pinned;
      const tags = (m.trigger_tags || '').trim();
      const clsList = [
        'mem-item',
        tMeta.itemCls,
        isPinned ? 'pinned-item' : '',
        pendingMythos ? 'pending-mythos-item' : '',
        isFresh ? 'fresh-item' : '',
      ].filter(Boolean).join(' ');
      return `
        <div class="${clsList}" data-mid="${m.id}" data-pinned="${isPinned ? '1' : '0'}" data-tier="${tMeta.name}" data-importance="${imp}" data-subject="${esc(subject)}" data-tags="${esc(tags)}">
          <div class="row-between" style="gap:8px; flex-wrap:wrap;">
            <div class="row" style="gap:6px; flex-wrap:wrap;">
              <span class="badge gemini tabular">#${m.id}</span>
              <span class="badge ${tMeta.badgeCls} tabular">${tMeta.label} ★${imp}</span>
              ${m.category === 'entity_dossier' ? '<span class="badge dossier-badge" title="离线蒸馏生成的高密度实体档案卡">实体卡</span>' : ''}
              ${tierLocked ? '<span class="badge lock-badge" title="已手动调整并锁定，72小时自动巡检不会覆盖此条">手动锁定</span>' : ''}
              ${pendingMythos ? '<span class="badge warn">候补 Mythos</span>' : ''}
              ${subject ? `<span class="badge subject-badge">${esc(subject)}</span>` : ''}
              <span class="badge ${meta.cls}">${esc(meta.label)}</span>
              ${recallCount > 0 ? `<span class="badge tabular" title="已被实际对话回忆并注入的次数">回忆 ${recallCount} 次</span>` : ''}
              ${isFresh ? '<span class="badge fresh">新学</span>' : ''}
              ${timeStr ? `<span class="muted mem-time tabular">${esc(timeStr)}</span>` : ''}
            </div>
            <div class="row" style="gap:6px;">
              <select class="select mem-tier-inline" data-mem-tier-select="${m.id}" aria-label="切换记忆层级">
                <option value="mythos" ${tierNum === 1 ? 'selected' : ''}>Mythos</option>
                <option value="opus" ${tierNum === 2 ? 'selected' : ''}>Opus</option>
                <option value="sonnet" ${tierNum === 3 ? 'selected' : ''}>Sonnet</option>
              </select>
              <button type="button" class="btn btn-secondary btn-sm" data-mem-action="edit" data-mid="${m.id}">编辑</button>
              <button type="button" class="btn btn-danger btn-sm" data-mem-action="delete" data-mid="${m.id}">归档</button>
            </div>
          </div>
          ${pendingMythos ? `
            <div class="mem-pending-bar">
              <span>Mythos 常驻槽已满 12 条，AI 推荐此条作为高优候补（可直接升入或保持 Opus）</span>
              <div class="row" style="gap:6px;">
                <button type="button" class="btn btn-primary btn-sm" data-mem-action="approve-mythos" data-mid="${m.id}">升为 Mythos</button>
                <button type="button" class="btn btn-secondary btn-sm" data-mem-action="dismiss-mythos" data-mid="${m.id}">保持 Opus</button>
              </div>
            </div>
          ` : ''}
          <div class="mem-text" data-mem-content="${m.id}">${esc(m.content)}</div>
          ${tags ? `<div class="mem-tags">触发词：${esc(tags)}</div>` : ''}
        </div>
      `;
    }).join('');
  } catch (e) {
    showToast(`加载记忆失败：${e.message}`, 'err');
  }
}

function startInlineMemoryEdit(mid) {
  const contentEl = document.querySelector(`[data-mem-content="${mid}"]`);
  const card = contentEl?.closest('.mem-item');
  if (!contentEl || contentEl.dataset.editing === '1') return;
  const oldText = contentEl.textContent;
  const oldTier = card?.dataset.tier || 'opus';
  const oldImp = card?.dataset.importance || '5';
  const oldSubject = card?.dataset.subject || '';
  const oldTags = card?.dataset.tags || '';
  contentEl.dataset.editing = '1';
  contentEl.dataset.oldText = oldText;
  contentEl.innerHTML = `
    <div style="display:flex; flex-direction:column; gap:8px;">
      <input class="input" id="mem-edit-input-${mid}" type="text" value="${esc(oldText)}" />
      <div class="mem-edit-meta-row">
        <select class="select" id="mem-edit-tier-${mid}" aria-label="记忆层级">
          <option value="mythos" ${oldTier === 'mythos' ? 'selected' : ''}>Mythos 核心（8~10）</option>
          <option value="opus" ${oldTier === 'opus' ? 'selected' : ''}>Opus 长期（4~7）</option>
          <option value="sonnet" ${oldTier === 'sonnet' ? 'selected' : ''}>Sonnet 细节（1~3）</option>
        </select>
        <input class="input tabular" id="mem-edit-imp-${mid}" type="number" min="1" max="10" value="${esc(oldImp)}" title="重要度评分 1~10" aria-label="重要度评分" />
        <input class="input" id="mem-edit-subject-${mid}" type="text" placeholder="主语（如：主人 / 群友名 / 全体）" value="${esc(oldSubject)}" />
      </div>
      <input class="input" id="mem-edit-tags-${mid}" type="text" placeholder="可选触发词（选填，逗号分隔，提高特定关键词召回率）" value="${esc(oldTags)}" />
      <div class="row" style="justify-content:flex-end;">
        <button type="button" class="btn btn-secondary btn-sm" data-mem-inline="cancel" data-mid="${mid}">取消</button>
        <button type="button" class="btn btn-primary btn-sm" data-mem-inline="save" data-mid="${mid}">保存更新</button>
      </div>
    </div>
  `;
  const inp = $(`mem-edit-input-${mid}`);
  inp.focus();
  inp.setSelectionRange(inp.value.length, inp.value.length);
  inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') saveInlineMemoryEdit(mid);
    if (e.key === 'Escape') {
      contentEl.dataset.editing = '0';
      contentEl.textContent = oldText;
    }
  });
}

async function saveInlineMemoryEdit(mid) {
  const inp = $(`mem-edit-input-${mid}`);
  const tierSel = $(`mem-edit-tier-${mid}`);
  const impInp = $(`mem-edit-imp-${mid}`);
  const subjInp = $(`mem-edit-subject-${mid}`);
  const tagsInp = $(`mem-edit-tags-${mid}`);
  if (!inp) return;
  const contentEl = document.querySelector(`[data-mem-content="${mid}"]`);
  const card = inp.closest('.mem-item');
  const oldText = contentEl?.dataset.oldText ?? '';
  const oldTier = card?.dataset.tier || 'opus';
  const oldImp = String(card?.dataset.importance || '5');
  const oldSubject = card?.dataset.subject || '';
  const oldTags = card?.dataset.tags || '';
  const next = inp.value.trim();
  const nextTier = tierSel ? tierSel.value : oldTier;
  const nextImp = impInp ? String(Math.max(1, Math.min(10, Number(impInp.value) || 5))) : oldImp;
  const nextSubject = subjInp ? subjInp.value.trim() : oldSubject;
  const nextTags = tagsInp ? tagsInp.value.trim() : oldTags;
  if (!next || (next === oldText && nextTier === oldTier && nextImp === oldImp && nextSubject === oldSubject && nextTags === oldTags)) {
    loadMemories();
    return;
  }
  try {
    const payload = {
      scope_key: state.selectedScope,
      tier: nextTier,
      importance: Number(nextImp),
      subject: nextSubject,
      trigger_tags: nextTags,
    };
    if (next !== oldText) payload.content = next;
    await api(`/api/memories/${mid}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    showToast(next !== oldText ? '记忆已更新并保留历史版本' : '记忆层级与属性已更新', 'ok');
    await loadMemories();
    petReact('memory_saved', { targetEl: $('memory-list'), text: '记忆已经改好保存进海屿账本啦~' });
  } catch (e) {
    showToast(`更新失败：${e.message}`, 'err');
  }
}

async function updateMemoryTierQuick(mid, nextTier, { pendingMythos } = {}) {
  try {
    const payload = { scope_key: state.selectedScope };
    if (nextTier) payload.tier = nextTier;
    if (pendingMythos !== undefined) payload.pending_mythos = pendingMythos;
    await api(`/api/memories/${mid}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const labelMap = { mythos: 'Mythos 核心档案', opus: 'Opus 长期记忆', sonnet: 'Sonnet 日常细节' };
    if (pendingMythos === false && !nextTier) {
      showToast(`记忆 #${mid} 已保持为 Opus 长期记忆`, 'ok');
    } else {
      showToast(`记忆 #${mid} 已调整为 ${labelMap[nextTier] || nextTier}`, 'ok');
    }
    await loadMemories();
    await loadMemoryLifecycle();
    petReact('memory_saved', { targetEl: $('memory-list') });
  } catch (e) {
    showToast(`层级调整失败：${e.message}`, 'err');
    await loadMemories();
  }
}

async function addMemory() {
  const inp = $('mem-new-content');
  const tierSel = $('mem-new-tier');
  const content = inp.value.trim();
  if (!content || !state.selectedScope) return;
  const tier = tierSel?.value || 'opus';
  try {
    await api('/api/memories', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scope_key: state.selectedScope,
        content,
        tier,
        pinned: tier === 'mythos',
      }),
    });
    inp.value = '';
    if (tierSel) tierSel.value = 'opus';
    showToast('已添加持久化记忆', 'ok');
    await loadMemories();
    await refreshAll({ silent: true });
    petReact('memory_saved', { targetEl: $('btn-mem-add') });
  } catch (e) {
    showToast(`新增失败：${e.message}`, 'err');
    petReact('error', { targetEl: $('btn-mem-add') });
  }
}

async function archiveMemory(mid) {
  const ok = await askConfirm({
    title: `归档记忆 #${mid}？`,
    desc: '归档后该条目将不再被检索召回。',
    okText: '确认归档',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/memories/${mid}?scope=${encodeURIComponent(state.selectedScope)}`, { method: 'DELETE' });
    showToast(`已归档记忆 #${mid}`, 'ok');
    await loadMemories();
    await refreshAll({ silent: true });
    petReact('memory_deleted', { targetEl: $('memory-list') });
  } catch (e) {
    showToast(`归档失败：${e.message}`, 'err');
  }
}

function renderTurnBubble(t) {
  const timeStr = formatEpoch(t.created_at);
  const mediaFiles = Array.isArray(t.media_files) ? t.media_files : [];
  let mediaHtml = '';
  if (mediaFiles.length) {
    const thumbs = mediaFiles.map((m, idx) => {
      if (!m || !m.url) return '';
      if (!m.exists) {
        return `<span class="badge">图片已清理</span>`;
      }
      const cap = `${t.sender_label || t.role} · ${timeStr || ''} · 图片 #${idx + 1}`.trim();
      return `<button type="button" class="turn-media-thumb-btn" data-lightbox-src="${esc(m.url)}" data-lightbox-caption="${esc(cap)}" title="点击放大查看图片"><img class="turn-media-thumb" src="${esc(m.url)}" loading="lazy" decoding="async" alt="聊天图片" /></button>`;
    }).filter(Boolean).join('');
    if (thumbs) {
      mediaHtml = `<div class="turn-media-grid">${thumbs}</div>`;
    }
  } else if (t.image_note) {
    mediaHtml = `<div class="turn-media-legacy"><span class="badge">${esc(t.image_note)}（旧记录未存原图）</span></div>`;
  }
  let stickerHtml = '';
  if (t.sticker) {
    if (t.sticker_url) {
      const cap = `表情包：${t.sticker}`;
      stickerHtml = `<div class="turn-sticker-wrap"><button type="button" class="turn-sticker-btn" data-lightbox-src="${esc(t.sticker_url)}" data-lightbox-caption="${esc(cap)}" title="点击放大查看表情包"><img class="turn-sticker-thumb" src="${esc(t.sticker_url)}" loading="lazy" decoding="async" alt="${esc(t.sticker)}" /><span>${esc(t.sticker)}</span></button></div>`;
    } else {
      stickerHtml = `<div class="turn-sticker-wrap"><span class="badge gemini">表情包：${esc(t.sticker)}</span></div>`;
    }
  }
  return `
    <div class="turn-bubble ${t.role === 'assistant' ? 'assistant' : ''}">
      <div class="row-between" style="margin-bottom:4px; gap:8px;">
        <strong style="font-size:12.5px;">${esc(t.sender_label || t.role)}</strong>
        <div class="row" style="gap:6px;">
          ${t.image_note && mediaFiles.length ? `<span class="badge">${esc(t.image_note)}</span>` : ''}
          ${timeStr ? `<span class="muted turn-time tabular">${esc(timeStr)}</span>` : ''}
        </div>
      </div>
      <div class="turn-text">${esc(t.content)}</div>
      ${mediaHtml}
      ${stickerHtml}
    </div>
  `;
}

async function loadTurns() {
  try {
    const scope = state.selectedScope;
    const d = await api(`/api/turns?scope=${encodeURIComponent(scope)}&limit=35`);
    if (state.selectedScope !== scope) return;
    const items = d.items || [];
    const totalCount = d.total_count ?? items.length;
    const previewLimit = d.preview_limit || 35;
    const ctxMax = d.context_max_turns ?? 12;
    $('turn-count-badge').textContent = items.length;
    if ($('turn-preview-desc')) {
      $('turn-preview-desc').textContent = `最近 ${previewLimit} 条预览 · 历史共 ${totalCount} 条（不进入模型上下文，模型窗口 ${ctxMax} 轮）`;
    }
    if ($('btn-open-history')) {
      $('btn-open-history').textContent = `历史聊天记录 (${totalCount})`;
    }
    const box = $('turn-list');
    if (!items.length) {
      box.innerHTML = '<div class="empty-state">当前作用域暂无短期对话记录</div>';
      return;
    }
    box.innerHTML = items.map((t) => renderTurnBubble(t)).join('');
    box.scrollTop = box.scrollHeight;
  } catch (e) {
    showToast(`加载对话失败：${e.message}`, 'err');
  }
}

function openHistoryModal() {
  if (!state.selectedScope) {
    showToast('请先选择一个会话作用域', 'err');
    return;
  }
  const modal = $('history-modal');
  if (!modal) return;
  modal.removeAttribute('inert');
  modal.setAttribute('aria-hidden', 'false');
  modal.classList.add('open');
  if ($('hist-scope-badge')) $('hist-scope-badge').textContent = state.selectedScope;
  loadHistoryTurns({ reset: true });
  setTimeout(() => $('hist-search')?.focus(), 60);
}

function closeHistoryModal() {
  const modal = $('history-modal');
  if (!modal) return;
  modal.classList.remove('open');
  modal.setAttribute('aria-hidden', 'true');
  modal.setAttribute('inert', '');
}

function openMediaLightbox(src, caption = '') {
  const lb = $('media-lightbox');
  const img = $('lightbox-img');
  const cap = $('lightbox-caption');
  if (!lb || !img || !src) return;
  img.src = src;
  if (cap) cap.textContent = caption;
  lb.removeAttribute('inert');
  lb.setAttribute('aria-hidden', 'false');
  lb.classList.add('open');
  setTimeout(() => $('btn-close-lightbox')?.focus(), 40);
}

function closeMediaLightbox() {
  const lb = $('media-lightbox');
  const img = $('lightbox-img');
  if (!lb) return;
  lb.classList.remove('open');
  lb.setAttribute('aria-hidden', 'true');
  lb.setAttribute('inert', '');
  if (img) img.removeAttribute('src');
}

function renderHistoryList() {
  const box = $('history-list');
  if (!box) return;
  const items = state.historyItems || [];
  if (!items.length) {
    box.innerHTML = '<div class="empty-state">当前筛选条件下暂无历史聊天记录</div>';
    return;
  }
  box.innerHTML = items.map((t) => renderTurnBubble(t)).join('');
}

async function loadHistoryTurns({ reset = true } = {}) {
  if (!state.selectedScope) return;
  if (!reset && state.historyLoading) return;
  const scope = state.selectedScope;
  const q = $('hist-search')?.value.trim() || '';
  const reqId = ++state.historyRequestId;
  if (reset) {
    state.historyBeforeId = null;
    state.historyHasMore = false;
    state.historyItems = [];
    if ($('history-list')) $('history-list').innerHTML = '<div class="empty-state">正在读取历史记录…</div>';
  }
  state.historyLoading = true;
  if ($('btn-hist-more')) $('btn-hist-more').disabled = true;
  try {
    const params = new URLSearchParams({ scope, media: 'all', limit: '50' });
    if (q) params.set('q', q);
    if (!reset && state.historyBeforeId) params.set('before_id', String(state.historyBeforeId));
    const d = await api(`/api/turns/history?${params.toString()}`);
    if (reqId !== state.historyRequestId || state.selectedScope !== scope) return;
    const batch = d.items || [];
    state.historyItems = reset ? batch : state.historyItems.concat(batch);
    state.historyHasMore = !!d.has_more;
    state.historyBeforeId = d.next_before_id ?? null;
    renderHistoryList();
    if ($('hist-stats-badge')) {
      $('hist-stats-badge').textContent = `共 ${d.total_count ?? 0} 条 · 图 ${d.image_turn_count ?? 0} · 表情 ${d.sticker_turn_count ?? 0}`;
    }
    if ($('hist-kpi-total')) $('hist-kpi-total').textContent = d.total_count ?? 0;
    if ($('hist-kpi-images')) $('hist-kpi-images').textContent = d.image_turn_count ?? 0;
    if ($('hist-kpi-stickers')) $('hist-kpi-stickers').textContent = d.sticker_turn_count ?? 0;
    if ($('hist-foot-info')) {
      $('hist-foot-info').textContent = `已加载 ${state.historyItems.length} / 匹配 ${d.filtered_count ?? state.historyItems.length} 条（最新在上）`;
    }
    if ($('btn-hist-more')) {
      $('btn-hist-more').hidden = !state.historyHasMore;
    }
  } catch (e) {
    if (reqId !== state.historyRequestId) return;
    showToast(`加载历史记录失败：${e.message}`, 'err');
    if (reset && $('history-list')) {
      $('history-list').innerHTML = '<div class="empty-state">历史记录加载失败</div>';
    }
  } finally {
    if (reqId === state.historyRequestId) {
      state.historyLoading = false;
      if ($('btn-hist-more')) $('btn-hist-more').disabled = false;
    }
  }
}

async function clearTurns() {
  if (!state.selectedScope) return;
  const ok = await askConfirm({
    title: '清空该作用域短期对话？',
    desc: `将清空 ${state.selectedScope} 的短期对话轮次并重置对应后端会话（保留长期记忆）。`,
    okText: '确认清空',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/turns?scope=${encodeURIComponent(state.selectedScope)}`, { method: 'DELETE' });
    showToast('已清空当前作用域短期对话', 'ok');
    await loadTurns();
    await refreshAll({ silent: true });
    petReact('memory_deleted', { targetEl: $('turn-list'), text: '短期对话画布清空啦，重新开始聊吧！' });
  } catch (e) {
    showToast(e.message, 'err');
  }
}

/* ==================== 合规与护栏 ==================== */
function renderTosBanner(enabled) {
  const banner = $('compliance-banner');
  const badge = $('gr-tos-badge');
  const title = $('gr-tos-title');
  banner.classList.toggle('unlocked', !enabled);
  if (enabled) {
    title.textContent = '单人订阅保护（仅允许已绑定主人触发群聊 @）';
    badge.className = 'badge ok';
    badge.innerHTML = '<span class="dot ok"></span>strict_tos_mode = true';
  } else {
    title.textContent = '群聊已放开（白名单群内所有群友均可 @大肥鱼）';
    badge.className = 'badge warn';
    badge.innerHTML = '<span class="dot warn"></span>strict_tos_mode = false';
  }
}

const REVIEW_DEFAULTS = {
  web_search_threshold: 0.68,
  decision_rewrite_threshold: 0.72,
  episode_min_score: 0.65,
  memory_dedup_threshold: 0.88,
};

function updateReviewThresholdSummary() {
  const el = $('review-threshold-summary');
  if (!el) return;
  const s = Number($('gr-search-threshold')?.value || REVIEW_DEFAULTS.web_search_threshold).toFixed(2);
  const r = Number($('gr-rewrite-threshold')?.value || REVIEW_DEFAULTS.decision_rewrite_threshold).toFixed(2);
  const e = Number($('gr-episode-min-score')?.value || REVIEW_DEFAULTS.episode_min_score).toFixed(2);
  const d = Number($('gr-memory-dedup-threshold')?.value || REVIEW_DEFAULTS.memory_dedup_threshold).toFixed(2);
  el.textContent = `联网\u00a0${s} · 自修\u00a0${r} · 情景\u00a0${e} · 去重\u00a0${d}`;
}

function resetReviewDefaults() {
  if ($('gr-search-threshold')) $('gr-search-threshold').value = REVIEW_DEFAULTS.web_search_threshold;
  if ($('gr-rewrite-threshold')) $('gr-rewrite-threshold').value = REVIEW_DEFAULTS.decision_rewrite_threshold;
  if ($('gr-episode-min-score')) $('gr-episode-min-score').value = REVIEW_DEFAULTS.episode_min_score;
  if ($('gr-memory-dedup-threshold')) $('gr-memory-dedup-threshold').value = REVIEW_DEFAULTS.memory_dedup_threshold;
  updateReviewThresholdSummary();
  showToast('已填入推荐默认值（联网 0.68 · 自修 0.72 · 情景 0.65 · 去重 0.88），点击右上角保存即可生效', 'ok');
}

function renderModelsSummary() {
  const s = state.status;
  const g = state.lastGuardrails || s?.guardrails;
  const creds = state.lastCredentials;

  const primaryEl = $('models-summary-primary');
  if (primaryEl && s) {
    primaryEl.textContent = formatActiveEngineDisplay(s).summaryText;
  }

  const reviewEl = $('models-summary-review');
  if (reviewEl && g) {
    const modeMap = { smart: '智能质检', always: '全量质检', off: '已关闭' };
    const modeText = modeMap[g.post_review_mode] || '智能质检';
    const wsText = g.web_search_enabled === false ? '联网关' : '联网开';
    reviewEl.textContent = `${modeText} · ${wsText}`;
    reviewEl.className = `msc-val ${g.post_review_mode === 'off' ? 'warn' : 'ok'}`;
  }

  const apiEl = $('models-summary-api');
  const navBadge = $('nav-models-badge');
  let apiReady = null;
  let provLabel = '';
  if (creds) {
    apiReady = !!creds.active_ready;
    provLabel = creds.active_provider === 'vertex_ai' ? 'Vertex AI' : 'AI Studio';
  } else if (g && typeof g.gemini_api_key_configured === 'boolean') {
    apiReady = g.gemini_api_key_configured;
    provLabel = g.gemini_api_provider === 'vertex_ai' ? 'Vertex AI' : 'AI Studio';
  }
  if (apiReady !== null) {
    if (apiEl) {
      apiEl.textContent = apiReady ? `${provLabel} 已就绪` : `${provLabel} 待配置`;
      apiEl.className = `msc-val ${apiReady ? 'ok' : 'warn'}`;
    }
    if (navBadge) {
      navBadge.textContent = apiReady ? 'API 就绪' : '待配 API';
    }
  }
}

function applyGuardrailFields(g) {
  if (!g) return;
  const strict = !!g.strict_tos_mode;
  $('gr-strict-tos').checked = strict;
  renderTosBanner(strict);
  $('gr-max-hour').value = g.max_requests_per_hour;
  $('gr-max-turns').value = g.max_turns;
  $('gr-top-k').value = g.top_k_memories;
  $('gr-media-win').value = g.media_link_window_sec;
  $('gr-model-cooldown').value = g.model_cooldown_sec ?? 120;
  $('gr-max-stk').value = g.max_sticker_candidates;
  $('gr-stk-gap').value = g.sticker_min_gap_turns ?? 2;
  if ($('gr-incremental-window')) $('gr-incremental-window').checked = g.incremental_window_enabled !== false;
  if ($('gr-consolidation-enabled')) $('gr-consolidation-enabled').checked = g.consolidation_enabled !== false;
  if ($('gr-window-max-tokens')) $('gr-window-max-tokens').value = g.window_max_tokens ?? 30000;
  if ($('gr-window-max-turns')) $('gr-window-max-turns').value = g.window_max_turns ?? 25;
  if ($('gr-window-max-age')) $('gr-window-max-age').value = g.window_max_age_hours ?? 48;
  if ($('gr-compact-idle-min')) $('gr-compact-idle-min').value = g.compact_idle_minutes ?? 30;
  if ($('gr-compact-min-turns')) $('gr-compact-min-turns').value = g.compact_min_new_turns ?? 8;
  if ($('gr-consolidate-min-mem')) $('gr-consolidate-min-mem').value = g.consolidate_min_memories ?? 100;
  if ($('gr-consolidate-min-chars')) $('gr-consolidate-min-chars').value = g.consolidate_min_chars ?? 8000;
  if ($('gr-consolidation-model')) $('gr-consolidation-model').value = g.consolidation_model || '';
  $('gr-bot-loc').value = g.bot_location_label || '';
  setTimezoneField('gr-bot-tz', g.bot_timezone || 'Asia/Shanghai');
  $('gr-user-loc').value = g.user_location_label || '';
  setTimezoneField('gr-user-tz', g.user_timezone || 'Asia/Shanghai');
  const allowPush = !!g.qq_push_authorized;
  $('gr-proactive-festival-enabled').disabled = !allowPush;
  $('gr-proactive-festival-hour').disabled = !allowPush;
  $('gr-proactive-festival-enabled').checked = allowPush && !!g.proactive_festival_enabled;
  $('gr-festival-desc').textContent = allowPush
    ? '仅限已获额外授权的部署。未送达时改在当天聊天中祝福。'
    : 'QQ 通用机器人已停止主动推送，会在当天聊天时自然送上祝福。';
  if ($('gr-proactive-festival-hour')) $('gr-proactive-festival-hour').value = g.proactive_festival_hour ?? 9;
  if (state.status?.spacetime?.note) {
    $('gr-spacetime-preview').textContent = state.status.spacetime.note;
  }
}

function applyReviewFields(g) {
  if (!g) return;
  $('gr-decision-model').value = g.decision_model || '';
  if ($('gr-review-mode')) $('gr-review-mode').value = g.post_review_mode || 'smart';
  if ($('gr-decision-enabled')) $('gr-decision-enabled').checked = g.decision_enabled !== false;
  if ($('gr-decision-rerank')) $('gr-decision-rerank').checked = g.decision_memory_rerank !== false;
  if ($('gr-web-search-enabled')) $('gr-web-search-enabled').checked = g.web_search_enabled !== false;
  if ($('gr-embedding-enabled')) $('gr-embedding-enabled').checked = g.embedding_enabled !== false;
  if ($('gr-episode-recall-enabled')) $('gr-episode-recall-enabled').checked = g.episode_recall_enabled !== false;
  if ($('gr-sticker-vector-enabled')) $('gr-sticker-vector-enabled').checked = g.sticker_vector_enabled !== false;
  if ($('gr-api-failover-enabled')) $('gr-api-failover-enabled').checked = g.api_failover_enabled !== false;
  if ($('gr-search-threshold')) $('gr-search-threshold').value = g.web_search_threshold ?? REVIEW_DEFAULTS.web_search_threshold;
  if ($('gr-rewrite-threshold')) $('gr-rewrite-threshold').value = g.decision_rewrite_threshold ?? REVIEW_DEFAULTS.decision_rewrite_threshold;
  if ($('gr-episode-min-score')) $('gr-episode-min-score').value = g.episode_min_score ?? REVIEW_DEFAULTS.episode_min_score;
  if ($('gr-memory-dedup-threshold')) $('gr-memory-dedup-threshold').value = g.memory_dedup_threshold ?? REVIEW_DEFAULTS.memory_dedup_threshold;
  updateReviewThresholdSummary();
}

function renderVectorStatus(v) {
  if (!v) return;
  const sumEl = $('vec-index-summary');
  if (sumEl) {
    sumEl.textContent = `索引覆盖（${v.model || 'gemini-embedding-2'} / ${v.dim || 768}维）：记忆 ${v.memories_indexed ?? 0}/${v.memories_total ?? 0} · 情景 ${v.episodes_indexed ?? 0}/${v.episodes_total ?? 0} · 表情包 ${v.stickers_indexed ?? 0}/${v.stickers_total ?? 0}`;
  }
  const renderBreaker = (elId, label, br) => {
    const el = $(elId);
    if (!el || !br) return;
    if (br.state === 'cooldown') {
      el.className = 'badge warn';
      el.textContent = `${label}：冷却 ${Math.ceil(br.cooldown_remaining_sec || 0)}s`;
      el.title = br.last_error || '';
    } else {
      const fo = br.failover_count ? ` · 热备${br.failover_count}次` : '';
      el.className = 'badge ok';
      el.textContent = `${label}：正常${fo}`;
      el.title = br.last_provider ? `最近渠道：${br.last_provider}` : '';
    }
  };
  renderBreaker('vec-breaker-badge', '向量', v.embedding_breaker);
  renderBreaker('d2-breaker-badge', '决策', v.decision_breaker);
}

async function loadVectorStatus() {
  try {
    const v = await api('/api/vectors/status');
    renderVectorStatus(v);
  } catch {
    if ($('vec-index-summary')) $('vec-index-summary').textContent = '索引状态读取失败';
  }
}

async function rebuildVectorIndex() {
  const btn = $('btn-vec-rebuild');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在补全索引…';
  }
  try {
    const res = await api('/api/vectors/rebuild', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: false }),
    });
    if (res.status) renderVectorStatus(res.status);
    showToast(`索引同步完成：新增切片 ${res.episodes_created ?? 0} · 更新记忆 ${res.memories_updated ?? 0} / 情景 ${res.episodes_updated ?? 0} / 表情包 ${res.stickers_updated ?? 0}（${res.elapsed_ms ?? 0}ms）`, 'ok');
  } catch (e) {
    showToast(`补全向量索引失败：${e.message}`, 'err');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '补全向量索引';
    }
  }
}

async function loadModelsConfig() {
  const [grRes] = await Promise.allSettled([
    api('/api/guardrails'),
    loadGeminiCredentials(),
    loadVectorStatus(),
  ]);
  if (grRes.status === 'fulfilled') {
    state.lastGuardrails = grRes.value;
    applyReviewFields(grRes.value);
  } else {
    showToast(`审校与联网配置加载失败：${grRes.reason?.message || grRes.reason}`, 'err');
  }
  renderModelsSummary();
}

async function loadGuardrails() {
  try {
    const g = await api('/api/guardrails');
    state.lastGuardrails = g;
    applyGuardrailFields(g);
    renderModelsSummary();
    await loadSpecialDays();
  } catch (e) {
    showToast(`护栏配置加载失败：${e.message}`, 'err');
  }
}

function renderSpecialDays(snap) {
  if (!snap) return;
  const todayBadge = $('sd-today-badge');
  if (todayBadge) {
    const names = (snap.today_special_days || []).map((d) => d.name);
    todayBadge.className = names.length ? 'badge ok' : 'badge gemini';
    todayBadge.textContent = names.length
      ? `${snap.today_date_cn || snap.today_date} · ${names.join(' / ')}`
      : `${snap.today_date_cn || snap.today_date} · ${snap.today_lunar || '普通日子'}`;
  }
  const proBadge = $('sd-proactive-badge');
  if (proBadge) {
    const states = snap.proactive_states || [];
    if (!snap.qq_push_authorized) {
      proBadge.className = 'badge';
      proBadge.textContent = states.some((s) => s.greeted) ? '今日已送祝福' : '随当天聊天祝福';
    } else if (!snap.proactive_festival_enabled) {
      proBadge.className = 'badge';
      proBadge.textContent = '主动祝福：已关闭（纯被动）';
    } else if (states.some((s) => s.attempt === 'ok')) {
      proBadge.className = 'badge ok';
      proBadge.textContent = '今日主动祝福：已送达';
    } else if (states.some((s) => String(s.attempt || '').startsWith('fallback_passive'))) {
      proBadge.className = 'badge warn';
      proBadge.textContent = '主动无权限 · 已自动降级被动祝福';
    } else if (states.some((s) => s.greeted)) {
      proBadge.className = 'badge ok';
      proBadge.textContent = '今日已在聊天中送出祝福';
    } else if ((snap.today_special_days || []).length) {
      proBadge.className = 'badge gemini';
      proBadge.textContent = `今日待祝福（${snap.proactive_festival_hour ?? 9}点起尝试主动）`;
    } else {
      proBadge.className = 'badge';
      proBadge.textContent = '主动祝福：待命（今日无节日）';
    }
  }
  const list = $('special-days-list');
  if (list) {
    const custom = snap.custom_days || [];
    if (!custom.length) {
      list.innerHTML = '<div class="empty-state">暂无自定义或自主学习的特殊日子（已内置常见阳历与农历节日）</div>';
    } else {
      list.innerHTML = custom.map((d) => {
        const calLabel = d.calendar === 'lunar' ? '农历' : '阳历';
        const srcBadge = d.source === 'learned' ? '<span class="badge ok">自主学习</span>' : '<span class="badge gemini">手动添加</span>';
        const hintPart = d.greeting_hint ? `<span class="muted">· ${esc(d.greeting_hint)}</span>` : '';
        return `
          <div class="sd-item">
            <div class="row" style="gap:6px; flex-wrap:wrap; min-width:0;">
              <strong>${esc(d.name)}</strong>
              <span class="badge tabular">${calLabel} ${d.month}月${d.day}日</span>
              ${srcBadge}
              ${hintPart}
            </div>
            <button type="button" class="btn btn-danger btn-sm" data-sd-delete="${d.id}">删除</button>
          </div>
        `;
      }).join('');
    }
  }
  const upEl = $('sd-upcoming-text');
  if (upEl) {
    const up = snap.upcoming_days || [];
    upEl.textContent = up.length
      ? '近期预告：' + up.slice(0, 5).map((u) => `${u.date.slice(5)} ${u.names.join('/')}（${u.days_left}天后）`).join(' · ')
      : '未来 30 天暂无内置或自定义特殊日子';
  }
}

async function loadSpecialDays() {
  try {
    const snap = await api('/api/special-days');
    renderSpecialDays(snap);
  } catch {
    if ($('sd-today-badge')) $('sd-today-badge').textContent = '特殊日子读取失败';
  }
}

async function addSpecialDay() {
  const name = $('sd-name')?.value.trim() || '';
  const calendar = $('sd-calendar')?.value || 'solar';
  const month = Number($('sd-month')?.value || 0);
  const day = Number($('sd-day')?.value || 0);
  const greeting_hint = $('sd-hint')?.value.trim() || '';
  if (!name || !month || !day) {
    showToast('请填写名称、月份和日期', 'err');
    return;
  }
  try {
    const res = await api('/api/special-days', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, calendar, month, day, greeting_hint }),
    });
    if ($('sd-name')) $('sd-name').value = '';
    if ($('sd-month')) $('sd-month').value = '';
    if ($('sd-day')) $('sd-day').value = '';
    if ($('sd-hint')) $('sd-hint').value = '';
    if (res.snapshot) renderSpecialDays(res.snapshot);
    showToast(`已记住特殊日子：${name}`, 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`添加失败：${e.message}`, 'err');
  }
}

async function deleteSpecialDay(sdId) {
  try {
    const res = await api(`/api/special-days/${sdId}`, { method: 'DELETE' });
    if (res.snapshot) renderSpecialDays(res.snapshot);
    showToast('已删除该特殊日子', 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`删除失败：${e.message}`, 'err');
  }
}

async function syncSpecialDaysFromMemories() {
  const btn = $('btn-sd-sync');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/special-days/sync-memories', { method: 'POST' });
    if (res.snapshot) renderSpecialDays(res.snapshot);
    showToast(res.added ? `从长期记忆学习到 ${res.added} 个特殊日子` : '扫描完成，长期记忆中暂未发现新的生日/纪念日', 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`扫描失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ==================== 双渠道 Gemini API 凭据管理（AI Studio / Vertex AI 独立卡片） ==================== */
function renderGeminiCredentialsSummary(data) {
  if (!data) return;
  state.lastCredentials = data;
  const activeProv = data.active_provider === 'vertex_ai' ? 'vertex_ai' : 'ai_studio';

  const srcText = (src) => (src === 'webui' ? '控制台密钥文件' : src === 'env' ? '环境变量' : '未配置');
  const ai = data.ai_studio || {};
  const vx = data.vertex_ai || {};

  const activeBadge = $('cred-active-channel-badge');
  if (activeBadge) {
    if (data.active_ready) {
      activeBadge.className = 'badge ok';
      activeBadge.textContent = `当前启用：${activeProv === 'vertex_ai' ? 'Google Cloud Vertex AI' : 'Google AI Studio'}`;
    } else {
      activeBadge.className = 'badge warn';
      activeBadge.textContent = '未启用外部 API';
    }
  }

  // Google AI Studio 独立卡片
  const aiActive = activeProv === 'ai_studio';
  $('provider-card-ai-studio')?.classList.toggle('is-active', aiActive && !!ai.configured);
  const aiBadge = $('cred-ai-studio-badge');
  if (aiBadge) {
    if (aiActive && ai.configured) {
      aiBadge.className = 'badge ok';
      aiBadge.textContent = '已启用';
    } else if (ai.configured) {
      aiBadge.className = 'badge gemini';
      aiBadge.textContent = '已配置';
    } else {
      aiBadge.className = 'badge';
      aiBadge.textContent = '未配置';
    }
  }
  if ($('cred-ai-studio-status')) {
    $('cred-ai-studio-status').textContent = ai.configured
      ? `${srcText(ai.source)} · ${ai.masked}`
      : '未配置（可在此录入或使用 GEMINI_API_KEY）';
  }
  if ($('btn-cred-save-ai-studio')) {
    $('btn-cred-save-ai-studio').textContent = aiActive && ai.configured ? '保存更改' : ai.configured ? '切换并启用' : '保存并启用';
  }

  // Google Cloud Vertex AI 独立卡片
  const vxActive = activeProv === 'vertex_ai';
  $('provider-card-vertex-ai')?.classList.toggle('is-active', vxActive && !!vx.configured);
  const vxBadge = $('cred-vertex-badge');
  if (vxBadge) {
    if (vxActive && vx.configured) {
      vxBadge.className = 'badge ok';
      vxBadge.textContent = '已启用';
    } else if (vx.configured) {
      vxBadge.className = 'badge gemini';
      vxBadge.textContent = '已配置';
    } else {
      vxBadge.className = 'badge';
      vxBadge.textContent = '未配置';
    }
  }
  if ($('cred-vertex-status')) {
    const modeLabel = vx.project ? `项目模式 ${vx.project} / ${vx.location || 'global'}` : 'Express Mode';
    $('cred-vertex-status').textContent = vx.configured
      ? `${srcText(vx.source)} · ${vx.masked} · ${modeLabel}`
      : '未配置（Express Mode 仅填 Key）';
  }
  if ($('btn-cred-save-vertex')) {
    $('btn-cred-save-vertex').textContent = vxActive && vx.configured ? '保存更改' : vx.configured ? '切换并启用' : '保存并启用';
  }
  if ($('cred-vertex-project')) $('cred-vertex-project').value = vx.project || '';
  if ($('cred-vertex-location')) $('cred-vertex-location').value = vx.location || 'global';

  const keyBadge = $('gr-decision-key-badge');
  if (keyBadge) {
    const provName = activeProv === 'vertex_ai' ? 'Vertex AI' : 'AI Studio';
    if (data.active_ready) {
      keyBadge.className = 'badge ok';
      keyBadge.textContent = `${provName} 已就绪`;
    } else {
      keyBadge.className = 'badge warn';
      keyBadge.textContent = `${provName} 未配置 · 订阅内降级`;
    }
  }
  renderModelsSummary();
}

async function loadGeminiCredentials() {
  try {
    const data = await api('/api/gemini-credentials');
    renderGeminiCredentialsSummary(data);
  } catch (e) {
    if ($('gr-decision-key-badge')) {
      $('gr-decision-key-badge').className = 'badge warn';
      $('gr-decision-key-badge').textContent = '凭据状态读取失败';
    }
  }
}

async function saveGeminiCredentials(provider) {
  const prov = provider === 'vertex_ai' ? 'vertex_ai' : 'ai_studio';
  const btn = $(prov === 'vertex_ai' ? 'btn-cred-save-vertex' : 'btn-cred-save-ai-studio');
  const payload = { provider: prov };
  if (prov === 'ai_studio') {
    const val = $('cred-ai-studio-key')?.value.trim() || '';
    if (val) payload.ai_studio_api_key = val;
  } else {
    const val = $('cred-vertex-key')?.value.trim() || '';
    if (val) payload.vertex_api_key = val;
    payload.vertex_project = $('cred-vertex-project')?.value.trim() || '';
    payload.vertex_location = $('cred-vertex-location')?.value.trim() || 'global';
  }
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/gemini-credentials', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (prov === 'ai_studio' && $('cred-ai-studio-key')) $('cred-ai-studio-key').value = '';
    if (prov === 'vertex_ai' && $('cred-vertex-key')) $('cred-vertex-key').value = '';
    renderGeminiCredentialsSummary(res.credentials);
    showToast(`已保存并切换至 ${prov === 'vertex_ai' ? 'Google Cloud Vertex AI' : 'Google AI Studio'}`, 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`保存凭据失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function testGeminiCredentials(provider) {
  const prov = provider === 'vertex_ai' ? 'vertex_ai' : 'ai_studio';
  const btn = $(prov === 'vertex_ai' ? 'btn-cred-test-vertex' : 'btn-cred-test-ai-studio');
  const out = $(prov === 'vertex_ai' ? 'cred-test-result-vertex' : 'cred-test-result-ai-studio');
  if (btn) btn.disabled = true;
  if (out) {
    out.hidden = false;
    out.className = 'cred-test-result';
    out.textContent = '正在探测连通性…';
  }
  try {
    const res = await fetch('/api/gemini-credentials/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: prov }),
    }).then((r) => r.json());
    if (out) {
      out.hidden = false;
      out.className = `cred-test-result ${res.ok ? 'ok' : 'err'}`;
      out.textContent = res.detail || (res.ok ? '连通成功' : '连通失败');
    }
    showToast(res.ok ? 'Gemini API 连通正常' : `连通测试未通过：${res.detail || '请检查 Key'}`, res.ok ? 'ok' : 'err');
  } catch (e) {
    if (out) {
      out.hidden = false;
      out.className = 'cred-test-result err';
      out.textContent = `测试失败：${e.message}`;
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function clearGeminiCredentials(provider) {
  const prov = provider === 'vertex_ai' ? 'vertex_ai' : 'ai_studio';
  const label = prov === 'vertex_ai' ? 'Google Cloud Vertex AI' : 'Google AI Studio';
  const ok = await askConfirm({
    title: `清除 ${label} 已存密钥？`,
    desc: '将移除控制台独立密钥文件中保存的该渠道凭据（不影响服务器环境变量）。',
    okText: '确认清除',
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await api(`/api/gemini-credentials?provider=${encodeURIComponent(prov)}`, { method: 'DELETE' });
    const out = $(prov === 'vertex_ai' ? 'cred-test-result-vertex' : 'cred-test-result-ai-studio');
    if (out) out.hidden = true;
    renderGeminiCredentialsSummary(res.credentials);
    showToast(`已清除 ${label} 控制台密钥`, 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`清除失败：${e.message}`, 'err');
  }
}

/* ==================== 版本更新记录 ==================== */
async function loadChangelog(force = false) {
  const box = $('changelog-list');
  if (!box) return;
  if (state.changelogLoaded && !force) return;
  try {
    const res = await fetch(`/api/changelog${ASSET_VER_QUERY}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const releases = Array.isArray(data.releases) ? data.releases : [];
    if (!releases.length) {
      box.innerHTML = '<div class="empty-state">暂无更新记录</div>';
      return;
    }
    box.innerHTML = releases.map((rel, idx) => {
      const items = (rel.highlights || []).map((h) => `<li>${esc(h)}</li>`).join('');
      const badgeCls = idx === 0 ? 'ok' : 'gemini';
      return `
        <article class="changelog-card ${idx === 0 ? 'is-latest' : ''}">
          <div class="row-between changelog-card-head">
            <div class="row" style="gap:8px;">
              <span class="badge ${badgeCls} tabular">v${esc(rel.version)}</span>
              ${rel.tag ? `<span class="badge">${esc(rel.tag)}</span>` : ''}
              <strong class="changelog-card-title">${esc(rel.title)}</strong>
            </div>
            <time class="muted tabular" style="font-size:12px;">${esc(rel.date || '')}</time>
          </div>
          <ul class="changelog-highlights">${items}</ul>
        </article>
      `;
    }).join('');
    state.changelogLoaded = true;
  } catch (e) {
    box.innerHTML = `<div class="empty-state">更新记录加载失败：${esc(e.message)}</div>`;
  }
}

async function saveReviewConfig() {
  const btn = $('btn-save-review');
  if (btn) btn.disabled = true;
  try {
    await api('/api/guardrails', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        post_review_mode: $('gr-review-mode')?.value || 'smart',
        decision_model: $('gr-decision-model').value.trim(),
        decision_enabled: !!$('gr-decision-enabled')?.checked,
        decision_memory_rerank: !!$('gr-decision-rerank')?.checked,
        web_search_enabled: !!$('gr-web-search-enabled')?.checked,
        embedding_enabled: !!$('gr-embedding-enabled')?.checked,
        episode_recall_enabled: !!$('gr-episode-recall-enabled')?.checked,
        sticker_vector_enabled: !!$('gr-sticker-vector-enabled')?.checked,
        api_failover_enabled: !!$('gr-api-failover-enabled')?.checked,
        web_search_threshold: Number($('gr-search-threshold')?.value || REVIEW_DEFAULTS.web_search_threshold),
        decision_rewrite_threshold: Number($('gr-rewrite-threshold')?.value || REVIEW_DEFAULTS.decision_rewrite_threshold),
        episode_min_score: Number($('gr-episode-min-score')?.value || REVIEW_DEFAULTS.episode_min_score),
        memory_dedup_threshold: Number($('gr-memory-dedup-threshold')?.value || REVIEW_DEFAULTS.memory_dedup_threshold),
      }),
    });
    showToast('决策与联网配置已保存并生效', 'ok');
    await refreshAll({ silent: true });
    await loadModelsConfig();
    petReact('guardrail_saved', { targetEl: btn });
  } catch (e) {
    showToast(`保存决策与联网配置失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn });
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveGuardrails() {
  try {
    await api('/api/guardrails', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        strict_tos_mode: $('gr-strict-tos').checked,
        max_requests_per_hour: Number($('gr-max-hour').value),
        max_turns: Number($('gr-max-turns').value),
        top_k_memories: Number($('gr-top-k').value),
        media_link_window_sec: Number($('gr-media-win').value),
        model_cooldown_sec: Number($('gr-model-cooldown').value),
        max_sticker_candidates: Number($('gr-max-stk').value),
        sticker_min_gap_turns: Number($('gr-stk-gap').value),
        incremental_window_enabled: !!$('gr-incremental-window')?.checked,
        consolidation_enabled: !!$('gr-consolidation-enabled')?.checked,
        window_max_tokens: Number($('gr-window-max-tokens')?.value || 30000),
        window_max_turns: Number($('gr-window-max-turns')?.value || 25),
        window_max_age_hours: Number($('gr-window-max-age')?.value || 48),
        compact_idle_minutes: Number($('gr-compact-idle-min')?.value || 30),
        compact_min_new_turns: Number($('gr-compact-min-turns')?.value || 8),
        consolidate_min_memories: Number($('gr-consolidate-min-mem')?.value || 100),
        consolidate_min_chars: Number($('gr-consolidate-min-chars')?.value || 8000),
        consolidation_model: $('gr-consolidation-model')?.value.trim() || '',
        bot_location_label: $('gr-bot-loc').value.trim(),
        bot_timezone: $('gr-bot-tz').value.trim(),
        user_location_label: $('gr-user-loc').value.trim(),
        user_timezone: $('gr-user-tz').value.trim(),
        proactive_festival_enabled: $('gr-proactive-festival-enabled')?.disabled ? undefined : !!$('gr-proactive-festival-enabled')?.checked,
        proactive_festival_hour: Number($('gr-proactive-festival-hour')?.value ?? 9),
      }),
    });
    showToast('合规与护栏配置已保存并生效', 'ok');
    await refreshAll({ silent: true });
    await loadGuardrails();
    petReact('guardrail_saved', { targetEl: $('btn-save-guardrails') });
  } catch (e) {
    showToast(`保存失败：${e.message}`, 'err');
    petReact('error', { targetEl: $('btn-save-guardrails') });
  }
}

/* ==================== 网页试聊沙箱 ==================== */
async function setSandboxImage(file) {
  state.sandboxFile = file || null;
  state.sandboxPreview = '';
  const chip = $('sb-img-preview');
  const thumb = $('sb-img-thumb');
  thumb.removeAttribute('src');
  chip.style.display = 'none';
  if (!file) {
    $('sb-image').value = '';
    return;
  }
  const extension = SANDBOX_IMAGE_EXT[file.type];
  if (!extension && !/\.(jpe?g|png|gif|webp)$/i.test(file.name)) {
    setSandboxImage(null);
    showToast('请选择 JPG、PNG、GIF 或 WebP 图片', 'err');
    return;
  }
  try {
    const url = await readPreview(file);
    if (state.sandboxFile !== file) return;
    state.sandboxPreview = url;
    thumb.src = url;
    $('sb-img-name').textContent = file.name || '剪贴板图片';
    chip.style.display = 'inline-flex';
  } catch (e) {
    if (state.sandboxFile !== file) return;
    setSandboxImage(null);
    showToast(e.message, 'err');
  }
}

async function sendSandbox() {
  const btn = $('sb-send-btn');
  const txtEl = $('sb-text');
  const text = txtEl.value.trim();
  const imgFile = state.sandboxFile;
  if (btn.disabled || (!text && !imgFile)) return;
  if (imgFile && !state.sandboxPreview) return showToast('正在读取图片，请稍候');

  const box = $('sb-chat-box');
  if (box.querySelector('.empty-state')) box.innerHTML = '';

  const uMsg = document.createElement('div');
  uMsg.className = 'chat-msg user';
  uMsg.innerHTML = `<div>${esc(text || '看看这张图')}</div>${imgFile ? `<div style="margin-top:8px;"><img src="${esc(state.sandboxPreview)}" style="max-height:130px; border-radius:8px;" alt="已发图片" /></div>` : ''}`;
  box.appendChild(uMsg);

  const thinking = document.createElement('div');
  thinking.className = 'chat-msg bot';
  thinking.innerHTML = '<div class="typing-dots"><span></span><span></span><span></span></div>';
  box.appendChild(thinking);
  box.scrollTop = box.scrollHeight;

  btn.disabled = true;
  txtEl.value = '';
  resizeSandboxTextarea();
  setSandboxImage(null);
  petReact('sandbox_thinking', { targetEl: btn });

  try {
    const fd = new FormData();
    fd.append('text', text);
    fd.append('scope_key', $('sb-scope').value);
    fd.append('is_owner', $('sb-owner').value);
    fd.append('persist', $('sb-persist').checked ? 'true' : 'false');
    if (imgFile) {
      const ext = SANDBOX_IMAGE_EXT[imgFile.type];
      fd.append('image', imgFile, ext ? `sandbox.${ext}` : imgFile.name);
    }

    const res = await api('/api/sandbox/chat', { method: 'POST', body: fd });
    const intMedia = res.integration_media;
    const intMediaHtml = (intMedia && intMedia.b64 && intMedia.mime)
      ? `<div style="margin-top:8px;"><img src="data:${esc(intMedia.mime)};base64,${esc(intMedia.b64)}" style="max-height:220px; max-width:100%; border-radius:10px;" alt="${esc(intMedia.caption || '插件配图')}" />${intMedia.caption ? `<div class="muted" style="font-size:11.5px; margin-top:4px;">${esc(intMedia.caption)}</div>` : ''}</div>`
      : '';
    const stkHtml = (!intMediaHtml && res.sticker_file)
      ? `<div style="margin-top:8px;"><img src="/stickers/${encodeURIComponent(res.sticker_file)}" style="max-height:140px; border-radius:10px;" alt="${esc(res.sticker)}" /></div>`
      : '';
    const mediaHtml = intMediaHtml || stkHtml;
    const memNote = res.memory_saved
      ? ` · 已自主写入记忆(${res.memory_op?.action || 'add'})`
      : res.memory_op && res.memory_op.action !== 'none'
        ? ` · 记忆:${res.memory_op.action}`
        : '';
    const routeNote = res.routed_from ? ` · 容灾自 ${res.routed_from}` : '';
    const rev = res.review;
    let revNote = '';
    if (rev && rev.triggered) {
      const wsTag = rev.search_triggered ? '+联网' : '';
      if (rev.rewritten_by_primary) {
        revNote = ` · D2自修(${wsTag ? '含联网' : '原主力'}: ${rev.issue_reason || '修正偏差'})`;
      } else if (rev.error) {
        revNote = ` · D2放行(${rev.error}${wsTag})`;
      } else if (rev.decision_used) {
        revNote = ` · D2放行${wsTag}(${rev.decision_latency_ms}ms)`;
      }
    } else if (res.web_search?.ok) {
      revNote = ` · 原生联网(${res.web_search.queries?.length || 1}次)`;
    }
    const bubbles = Array.isArray(res.reply_bubbles) && res.reply_bubbles.length
      ? res.reply_bubbles
      : (res.reply ? [res.reply] : []);
    const bubbleNote = bubbles.length > 1 ? ` · ${bubbles.length}条气泡` : '';
    const vs = res.vector_search;
    let vecNote = '';
    if (vs && vs.used) {
      const epPart = vs.recalled_episodes ? `+旧事${vs.recalled_episodes}段` : '';
      const foPart = vs.failed_over ? '(热备)' : '';
      vecNote = ` · 向量${vs.latency_ms}ms${epPart}${foPart}`;
    } else if (vs && vs.skipped_by_breaker) {
      vecNote = ' · 向量冷却(FTS5)';
    }
    const win = res.window;
    const winNote = win ? (win.mode === 'delta' ? ` · 增量窗#${win.turns_in_window || 2}` : ' · 新窗首轮') : '';
    const intAct = res.integration_action;
    const intNote = intAct ? ` · 连接:${intAct.service}.${intAct.action}${intAct.ok ? '' : '(拦截)'}` : '';
    const lm = res.life_mood;
    const moodNote = (lm && lm.mood_label)
      ? ` · 心境:${lm.mood_label}${lm.reason ? `(${lm.reason})` : ''}`
      : '';
    const dr = res.dynamic_routing;
    const dynNote = (dr && dr.used && dr.reason) ? ` · 动态[${dr.reason}]` : '';
    const traceList = Array.isArray(res.integrations_trace) ? res.integrations_trace : [];
    const hasActivePlugin = traceList.some((t) => t && (t.kind === 'action' || t.kind === 'enriched'));
    const hasWebSearch = !!(res.web_search && res.web_search.ok);
    const capParts = [];
    const traceBadgesHtml = renderPluginTraceBadges(traceList, { showUnused: false });
    if (traceBadgesHtml) capParts.push(traceBadgesHtml);
    if (hasWebSearch) {
      const qList = Array.isArray(res.web_search.queries) ? res.web_search.queries : [];
      const qTip = qList.length ? `搜索词：${qList.join(' / ')}` : '本轮调用了模型内置只读 search_web';
      capParts.push(`<span class="badge gemini" title="${esc(qTip)}">原生联网 · ${qList.length || 1}次</span>`);
    }
    if (!hasActivePlugin && !hasWebSearch) {
      capParts.push('<span class="badge" title="本轮未调用拓展插件与原生联网">纯模型推理</span>');
    }
    const capStripHtml = `<div class="sb-cap-strip">${capParts.join('')}</div>`;
    const metaHtml = `${capStripHtml}<div class="chat-meta tabular">${esc(res.model)}${esc(routeNote)}${esc(dynNote)} · ${res.latency_ms} ms · 召回 ${res.recalled_memories} 条记忆${esc(winNote)}${esc(bubbleNote)}${esc(vecNote)}${esc(intNote)}${esc(moodNote)}${esc(revNote)}${esc(memNote)}</div>`;
    if (bubbles.length > 1) {
      thinking.innerHTML = `<div>${esc(bubbles[0])}</div>`;
      bubbles.slice(1).forEach((textItem, idx) => {
        const bMsg = document.createElement('div');
        bMsg.className = 'chat-msg bot';
        const isLast = idx === bubbles.length - 2;
        bMsg.innerHTML = `<div>${esc(textItem)}</div>${isLast ? `${mediaHtml}${metaHtml}` : ''}`;
        box.appendChild(bMsg);
      });
    } else {
      thinking.innerHTML = `
        <div>${esc(bubbles[0] || (res.sticker ? `[发送了表情包：${res.sticker}]` : '（空回复）'))}</div>
        ${mediaHtml}
        ${metaHtml}
      `;
    }
    box.scrollTop = box.scrollHeight;
    await refreshAll({ silent: true });
    petReact('sandbox_replied', {
      targetEl: thinking,
      text: res.memory_saved ? '回复送达！本鱼还顺手记下一条新记忆哦~' : undefined,
    });
  } catch (e) {
    thinking.remove();
    showToast(`试聊失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn, text: `试聊出错啦：${e.message}` });
  } finally {
    btn.disabled = false;
    if (!window.matchMedia('(pointer: coarse)').matches) {
      txtEl.focus();
    }
  }
}

function resizeSandboxTextarea() {
  const el = $('sb-text');
  if (!el) return;
  el.style.height = 'auto';
  el.style.height = `${Math.min(el.scrollHeight, 132)}px`;
}

/* ==================== 事件绑定初始化 ==================== */
function setTimezoneField(id, value) {
  const input = $(id);
  const preset = $(id + '-preset');
  input.value = value;
  preset.value = [...preset.options].some(option => option.value === value) ? value : '';
  input.hidden = !!preset.value;
}

function bindEvents() {
  for (const id of ['gr-bot-tz', 'gr-user-tz']) {
    const input = $(id);
    const preset = $(id + '-preset');
    preset.append($('tz-presets').content.cloneNode(true));
    preset.addEventListener('change', () => {
      input.hidden = !!preset.value;
      if (preset.value) input.value = preset.value;
      else input.select();
    });
  }
  const controls = $('console-controls');
  document.addEventListener('pointerdown', e => {
    if (controls.open && !controls.contains(e.target)) controls.open = false;
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && controls.open) {
      controls.open = false;
      controls.querySelector('summary').focus();
    }
  });
  $('catalog-group').addEventListener('change', () => {
    if (state.intCatalogFilter === 'installed') {
      if (state.intRawData) renderIntegrations(state.intRawData);
    } else {
      renderIntegrationCatalog(state.intCatalog);
    }
  });
  $('catalog-region').addEventListener('change', () => renderIntegrationCatalog(state.intCatalog));
  // 电脑横向导航与手机底部常用入口
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });
  const dock = $('phone-dock');
  for (const tab of ['overview', 'sandbox', 'integrations', 'memories']) {
    const nav = document.querySelector(`.nav-item[data-tab="${tab}"]`);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.dataset.jumpTab = tab;
    btn.append(nav.querySelector('svg').cloneNode(true), nav.querySelector('span').cloneNode(true));
    btn.addEventListener('click', () => switchTab(tab));
    dock.insertBefore(btn, $('btn-mobile-menu'));
  }
  $('btn-mobile-menu').addEventListener('click', () => setMobileSidebar(true));
  $('btn-refresh-all').addEventListener('click', () => refreshAll());

  // 模型调度工作台：协议切换、模式切换、槽位弹窗选型与统一保存
  $('backend-pills').addEventListener('click', (e) => {
    const pill = e.target.closest('[data-backend]');
    if (!pill || !state.dispatchDraft) return;
    const key = pill.dataset.backend;
    state.dispatchDraft.backend = key;
    const { info, models } = getBackendCatalog(state.status, key);
    state.dispatchDraft.primaryModel = models.includes(info.current_model) ? info.current_model : (models[0] || '');
    state.dispatchDirty = true;
    renderDispatchWorkbench(state.status);
    petReact('model_pick', { targetEl: pill, text: `切到 ${pill.textContent.trim()} 看看可选模型~` });
  });

  ['dyn-mode-fixed', 'dyn-mode-dual', 'dyn-mode-auto'].forEach((id) => {
    $(id)?.addEventListener('change', (e) => {
      if (!state.dispatchDraft || !e.target.checked) return;
      state.dispatchDraft.mode = e.target.value;
      state.dispatchDirty = true;
      renderDispatchWorkbench(state.status);
    });
  });

  // 槽位卡片统一事件委托 -> 呼出统一模型选择器弹窗
  [$('dispatch-stage'), $('dispatch-saver-slot'), $('dispatch-fallback-slots')].forEach((zone) => {
    zone?.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-pick-slot]');
      if (!btn || btn.disabled) return;
      openModelPicker(btn.dataset.pickSlot, btn);
    });
  });

  // 统一模型选择器弹窗事件
  $('btn-close-model-picker')?.addEventListener('click', closeModelPicker);
  $('model-picker-modal')?.addEventListener('click', (e) => {
    if (e.target === $('model-picker-modal')) {
      closeModelPicker();
      return;
    }
    const pick = e.target.closest('[data-pick-model]');
    if (!pick || !state.pickerSlot) return;
    const val = pick.dataset.pickModel ?? '';
    const slotKey = state.pickerSlot;
    setPickerSlotValue(slotKey, val);
    closeModelPicker();
    renderDispatchWorkbench(state.status);
    petReact('model_pick', {
      targetEl: $('btn-dispatch-apply'),
      text: val ? `选好 ${getModelDisplayLabel(state.status, val, state.dispatchDraft?.backend)} 了，点底下一键保存就生效！` : '已切回自动择优/清空该槽位，点保存生效！',
    });
  });

  // 动态思考 / 高级参数 / 省电 / 容灾开关同步到草稿状态
  const syncDispatchInput = (id, applyFn) => {
    $(id)?.addEventListener('change', (e) => {
      if (!state.dispatchDraft) return;
      applyFn(e.target);
      state.dispatchDirty = true;
      renderDispatchWorkbench(state.status);
    });
  };
  syncDispatchInput('dyn-effort-enabled', (el) => { state.dispatchDraft.effortEnabled = !!el.checked; });
  syncDispatchInput('dyn-effort-casual', (el) => { state.dispatchDraft.casualEffort = el.value; });
  syncDispatchInput('dyn-effort-standard', (el) => { state.dispatchDraft.standardEffort = el.value; });
  syncDispatchInput('dyn-effort-deep', (el) => { state.dispatchDraft.deepEffort = el.value; });
  syncDispatchInput('dyn-deep-threshold', (el) => { state.dispatchDraft.deepThreshold = Number(el.value || 0.68); });
  syncDispatchInput('dyn-boost-media-search', (el) => { state.dispatchDraft.boostOnMediaSearch = !!el.checked; });
  syncDispatchInput('dyn-saver-enabled', (el) => { state.dispatchDraft.saverEnabled = !!el.checked; });
  syncDispatchInput('dyn-saver-threshold', (el) => { state.dispatchDraft.saverThresholdPct = Number(el.value || 20); });
  syncDispatchInput('dyn-saver-cross-pool', (el) => { state.dispatchDraft.saverCrossPool = !!el.checked; });
  syncDispatchInput('rt-enabled', (el) => {
    state.dispatchDraft.rtEnabled = !!el.checked;
    petReact('routing_edit', { targetEl: el });
  });

  $('btn-dispatch-apply')?.addEventListener('click', applyDispatchConfig);
  $('btn-dispatch-discard')?.addEventListener('click', discardDispatchDraft);
  $('btn-dyn-reset-defaults')?.addEventListener('click', resetDynamicRoutingDefaults);
  $('btn-refresh-quota').addEventListener('click', refreshQuota);
  $('btn-reset-sessions').addEventListener('click', resetSessions);
  $('btn-quick-sandbox').addEventListener('click', () => switchTab('sandbox'));

  // 模型与接口：页内子标签 & 审校与联网独立保存
  $('models-subtabs')?.addEventListener('click', (e) => {
    const tab = e.target.closest('[data-models-sub]');
    if (!tab) return;
    switchModelsSubtab(tab.dataset.modelsSub);
  });
  $('btn-save-review')?.addEventListener('click', saveReviewConfig);
  $('btn-vec-rebuild')?.addEventListener('click', rebuildVectorIndex);
  $('btn-reset-review-defaults')?.addEventListener('click', resetReviewDefaults);
  $('btn-jump-credentials')?.addEventListener('click', () => switchModelsSubtab('credentials'));
  ['gr-search-threshold', 'gr-rewrite-threshold', 'gr-episode-min-score', 'gr-memory-dedup-threshold'].forEach((id) => {
    $(id)?.addEventListener('input', updateReviewThresholdSummary);
  });
  let reviewReactTimer = null;
  document.querySelectorAll('#models-sub-review input, #models-sub-review select').forEach((el) => {
    const evt = el.tagName === 'SELECT' || el.type === 'checkbox' ? 'change' : 'input';
    el.addEventListener(evt, () => {
      clearTimeout(reviewReactTimer);
      reviewReactTimer = setTimeout(() => {
        if (state.activeTab === 'models' && state.modelsSubtab === 'review') {
          petReact('guardrail_edit', { targetEl: $('btn-save-review') });
        }
      }, 650);
    });
  });

  // 人设工坊
  let personaReactTimer = null;
  $('persona-editor').addEventListener('input', () => {
    updatePersonaStats();
    clearTimeout(personaReactTimer);
    personaReactTimer = setTimeout(() => {
      if (state.activeTab === 'persona' && $('persona-editor').value !== state.personaSavedText) {
        petReact('persona_editing', { targetEl: $('btn-persona-save') });
      }
    }, 650);
  });
  $('btn-persona-save').addEventListener('click', savePersona);
  $('btn-persona-discard').addEventListener('click', () => {
    $('persona-editor').value = state.personaSavedText;
    updatePersonaStats();
    petReact('persona_discard', { targetEl: $('btn-persona-discard') });
  });
  $('persona-backups').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-rollback]');
    if (btn) rollbackPersona(btn.dataset.rollback);
  });

  // 表情包库与抽屉
  let stkTimer = null;
  $('stk-search').addEventListener('input', () => {
    clearTimeout(stkTimer);
    stkTimer = setTimeout(loadStickers, 160);
  });
  $('stk-filter-pills').addEventListener('click', (e) => {
    const pill = e.target.closest('[data-filter]');
    if (!pill) return;
    state.stickerFilter = pill.dataset.filter;
    document.querySelectorAll('#stk-filter-pills .filter-pill').forEach((p) => {
      p.classList.toggle('active', p === pill);
    });
    renderStickers();
  });
  $('btn-stk-refresh').addEventListener('click', loadStickers);
  $('btn-open-upload').addEventListener('click', () => openStickerDrawer('upload'));
  $('btn-close-drawer').addEventListener('click', closeStickerDrawer);
  $('btn-drawer-cancel').addEventListener('click', closeStickerDrawer);
  $('btn-drawer-submit').addEventListener('click', submitStickerDrawer);
  $('btn-drawer-delete').addEventListener('click', deleteEditingSticker);

  $('sticker-grid').addEventListener('click', (e) => {
    const btn = e.target.closest('[data-stk-action]');
    if (!btn) return;
    const sid = Number(btn.dataset.sid);
    if (btn.dataset.stkAction === 'edit') {
      const rec = state.stickers.find((s) => s.id === sid);
      if (rec) openStickerDrawer('edit', rec);
    } else if (btn.dataset.stkAction === 'toggle') {
      toggleStickerQuick(sid);
    }
  });

  const dz = $('stk-dropzone');
  $('stk-upload-file').addEventListener('change', (e) => previewUploadFile(e.target.files?.[0]));
  dz.addEventListener('dragover', (e) => { e.preventDefault(); dz.classList.add('dragover'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('dragover'));
  dz.addEventListener('drop', (e) => {
    e.preventDefault();
    dz.classList.remove('dragover');
    const file = e.dataTransfer?.files?.[0];
    if (file) {
      previewUploadFile(file);
    }
  });

  // 记忆与上下文
  $('scope-pills').addEventListener('click', (e) => {
    const pill = e.target.closest('[data-scope]');
    if (!pill) return;
    if (state.selectedScope === pill.dataset.scope) return;
    $('memory-list').textContent = $('turn-list').textContent = '正在读取…';
    $('mem-count-badge').textContent = $('turn-count-badge').textContent = '—';
    state.selectedScope = pill.dataset.scope;
    renderScopes(state.status?.scopes || []);
    loadScopeData();
  });
  $('mem-source-pills').addEventListener('click', (e) => {
    const pill = e.target.closest('[data-mem-source]');
    if (!pill) return;
    state.memorySource = pill.dataset.memSource;
    document.querySelectorAll('#mem-source-pills .filter-pill').forEach((p) => {
      p.classList.toggle('active', p === pill);
    });
    loadMemories();
  });
  $('btn-mem-refresh').addEventListener('click', () => loadScopeData());
  $('btn-mem-classify')?.addEventListener('click', triggerClassifyScopeTiers);
  $('btn-mem-compact')?.addEventListener('click', triggerCompactScope);
  $('btn-mem-consolidate')?.addEventListener('click', triggerConsolidateScope);
  $('btn-mem-distill-dossiers')?.addEventListener('click', triggerDistillDossiers);
  $('btn-mem-graph-backfill')?.addEventListener('click', triggerBackfillMemoryGraph);
  $('mem-graph-top-entities')?.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-graph-entity]');
    if (!chip) return;
    const inp = $('mem-search');
    if (inp) inp.value = chip.dataset.graphEntity || '';
    loadMemories();
  });
  $('btn-mem-export-json')?.addEventListener('click', () => triggerMemoryExport('json'));
  $('btn-mem-export-md')?.addEventListener('click', () => triggerMemoryExport('md'));
  $('btn-mem-export-sqlite')?.addEventListener('click', () => triggerMemoryExport('sqlite'));
  $('btn-mem-bak-create')?.addEventListener('click', createMemoryBackupNow);
  $('btn-mem-bak-save-cfg')?.addEventListener('click', saveMemoryBackupSettings);
  $('btn-mem-import')?.addEventListener('click', () => $('mem-import-file')?.click());
  $('mem-import-file')?.addEventListener('change', (e) => {
    const f = e.target.files?.[0];
    if (f) importMemoryBackupFile(f);
  });
  $('mem-backups-list')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-bak-act]');
    if (btn) handleMemoryBackupAction(btn.dataset.bakAct, btn.dataset.bakName);
  });
  $('consolidation-logs-list')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-log-revert]');
    if (btn) revertConsolidationLog(Number(btn.dataset.logRevert));
  });
  $('btn-mem-search').addEventListener('click', loadMemories);
  $('mem-search').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadMemories(); });
  $('btn-mem-add').addEventListener('click', addMemory);
  $('mem-new-content').addEventListener('keydown', (e) => { if (e.key === 'Enter') addMemory(); });
  $('btn-clear-turns').addEventListener('click', clearTurns);
  $('btn-open-history')?.addEventListener('click', openHistoryModal);
  $('btn-close-history')?.addEventListener('click', closeHistoryModal);
  $('history-modal')?.addEventListener('click', (e) => {
    if (e.target === $('history-modal')) closeHistoryModal();
  });
  $('btn-hist-search')?.addEventListener('click', () => loadHistoryTurns({ reset: true }));
  $('hist-search')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') loadHistoryTurns({ reset: true });
  });
  $('btn-hist-more')?.addEventListener('click', () => loadHistoryTurns({ reset: false }));
  $('btn-close-lightbox')?.addEventListener('click', closeMediaLightbox);
  $('media-lightbox')?.addEventListener('click', (e) => {
    if (e.target === $('media-lightbox')) closeMediaLightbox();
  });
  const handleLightboxClick = (e) => {
    const btn = e.target.closest('[data-lightbox-src]');
    if (btn) openMediaLightbox(btn.dataset.lightboxSrc, btn.dataset.lightboxCaption || '');
  };
  $('turn-list')?.addEventListener('click', handleLightboxClick);
  $('history-list')?.addEventListener('click', handleLightboxClick);

  $('memory-list').addEventListener('click', (e) => {
    const act = e.target.closest('[data-mem-action]');
    if (act) {
      const mid = Number(act.dataset.mid);
      if (act.dataset.memAction === 'approve-mythos') updateMemoryTierQuick(mid, 'mythos', { pendingMythos: false });
      if (act.dataset.memAction === 'dismiss-mythos') updateMemoryTierQuick(mid, 'opus', { pendingMythos: false });
      if (act.dataset.memAction === 'edit') startInlineMemoryEdit(mid);
      if (act.dataset.memAction === 'delete') archiveMemory(mid);
      return;
    }
    const inl = e.target.closest('[data-mem-inline]');
    if (inl) {
      const mid = Number(inl.dataset.mid);
      if (inl.dataset.memInline === 'cancel') loadMemories();
      if (inl.dataset.memInline === 'save') saveInlineMemoryEdit(mid);
    }
  });
  $('memory-list').addEventListener('change', (e) => {
    const sel = e.target.closest('[data-mem-tier-select]');
    if (!sel) return;
    const mid = Number(sel.dataset.memTierSelect);
    if (mid) updateMemoryTierQuick(mid, sel.value);
  });

  // 合规与护栏
  $('gr-strict-tos').addEventListener('change', (e) => {
    renderTosBanner(e.target.checked);
    petReact('guardrail_edit', {
      targetEl: e.target,
      text: e.target.checked ? '切回单人合规保护咯，记得点保存~' : '准备放开白名单群友 @ 啦，请记得保存哦~',
    });
  });
  let guardrailReactTimer = null;
  document.querySelectorAll('#tab-guardrails input').forEach((inp) => {
    if (inp.id === 'gr-strict-tos') return;
    inp.addEventListener('input', () => {
      clearTimeout(guardrailReactTimer);
      guardrailReactTimer = setTimeout(() => {
        if (state.activeTab === 'guardrails') {
          petReact('guardrail_edit', { targetEl: $('btn-save-guardrails') });
        }
      }, 650);
    });
  });
  $('btn-save-guardrails').addEventListener('click', saveGuardrails);
  $('btn-sd-add')?.addEventListener('click', addSpecialDay);
  $('btn-sd-sync')?.addEventListener('click', syncSpecialDaysFromMemories);
  $('special-days-list')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-sd-delete]');
    if (btn) deleteSpecialDay(Number(btn.dataset.sdDelete));
  });
  $('btn-cred-save-ai-studio')?.addEventListener('click', () => saveGeminiCredentials('ai_studio'));
  $('btn-cred-test-ai-studio')?.addEventListener('click', () => testGeminiCredentials('ai_studio'));
  $('btn-cred-clear-ai-studio')?.addEventListener('click', () => clearGeminiCredentials('ai_studio'));
  $('btn-cred-save-vertex')?.addEventListener('click', () => saveGeminiCredentials('vertex_ai'));
  $('btn-cred-test-vertex')?.addEventListener('click', () => testGeminiCredentials('vertex_ai'));
  $('btn-cred-clear-vertex')?.addEventListener('click', () => clearGeminiCredentials('vertex_ai'));
  $('btn-changelog-refresh')?.addEventListener('click', () => loadChangelog(true));
  $('btn-int-refresh')?.addEventListener('click', () => loadIntegrations());
  $('btn-int-catalog-refresh')?.addEventListener('click', () => loadIntegrationCatalog(true));
  $('btn-int-plugin-upload')?.addEventListener('click', uploadPluginZip);
  $('btn-int-plugin-install-url')?.addEventListener('click', installPluginFromUrl);
  $('catalog-search').addEventListener('input', () => renderIntegrationCatalog(state.intCatalog));
  $('int-catalog-filters')?.addEventListener('click', (e) => {
    const pill = e.target.closest('[data-int-filter]');
    if (!pill) return;
    state.intCatalogFilter = pill.dataset.intFilter;
    $('catalog-search').value = '';
    $('catalog-group').value = '';
    $('catalog-region').value = '';
    document.querySelectorAll('#int-catalog-filters button').forEach((el) => {
      el.classList.toggle('active', el === pill);
      el.setAttribute('aria-pressed', String(el === pill));
    });
    renderIntegrationCatalog(state.intCatalog);
    if (state.intCatalogFilter === 'installed' && state.intRawData) {
      renderIntegrations(state.intRawData);
    }
  });
  $('int-np-allow-group')?.addEventListener('change', (e) => saveNowPlayingPrivacy(e.target.checked));
  $('integrations-list')?.addEventListener('click', (e) => {
    const openBtn = e.target.closest('[data-int-open]');
    if (openBtn) { openIntegrationDrawer(openBtn.dataset.intOpen, 'config'); return; }
    const guideBtn = e.target.closest('[data-int-guide]');
    if (guideBtn) { openIntegrationDrawer(guideBtn.dataset.intGuide, 'guide'); return; }
    const updBtn = e.target.closest('[data-int-install]');
    if (updBtn) { installCatalogPlugin(updBtn.dataset.intInstall); return; }
    const rmBtn = e.target.closest('[data-int-uninstall]');
    if (rmBtn) { uninstallIntegrationPlugin(rmBtn.dataset.intUninstall); }
  });
  $('integrations-list')?.addEventListener('change', (e) => {
    const toggle = e.target.closest('input[data-int-quick-toggle]');
    if (toggle) {
      quickToggleIntegration(toggle.dataset.intQuickToggle, toggle.checked);
    }
  });
  $('btn-close-int-drawer')?.addEventListener('click', closeIntegrationDrawer);
  $('btn-int-drawer-cancel')?.addEventListener('click', closeIntegrationDrawer);
  $('btn-int-drawer-save')?.addEventListener('click', () => {
    if (state.activeIntDrawerId) {
      const save = $('btn-int-drawer-save');
      save.disabled = true;
      save.textContent = '保存中…';
      saveIntegrationCard(state.activeIntDrawerId).finally(() => {
        save.disabled = false;
        save.textContent = '保存配置';
      });
    }
  });
  $('btn-int-drawer-test')?.addEventListener('click', () => {
    if (state.activeIntDrawerId) testIntegrationCard(state.activeIntDrawerId);
  });
  $('btn-int-drawer-uninstall')?.addEventListener('click', () => {
    if (state.activeIntDrawerId) uninstallIntegrationPlugin(state.activeIntDrawerId);
  });
  $('int-drawer-body')?.addEventListener('click', (e) => {
    const switchBtn = e.target.closest('[data-int-switch-tab]');
    if (switchBtn) { switchIntegrationDrawerTab(switchBtn.dataset.intSwitchTab, true); return; }
    const copyBtn = e.target.closest('[data-int-copy]');
    if (copyBtn) { copyIntegrationGuideText(copyBtn.dataset.intCopy || ''); return; }
    const clearBtn = e.target.closest('[data-int-clear]');
    if (clearBtn) { clearIntegrationSecrets(clearBtn.dataset.intClear); return; }
    const oauth = e.target.closest('[data-spotify-auth]');
    if (oauth) { authorizeSpotify(oauth); return; }
    const qrStartBtn = e.target.closest('[data-int-qr-start]');
    if (qrStartBtn) { startIntegrationQrLogin(qrStartBtn.dataset.intQrStart); return; }
    const qrCancelBtn = e.target.closest('[data-int-qr-cancel]');
    if (qrCancelBtn) { stopIntegrationQrPoll(qrCancelBtn.dataset.intQrCancel, true); return; }
    const updActionBtn = e.target.closest('[data-updater-action]');
    if (updActionBtn) { handleSelfUpdaterAction(updActionBtn.dataset.updaterAction, updActionBtn); return; }
    const updRollbackBtn = e.target.closest('[data-updater-rollback]');
    if (updRollbackBtn) { handleSelfUpdaterRollback(updRollbackBtn.dataset.updaterRollback || ''); }
  });
  $('int-drawer-body')?.addEventListener('change', (e) => {
    const wcSel = e.target.closest('select[data-wc-level]');
    if (wcSel) {
      const wrap = wcSel.closest('.world-cascader');
      if (wrap) handleWorldCascaderChange(wrap, wcSel.dataset.wcLevel || '');
      return;
    }
    const provSel = e.target.closest('select[data-int-region-prov]');
    if (provSel) {
      const ref = provSel.dataset.intRegionProv || '';
      const regions = state.intRegionDefs?.[ref] || [];
      const target = regions.find((r) => String(r.province) === provSel.value) || regions[0];
      const citySel = provSel.closest('.region-select-row')?.querySelector('select[data-int-cfg-key]');
      if (citySel && target) {
        citySel.innerHTML = buildRegionCityOptionsHtml(target.cities || [], '');
        const hintEl = provSel.closest('.region-field-wrap')?.querySelector('[data-int-sync-hint]');
        if (hintEl) hintEl.hidden = citySel.value !== '__sync_spacetime__';
      }
      return;
    }
    const sel = e.target.closest('select[data-int-cfg-key]');
    if (!sel) return;
    const hintEl = sel.closest('div')?.closest('.region-field-wrap')?.querySelector('[data-int-sync-hint]')
      || sel.closest('div')?.querySelector('[data-int-sync-hint]');
    if (hintEl) {
      hintEl.hidden = sel.value !== '__sync_spacetime__';
    }
  });
  $('integrations-catalog-grid')?.addEventListener('click', (e) => {
    const settings = e.target.closest('[data-cat-open]');
    if (settings) { openIntegrationDrawer(settings.dataset.catOpen); return; }
    const instBtn = e.target.closest('[data-cat-install]');
    if (instBtn) {
      const label = instBtn.textContent;
      instBtn.disabled = true;
      instBtn.textContent = '正在校验…';
      installCatalogPlugin(instBtn.dataset.catInstall).finally(() => {
        instBtn.disabled = false;
        instBtn.textContent = label;
      });
      return;
    }
    const rmBtn = e.target.closest('[data-cat-uninstall]');
    if (rmBtn) { uninstallIntegrationPlugin(rmBtn.dataset.catUninstall); }
  });
  $('hdr-version')?.addEventListener('click', () => switchTab('changelog'));
  $('hdr-version')?.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      switchTab('changelog');
    }
  });
  // 认知与印象页面事件绑定
  $('btn-cog-pet-act')?.addEventListener('click', () => window.DafeiyuPet?.performAct?.(null, { sayLine: true }));
  $('btn-cog-pet-sleep')?.addEventListener('click', () => {
    const label = $('btn-cog-pet-sleep')?.textContent || '';
    if (label.includes('叫醒')) window.DafeiyuPet?.wakeUp?.({ silent: false });
    else window.DafeiyuPet?.enterSleep?.();
  });
  $('btn-cog-refresh-imp')?.addEventListener('click', refreshCognitionImpression);
  $('btn-cog-save-all')?.addEventListener('click', saveCognitionProfile);
  $('btn-cog-tune-reset')?.addEventListener('click', resetCognitionTuningDefaults);
  $('btn-cog-geocode')?.addEventListener('click', geocodeOwnerAddress);
  $('btn-cog-amap-save')?.addEventListener('click', () => saveCognitionMapKey('amap'));
  $('btn-cog-amap-test')?.addEventListener('click', () => testCognitionMapKey('amap'));
  $('btn-cog-amap-clear')?.addEventListener('click', () => clearCognitionMapKey('amap'));
  $('btn-cog-google-save')?.addEventListener('click', () => saveCognitionMapKey('google'));
  $('btn-cog-google-test')?.addEventListener('click', () => testCognitionMapKey('google'));
  $('btn-cog-google-clear')?.addEventListener('click', () => clearCognitionMapKey('google'));
  $('btn-cog-nearby-test')?.addEventListener('click', testCognitionNearby);
  ['cog-tune-clinginess', 'cog-tune-teasing', 'cog-tune-warmth'].forEach((id) => {
    $(id)?.addEventListener('input', updateCognitionSliderLabels);
  });
  ['cog-tune-reply-len', 'cog-tune-sleep-policy', 'cog-tune-life-influence', 'cog-tune-proactive-care'].forEach((id) => {
    $(id)?.addEventListener('change', updateCognitionSliderLabels);
  });
  $('btn-confirm-meeting')?.addEventListener('click', confirmFirstMeeting);
  $('btn-confirm-deployed')?.addEventListener('click', confirmDeployedDate);
  $('sb-scope')?.addEventListener('change', updateSandboxPersistence);
  $('bond-form')?.addEventListener('submit', saveBondSettings);
  $('bond-form')?.addEventListener('input', (event) => {
    if (event.target.id === 'bond-met-input') {
      const input = event.target;
      $('btn-confirm-meeting').textContent = input.value === input.dataset.observed ? '确认并锁定' : '校正并锁定';
      return;
    }
    if (event.target.id === 'bond-deployed-input') {
      const input = event.target;
      if ($('btn-confirm-deployed') && !input.disabled) {
        $('btn-confirm-deployed').textContent = input.value === input.dataset.observed ? '确认并锁定' : '校正并锁定';
      }
      return;
    }
    event.currentTarget.dataset.dirty = 'true';
    $('btn-bond-save').disabled = false;
    updateBondGuide();
  });
  $('btn-life-save-settings')?.addEventListener('click', saveLifeSettings);
  $('life-interact-bar')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-life-act]');
    if (btn) interactWithLife(btn.dataset.lifeAct, btn);
  });
  $('cog-tune-directives')?.addEventListener('input', updateCognitionSliderLabels);
  $('cog-region-cascader')?.addEventListener('change', (e) => {
    const wcSel = e.target.closest('select[data-wc-level]');
    if (wcSel) handleWorldCascaderChange($('cog-region-cascader'), wcSel.dataset.wcLevel || '');
  });
  $('btn-edit-spacetime').addEventListener('click', () => {
    switchTab('guardrails');
    setTimeout(() => {
      $('spacetime-settings-card')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      $('gr-bot-loc')?.focus();
    }, 80);
  });

  // 网页试聊沙箱
  $('btn-sb-pick-img').addEventListener('click', () => $('sb-image').click());
  $('sb-image').addEventListener('change', (e) => setSandboxImage(e.target.files?.[0]));
  $('btn-sb-rm-img').addEventListener('click', () => setSandboxImage(null));
  $('sb-send-btn').addEventListener('click', sendSandbox);
  $('sb-text').addEventListener('input', resizeSandboxTextarea);
  $('sb-text').addEventListener('focus', () => {
    if (window.matchMedia('(max-width: 900px)').matches) {
      setTimeout(() => {
        $('sb-text')?.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }, 180);
    }
  });
  $('sb-text').addEventListener('keydown', (e) => {
    const isTouch = window.matchMedia('(pointer: coarse)').matches;
    if (!isTouch && e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      sendSandbox();
    }
  });
  $('sb-text').addEventListener('paste', (e) => {
    const item = Array.from(e.clipboardData?.items || []).find((i) => i.type.startsWith('image/'));
    if (item) {
      const file = item.getAsFile();
      if (file) setSandboxImage(file);
    }
  });
  $('btn-sb-clear').addEventListener('click', () => {
    $('sb-chat-box').innerHTML = '<div class="empty-state">已清空当前试聊画布</div>';
  });

  // 遮罩与全局快捷键
  $('backdrop').addEventListener('click', () => {
    if ($('confirm-modal').classList.contains('open')) closeConfirm(false);
    else if ($('integration-drawer')?.classList.contains('open')) closeIntegrationDrawer();
    else if ($('sticker-drawer').classList.contains('open')) closeStickerDrawer();
    else setMobileSidebar(false);
  });
  $('btn-confirm-cancel').addEventListener('click', () => closeConfirm(false));
  $('btn-confirm-ok').addEventListener('click', () => closeConfirm(true));

  document.addEventListener('keydown', (e) => {
    if ($('quick-nav').open) return;
    if (e.key === 'Tab') {
      const layer = [$('confirm-modal'), $('model-picker-modal'), $('integration-drawer'), $('sticker-drawer'), $('sidebar')].find((el) => el?.classList.contains('open'));
      if (layer) {
        const controls = [...layer.querySelectorAll('a[href], button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled)')].filter((el) => el.getClientRects().length);
        const first = controls[0], last = controls[controls.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
        if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
      }
    }
    if (e.key === 'Escape') {
      if ($('media-lightbox')?.classList.contains('open')) closeMediaLightbox();
      else if ($('confirm-modal').classList.contains('open')) closeConfirm(false);
      else if ($('model-picker-modal')?.classList.contains('open')) closeModelPicker();
      else if ($('history-modal')?.classList.contains('open')) closeHistoryModal();
      else if ($('integration-drawer')?.classList.contains('open')) closeIntegrationDrawer();
      else if ($('sticker-drawer').classList.contains('open')) closeStickerDrawer();
      else setMobileSidebar(false);
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's' && state.activeTab === 'persona') {
      e.preventDefault();
      savePersona();
    }
  });
}

/* ==================== 插件市场与第三方连接中心 ==================== */
const INT_AUTH_LABEL = {
  none: '零申请免 Key',
  api_key: 'API Key / Token',
  oauth2: '官方 OAuth2',
  qr_cookie: '控制台扫码',
};

const INT_CAT_LABEL = {
  companion: '日常陪伴',
  media: '影音游戏',
  knowledge: '百科知识',
  productivity: '效率待办',
  social: '跨平台社交',
};

const INT_GROUPS = [
  {
    key: 'utility',
    title: '实用与知识库',
    desc: '天气、百科等免绑外部账号的日常信息与知识查询能力',
  },
  {
    key: 'third_party',
    title: '第三方应用',
    desc: '连接 B站、Steam、Spotify、Discord 等外部平台与个人账号',
  },
];

function getIntegrationGroupKey(item) {
  const cat = String(item?.category || '').toLowerCase();
  if (cat === 'media' || cat === 'social') return 'third_party';
  if (cat === 'companion' || cat === 'knowledge' || cat === 'productivity') return 'utility';
  const auth = String(item?.auth_mode || 'none').toLowerCase();
  return auth === 'none' ? 'utility' : 'third_party';
}

function renderGroupedIntegrationSections(items, groupFilter, cardsClass, renderCard) {
  const activeGroups = groupFilter
    ? INT_GROUPS.filter((g) => g.key === groupFilter)
    : INT_GROUPS;
  const sections = [];
  for (const g of activeGroups) {
    const bucket = items.filter((it) => getIntegrationGroupKey(it) === g.key);
    if (!bucket.length) continue;
    sections.push(`
      <section class="int-group-section" data-int-group="${esc(g.key)}">
        <header class="int-group-head">
          <div class="int-group-title-row">
            <h3 class="int-group-title">${esc(g.title)}</h3>
            <span class="int-group-count tabular">${bucket.length}</span>
          </div>
          <p class="int-group-desc">${esc(g.desc)}</p>
        </header>
        <div class="${cardsClass}">
          ${bucket.map(renderCard).join('')}
        </div>
      </section>
    `);
  }
  return sections.join('');
}

function normalizeRegionOption(item) {
  if (item && typeof item === 'object') {
    return { value: String(item.value ?? ''), label: String(item.label ?? item.value ?? '') };
  }
  const s = String(item ?? '');
  return { value: s, label: s };
}

function buildRegionCityOptionsHtml(cities, selectedVal) {
  return (cities || []).map((raw) => {
    const o = normalizeRegionOption(raw);
    const sel = o.value === selectedVal ? ' selected' : '';
    return `<option value="${esc(o.value)}"${sel}>${esc(o.label)}</option>`;
  }).join('');
}

function renderConfigField(sid, f, currentVal, hostLocation) {
  const key = esc(f.key);
  const id = `int-cfg-${sid}-${key}`;
  const valStr = String(currentVal ?? f.default ?? '');
  if (f.type === 'world_cascader') {
    const dataUrl = String(f.data_url || `/api/integrations/${sid}/data/regions`);
    const showSyncHint = valStr === '__sync_spacetime__';
    const locLabel = hostLocation || '未填写（可在「合规与护栏 → 时空自知」设置）';
    return `
      <div class="world-cascader" data-wc-url="${esc(dataUrl)}" data-wc-value="${esc(valStr)}">
        <label class="field-label" for="${id}-country">${esc(f.label)}</label>
        <input id="${id}" type="hidden" data-int-cfg-key="${key}" value="${esc(valStr)}" />
        <div class="world-cascader-grid">
          <select id="${id}-country" class="select" aria-label="选择国家或地区" data-wc-level="country">
            <option value="">加载全球行政区划中…</option>
          </select>
          <select class="select" aria-label="选择省或州" data-wc-level="prov" hidden></select>
          <select class="select" aria-label="选择城市" data-wc-level="city" hidden></select>
          <select class="select" aria-label="选择区或县" data-wc-level="area" hidden></select>
        </div>
        <div class="field-hint" data-int-sync-hint${showSyncHint ? '' : ' hidden'}>当前「时空自知」地点：${esc(locLabel)}</div>
      </div>
    `;
  }
  if (f.type === 'region_select') {
    const regions = Array.isArray(f.regions) ? f.regions : [];
    const refKey = `${sid}:${f.key}`;
    state.intRegionDefs[refKey] = regions;
    let matchedProv = regions[0]?.province || '';
    let foundCity = false;
    for (const r of regions) {
      for (const raw of (r.cities || [])) {
        const o = normalizeRegionOption(raw);
        if (o.value === valStr) {
          matchedProv = r.province;
          foundCity = true;
          break;
        }
      }
      if (foundCity) break;
    }
    const provOptsHtml = regions.map((r) => {
      const p = String(r.province || '');
      return `<option value="${esc(p)}"${p === matchedProv ? ' selected' : ''}>${esc(p)}</option>`;
    }).join('');
    const curRegion = regions.find((r) => r.province === matchedProv) || regions[0] || { cities: [] };
    let cityOptsHtml = buildRegionCityOptionsHtml(curRegion.cities || [], valStr);
    if (valStr && !foundCity) {
      cityOptsHtml = `<option value="${esc(valStr)}" selected>当前：${esc(valStr)}</option>` + cityOptsHtml;
    }
    const showSyncHint = valStr === '__sync_spacetime__';
    const locLabel = hostLocation || '未填写（可在「合规与护栏 → 时空自知」设置）';
    return `
      <div class="region-field-wrap">
        <label class="field-label" for="${id}">${esc(f.label)}</label>
        <div class="region-select-row">
          <select class="select" aria-label="选择省或大区" data-int-region-prov="${esc(refKey)}">${provOptsHtml}</select>
          <select id="${id}" class="select" aria-label="选择城市" data-int-cfg-key="${key}">${cityOptsHtml}</select>
        </div>
        <div class="field-hint" data-int-sync-hint${showSyncHint ? '' : ' hidden'}>当前「时空自知」地点：${esc(locLabel)}</div>
      </div>
    `;
  }
  if (f.type === 'select') {
    const allOpts = [];
    let bodyHtml = '';
    const groups = Array.isArray(f.groups) ? f.groups : null;
    if (groups && groups.length) {
      bodyHtml = groups.map((g) => {
        const opts = (g.options || []).map((o) => {
          const ov = String(o.value ?? '');
          allOpts.push(ov);
          const sel = ov === valStr ? ' selected' : '';
          return `<option value="${esc(ov)}"${sel}>${esc(o.label ?? ov)}</option>`;
        }).join('');
        return `<optgroup label="${esc(g.label || '')}">${opts}</optgroup>`;
      }).join('');
    } else {
      bodyHtml = (f.options || []).map((o) => {
        const ov = String(o.value ?? '');
        allOpts.push(ov);
        const sel = ov === valStr ? ' selected' : '';
        return `<option value="${esc(ov)}"${sel}>${esc(o.label ?? ov)}</option>`;
      }).join('');
    }
    if (valStr && !allOpts.includes(valStr)) {
      bodyHtml = `<option value="${esc(valStr)}" selected>当前：${esc(valStr)}</option>` + bodyHtml;
    }
    const showSyncHint = valStr === '__sync_spacetime__';
    const locLabel = hostLocation || '未填写（可在「合规与护栏 → 时空自知」设置）';
    return `
      <div>
        <label class="field-label" for="${id}">${esc(f.label)}</label>
        <select id="${id}" class="select" data-int-cfg-key="${key}">${bodyHtml}</select>
        <div class="field-hint" data-int-sync-hint${showSyncHint ? '' : ' hidden'}>当前「时空自知」地点：${esc(locLabel)}</div>
      </div>
    `;
  }
  return `
    <div>
      <label class="field-label" for="${id}">${esc(f.label)}</label>
      <input id="${id}" class="input" type="${f.type === 'number' ? 'number' : 'text'}" data-int-cfg-key="${key}" placeholder="${esc(f.placeholder || '')}" value="${esc(valStr)}" />
    </div>
  `;
}

function formatIntegrationSummary(it) {
  if (it.last_error) return { text: `异常：${it.last_error}`, cls: 'is-error' };
  if (it.cached_ambient) return { text: it.cached_ambient, cls: 'is-live' };
  if (it.service_id === 'weather' && it.config?.city) {
    const raw = String(it.config.city).trim();
    if (raw === '__sync_spacetime__') {
      return { text: '当前关注：自动跟随「时空自知」主人地点', cls: 'is-live' };
    }
    return { text: `当前关注：${raw.replace(/^CN\|/, '').replace(/\|/g, '·')}`, cls: '' };
  }
  if (it.service_id === 'spotify') {
    return { text: it.configured ? '已授权 · 可查询播放状态与收听记录' : '待绑定 · 打开接入教程，连接 Spotify 账号', cls: '' };
  }
  if (it.service_id === 'repo_auto_updater') {
    const repo = String(it.config?.repo_url || 'Zuo-yan/dafeiyu-lite').replace(/^https?:\/\/github\.com\//i, '').replace(/\.git$/i, '');
    const br = String(it.config?.branch || 'main');
    const modeMap = { auto: '全自动合并部署', confirm: '预合并待确认', manual: '手动触发' };
    const mTxt = modeMap[String(it.config?.sync_mode || 'auto')] || '全自动合并部署';
    return { text: `绑定 ${repo} (${br}) · ${mTxt}`, cls: it.enabled ? 'is-live' : '' };
  }
  if (it.auth_mode === 'qr_cookie') {
    const hasSecrets = Object.keys(it.secrets_masked || {}).length > 0;
    return {
      text: hasSecrets ? '已绑定账号凭据 · 点「详细设置」管理或测试' : '免登录基础能力可用 · 点「详细设置」扫码绑定账号',
      cls: '',
    };
  }
  return { text: it.description || '', cls: '' };
}

function renderIntegrations(data) {
  state.intRawData = data || null;
  const items = Array.isArray(data?.items) ? data.items : [];
  state.intItems = items;
  const installedCount = data?.installed_count ?? items.length;
  const enabledCount = data?.enabled_count ?? 0;
  state.intHostLocation = String(data?.host_user_location || '');
  if ($('nav-integrations-cnt')) {
    $('nav-integrations-cnt').textContent = installedCount ? `${enabledCount}/${installedCount}` : '0';
  }
  if ($('int-installed-summary')) {
    $('int-installed-summary').textContent = String(installedCount);
  }
  const listEl = $('integrations-list');
  if (listEl) {
    const groupFilter = $('catalog-group')?.value || '';
    if (!items.length) {
      listEl.innerHTML = '<div class="empty-state">还没有安装拓展，前往「发现拓展」挑选。</div>';
    } else {
      const renderInstalledCard = (it) => {
        const sid = esc(it.service_id);
        const ver = esc(it.plugin_version || '1.0.0');
        const regionTag = it.region === 'cn' ? '国内可用' : '海外直连';
        const authTag = INT_AUTH_LABEL[it.auth_mode] || it.auth_mode || '标准';
        const statusCls = it.last_error ? 'warn' : (it.enabled ? 'ok' : '');
        const statusTxt = it.last_error ? '异常' : (it.enabled ? '已启用' : '未启用');
        const summaryInfo = formatIntegrationSummary(it);
        const usage = it.usage || {};
        const totalActive = Number(usage.total_active) || 0;
        const ambientHits = Number(usage.ambient_hits) || 0;
        const usageBadgeHtml = totalActive > 0
          ? `<span class="badge plugin-active tabular" title="主动调用 ${usage.action_calls || 0} 次 · 链接预解析 ${usage.enrich_hits || 0} 次">命中 ${totalActive} 次</span>`
          : (ambientHits > 0
            ? `<span class="badge plugin-ambient tabular" title="静默环境背景注入次数">背景 ${ambientHits} 次</span>`
            : (it.enabled ? '<span class="badge" title="本次运行以来尚未在对话中触发">暂未触发</span>' : ''));
        const updateBtn = it.update_available
          ? `<button type="button" class="btn btn-secondary btn-sm" data-int-install="${sid}">更新</button>`
          : '';
        return `
          <article class="integration-card" data-int-card="${sid}">
            <div class="integration-card-head">
              <div style="min-width:0;">
                <div class="row" style="gap:6px; flex-wrap:wrap;">
                  <strong>${esc(it.display_name)}</strong>
                  <span class="badge tabular">v${ver}</span>
                  <span class="badge ${statusCls}">${statusTxt}</span>
                </div>
                <div class="row" style="gap:6px; flex-wrap:wrap; margin-top:6px;">
                  <span class="badge gemini">${regionTag}</span>
                  <span class="badge">${esc(authTag)}</span>
                  ${usageBadgeHtml}
                </div>
              </div>
              <label class="toggle-switch" title="快捷启用或停用 ${esc(it.display_name)}">
                <input type="checkbox" aria-label="快捷启用 ${esc(it.display_name)}" data-int-quick-toggle="${sid}" ${it.enabled ? 'checked' : ''} />
                <span class="toggle-slider"></span>
              </label>
            </div>
            <div class="int-summary-line ${summaryInfo.cls}">${esc(summaryInfo.text)}</div>
            <div class="int-card-foot">
              <button type="button" class="btn btn-primary btn-sm" data-int-open="${sid}">详细设置</button>
              ${it.setup_guide ? `<button type="button" class="btn btn-secondary btn-sm" data-int-guide="${sid}">接入教程</button>` : ''}
              ${updateBtn}
              <button type="button" class="btn btn-ghost btn-sm" data-int-uninstall="${sid}" style="margin-left:auto;">卸载</button>
            </div>
          </article>
        `;
      };
      const groupedHtml = renderGroupedIntegrationSections(items, groupFilter, 'int-installed-cards', renderInstalledCard);
      listEl.innerHTML = groupedHtml || '<div class="empty-state">当前分类下还没有已安装的拓展，切换「全部分类」或前往「发现拓展」安装。</div>';
    }
  }

  // 若详细设置抽屉正打开，同步更新头部徽章与实时缓存预览（不覆盖未保存输入）
  if (state.activeIntDrawerId) {
    const activeItem = items.find((x) => x.service_id === state.activeIntDrawerId);
    if (!activeItem) {
      closeIntegrationDrawer();
    } else {
      updateIntegrationDrawerMeta(activeItem);
    }
  }

  const np = data?.now_playing || {};
  if ($('int-np-allow-group')) $('int-np-allow-group').checked = !!np.allow_in_group;
  if ($('int-np-badge')) {
    $('int-np-badge').textContent = np.active ? '正在播放' : '未上报';
    $('int-np-badge').className = `badge ${np.active ? 'ok' : ''}`;
  }
  if ($('int-np-status')) {
    if (np.active && np.title) {
      const appPart = np.source_app ? `（${np.source_app}）` : '';
      const songPart = np.artist ? `${np.artist}《${np.title}》` : `《${np.title}》`;
      $('int-np-status').textContent = `当前感知到主人正在播放${appPart}：${songPart}`;
    } else {
      $('int-np-status').textContent = '当前暂无实时播放上报（接入本机小助手后自动实时展示）';
    }
  }
}

function formatIntegrationUsageText(usage) {
  const u = usage || {};
  const act = Number(u.action_calls) || 0;
  const enr = Number(u.enrich_hits) || 0;
  const amb = Number(u.ambient_hits) || 0;
  let line = `运行期统计：主动调用 ${act} 次 · 链接预解析 ${enr} 次 · 背景注入 ${amb} 次`;
  if (u.last_used_at) {
    const dt = new Date(Number(u.last_used_at) * 1000);
    const tStr = Number.isNaN(dt.getTime()) ? '' : dt.toLocaleTimeString('zh-CN', { hour12: false });
    const lbl = u.last_used_label || u.last_used_kind || '调用';
    const stTag = u.last_used_ok === false ? '（未执行）' : '';
    if (tStr) line += ` · 最近：${tStr} · ${lbl}${stTag}`;
  }
  return line;
}

function updateIntegrationDrawerMeta(it) {
  const verEl = $('int-drawer-ver');
  const stEl = $('int-drawer-status');
  if ($('int-drawer-title')) $('int-drawer-title').textContent = it.display_name || it.service_id;
  if (verEl) verEl.textContent = `v${it.plugin_version || '1.0.0'}`;
  if (stEl) {
    stEl.textContent = it.last_error ? '异常' : (it.enabled ? '已启用' : '未启用');
    stEl.className = `badge ${it.last_error ? 'warn' : (it.enabled ? 'ok' : '')}`;
  }
  const cacheEl = $('int-drawer-cache-preview');
  if (cacheEl) {
    cacheEl.textContent = it.cached_ambient || (it.last_error ? `最近错误：${it.last_error}` : '保存并启用后将自动刷新缓存（也可点左下角「测试连通」立即查看）');
  }
  const usageEl = $('int-drawer-usage');
  if (usageEl) {
    usageEl.textContent = formatIntegrationUsageText(it.usage);
  }
}

function copyIntegrationGuideText(text) {
  const val = String(text || '').trim();
  if (!val) return;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    navigator.clipboard.writeText(val).then(
      () => showToast('已复制到剪贴板', 'ok'),
      () => fallbackCopyGuideText(val)
    );
    return;
  }
  fallbackCopyGuideText(val);
}

function fallbackCopyGuideText(val) {
  try {
    const ta = document.createElement('textarea');
    ta.value = val;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    document.body.appendChild(ta);
    ta.select();
    let copied;
    try { copied = document.execCommand('copy'); } finally { ta.remove(); }
    if (!copied) throw new Error('复制未获允许');
    showToast('已复制到剪贴板', 'ok');
  } catch {
    showToast(`请手动复制：${val}`, 'err');
  }
}

function switchIntegrationDrawerTab(tab, focusInput = false) {
  const body = $('int-drawer-body');
  if (!body) return;
  const target = tab === 'guide' ? 'guide' : 'config';
  const cfgPanel = body.querySelector('[data-int-tab-panel="config"]');
  const guidePanel = body.querySelector('[data-int-tab-panel="guide"]');
  if (target === 'guide' && !guidePanel) return;
  state.activeIntDrawerTab = target;
  body.querySelectorAll('[data-int-tab-btn]').forEach((btn) => {
    const active = btn.dataset.intTabBtn === target;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  if (cfgPanel) cfgPanel.hidden = target !== 'config';
  if (guidePanel) guidePanel.hidden = target !== 'guide';
  if (focusInput && target === 'config' && cfgPanel) {
    body.scrollTo({ top: 0, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
    const targetEl = cfgPanel.querySelector('[data-int-qr-start]') || cfgPanel.querySelector('input[data-int-sec-key], input[data-int-cfg-key="client_id"]');
    if (targetEl) setTimeout(() => targetEl.focus(), 80);
  } else if (focusInput && target === 'guide') {
    body.scrollTo({ top: 0, behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
  }
}

function renderIntegrationSetupGuide(it) {
  const guide = it?.setup_guide;
  if (!guide || typeof guide !== 'object') return '';
  const modes = Array.isArray(guide.modes) ? guide.modes : [];
  const quickLinks = Array.isArray(guide.quick_links) ? guide.quick_links : [];
  const steps = Array.isArray(guide.steps) ? guide.steps : [];
  const faq = Array.isArray(guide.faq) ? guide.faq : [];
  const examples = Array.isArray(guide.examples) ? guide.examples : [];
  if (!modes.length && !quickLinks.length && !steps.length && !faq.length && !examples.length && !guide.summary) {
    return '';
  }

  const modesHtml = modes.map((m, idx) => `
    <div class="int-guide-mode-card ${idx === 1 ? 'is-bound' : ''}">
      <div class="row" style="gap:6px; align-items:center; flex-wrap:wrap;">
        <span class="badge ${idx === 1 ? 'gemini' : 'ok'}">${esc(m.badge || '')}</span>
        <strong class="int-guide-mode-title">${esc(m.title || '')}</strong>
      </div>
      <ul class="int-guide-mode-list">
        ${(Array.isArray(m.items) ? m.items : []).map((x) => `<li>${esc(x)}</li>`).join('')}
      </ul>
    </div>
  `).join('');

  const linksHtml = quickLinks.map((lk) => {
    const rawUrl = String(lk.url || '').trim();
    if (!rawUrl.startsWith('https://')) return '';
    return `
      <a class="int-quick-link-card" href="${esc(rawUrl)}" target="_blank" rel="noopener noreferrer">
        <div class="int-quick-link-top">
          <span class="int-quick-link-label">${esc(lk.label || '官方页面')}</span>
          <span class="int-quick-link-arrow">↗</span>
        </div>
        ${lk.desc ? `<div class="int-quick-link-desc">${esc(lk.desc)}</div>` : ''}
      </a>
    `;
  }).join('');

  const stepsHtml = steps.map((s, idx) => {
    const rawUrl = String(s.link_url || '').trim();
    const safeUrl = rawUrl.startsWith('https://') ? rawUrl : '';
    const linkHtml = safeUrl
      ? `<a class="int-guide-link" href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${esc(s.link_label || '前往官方页面 ↗')}</a>`
      : '';
    const copyHtml = s.copy_text
      ? `<button type="button" class="btn btn-secondary btn-sm int-guide-copy-btn" data-int-copy="${esc(s.copy_text)}">${esc(s.copy_label || '复制')}</button>`
      : '';
    return `
      <li class="int-guide-step">
        <span class="int-guide-num">${idx + 1}</span>
        <div class="int-guide-step-content">
          <div class="int-guide-step-title">${esc(s.title || `第 ${idx + 1} 步`)}</div>
          ${s.detail ? `<div class="int-guide-step-detail">${esc(s.detail)}</div>` : ''}
          ${(linkHtml || copyHtml) ? `<div class="int-guide-step-actions">${linkHtml}${copyHtml}</div>` : ''}
        </div>
      </li>
    `;
  }).join('');

  const faqHtml = faq.map((item) => `
    <details class="int-faq-item">
      <summary class="int-faq-q">${esc(item.q || '')}</summary>
      <div class="int-faq-a">${esc(item.a || '')}</div>
    </details>
  `).join('');

  const examplesHtml = examples.map((ex) => `
    <div class="int-example-item">
      <span class="int-example-text">「${esc(ex)}」</span>
      <button type="button" class="btn btn-ghost btn-sm int-guide-copy-btn" data-int-copy="${esc(ex)}">复制</button>
    </div>
  `).join('');

  const ctaLabel = it.auth_mode === 'qr_cookie'
    ? '我已准备好，切回配置页扫码绑定 →'
    : '我已准备好，切回配置页填写并保存 →';

  return `
    <div class="int-guide-panel">
      <div class="int-guide-hero">
        <div class="int-guide-hero-title">${esc(guide.title || `${it.display_name} 接入教程与直达`)}</div>
        ${guide.summary ? `<div class="int-guide-intro">${esc(guide.summary)}</div>` : ''}
      </div>

      ${modesHtml ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">能力对比：免绑 vs 绑定后</h4>
          <div class="int-guide-modes">${modesHtml}</div>
        </div>
      ` : ''}

      ${linksHtml ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">官方快捷直达</h4>
          <div class="int-quick-links">${linksHtml}</div>
        </div>
      ` : ''}

      ${stepsHtml ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">手把手分步教程</h4>
          <ol class="int-guide-steps">${stepsHtml}</ol>
        </div>
      ` : ''}

      ${faqHtml ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">常见问题与排障</h4>
          <div class="int-faq-list">${faqHtml}</div>
        </div>
      ` : ''}

      ${examplesHtml ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">绑定后可以直接这样问大肥鱼</h4>
          <div class="int-example-list">${examplesHtml}</div>
        </div>
      ` : ''}

      ${guide.tip ? `<div class="int-guide-tip">${esc(guide.tip)}</div>` : ''}

      <button type="button" class="btn btn-primary" style="width:100%;" data-int-switch-tab="config">${esc(ctaLabel)}</button>
    </div>
  `;
}

function renderIntegrationDrawer(it) {
  const body = $('int-drawer-body');
  if (!body || !it) return;
  const sid = esc(it.service_id);
  updateIntegrationDrawerMeta(it);

  const cfgInputs = (it.config_schema || []).map((f) =>
    renderConfigField(sid, f, it.config?.[f.key], state.intHostLocation)
  ).join('');
  const secInputs = (it.secret_fields || []).map((f) => {
    const masked = it.secrets_masked?.[f.key] || '';
    return `
      <div>
        <label class="field-label" for="int-sec-${sid}-${esc(f.key)}">${esc(f.label)}${masked ? `（已保存：${esc(masked)}）` : ''}</label>
        <input id="int-sec-${sid}-${esc(f.key)}" class="input tabular" type="password" autocomplete="off" spellcheck="false" data-int-sec-key="${esc(f.key)}" placeholder="${esc(f.placeholder || '留空保存不覆盖已有密钥')}" />
      </div>
    `;
  }).join('');
  const hasSecrets = Object.keys(it.secrets_masked || {}).length > 0;
  const isQrAuth = it.auth_mode === 'qr_cookie';
  const guideHtml = renderIntegrationSetupGuide(it);
  const hasGuide = Boolean(guideHtml);
  const activeTab = (hasGuide && state.activeIntDrawerTab === 'guide') ? 'guide' : 'config';
  state.activeIntDrawerTab = activeTab;

  const actsHtml = (it.actions || []).map((a) => {
    const pLabel = a.permission === 'owner_write' ? '主人写' : (a.permission === 'personal_read' ? '个人读' : '公共查');
    const pCls = a.permission === 'owner_write' ? 'warn' : (a.permission === 'personal_read' ? 'gemini' : 'ok');
    return `<span class="badge ${pCls}" title="${esc(a.description)}">${esc(a.name)} · ${pLabel}</span>`;
  }).join('');
  const cacheLine = it.cached_ambient || (it.last_error ? `最近错误：${it.last_error}` : '保存并启用后将自动刷新缓存（也可点左下角「测试连通」立即查看）');
  const isSpotify = it.service_id === 'spotify' && it.auth_mode === 'oauth2';
  const isSelfUpdater = it.service_id === 'repo_auto_updater';
  const showAuthSection = isSpotify || isQrAuth || (it.secret_fields || []).length > 0;

  body.innerHTML = `
    ${hasGuide ? `
      <div class="int-drawer-tabs" role="tablist" aria-label="${esc(it.display_name)} 设置与教程">
        <button type="button" class="int-drawer-tab ${activeTab === 'config' ? 'active' : ''}" role="tab" aria-selected="${activeTab === 'config' ? 'true' : 'false'}" data-int-tab-btn="config" data-int-switch-tab="config">配置与状态</button>
        <button type="button" class="int-drawer-tab ${activeTab === 'guide' ? 'active' : ''}" role="tab" aria-selected="${activeTab === 'guide' ? 'true' : 'false'}" data-int-tab-btn="guide" data-int-switch-tab="guide">接入教程与直达</button>
      </div>
    ` : ''}

    <div data-int-tab-panel="config" ${activeTab === 'config' ? '' : 'hidden'} style="display:flex; flex-direction:column; gap:12px;">
      <div class="int-drawer-section">
        <div class="row-between" style="gap:10px;">
          <h4 class="int-drawer-section-title">基础状态与隐私</h4>
          <label class="toggle-switch" title="启用或停用 ${esc(it.display_name)}">
            <input id="int-enabled-${sid}" type="checkbox" ${it.enabled ? 'checked' : ''} />
            <span class="toggle-slider"></span>
          </label>
        </div>
        <div class="integration-desc" style="margin-top:0;">${esc(it.description)}</div>
        ${it.is_personal_ambient ? `
          <label class="mem-pin-check" style="align-self:flex-start;">
            <input id="int-group-${sid}" type="checkbox" ${it.allow_in_group ? 'checked' : ''} />
            <span>${isSpotify ? '允许群聊查看播放状态、收听历史和常听歌曲' : '允许群聊感知状态（关闭时仅主人私聊可见）'}</span>
          </label>
        ` : ''}
      </div>

      ${isSelfUpdater ? `
        <div id="int-self-updater-panel" class="int-drawer-section updater-panel">
          <div class="empty-state">正在读取 GitHub 自动同步引擎状态…</div>
        </div>
      ` : ''}

      ${cfgInputs ? `
        <div class="int-drawer-section">
          <h4 class="int-drawer-section-title">参数配置</h4>
          <div class="integration-form-body">${cfgInputs}</div>
        </div>
      ` : ''}

      ${showAuthSection ? `
        <div class="int-drawer-section">
          <div class="row-between" style="gap:8px; flex-wrap:wrap;">
            <div class="row" style="gap:8px; align-items:center;">
              <h4 class="int-drawer-section-title">账号授权与凭据</h4>
              ${!isQrAuth ? `<span class="badge ${hasSecrets ? 'ok' : ''}">${hasSecrets ? '已保存' : '未录入'}</span>` : ''}
            </div>
            <div class="row" style="gap:6px;">
              ${isQrAuth ? `<button type="button" class="btn btn-secondary btn-sm" data-int-qr-start="${sid}">扫码登录</button>` : ''}
              ${hasSecrets ? `<button type="button" class="btn btn-danger btn-sm" data-int-clear="${sid}">清除凭据</button>` : ''}
            </div>
          </div>
          ${(!hasSecrets && hasGuide) ? `
            <div class="int-auth-guide-banner">
              <span>${isQrAuth ? '第一次绑定？扫码流程、备用 Cookie 提取与安全管理入口都在这里：' : '不知道去哪领 Key 或找 ID？已备好官方直达链接与手把手教程：'}</span>
              <button type="button" class="btn btn-secondary btn-sm" data-int-switch-tab="guide">查看完整接入教程 →</button>
            </div>
          ` : ''}
          ${isSpotify ? `
            <div class="spotify-connect">
              <p>先保存 Client ID，再生成授权链接。无需输入 Spotify 密码或 Client Secret。</p>
              <button type="button" class="btn btn-secondary" data-spotify-auth="start">生成 Spotify 授权链接</button>
              <div id="spotify-auth-panel" hidden>
                <a id="spotify-authorize" class="btn btn-primary" target="_blank" rel="noopener noreferrer">前往 Spotify 授权 ↗</a>
                <label for="spotify-callback">同意后，本机回调页可能显示无法连接。请在 5 分钟内复制地址栏完整网址并粘贴到这里，勿分享给他人。</label>
                <input class="input" id="spotify-callback" autocomplete="off" spellcheck="false" type="password" placeholder="http://127.0.0.1:43819/callback?…" />
                <button type="button" class="btn btn-primary" data-spotify-auth="finish">完成绑定</button>
              </div>
            </div>` : ''}
          ${isQrAuth ? `<div id="int-qr-box-${sid}" class="int-qr-box" hidden></div>` : ''}
          ${secInputs ? (isQrAuth ? `
            <details class="advanced-fold">
              <summary class="advanced-fold-summary">
                <span>手动录入凭据 / 查看脱敏状态</span>
                <span class="badge ${hasSecrets ? 'ok' : ''}">${hasSecrets ? '已保存' : '未录入'}</span>
              </summary>
              <div class="advanced-fold-body" style="display:flex; flex-direction:column; gap:10px;">
                ${secInputs}
              </div>
            </details>
          ` : `
            <div class="integration-form-body">${secInputs}</div>
          `) : ''}
        </div>
      ` : ''}

      <div class="int-drawer-section">
        <h4 class="int-drawer-section-title">实时状态与开放能力</h4>
        <div id="int-drawer-usage" class="int-usage-box tabular">${esc(formatIntegrationUsageText(it.usage))}</div>
        <div id="int-drawer-cache-preview" class="int-cache-preview">${esc(cacheLine)}</div>
        ${actsHtml ? `<div class="row" style="gap:6px; flex-wrap:wrap;">${actsHtml}</div>` : ''}
        <div id="int-test-result-${sid}" class="cred-test-result" hidden></div>
      </div>
    </div>

    ${hasGuide ? `
      <div data-int-tab-panel="guide" ${activeTab === 'guide' ? '' : 'hidden'}>
        ${guideHtml}
      </div>
    ` : ''}
  `;
  hydrateWorldCascaders();
  if (isSelfUpdater) {
    loadSelfUpdaterPanel();
  } else {
    stopSelfUpdaterPoll();
  }
}

function openIntegrationDrawer(serviceId, initialTab = 'config') {
  const it = (state.intItems || []).find((x) => x.service_id === serviceId);
  if (!it) return;
  stopAllQrPolls();
  state.integrationOpener = document.activeElement;
  $('int-drawer-body').scrollTop = 0;
  state.activeIntDrawerId = serviceId;
  state.activeIntDrawerTab = (initialTab === 'guide' && it.setup_guide) ? 'guide' : 'config';
  renderIntegrationDrawer(it);
  const drawer = $('integration-drawer');
  if (drawer) {
    drawer.inert = false;
    drawer.setAttribute('aria-hidden', 'false');
    drawer.classList.add('open');
  }
  $('backdrop')?.classList.add('open');
  setTimeout(() => $('btn-close-int-drawer')?.focus(), 50);
}

function closeIntegrationDrawer() {
  stopAllQrPolls();
  stopSelfUpdaterPoll();
  const sid = state.activeIntDrawerId;
  state.activeIntDrawerId = null;
  const opener = state.integrationOpener;
  state.integrationOpener = null;
  if (sid) (opener?.isConnected && opener !== document.body ? opener :
    document.querySelector(`[data-int-open="${CSS.escape(sid)}"]`))?.focus();
  const drawer = $('integration-drawer');
  if (drawer) {
    drawer.classList.remove('open');
    drawer.setAttribute('aria-hidden', 'true');
    drawer.inert = true;
  }
  if (
    !$('sticker-drawer')?.classList.contains('open')
    && !$('confirm-modal')?.classList.contains('open')
    && !$('sidebar')?.classList.contains('open')
  ) {
    $('backdrop')?.classList.remove('open');
  }
}

async function quickToggleIntegration(serviceId, enabled) {
  try {
    const res = await api(`/api/integrations/${encodeURIComponent(serviceId)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ config: { enabled: !!enabled } }),
    });
    if (res.summary) renderIntegrations(res.summary);
    showToast(`${enabled ? '已启用' : '已停用'}「${res.item?.display_name || serviceId}」`, 'ok');
  } catch (e) {
    showToast(`切换失败：${e.message}`, 'err');
    await loadIntegrations();
  }
}

function parseWcValue(raw, data) {
  const s = String(raw || '').trim();
  const cnPca = data?.cn_pca || {};
  if (!s || s === '__sync_spacetime__') {
    return { country: s === '__sync_spacetime__' ? '__sync_spacetime__' : 'CN', prov: '北京市', city: '市辖区', area: '' };
  }
  if (s.includes('|')) {
    const parts = s.split('|').map((p) => p.trim());
    const cc = (parts[0] || '').toUpperCase();
    if (cc === 'CN') {
      const prov = parts[1] || '';
      let city = parts[2] || '';
      let area = parts[3] || '';
      const citiesMap = cnPca[prov] || {};
      if (city && !citiesMap[city] && citiesMap['市辖区'] && (citiesMap['市辖区'] || []).includes(city)) {
        area = city;
        city = '市辖区';
      }
      return { country: 'CN', prov, city, area };
    }
    return { country: cc, prov: parts[1] || '', city: '', area: '' };
  }
  // 兼容旧纯文本值（如 "常州"、"北京"、"杭州"）
  for (const [prov, citiesMap] of Object.entries(cnPca)) {
    const bareProv = prov.replace(/(省|市|特别行政区|自治区)$/, '');
    if (s === prov || s === bareProv) {
      const keys = Object.keys(citiesMap || {});
      return { country: 'CN', prov, city: keys.includes('市辖区') ? '市辖区' : (keys[0] || ''), area: '' };
    }
    for (const [city, areas] of Object.entries(citiesMap || {})) {
      const bareCity = city.replace(/(市|盟|州|地区)$/, '');
      if (s === city || s === bareCity) {
        return { country: 'CN', prov, city, area: '' };
      }
      for (const a of (areas || [])) {
        if (s === a) return { country: 'CN', prov, city, area: a };
      }
    }
  }
  return { country: 'CN', prov: '北京市', city: '市辖区', area: '', legacyLabel: s };
}

function fillSelectOptions(sel, items, selected) {
  sel.innerHTML = items.map((it) => {
    const v = String(it.value ?? '');
    const l = String(it.label ?? v);
    return `<option value="${esc(v)}"${v === selected ? ' selected' : ''}>${esc(l)}</option>`;
  }).join('');
}

function applyWorldCascaderUI(wrap, data, selState) {
  const cSel = wrap.querySelector('[data-wc-level="country"]');
  const pSel = wrap.querySelector('[data-wc-level="prov"]');
  const mSel = wrap.querySelector('[data-wc-level="city"]');
  const aSel = wrap.querySelector('[data-wc-level="area"]');
  const hiddenInp = wrap.querySelector('input[data-int-cfg-key]');
  const syncHint = wrap.querySelector('[data-int-sync-hint]');
  if (!cSel || !pSel || !mSel || !aSel || !hiddenInp) return;

  const rawCountries = Array.isArray(data?.countries) ? data.countries : [];
  const excludeSync = wrap.dataset.wcExcludeSync === 'true';
  const countries = excludeSync ? rawCountries.filter((c) => c.c !== '__sync_spacetime__') : rawCountries;
  const cnPca = data?.cn_pca || {};
  let country = selState.country || 'CN';
  if (excludeSync && country === '__sync_spacetime__') country = 'CN';
  fillSelectOptions(
    cSel,
    countries.map((c) => ({ value: c.c, label: c.n })),
    country,
  );
  if (syncHint) syncHint.hidden = country !== '__sync_spacetime__';

  if (country === '__sync_spacetime__') {
    pSel.hidden = true;
    mSel.hidden = true;
    aSel.hidden = true;
    hiddenInp.value = '__sync_spacetime__';
    wrap.dataset.wcValue = hiddenInp.value;
    return;
  }

  if (country === 'CN') {
    const provNames = Object.keys(cnPca);
    const prov = provNames.includes(selState.prov) ? selState.prov : (provNames[0] || '');
    fillSelectOptions(pSel, provNames.map((p) => ({ value: p, label: p })), prov);
    pSel.hidden = false;

    const citiesMap = cnPca[prov] || {};
    const cityKeys = Object.keys(citiesMap);
    const isDirectMunicipality = cityKeys.length === 1 && cityKeys[0] === '市辖区';
    if (isDirectMunicipality) {
      mSel.hidden = true;
      const areas = citiesMap['市辖区'] || [];
      const area = areas.includes(selState.area) ? selState.area : '';
      fillSelectOptions(
        aSel,
        [{ value: '', label: '全市（默认）' }, ...areas.map((a) => ({ value: a, label: a }))],
        area,
      );
      aSel.hidden = !areas.length;
      hiddenInp.value = area ? `CN|${prov}|${area}` : `CN|${prov}`;
    } else {
      const city = cityKeys.includes(selState.city) ? selState.city : (cityKeys[0] || '');
      fillSelectOptions(mSel, cityKeys.map((c) => ({ value: c, label: c })), city);
      mSel.hidden = !cityKeys.length;
      const areas = citiesMap[city] || [];
      const area = areas.includes(selState.area) ? selState.area : '';
      if (areas.length) {
        fillSelectOptions(
          aSel,
          [{ value: '', label: '全市（默认）' }, ...areas.map((a) => ({ value: a, label: a }))],
          area,
        );
        aSel.hidden = false;
      } else {
        aSel.hidden = true;
      }
      hiddenInp.value = area ? `CN|${prov}|${city}|${area}` : `CN|${prov}|${city}`;
    }
    wrap.dataset.wcValue = hiddenInp.value;
    return;
  }

  // 其他国家：展示州/省（若该国有）
  const cObj = countries.find((c) => c.c === country);
  const states = Array.isArray(cObj?.s) ? cObj.s : [];
  mSel.hidden = true;
  aSel.hidden = true;
  if (states.length) {
    const stateNames = states.map((s) => String(s[0] || '')).filter(Boolean);
    const prov = stateNames.includes(selState.prov) ? selState.prov : stateNames[0];
    fillSelectOptions(pSel, stateNames.map((n) => ({ value: n, label: n })), prov);
    pSel.hidden = false;
    hiddenInp.value = `${country}|${prov}`;
  } else {
    pSel.hidden = true;
    hiddenInp.value = country;
  }
  wrap.dataset.wcValue = hiddenInp.value;
}

function handleWorldCascaderChange(wrap, level) {
  const url = wrap.dataset.wcUrl || '';
  const data = state.cascaderCache?.[url];
  if (!data) return;
  const cSel = wrap.querySelector('[data-wc-level="country"]');
  const pSel = wrap.querySelector('[data-wc-level="prov"]');
  const mSel = wrap.querySelector('[data-wc-level="city"]');
  const aSel = wrap.querySelector('[data-wc-level="area"]');
  const next = {
    country: cSel?.value || 'CN',
    prov: level === 'country' ? '' : (pSel?.value || ''),
    city: (level === 'country' || level === 'prov') ? '' : (mSel?.value || ''),
    area: (level === 'area') ? (aSel?.value || '') : '',
  };
  applyWorldCascaderUI(wrap, data, next);
}

async function hydrateWorldCascaders() {
  const wraps = [...document.querySelectorAll('.world-cascader')];
  for (const wrap of wraps) {
    const url = wrap.dataset.wcUrl || '';
    if (!url) continue;
    try {
      if (!state.cascaderCache[url]) {
        state.cascaderCache[url] = await api(url);
      }
      const data = state.cascaderCache[url];
      const parsed = parseWcValue(wrap.dataset.wcValue || '', data);
      applyWorldCascaderUI(wrap, data, parsed);
    } catch (e) {
      const cSel = wrap.querySelector('[data-wc-level="country"]');
      if (cSel) cSel.innerHTML = `<option value="">加载地区数据失败：${esc(e.message)}</option>`;
    }
  }
}

function catalogIcon(id) {
  const paths = {
    weather: 'M7 19a4 4 0 1 1 1-8 6 6 0 0 1 11 3 3 3 0 0 1-1 6H7 M4 8a4 4 0 0 1 7-4',
    steam: 'M2 13l6 3 5-7a4.5 4.5 0 1 1 4 4l-5 5a3 3 0 1 1-4-4l3 2 M16 8a1.5 1.5 0 1 0 3 0 1.5 1.5 0 1 0-3 0',
    wiki_moegirl: 'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
    bilibili: 'M7 3l4 4m6-4-4 4M5 7h14q3 0 3 3v8q0 3-3 3H5q-3 0-3-3v-8q0-3 3-3M8 12v3m8-3v3',
    spotify: 'M3 10v4m4-8v12m5-15v18m5-14v10m4-7v4',
    repo_auto_updater: 'M6 3v12m0 0a3 3 0 1 0 3 3 3 3 0 0 0-3-3m12-9a3 3 0 1 0-3-3 3 3 0 0 0 3 3m0 0v3a4 4 0 0 1-4 4H9',
  };
  return `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[id] || 'M4 4h16v13H9l-5 4Z'}"/></svg>`;
}

const pluginNotes = {
  spotify: '看看正在听的歌和近期排行，切歌、收藏，或加入你喜欢的歌单。',
  steam: '随手查游戏折扣、在线人数和成就，连接账号后还能分享正在玩的游戏。',
  bilibili: '分享视频链接就能看懂内容，扫码后还可查询历史、点赞和加入稍后再看。',
  weather: '同步两地的天气与空气质量，出门前提醒带伞，也能查全球城市。',
  wiki_moegirl: '从动漫角色到日常冷知识，一次查询萌娘百科和维基百科。',
  repo_auto_updater: '绑定 GitHub 开源仓库，发现新功能自动三路合并、模型解冲突、跑通门禁测试并热部署重启。',
};

let selfUpdaterPollTimer = null;

function stopSelfUpdaterPoll() {
  if (selfUpdaterPollTimer) {
    clearTimeout(selfUpdaterPollTimer);
    selfUpdaterPollTimer = null;
  }
}

function formatUpdaterTs(ts) {
  const n = Number(ts || 0);
  if (!n) return '暂无';
  const d = new Date(n * 1000);
  if (Number.isNaN(d.getTime())) return '暂无';
  return d.toLocaleString('zh-CN', { hour12: false, month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function renderSelfUpdaterPanel(snap) {
  const panel = $('int-self-updater-panel');
  if (!panel) return;
  if (!snap || typeof snap !== 'object') {
    panel.innerHTML = '<div class="empty-state">暂未获取到自更新引擎状态</div>';
    return;
  }
  const st = String(snap.status || 'idle');
  const running = Boolean(snap.running || st === 'restarting');
  const behind = Number(snap.behind_count || 0);
  const statusMap = {
    idle: ['待检查', ''],
    checking: ['检查中…', 'gemini'],
    up_to_date: ['已是最新', 'ok'],
    update_available: [`有 ${behind} 条新提交`, 'warn'],
    running: ['自动合并中…', 'gemini'],
    ready_to_deploy: ['已预合并待部署', 'gemini'],
    restarting: ['看门狗重启自检中…', 'gemini'],
    deployed: ['已同步上线', 'ok'],
    deployed_need_restart: ['已同步待重启', 'warn'],
    rolled_back: ['已自动回滚', 'warn'],
    error: ['执行异常', 'warn'],
    restart_failed: ['重启失败', 'warn'],
    rollback_failed: ['回滚异常', 'warn'],
  };
  const [stLabel, stCls] = statusMap[st] || [st, ''];
  const repoLabel = snap.configured_repo_slug || snap.repo_slug || snap.configured_repo_url || snap.repo_url || 'Zuo-yan/dafeiyu-lite';
  const branchLabel = snap.configured_branch || snap.branch || 'main';
  const localVer = snap.local_version || '--';
  const remoteVer = snap.remote_version || '';
  const remoteSha = (snap.last_remote_sha || '').slice(0, 8);
  const deployBtnLabel = snap.ready_to_deploy ? '确认并部署已验收版本' : '立即合并并部署';

  const pending = Array.isArray(snap.pending_commits) ? snap.pending_commits : [];
  const pendingHtml = pending.length ? `
    <div class="updater-subblock">
      <div class="updater-subhead">待合入上游提交（${behind || pending.length} 条）</div>
      <ul class="updater-commits-list">
        ${pending.slice(0, 6).map((c) => `
          <li>
            <code class="updater-sha">${esc(c.short_sha || '')}</code>
            <span class="updater-commit-msg">${esc(c.subject || '')}</span>
          </li>
        `).join('')}
      </ul>
    </div>
  ` : '';

  const checks = Array.isArray(snap.last_verify_report?.checks) ? snap.last_verify_report.checks : [];
  const verifyHtml = checks.length ? `
    <div class="updater-verify-chips">
      ${checks.map((c) => `<span class="badge ${c.ok ? 'ok' : 'warn'}" title="${esc(c.detail || '')}">${c.ok ? '✓' : '✕'} ${esc(c.name || '')}</span>`).join('')}
    </div>
  ` : '';

  const aiFiles = Array.isArray(snap.last_ai_resolved_files) ? snap.last_ai_resolved_files : [];
  const aiNoteHtml = aiFiles.length ? `
    <div class="updater-ai-note">最近由模型${snap.last_ai_model ? `（${esc(snap.last_ai_model)}）` : ''}智能融合 ${aiFiles.length} 个冲突文件：${esc(aiFiles.join('、'))}</div>
  ` : '';

  const backups = Array.isArray(snap.backups) ? snap.backups : [];
  const backupsHtml = backups.length ? `
    <div class="updater-subblock">
      <div class="updater-subhead">可回滚代码快照（自动保留最近 2 份，绝不触碰记忆与表情包）</div>
      <div class="updater-backups-list">
        ${backups.map((b) => `
          <div class="updater-backup-row">
            <div class="updater-backup-meta">
              <strong class="tabular">${esc(b.name)}</strong>
              <span class="muted tabular">${esc(String(b.size_kb))} KiB · ${esc(formatUpdaterTs(b.created_at))}</span>
            </div>
            <button type="button" class="btn btn-secondary btn-sm" data-updater-rollback="${esc(b.name)}" ${running ? 'disabled' : ''}>回滚此版</button>
          </div>
        `).join('')}
      </div>
    </div>
  ` : '';

  const hist = Array.isArray(snap.history) ? snap.history : [];
  const histHtml = hist.length ? `
    <details class="advanced-fold">
      <summary class="advanced-fold-summary">
        <span>最近更新与合并记录</span>
        <span class="badge tabular">${hist.length} 条</span>
      </summary>
      <div class="advanced-fold-body updater-history-list">
        ${hist.slice(0, 8).map((h) => `
          <div class="updater-history-item">
            <div class="row-between" style="gap:6px; flex-wrap:wrap;">
              <span class="badge ${h.ok ? 'ok' : 'warn'}">${h.ok ? '成功' : '失败'} · ${esc(h.action || 'sync')}</span>
              <span class="muted tabular">${esc(formatUpdaterTs(h.ts))}</span>
            </div>
            <div class="updater-history-desc">${esc(h.summary || h.error || `${h.from_version || ''} -> ${h.to_version || ''}`)}</div>
          </div>
        `).join('')}
      </div>
    </details>
  ` : '';

  panel.innerHTML = `
    <div class="row-between" style="gap:8px; flex-wrap:wrap;">
      <h4 class="int-drawer-section-title">GitHub 自动同步控制台</h4>
      <span class="badge ${stCls}">${esc(stLabel)}</span>
    </div>
    <div class="updater-status-grid tabular">
      <div class="updater-kv"><span>绑定仓库</span><strong>${esc(repoLabel)} (${esc(branchLabel)})</strong></div>
      <div class="updater-kv"><span>版本对照</span><strong>v${esc(localVer)}${remoteVer ? ` → v${esc(remoteVer)}` : ''}${remoteSha ? ` (${esc(remoteSha)})` : ''}</strong></div>
      <div class="updater-kv"><span>上次检查</span><strong>${esc(formatUpdaterTs(snap.last_checked_at))}</strong></div>
      <div class="updater-kv"><span>环境依赖</span><strong>${snap.git_available ? 'git 正常' : '缺少 git'} · ${snap.node_available ? 'node 正常' : '无 node'}</strong></div>
    </div>
    <div class="updater-stage-bar ${running ? 'is-running' : (snap.last_error ? 'is-error' : '')}">
      <span>${esc(snap.stage_message || '已就绪，点击下方按钮立即检查或开启定时巡检')}</span>
    </div>
    ${snap.last_run_summary ? `<div class="updater-summary-line">最近更新摘要：${esc(snap.last_run_summary)}</div>` : ''}
    ${aiNoteHtml}
    ${verifyHtml}
    ${snap.last_error ? `<div class="updater-error-box">${esc(snap.last_error)}</div>` : ''}
    <div class="updater-actions-row">
      <button type="button" class="btn btn-secondary btn-sm" data-updater-action="check" ${running ? 'disabled' : ''}>立即检查更新</button>
      <button type="button" class="btn btn-primary btn-sm" data-updater-action="deploy" ${running ? 'disabled' : ''}>${esc(deployBtnLabel)}</button>
      <button type="button" class="btn btn-ghost btn-sm" data-updater-action="stage" ${running ? 'disabled' : ''}>仅预合并与测试</button>
    </div>
    ${pendingHtml}
    ${backupsHtml}
    ${histHtml}
  `;
}

async function loadSelfUpdaterPanel() {
  stopSelfUpdaterPoll();
  if (state.activeIntDrawerId !== 'repo_auto_updater') return;
  try {
    const snap = await api('/api/self-updater/status');
    renderSelfUpdaterPanel(snap);
    if (state.activeIntDrawerId === 'repo_auto_updater' && (snap.running || snap.status === 'restarting')) {
      selfUpdaterPollTimer = setTimeout(loadSelfUpdaterPanel, 2500);
    }
  } catch (e) {
    const panel = $('int-self-updater-panel');
    if (panel) {
      panel.innerHTML = `<div class="updater-error-box">读取同步状态失败：${esc(e.message)}（若服务正在重启，请几秒后刷新）</div>`;
    }
    if (state.activeIntDrawerId === 'repo_auto_updater') {
      selfUpdaterPollTimer = setTimeout(loadSelfUpdaterPanel, 3500);
    }
  }
}

async function handleSelfUpdaterAction(action, btnEl) {
  if (btnEl) btnEl.disabled = true;
  try {
    if (action === 'check') {
      showToast('正在连接 GitHub 检查仓库提交…', 'info');
      const res = await api('/api/self-updater/check', { method: 'POST' });
      if (res.status) renderSelfUpdaterPanel(res.status);
      if (res.has_update) {
        showToast(`发现 ${res.behind_count} 条新提交（远端 v${res.remote_version || '?'}）`, 'ok');
      } else {
        showToast('当前代码已是仓库最新版本', 'ok');
      }
      await loadIntegrations();
      return;
    }
    const applyDeploy = action === 'deploy';
    if (applyDeploy) {
      const ok = await askConfirm({
        title: '立即合并最新代码并热部署？',
        desc: '系统将在隔离暂存区执行三路合并（遇冲突自动调用模型融合），跑通全部语法与测试门禁后自动备份并重启服务；若新版本启动异常将自动回滚。',
        okText: '确认合并并部署',
      });
      if (!ok) return;
    }
    const res = await api('/api/self-updater/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ apply_deploy: applyDeploy }),
    });
    if (res.status) renderSelfUpdaterPanel(res.status);
    showToast(applyDeploy ? '已启动自动合并与热部署流水线，请观察实时进度…' : '已启动暂存区预合并与测试校验…', 'info');
    stopSelfUpdaterPoll();
    selfUpdaterPollTimer = setTimeout(loadSelfUpdaterPanel, 1500);
  } catch (e) {
    showToast(`操作失败：${e.message}`, 'err');
    await loadSelfUpdaterPanel();
  } finally {
    if (btnEl && btnEl.isConnected) btnEl.disabled = false;
  }
}

async function handleSelfUpdaterRollback(backupName) {
  const ok = await askConfirm({
    title: `回滚到备份快照「${backupName}」？`,
    desc: '将还原该快照中的代码文件并按设置自动重启服务（绝不会影响记忆数据库、表情包、人设与 .env 密钥）。',
    okText: '确认回滚',
    danger: true,
  });
  if (!ok) return;
  try {
    showToast('正在还原代码备份快照…', 'info');
    const res = await api('/api/self-updater/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ backup: backupName }),
    });
    if (res.status) renderSelfUpdaterPanel(res.status);
    showToast(
      res.restarting ? `已回滚至 v${res.to_version || ''}，正在重启服务…` : `已回滚至 v${res.to_version || ''}`,
      'ok'
    );
    if (res.restarting) {
      stopSelfUpdaterPoll();
      selfUpdaterPollTimer = setTimeout(loadSelfUpdaterPanel, 3000);
    }
  } catch (e) {
    showToast(`回滚失败：${e.message}`, 'err');
  }
}

function renderIntegrationCatalog(cat) {
  const filter = state.intCatalogFilter;
  const installed = filter === 'installed';
  const tools = filter === 'tools';
  const grid = $('integrations-catalog-grid');
  grid.hidden = installed || tools;
  $('integrations-list').hidden = !installed;
  $('integration-tools').hidden = !tools;
  $('btn-int-refresh').hidden = !installed;
  $('catalog-group').hidden = tools;
  $('catalog-region').hidden = installed || tools;
  $('catalog-search').parentElement.hidden = installed || tools;
  if (installed || tools) return;
  const query = $('catalog-search').value.trim().toLowerCase();
  const groupFilter = $('catalog-group').value;
  const region = $('catalog-region').value;
  const items = (cat?.plugins || []).filter(p =>
    p.status === filter &&
    (!groupFilter || getIntegrationGroupKey(p) === groupFilter) &&
    (!region || region === p.region) &&
    [p.plugin_id, p.display_name, p.summary, pluginNotes[p.plugin_id]].join(' ').toLowerCase().includes(query)
  );
  items.sort((a, b) => Number(b.plugin_id === 'spotify') - Number(a.plugin_id === 'spotify'));
  if (!items.length) {
    grid.innerHTML = '<div class="empty-state">没有匹配的拓展，换个分类、关键词或地区试试。</div>';
    return;
  }
  const renderCatalogCard = (p) => {
    const pid = esc(p.plugin_id);
    const isInstalled = p.installed && !p.update_available;
    const action = p.status !== 'available' ? '<span>敬请期待</span>' : isInstalled
      ? `<button type="button" class="btn btn-secondary" data-cat-open="${pid}">设置 ↗</button>`
      : `<button type="button" class="btn btn-primary" data-cat-install="${pid}">${p.update_available ? '更新 ↑' : '＋ 安装'}</button>`;
    return `<article data-plugin="${pid}" class="catalog-card">
      <div class="plugin-top">
        ${catalogIcon(p.plugin_id)}
        <div><small>${esc(INT_CAT_LABEL[p.category] || '拓展')}　/　${p.region === 'cn' ? '国内' : '海外'}</small>
          <h3>${esc(p.display_name)}</h3></div>
      </div>
      <p>${esc(pluginNotes[p.plugin_id] || p.summary)}</p>
      <div class="catalog-card-foot">
        <span>${isInstalled ? '✓ 已安装' : esc(INT_AUTH_LABEL[p.auth_mode] || '标准')} · v${esc(p.version)}</span>${action}
      </div>
    </article>`;
  };
  grid.innerHTML = renderGroupedIntegrationSections(items, groupFilter, 'int-catalog-cards', renderCatalogCard);
}

async function loadIntegrations() {
  try {
    const data = await api('/api/integrations');
    renderIntegrations(data);
  } catch (e) {
    showToast(`加载已安装插件失败：${e.message}`, 'err');
  }
}

async function loadIntegrationCatalog(forceRemote = false) {
  const btn = $('btn-int-catalog-refresh');
  if (btn) btn.disabled = true;
  try {
    const data = await api(`/api/integrations/catalog${forceRemote ? '?refresh=1' : ''}`);
    state.intCatalog = data;
    renderIntegrationCatalog(data);
    if (forceRemote) {
      showToast(data.source === 'remote' ? '已检查到最新远端拓展目录' : '远端暂不可达，已继续使用随仓库内置目录', data.source === 'remote' ? 'ok' : 'info');
    }
  } catch (e) {
    showToast(`加载插件市场失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function installCatalogPlugin(pluginId) {
  showToast(`正在下载并校验插件「${pluginId}」…`, 'info');
  try {
    const res = await api('/api/integrations/plugins/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plugin_id: pluginId }),
    });
    if (res.summary) renderIntegrations(res.summary);
    if (res.catalog) {
      state.intCatalog = res.catalog;
      renderIntegrationCatalog(res.catalog);
    }
    if (state.activeTab === 'integrations' && !state.activeIntDrawerId && res.item?.auth_mode === 'oauth2') {
      openIntegrationDrawer(pluginId, 'guide');
    }
    showToast(`已安装并启用「${res.item?.display_name || pluginId}」v${res.item?.plugin_version || ''}`, 'ok');
  } catch (e) {
    showToast(`安装插件失败：${e.message}`, 'err');
  }
}

async function uninstallIntegrationPlugin(pluginId) {
  const ok = await askConfirm({
    title: `卸载扩展插件「${pluginId}」？`,
    desc: '卸载后将移除插件文件、相关配置及已存凭据，可随时从市场重新下载安装。',
    okText: '确认卸载',
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await api(`/api/integrations/plugins/${encodeURIComponent(pluginId)}`, { method: 'DELETE' });
    if (res.summary) renderIntegrations(res.summary);
    if (res.catalog) {
      state.intCatalog = res.catalog;
      renderIntegrationCatalog(res.catalog);
    }
    showToast(`已卸载插件「${pluginId}」`, 'ok');
  } catch (e) {
    showToast(`卸载失败：${e.message}`, 'err');
  }
}

async function uploadPluginZip() {
  const inp = $('int-plugin-zip-file');
  const file = inp?.files?.[0];
  if (!file) {
    showToast('请先选择一个 .zip 插件压缩包', 'err');
    return;
  }
  const btn = $('btn-int-plugin-upload');
  if (btn) btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append('file', file, file.name);
    const res = await api('/api/integrations/plugins/upload', { method: 'POST', body: fd });
    if (inp) inp.value = '';
    if (res.summary) renderIntegrations(res.summary);
    if (res.catalog) {
      state.intCatalog = res.catalog;
      renderIntegrationCatalog(res.catalog);
    }
    showToast(`已导入并启用「${res.item?.display_name || ''}」`, 'ok');
  } catch (e) {
    showToast(`上传安装失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function installPluginFromUrl() {
  const inp = $('int-plugin-url');
  const url = inp?.value.trim() || '';
  if (!url) {
    showToast('请输入 HTTPS 插件压缩包直链', 'err');
    return;
  }
  const btn = $('btn-int-plugin-install-url');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/integrations/plugins/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url }),
    });
    if (inp) inp.value = '';
    if (res.summary) renderIntegrations(res.summary);
    if (res.catalog) {
      state.intCatalog = res.catalog;
      renderIntegrationCatalog(res.catalog);
    }
    showToast(`已从链接安装并启用「${res.item?.display_name || ''}」`, 'ok');
  } catch (e) {
    showToast(`链接安装失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveIntegrationCard(serviceId) {
  const scopeEl = state.activeIntDrawerId === serviceId
    ? $('int-drawer-body')
    : document.querySelector(`[data-int-card="${serviceId}"]`);
  if (!scopeEl) return;
  const cfg = {
    enabled: !!$(`int-enabled-${serviceId}`)?.checked,
  };
  const grpEl = $(`int-group-${serviceId}`);
  if (grpEl) cfg.allow_in_group = !!grpEl.checked;
  scopeEl.querySelectorAll('[data-int-cfg-key]').forEach((inp) => {
    cfg[inp.dataset.intCfgKey] = inp.value.trim();
  });
  const secrets = {};
  scopeEl.querySelectorAll('[data-int-sec-key]').forEach((inp) => {
    const val = inp.value.trim();
    if (val) secrets[inp.dataset.intSecKey] = val;
  });
  try {
    const payload = { config: cfg };
    if (Object.keys(secrets).length) payload.secrets = secrets;
    const res = await api(`/api/integrations/${encodeURIComponent(serviceId)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.summary) renderIntegrations(res.summary);
    if (state.activeIntDrawerId === serviceId && res.item) {
      renderIntegrationDrawer(res.item);
    }
    showToast(`已保存「${res.item?.display_name || serviceId}」配置`, 'ok');
  } catch (e) {
    showToast(`保存失败：${e.message}`, 'err');
  }
}

async function testIntegrationCard(serviceId) {
  const outEl = $(`int-test-result-${serviceId}`);
  if (outEl) {
    outEl.hidden = false;
    outEl.scrollIntoView({ block: 'nearest' });
    outEl.className = 'cred-test-result';
    outEl.textContent = '正在测试连通性…';
  }
  try {
    const res = await api(`/api/integrations/${encodeURIComponent(serviceId)}/test`, {
      method: 'POST',
    });
    if (outEl) {
      outEl.hidden = false;
      outEl.className = `cred-test-result ${res.ok ? 'ok' : 'err'}`;
      outEl.textContent = `${res.ok ? '连通成功' : '连通失败'}${res.latency_ms ? `（${res.latency_ms}ms）` : ''}：${res.detail || ''}`;
    }
    if (res.ok) await loadIntegrations();
  } catch (e) {
    if (outEl) {
      outEl.hidden = false;
      outEl.className = 'cred-test-result err';
      outEl.textContent = `连通失败：${e.message}`;
    }
  }
}

async function authorizeSpotify(button) {
  const finish = button.dataset.spotifyAuth === 'finish';
  const callback = $('spotify-callback');
  const panel = $('spotify-auth-panel');
  const link = $('spotify-authorize');
  if (!finish) {
    const client = $('int-drawer-body').querySelector('[data-int-cfg-key="client_id"]');
    const saved = state.intItems.find(it => it.service_id === 'spotify')?.config?.client_id;
    if (!saved || client.value.trim() !== saved) {
      showToast('请先填写 Client ID 并保存配置', 'err');
      client.focus();
      return;
    }
    panel.hidden = true;
  }
  button.disabled = true;
  try {
    const payload = finish ? {callback: callback.value.trim()} : {};
    callback.value = '';
    const res = await api('/api/integrations/spotify/oauth', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    });
    if (finish) {
      renderIntegrations(res.summary);
      if (button.isConnected && state.activeIntDrawerId === 'spotify') renderIntegrationDrawer(res.item);
      showToast('Spotify 已绑定，可测试连通性', 'ok');
    } else {
      const url = new URL(res.url);
      if (url.origin !== 'https://accounts.spotify.com' || url.pathname !== '/authorize') throw new Error('无效的授权地址');
      link.href = url.href;
      panel.hidden = false;
      if (button.isConnected && state.activeIntDrawerId === 'spotify') link.focus();
    }
  } catch (err) {
    showToast(err.message, 'err');
  } finally {
    button.disabled = false;
  }
}

function stopIntegrationQrPoll(serviceId, hideBox = false) {
  const session = state.qrSessions.get(serviceId);
  if (session) {
    state.qrSessions.delete(serviceId);
    clearInterval(session.timer);
    session.controller.abort();
  }
  if (hideBox) {
    const box = $(`int-qr-box-${serviceId}`);
    if (box) {
      box.hidden = true;
      box.innerHTML = '';
    }
  }
}

function stopAllQrPolls() {
  for (const sid of state.qrSessions.keys()) stopIntegrationQrPoll(sid);
}

async function startIntegrationQrLogin(serviceId) {
  stopIntegrationQrPoll(serviceId, false);
  const box = $(`int-qr-box-${serviceId}`);
  if (!box) return;
  const session = { controller: new AbortController(), timer: null };
  state.qrSessions.set(serviceId, session);
  const { signal } = session.controller;
  box.hidden = false;
  box.innerHTML = '<div class="muted" style="font-size:12.5px;">正在生成登录二维码…</div>';
  try {
    const res = await api(`/api/integrations/${encodeURIComponent(serviceId)}/qr/start`, { method: 'POST', signal });
    if (signal.aborted) return;
    if (!res.qr_key) throw new Error('二维码缺少轮询标识');
    box.hidden = false;
    box.innerHTML = `
      <img class="int-qr-img" src="${esc(res.qr_svg_data_uri || '')}" alt="扫码登录二维码" />
      <div class="int-qr-meta">
        <strong style="font-size:13px;">手机扫码登录</strong>
        <div id="int-qr-status-${esc(serviceId)}" class="muted" style="font-size:12px;">${esc(res.hint || '请使用对应手机 App 扫描二维码并确认登录')}</div>
        <div class="row" style="gap:6px; margin-top:6px;">
          <button type="button" class="btn btn-secondary btn-sm" data-int-qr-start="${esc(serviceId)}">刷新二维码</button>
          <button type="button" class="btn btn-ghost btn-sm" data-int-qr-cancel="${esc(serviceId)}">取消扫码</button>
        </div>
      </div>
    `;
    const qrKey = String(res.qr_key || '');
    let polling = false;
    session.timer = setInterval(async () => {
      if (signal.aborted || polling) return;
      polling = true;
      try {
        const pr = await api(`/api/integrations/${encodeURIComponent(serviceId)}/qr/poll`, {
          method: 'POST', signal,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ qr_key: qrKey }),
        });
        if (signal.aborted) return;
        const stEl = $(`int-qr-status-${serviceId}`);
        if (stEl && pr.message) stEl.textContent = pr.message;
        if (pr.status === 'confirmed') {
          stopIntegrationQrPoll(serviceId, true);
          if (pr.summary) renderIntegrations(pr.summary);
          showToast(pr.message || '扫码登录成功，凭据已安全保存', 'ok');
        } else if (pr.status === 'expired' || pr.status === 'error') {
          stopIntegrationQrPoll(serviceId, false);
          if (stEl) stEl.textContent = pr.message || '二维码已失效，请点击刷新二维码重试';
        }
      } catch (err) {
        if (signal.aborted) return;
        stopIntegrationQrPoll(serviceId, false);
        const stEl = $(`int-qr-status-${serviceId}`);
        if (stEl) stEl.textContent = `轮询异常：${err.message}`;
      } finally {
        polling = false;
      }
    }, 2500);
  } catch (e) {
    if (signal.aborted) return;
    stopIntegrationQrPoll(serviceId);
    if (box) {
      box.hidden = false;
      box.innerHTML = `<div class="muted" style="font-size:12.5px;">获取二维码失败：${esc(e.message)}</div>`;
    }
    showToast(`获取扫码二维码失败：${e.message}`, 'err');
  }
}

async function clearIntegrationSecrets(serviceId) {
  try {
    const res = await api(`/api/integrations/${encodeURIComponent(serviceId)}/secrets`, { method: 'DELETE' });
    if (res.summary) renderIntegrations(res.summary);
    if (state.activeIntDrawerId === serviceId && res.item) {
      renderIntegrationDrawer(res.item);
    }
    showToast('已清除该连接的凭据', 'ok');
  } catch (e) {
    showToast(`清除失败：${e.message}`, 'err');
  }
}

async function saveNowPlayingPrivacy(allowInGroup) {
  try {
    await api('/api/integrations/now-playing', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ allow_in_group: !!allowInGroup }),
    });
    showToast(allowInGroup ? '已允许群聊感知实时播放曲目' : '实时播放已收紧为仅主人私聊感知', 'ok');
  } catch (e) {
    showToast(`更新实时播放隐私设置失败：${e.message}`, 'err');
  }
}

/* ==================== 认知与印象（主人档案 / 地图 API / 性格调教） ==================== */
const COG_SLIDER_LABELS = {
  clinginess: ['跟随人设卡默认', '独立克制', '偏独立', '适度亲近', '偏黏人', '超级贴贴'],
  teasing: ['跟随人设卡默认', '乖巧软萌', '温和打趣', '活泼调侃', '嘴硬心软', '机灵小毒舌'],
  warmth: ['跟随人设卡默认', '干脆务实', '平和自然', '友善暖心', '温柔体贴', '极度治愈'],
};

function updateCognitionSliderLabels() {
  const c = Number($('cog-tune-clinginess')?.value || 0);
  const t = Number($('cog-tune-teasing')?.value || 0);
  const w = Number($('cog-tune-warmth')?.value || 0);
  const setBadge = (elId, val, list, activeCls) => {
    const el = $(elId);
    if (!el) return;
    if (val > 0) {
      el.className = `badge ${activeCls} tabular`;
      el.textContent = `${val}/5 · ${list[val] || ''}`;
    } else {
      el.className = 'badge tabular';
      el.textContent = list[0];
    }
  };
  setBadge('cog-tune-clinginess-lbl', c, COG_SLIDER_LABELS.clinginess, 'gemini');
  setBadge('cog-tune-teasing-lbl', t, COG_SLIDER_LABELS.teasing, 'claude');
  setBadge('cog-tune-warmth-lbl', w, COG_SLIDER_LABELS.warmth, 'ok');

  let overrides = 0;
  if (c > 0) overrides += 1;
  if (t > 0) overrides += 1;
  if (w > 0) overrides += 1;
  const rl = $('cog-tune-reply-len')?.value || 'default';
  if (rl !== 'default') overrides += 1;
  const sp = $('cog-tune-sleep-policy')?.value || 'default';
  if (sp !== 'default') overrides += 1;
  const li = $('cog-tune-life-influence')?.value || 'gentle';
  if (li !== 'gentle') overrides += 1;
  if ($('cog-tune-proactive-care') && !$('cog-tune-proactive-care').checked) overrides += 1;
  if (($('cog-tune-directives')?.value || '').trim()) overrides += 1;

  const stBadge = $('cog-tuning-status-badge');
  if (stBadge) {
    if (overrides > 0) {
      stBadge.className = 'badge plugin-active tabular';
      stBadge.textContent = `已增量微调 ${overrides} 项`;
    } else {
      stBadge.className = 'badge ok';
      stBadge.textContent = '跟随人设卡';
    }
  }
}

function resetCognitionTuningDefaults() {
  if ($('cog-tune-clinginess')) $('cog-tune-clinginess').value = '0';
  if ($('cog-tune-teasing')) $('cog-tune-teasing').value = '0';
  if ($('cog-tune-warmth')) $('cog-tune-warmth').value = '0';
  if ($('cog-tune-reply-len')) $('cog-tune-reply-len').value = 'default';
  if ($('cog-tune-sleep-policy')) $('cog-tune-sleep-policy').value = 'default';
  if ($('cog-tune-life-influence')) $('cog-tune-life-influence').value = 'gentle';
  if ($('cog-tune-proactive-care')) $('cog-tune-proactive-care').checked = true;
  if ($('cog-tune-directives')) $('cog-tune-directives').value = '';
  updateCognitionSliderLabels();
  showToast('已全部恢复为「跟随人设卡默认」，保存后生效', 'ok');
}

function updateBondGuide() {
  const form = $('bond-form');
  if (!form) return;
  if ($('bond-sharing').hidden) {
    $('bond-hint').textContent = '当前仅使用私聊。绑定群聊后可在这里设置记忆和心情的分享方向。';
    return;
  }
  $('bond-reverse-info').hidden = !$('bond-private-memory').checked;
  const paired = $('bond-group-memory').checked && $('bond-group-mood').checked;
  const active = state.cognitionSnap?.life?.qq_push_authorized && state.cognitionSnap?.life?.proactive?.group_hurt_enabled;
  $('bond-hint').textContent = paired && state.cognitionSnap?.life?.group_bound
    ? (active ? '群里的小插曲也可以在主人私聊中聊起。' : '群里的小插曲可以等主人下次私聊时再聊起。')
    : '记忆决定能接续哪些话题，心情只传递感受。';
}

async function confirmFirstMeeting() {
  const input = $('bond-met-input');
  const button = $('btn-confirm-meeting');
  if (button.disabled || input.disabled || !input.dataset.observed) return;
  if (!input.value) {
    showToast('请先选择初识日期', 'err');
    input.focus();
    return;
  }
  if (!input.reportValidity()) return;
  const observed = input.dataset.observed;
  const chosen = input.value;
  const changed = chosen !== observed;
  const ok = await askConfirm({
    title: changed ? '校正并锁定初识日期' : '确认初识日期',
    desc: (changed ? '将首次聊天记录的 ' + observed + ' 校正为 ' : '将初识日期定为 ') +
      chosen + '。确认后永久锁定，无法再次更改，恢复备份也不会改写这个日期。',
    okText: '确认并锁定',
    danger: true,
  });
  if (!ok) return;
  button.disabled = true;
  try {
    const res = await api('/api/life/meeting/confirm', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ observed, chosen, confirm: true }),
    });
    if (state.cognitionSnap) state.cognitionSnap.life = res.life;
    renderLifePanel(res.life);
    showToast('初识日期已锁定为 ' + res.life.companion.met, 'ok');
  } catch (e) {
    button.disabled = false;
    showToast(e.message || '确认失败，请重新核对', 'err');
    try {
      const fresh = await api('/api/cognition');
      if (fresh.life) renderLifePanel(fresh.life);
    } catch {}
  }
}

function renderFirstMeeting(cal) {
  const input = $('bond-met-input');
  const button = $('btn-confirm-meeting');
  const locked = !!cal.met_locked;
  const ready = !!cal.met && !locked;
  if (locked) input.type = 'text';
  else if (input.type !== 'date') input.type = 'date';
  if (!ready || input.dataset.observed !== cal.met) input.value = cal.met || '';
  input.max = cal.today;
  input.dataset.observed = cal.met || '';
  input.disabled = !ready;
  input.hidden = !cal.met;
  button.hidden = !cal.met;
  button.disabled = !ready;
  button.textContent = locked ? '已锁定' : input.value !== cal.met ? '校正并锁定' : '确认并锁定';
  $('bond-met-info').textContent = locked
    ? (cal.met_corrected ? '初识日期已校正并锁定。' : '初识日期已确认并锁定。') + '此后不能更改。'
    : cal.met ? '取自主人第一次 QQ 聊天。若日期有误，请在确认前校正。只能确认一次，锁定后无法更改。'
    : '主人首次发来 QQ 消息后，自动记录初识日期。网页试聊不计入。';
}

async function confirmDeployedDate() {
  const input = $('bond-deployed-input');
  const button = $('btn-confirm-deployed');
  if (!input || !button || button.disabled || input.disabled || !input.dataset.observed) return;
  if (!input.value) {
    showToast('请先选择上线日期', 'err');
    input.focus();
    return;
  }
  if (!input.reportValidity()) return;
  const observed = input.dataset.observed;
  const chosen = input.value;
  const changed = chosen !== observed;
  const ok = await askConfirm({
    title: changed ? '校正并锁定上线日期' : '确认上线日期',
    desc: (changed ? '将默认上线日期 ' + observed + ' 校正为 ' : '将上线日期定为 ') +
      chosen + '。确认后永久锁定，无法再次更改，恢复备份也不会改写这个日期。',
    okText: '确认并锁定',
    danger: true,
  });
  if (!ok) return;
  button.disabled = true;
  try {
    const res = await api('/api/life/deployed/confirm', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ observed, chosen, confirm: true }),
    });
    if (state.cognitionSnap) state.cognitionSnap.life = res.life;
    renderLifePanel(res.life);
    showToast('上线日期已锁定为 ' + res.life.companion.deployed, 'ok');
  } catch (e) {
    button.disabled = false;
    showToast(e.message || '确认失败，请重新核对', 'err');
    try {
      const fresh = await api('/api/cognition');
      if (fresh.life) renderLifePanel(fresh.life);
    } catch {}
  }
}

function renderDeployedDate(cal) {
  const input = $('bond-deployed-input');
  const button = $('btn-confirm-deployed');
  const info = $('bond-deployed-info');
  if (!input || !button || !info) return;
  const locked = !!cal.deployed_locked;
  const effective = cal.deployed || cal.today || '';
  const ready = !!effective && !locked;
  if (locked) input.type = 'text';
  else if (input.type !== 'date') input.type = 'date';
  if (!ready || input.dataset.observed !== effective || !input.value) {
    input.value = effective;
  }
  input.max = cal.today || '';
  input.dataset.observed = effective;
  input.disabled = !ready;
  button.disabled = !ready;
  button.textContent = locked ? '已锁定' : input.value !== effective ? '校正并锁定' : '确认并锁定';
  info.textContent = locked
    ? (cal.deployed_corrected ? '上线日期已校正并锁定。' : '上线日期已确认并锁定。') + '此后不能更改。'
    : (cal.estimated ? '按最早 QQ 记录估算默认上线日期。' : '默认使用自动记录的上线日期。') + '若日期有误可在确认前校正，锁定后无法更改。';
}

function renderBond(life) {
  const cal = life.companion;
  const form = $('bond-form');
  if (!form || !cal) return;
  $('bond-together').textContent = cal.together_day ? '第 ' + cal.together_day + ' 天' : '等待初次见面';
  renderFirstMeeting(cal);
  renderDeployedDate(cal);
  $('bond-met').textContent = cal.met
    ? cal.met + (cal.met_locked ? ' · 已锁定' : ' · 待确认') : '从主人第一次聊天算起';
  $('bond-age').textContent = cal.age_years
    ? cal.age_years + ' 周岁' : '第 ' + cal.deployment_day + ' 天';
  $('bond-deployed').textContent = cal.deployed_locked
    ? cal.deployed + ' · 已锁定' + (cal.age_years ? ' · 已过 ' + cal.age_days + ' 天' : '')
    : (cal.estimated ? '约 ' : '') + cal.deployed + ' 上线'
      + (cal.age_years ? ' · 已过 ' + cal.age_days + ' 天' : '');
  const sharing = life.sharing || {};
  $('bond-sharing').hidden = !life.group_bound;
  $('bond-sharing').disabled = !life.group_bound;
  $('bond-settings-label').textContent = life.group_bound ? '日期与会话设置' : '陪伴日期设置';
  const inbound = sharing.group_memory_to_private || sharing.group_mood_to_private;
  const outbound = sharing.private_memory_to_group || sharing.private_mood_to_group;
  $('bond-bridge-badge').textContent = !life.group_bound ? '仅私聊'
    : inbound && outbound ? '双向分享' : inbound ? '群聊 → 私聊' : outbound ? '私聊 → 群聊' : '互相独立';
  $('bond-bound-info').textContent = life.strict_tos_mode
    ? (life.group_owner_bound ? '严格模式只响应主人在群里的 @，看不到普通群消息。' : '严格模式还需绑定群内主人身份，才能响应群里的 @。')
    : '只处理绑定群里收到的 @，看不到普通群消息。';
  if (form.dataset.dirty !== 'true') {
    for (const input of form.elements) {
      if (input.type === 'checkbox') input.checked = !!sharing[input.name];
    }
    $('btn-bond-save').disabled = true;
  }
  updateBondGuide();
}

async function saveBondSettings(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const btn = $('btn-bond-save');
  const payload = { sharing: {} };
  for (const input of form.elements) {
    if (input.type === 'checkbox') payload.sharing[input.name] = input.checked;
  }
  if ($('bond-sharing').disabled) delete payload.sharing;
  if (!payload.sharing) {
    btn.disabled = true;
    return;
  }
  btn.disabled = true;
  try {
    const res = await api('/api/life/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    delete form.dataset.dirty;
    if (state.cognitionSnap) state.cognitionSnap.life = res.life;
    renderLifePanel(res.life);
    showToast('会话分享范围已保存', 'ok');
  } catch (e) {
    showToast(e.message || '保存陪伴设置失败', 'err');
    btn.disabled = false;
  }
}

function renderLifePanel(life) {
  if (!life || typeof life !== 'object') return;
  const v = life.vitals || {};
  const cur = life.current_slot || {};
  renderBond(life);
  const pro = life.proactive || {};

  const placeName = life.bot_location || '驻地';
  if ($('life-clock-badge')) {
    $('life-clock-badge').textContent = `${placeName} ${life.bot_clock_hm || '--:--'}`;
  }
  if ($('life-mood-badge')) {
    $('life-mood-badge').textContent = life.mood_label || '惬意在线';
    $('life-mood-badge').className = `badge ${life.mood_badge_cls || 'ok'}`;
  }
  if ($('life-meta-desc')) {
    const srcTag = life.day_llm_enriched ? '今日趣事已由大肥鱼亲笔润色' : '今日日程自动演化中';
    $('life-meta-desc').textContent = `按 ${placeName} 当地时间推进 · ${srcTag}`;
  }
  if ($('life-tl-heading')) {
    $('life-tl-heading').textContent = `今日 ${placeName} 生活时间轴`;
  }
  if ($('life-now-slot')) {
    $('life-now-slot').textContent = `${cur.time_range || '--:--'} · ${cur.title || '此刻日常'}`;
  }
  if ($('life-now-weather')) {
    $('life-now-weather').textContent = life.bot_weather ? `当地天气：${life.bot_weather}` : `${placeName}当地时钟同步中`;
  }
  if ($('life-now-activity')) $('life-now-activity').textContent = cur.activity || '';
  if ($('life-now-story')) {
    $('life-now-story').textContent = cur.story ? `今日小趣事：${cur.story}` : '';
    $('life-now-story').hidden = !cur.story;
  }

  for (const key of ['mood', 'energy', 'satiety', 'warmth']) {
    const val = Math.max(0, Math.min(100, Number(v[key] ?? 70)));
    if ($(`life-val-${key}`)) $(`life-val-${key}`).textContent = String(val);
    if ($(`life-bar-${key}`)) $(`life-bar-${key}`).style.width = `${val}%`;
  }

  const mhEl = $('life-mood-history-list');
  if (mhEl) {
    const mh = Array.isArray(life.mood_history) ? life.mood_history : [];
    if (!mh.length) {
      mhEl.innerHTML = '<li class="life-mood-empty">聊几句或点上方按钮互动后，这里会记录大肥鱼每次心情波动的原因~</li>';
    } else {
      const srcNames = { llm: '聊天语境', rule: '对话互动', interact: '控制台互动', group: '群聊影响', private: '私聊影响' };
      mhEl.innerHTML = mh.slice(0, 6).map((item) => {
        const dMood = Number(item.mood_delta || 0);
        const dSat = Number(item.satiety_delta || 0);
        const dEng = Number(item.energy_delta || 0);
        let deltaTag = item.empathy === 'caring' ? '暖心陪伴' : (item.mood_label || '心境更新');
        let deltaCls = item.empathy === 'caring' ? 'claude' : 'gemini';
        if (dMood > 0) {
          deltaTag = `心情 +${dMood}`;
          deltaCls = 'ok';
        } else if (dMood < 0) {
          deltaTag = `心情 ${dMood}`;
          deltaCls = 'warn';
        } else if (dSat > 0) {
          deltaTag = `饱食 +${dSat}`;
          deltaCls = 'ok';
        } else if (dSat < 0) {
          deltaTag = `嘴馋 ${dSat}`;
          deltaCls = 'warn';
        } else if (dEng > 0) {
          deltaTag = `精力 +${dEng}`;
          deltaCls = 'ok';
        }
        const hm = item.at ? formatEpoch(item.at).slice(-8, -3) : '--:--';
        const srcLabel = srcNames[item.source] || '对话';
        return `
          <li class="life-mood-log-item">
            <div class="life-mood-log-top">
              <span class="badge ${deltaCls}">${esc(deltaTag)}</span>
              <span class="life-mood-log-src">${esc(srcLabel)} · ${esc(item.mood_label || '')}</span>
              <span class="life-mood-log-time tabular">${esc(hm)}</span>
            </div>
            <div class="life-mood-log-reason">${esc(item.reason || '状态自然波动')}</div>
          </li>
        `;
      }).join('');
    }
  }

  if ($('life-dream-note')) $('life-dream-note').textContent = life.dream_note || '昨晚睡得很香，没记住梦到了什么~';
  if ($('life-yesterday-note')) {
    $('life-yesterday-note').textContent = life.yesterday_summary || '';
    $('life-yesterday-note').hidden = !life.yesterday_summary;
  }
  if ($('life-day-tag')) $('life-day-tag').textContent = life.day_key || '--';

  const tlEl = $('life-timeline-list');
  if (tlEl) {
    const tl = Array.isArray(life.timeline) ? life.timeline : [];
    if (!tl.length) {
      tlEl.innerHTML = '<li class="empty-state">今日时间轴正在初始化…</li>';
    } else {
      const phaseLabels = { done: '已过', now: '正在进行', upcoming: '稍后' };
      tlEl.innerHTML = tl.map((item) => {
        const ph = item.phase || 'upcoming';
        const sharedTag = item.shared ? '<span class="badge ok">已聊过</span>' : '';
        return `
          <li class="life-tl-item is-${esc(ph)}">
            <div class="life-tl-top">
              <span class="life-tl-time tabular">${esc(item.time_range)}</span>
              <strong class="life-tl-title">${esc(item.title)}</strong>
              <span class="badge ${ph === 'now' ? 'gemini' : ''}">${esc(phaseLabels[ph] || '')}</span>
              ${sharedTag}
            </div>
            <div class="life-tl-act">${esc(item.activity)}</div>
            ${item.story ? `<div class="life-tl-story">✦ ${esc(item.story)}</div>` : ''}
          </li>
        `;
      }).join('');
    }
  }

  const authorized = !!life.qq_push_authorized;
  $('life-push-options').hidden = !authorized;
  $('life-qq-limit').textContent = authorized
    ? '当前部署声明有额外的 QQ 主动消息权限，实际能否发送以平台返回为准。'
    : 'QQ 通用机器人已停止主动推送。大肥鱼会在回复私聊时分享近况，不会借用群消息给你发私信。';
  const canVent = life.group_bound && !life.strict_tos_mode
    && life.sharing?.group_memory_to_private && life.sharing?.group_mood_to_private;
  $('life-proactive-hurt').disabled = !canVent;
  $('life-proactive-hurt').checked = !!pro.group_hurt_enabled;
  $('life-hurt-info').textContent = canVent
    ? '只在群友明确针对大肥鱼时触发，和生活分享共用次数与免打扰设置。'
    : '需要绑定群聊、能接收群友的 @，并允许群聊记忆和心情一起带入私聊。';
  if ($('life-proactive-enabled')) $('life-proactive-enabled').checked = !!pro.enabled;
  if ($('life-proactive-max')) $('life-proactive-max').value = String(pro.max_per_day ?? 1);
  if ($('life-proactive-idle')) $('life-proactive-idle').value = String(Math.round(Number(pro.min_idle_hours ?? 4)));
  if ($('life-quiet-start')) $('life-quiet-start').value = String(pro.quiet_start_hour ?? 9);
  if ($('life-quiet-end')) $('life-quiet-end').value = String(pro.quiet_end_hour ?? 17);
  if ($('life-proactive-badge')) {
    const active = authorized && (pro.enabled || (canVent && pro.group_hurt_enabled));
    $('life-proactive-badge').textContent = !authorized ? '仅聊天时回复' : active ? '已开启' : '已关闭';
    $('life-proactive-badge').className = active ? 'badge ok' : 'badge';
  }
  if ($('life-proactive-status')) {
    if (pro.last_status === 'ok' && pro.last_sent_text) {
      $('life-proactive-status').textContent = `最近主动分享：「${pro.last_sent_text}」`;
    } else if (pro.last_status && pro.last_status.startsWith('fallback:')) {
      $('life-proactive-status').textContent = `上次主动推送已自动降级为被动聊天（${pro.last_status.slice(9)}）`;
    } else {
      $('life-proactive-status').textContent = '两项默认关闭，按主人时区避开免打扰。';
    }
  }
}

async function interactWithLife(action, btnEl) {
  if (btnEl) btnEl.disabled = true;
  try {
    const res = await api('/api/life/interact', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
    });
    if (res.cognition) renderCognition(res.cognition);
    else if (res.life) renderLifePanel(res.life);
    showToast(res.reply || '大肥鱼收到啦！', 'ok');
    if (action === 'nap') {
      window.DafeiyuPet?.enterSleep?.();
    } else {
      petReact(`life_${action}`, { targetEl: btnEl });
    }
  } catch (e) {
    showToast(`互动失败：${e.message}`, 'err');
  } finally {
    if (btnEl) btnEl.disabled = false;
  }
}

async function saveLifeSettings() {
  const btn = $('btn-life-save-settings');
  if (btn) btn.disabled = true;
  try {
    const payload = {
      proactive: {
        enabled: !!$('life-proactive-enabled')?.checked,
        group_hurt_enabled: !!$('life-proactive-hurt')?.checked,
        max_per_day: Number($('life-proactive-max')?.value || 1),
        min_idle_hours: Number($('life-proactive-idle')?.value || 4),
        quiet_start_hour: Number($('life-quiet-start')?.value ?? 9),
        quiet_end_hour: Number($('life-quiet-end')?.value ?? 17),
      },
    };
    const res = await api('/api/life/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.cognition) renderCognition(res.cognition);
    else if (res.life) renderLifePanel(res.life);
    showToast('私聊搭话设置已保存', 'ok');
  } catch (e) {
    showToast(`保存生活设置失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderCognition(snap) {
  if (!snap) return;
  state.cognitionSnap = snap;
  const prof = snap.profile || {};
  const owner = prof.owner || {};
  const bot = prof.bot || {};
  const maps = prof.maps || {};
  const tuning = prof.tuning || {};
  const imp = prof.impression || {};
  const sec = snap.map_secrets || {};
  const w = snap.weather || {};
  const life = snap.life || null;

  if ($('cog-bond-title')) $('cog-bond-title').textContent = imp.bond_title || '海屿手账的专属主人';
  const liveMood = (life && life.enabled && life.mood_label) ? life.mood_label : (imp.mood || '元气值班中');
  const liveMoodCls = (life && life.enabled && life.mood_badge_cls) ? life.mood_badge_cls : 'ok';
  const liveBubble = (life && life.enabled && life.bubble_line)
    ? life.bubble_line
    : (imp.mood_note || '正在小岛上晃尾巴，等主人随时来聊天~');
  if ($('cog-mood-badge')) {
    $('cog-mood-badge').textContent = liveMood;
    $('cog-mood-badge').className = `badge ${liveMoodCls}`;
  }
  if ($('nav-cognition-badge')) $('nav-cognition-badge').textContent = liveMood.slice(0, 6);
  if ($('cog-mood-note')) $('cog-mood-note').textContent = liveBubble;
  if (life) renderLifePanel(life);
  if ($('cog-impression-summary')) $('cog-impression-summary').textContent = imp.summary || '';
  if ($('cog-impression-tags')) {
    const tags = Array.isArray(imp.tags) ? imp.tags : [];
    $('cog-impression-tags').innerHTML = tags.length
      ? tags.map((t) => `<span class="badge plugin-active"># ${esc(t)}</span>`).join('')
      : '<span class="muted" style="font-size:12px;">暂无印象标签</span>';
  }
  if ($('cog-impression-meta')) {
    const upd = imp.updated_at ? `上次更新 ${formatEpoch(imp.updated_at)}` : '尚未生成（可点击左侧「让大肥鱼重写印象」）';
    const ms = snap.memory_stats || {};
    $('cog-impression-meta').textContent = `${upd} · 采样记忆 ${ms.total_sampled ?? 0} 条（仅页面展示，不重复回灌 Prompt）`;
  }
  if ($('cog-imp-locked')) $('cog-imp-locked').checked = !!imp.locked;
  if ($('cog-imp-auto-hours')) $('cog-imp-auto-hours').value = String(imp.auto_refresh_hours ?? 72);
  if ($('cog-imp-manual-note')) $('cog-imp-manual-note').value = imp.manual_note || '';

  if ($('cog-weather-owner')) {
    $('cog-weather-owner').textContent = w.owner?.summary
      || (w.installed ? (w.enabled ? '正在同步主人所在地天气，保存住址后立即刷新' : '「实时天气」拓展已装但未启用') : '安装「实时天气」拓展后自动同步主人住址天气');
  }
  if ($('cog-weather-bot')) {
    $('cog-weather-bot').textContent = w.bot?.summary
      || (bot.bot_weather_enabled ? '等待刷新大肥鱼所在地天气…' : '已关闭大肥鱼所在地天气感知');
  }

  if ($('cog-owner-nickname')) $('cog-owner-nickname').value = owner.nickname || '';
  if ($('cog-detail-address')) $('cog-detail-address').value = owner.detail_address || '';
  if ($('cog-user-tz')) $('cog-user-tz').value = owner.timezone || 'Asia/Shanghai';
  if ($('cog-group-vis')) $('cog-group-vis').value = owner.group_location_visibility || 'city';
  if ($('cog-bot-loc')) $('cog-bot-loc').value = bot.location_label || '';
  if ($('cog-bot-tz')) $('cog-bot-tz').value = bot.timezone || 'Asia/Shanghai';
  if ($('cog-bot-weather-enabled')) $('cog-bot-weather-enabled').checked = bot.bot_weather_enabled !== false;

  const cascader = $('cog-region-cascader');
  if (cascader) {
    const regVal = owner.region_value || owner.city_label || 'CN|北京市|东城区';
    cascader.dataset.wcValue = regVal;
    if ($('cog-region-value')) $('cog-region-value').value = regVal;
    hydrateWorldCascaders();
  }

  if ($('cog-geo-preview')) {
    if (owner.lat != null && owner.lon != null) {
      const addrPart = owner.formatted_address ? `${owner.formatted_address} · ` : '';
      $('cog-geo-preview').textContent = `已精准定位：${addrPart}WGS84 (${owner.lat}, ${owner.lon})`;
    } else {
      $('cog-geo-preview').textContent = `当前公开地区：${owner.city_label || '未设置'}（配好地图 Key 后可一键解析详细住址坐标）`;
    }
  }

  if ($('cog-map-provider')) $('cog-map-provider').value = maps.provider || 'auto';
  if ($('cog-map-nearby-enabled')) $('cog-map-nearby-enabled').checked = maps.nearby_enabled !== false;

  const amap = sec.amap || {};
  const google = sec.google || {};
  if ($('cog-amap-badge')) {
    $('cog-amap-badge').textContent = amap.configured ? `已配置 ${amap.masked}` : '未配置';
    $('cog-amap-badge').className = `badge ${amap.configured ? 'ok' : ''}`;
  }
  if ($('cog-google-badge')) {
    $('cog-google-badge').textContent = google.configured ? `已配置 ${google.masked}` : '未配置';
    $('cog-google-badge').className = `badge ${google.configured ? 'ok' : ''}`;
  }
  if ($('cog-maps-cred-summary')) {
    const parts = [];
    if (amap.configured) parts.push('高德已就绪');
    if (google.configured) parts.push('Google已就绪');
    $('cog-maps-cred-summary').textContent = parts.length ? parts.join(' · ') : '未配置 Key';
    $('cog-maps-cred-summary').className = `badge ${parts.length ? 'ok' : ''}`;
  }
  if ($('cog-maps-ready-badge')) {
    $('cog-maps-ready-badge').textContent = snap.maps_ready ? '地图精准定位已就绪' : (sec.any_configured ? 'Key 已配 · 待解析坐标' : '基础定位');
    $('cog-maps-ready-badge').className = `badge ${snap.maps_ready ? 'ok' : (sec.any_configured ? 'gemini' : '')}`;
  }

  if ($('cog-tune-clinginess')) $('cog-tune-clinginess').value = String(tuning.clinginess ?? 0);
  if ($('cog-tune-teasing')) $('cog-tune-teasing').value = String(tuning.teasing ?? 0);
  if ($('cog-tune-warmth')) $('cog-tune-warmth').value = String(tuning.warmth ?? 0);
  const rlNorm = (tuning.reply_length === 'balanced' || !tuning.reply_length) ? 'default' : tuning.reply_length;
  const spNorm = (tuning.sleep_reminder_policy === 'respect_memory' || !tuning.sleep_reminder_policy) ? 'default' : tuning.sleep_reminder_policy;
  if ($('cog-tune-reply-len')) $('cog-tune-reply-len').value = rlNorm;
  if ($('cog-tune-sleep-policy')) $('cog-tune-sleep-policy').value = spNorm;
  if ($('cog-tune-life-influence')) $('cog-tune-life-influence').value = tuning.life_influence || 'gentle';
  if ($('cog-tune-proactive-care')) $('cog-tune-proactive-care').checked = tuning.proactive_care !== false;
  if ($('cog-tune-directives')) $('cog-tune-directives').value = tuning.custom_directives || '';
  const pvText = String(snap.prompt_preview_private || '').trim();
  if ($('cog-prompt-preview')) {
    $('cog-prompt-preview').textContent = pvText || '当前零冗余：未额外注入任何重复指令，完全遵循「极简人设工坊」与长期记忆。';
  }
  if ($('cog-prompt-preview-badge')) {
    $('cog-prompt-preview-badge').className = `badge ${pvText ? 'gemini' : 'ok'}`;
    $('cog-prompt-preview-badge').textContent = pvText ? `增量 ${pvText.split('\n').length} 条` : '零冗余';
  }
  updateCognitionSliderLabels();
}

async function loadCognition() {
  try {
    const snap = await api('/api/cognition');
    renderCognition(snap);
  } catch (e) {
    showToast(`认知档案加载失败：${e.message}`, 'err');
  }
}

async function saveCognitionProfile() {
  const btn = $('btn-cog-save-all');
  if (btn) btn.disabled = true;
  try {
    const payload = {
      sync_weather: !!$('cog-sync-weather')?.checked,
      owner: {
        nickname: $('cog-owner-nickname')?.value.trim() || '',
        region_value: $('cog-region-value')?.value.trim() || '',
        detail_address: $('cog-detail-address')?.value.trim() || '',
        timezone: $('cog-user-tz')?.value.trim() || 'Asia/Shanghai',
        group_location_visibility: $('cog-group-vis')?.value || 'city',
      },
      bot: {
        location_label: $('cog-bot-loc')?.value.trim() || '',
        timezone: $('cog-bot-tz')?.value.trim() || 'Asia/Shanghai',
        bot_weather_enabled: !!$('cog-bot-weather-enabled')?.checked,
      },
      maps: {
        provider: $('cog-map-provider')?.value || 'auto',
        nearby_enabled: !!$('cog-map-nearby-enabled')?.checked,
      },
      tuning: {
        clinginess: Number($('cog-tune-clinginess')?.value || 0),
        teasing: Number($('cog-tune-teasing')?.value || 0),
        warmth: Number($('cog-tune-warmth')?.value || 0),
        reply_length: $('cog-tune-reply-len')?.value || 'default',
        sleep_reminder_policy: $('cog-tune-sleep-policy')?.value || 'default',
        life_influence: $('cog-tune-life-influence')?.value || 'gentle',
        proactive_care: !!$('cog-tune-proactive-care')?.checked,
        custom_directives: $('cog-tune-directives')?.value.trim() || '',
      },
      impression: {
        manual_note: $('cog-imp-manual-note')?.value.trim() || '',
        locked: !!$('cog-imp-locked')?.checked,
        auto_refresh_hours: Number($('cog-imp-auto-hours')?.value || 72),
      },
    };
    const res = await api('/api/cognition/profile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.snapshot) renderCognition(res.snapshot);
    showToast('主人档案与性格调教已保存，时空与天气已联动同步', 'ok');
    petReact('cognition_saved', { targetEl: btn });
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`保存失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn });
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function saveCognitionMapKey(provider) {
  const inp = $(provider === 'amap' ? 'cog-amap-key' : 'cog-google-key');
  const keyVal = inp?.value.trim() || '';
  const body = {
    provider: $('cog-map-provider')?.value || 'auto',
    nearby_enabled: !!$('cog-map-nearby-enabled')?.checked,
  };
  if (provider === 'amap') body.amap_api_key = keyVal;
  else body.google_maps_api_key = keyVal;
  try {
    const res = await api('/api/cognition/map-keys', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (inp) inp.value = '';
    if (res.snapshot) renderCognition(res.snapshot);
    showToast(`${provider === 'amap' ? '高德地图' : 'Google Maps'} API 凭据已安全保存`, 'ok');
  } catch (e) {
    showToast(`保存地图密钥失败：${e.message}`, 'err');
  }
}

async function testCognitionMapKey(provider) {
  const out = $(provider === 'amap' ? 'cog-amap-test-res' : 'cog-google-test-res');
  if (out) {
    out.hidden = false;
    out.className = 'cred-test-result';
    out.textContent = '正在测试地图 API 连通性…';
  }
  try {
    const res = await fetch('/api/cognition/map-keys/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider }),
    }).then((r) => r.json());
    if (out) {
      out.hidden = false;
      out.className = `cred-test-result ${res.ok ? 'ok' : 'err'}`;
      out.textContent = res.detail || (res.ok ? '连通正常' : '连通失败');
    }
    showToast(res.ok ? '地图 API 连通正常' : `测试未通过：${res.detail || ''}`, res.ok ? 'ok' : 'err');
  } catch (e) {
    if (out) {
      out.hidden = false;
      out.className = 'cred-test-result err';
      out.textContent = `测试失败：${e.message}`;
    }
  }
}

async function clearCognitionMapKey(provider) {
  const label = provider === 'amap' ? '高德地图' : 'Google Maps';
  const ok = await askConfirm({
    title: `清除 ${label} API Key？`,
    desc: '将移除本地受限密钥文件中保存的该渠道 Key。',
    okText: '确认清除',
    danger: true,
  });
  if (!ok) return;
  try {
    const res = await api(`/api/cognition/map-keys?provider=${encodeURIComponent(provider)}`, { method: 'DELETE' });
    if (res.snapshot) renderCognition(res.snapshot);
    const out = $(provider === 'amap' ? 'cog-amap-test-res' : 'cog-google-test-res');
    if (out) out.hidden = true;
    showToast(`已清除 ${label} 密钥`, 'ok');
  } catch (e) {
    showToast(`清除失败：${e.message}`, 'err');
  }
}

async function geocodeOwnerAddress() {
  const addr = $('cog-detail-address')?.value.trim() || '';
  if (!addr) {
    showToast('请先填写详细住址、小区或商圈地标', 'err');
    return;
  }
  const btn = $('btn-cog-geocode');
  if (btn) btn.disabled = true;
  try {
    const res = await api('/api/cognition/geocode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        address: addr,
        region_value: $('cog-region-value')?.value.trim() || '',
        provider: $('cog-map-provider')?.value || 'auto',
        sync_weather: !!$('cog-sync-weather')?.checked,
      }),
    });
    if (res.snapshot) renderCognition(res.snapshot);
    showToast(`精准坐标解析成功：${res.geocode?.formatted_address || addr}`, 'ok');
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`解析坐标失败：${e.message}`, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function testCognitionNearby() {
  const kw = $('cog-nearby-kw')?.value.trim() || '奶茶';
  const out = $('cog-nearby-res');
  if (out) {
    out.hidden = false;
    out.className = 'cred-test-result';
    out.textContent = `正在查询主人住址周边「${kw}」…`;
  }
  try {
    const res = await fetch('/api/cognition/nearby-test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keyword: kw, radius_m: 2000 }),
    }).then((r) => r.json());
    if (out) {
      out.hidden = false;
      out.className = `cred-test-result ${res.ok ? 'ok' : 'err'}`;
      out.textContent = res.summary || res.error || (res.ok ? '查询成功' : '查询失败');
    }
  } catch (e) {
    if (out) {
      out.hidden = false;
      out.className = 'cred-test-result err';
      out.textContent = `查询失败：${e.message}`;
    }
  }
}

async function refreshCognitionImpression() {
  const btn = $('btn-cog-refresh-imp');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '大肥鱼正在翻手账写印象…';
  }
  petReact('impression_refreshing', { targetEl: btn });
  try {
    const res = await api('/api/cognition/impression/refresh', { method: 'POST' });
    if (res.snapshot) renderCognition(res.snapshot);
    showToast('大肥鱼已写好全新手账印象啦！', 'ok');
    petReact('impression_refreshed', { targetEl: btn });
    await refreshAll({ silent: true });
  } catch (e) {
    showToast(`刷新印象失败：${e.message}`, 'err');
    petReact('error', { targetEl: btn });
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '让大肥鱼重写印象';
    }
  }
}

/* ==================== 启动引导 ==================== */
(async function init() {
  bindEvents();
  window.DafeiyuPet?.init?.();
  const navBreakpoint = window.matchMedia('(max-width: 900px)');
  navBreakpoint.addEventListener('change', () => setMobileSidebar(false));
  window.addEventListener('hashchange', () => switchTab(location.hash.slice(1), { updateHash: false }));
  try { $('auto-sync').checked = localStorage.getItem('dafeiyu.autoSync') !== 'off'; } catch {}
  $('auto-sync').addEventListener('change', (e) => {
    try { localStorage.setItem('dafeiyu.autoSync', e.target.checked ? 'on' : 'off'); } catch {}
  });
  setInterval(() => {
    if (!document.hidden && (state.activeTab === 'overview' || state.activeTab === 'models') && $('auto-sync').checked && !$('backdrop').classList.contains('open'))
      refreshAll({ silent: true });
  }, 30000);
  setInterval(() => {
    if (!document.hidden && state.activeTab === 'overview') tickSpacetimeClocks();
  }, 1000);
  setMobileSidebar(false);
  renderQuota(null);
  switchTab(location.hash.slice(1) || 'overview', { updateHash: false });
  await refreshAll({ silent: true });
})();
