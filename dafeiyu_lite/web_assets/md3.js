/* 大肥鱼 Lite · Material Design 3 主题切换、顶栏层级与指针水波纹模块
 * 设计令牌与动效曲线参考 Google material-components/material-web (Apache-2.0)
 * 零外部依赖、零 inline handler、兼容严格 CSP 与首帧零闪烁切换。
 */
(() => {
  'use strict';

  const STORAGE_KEY = 'dafeiyu-md3-theme';
  const RAIL_STORAGE_KEY = 'dafeiyu-g-rail-collapsed';
  const VALID_MODES = ['auto', 'light', 'dark'];
  const THEME_META_COLOR = {
    light: '#F0F4F9',
    dark: '#131314',
  };
  const MODE_LABELS = {
    auto: '跟随系统',
    light: '浅色模式',
    dark: '深色模式',
  };
  const RIPPLE_SELECTOR = [
    '.btn:not(:disabled)',
    '.nav-item',
    '.seg-tab',
    '.filter-pill',
    '.int-drawer-tab',
    '.scope-pill',
    '#phone-dock button',
    '.shelf-tabs button',
    '.pet-menu-chip',
    '.pet-menu-item',
    '.dyn-mode-card',
    '.picker-family-card',
    '.model-slot-card:not(.is-readonly)',
    '.theme-seg-btn',
    '#btn-rail-toggle',
    '#btn-quick-nav',
    '#btn-theme-cycle',
  ].join(', ');

  const root = document.documentElement;
  const darkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  const reduceMotionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;

  function readStoredMode() {
    try {
      const val = window.localStorage.getItem(STORAGE_KEY);
      if (VALID_MODES.includes(val)) return val;
    } catch (_err) {
      /* 隐私模式或受限环境降级为跟随系统 */
    }
    return 'auto';
  }

  function writeStoredMode(mode) {
    try {
      window.localStorage.setItem(STORAGE_KEY, mode);
    } catch (_err) {
      /* 忽略存储失败 */
    }
  }

  function resolveTheme(mode) {
    if (mode === 'light' || mode === 'dark') return mode;
    return darkQuery && darkQuery.matches ? 'dark' : 'light';
  }

  function updateThemeColorMeta(resolved) {
    const color = THEME_META_COLOR[resolved] || THEME_META_COLOR.light;
    let meta = document.querySelector('meta[name="theme-color"]');
    if (!meta) {
      meta = document.createElement('meta');
      meta.setAttribute('name', 'theme-color');
      document.head.appendChild(meta);
    }
    meta.setAttribute('content', color);
  }

  function syncThemeControls(mode, resolved) {
    const cycleBtn = document.getElementById('btn-theme-cycle');
    if (cycleBtn) {
      const nextMode = VALID_MODES[(VALID_MODES.indexOf(mode) + 1) % VALID_MODES.length];
      const label = `主题：${MODE_LABELS[mode]}（当前${resolved === 'dark' ? '深色' : '浅色'}），点击切换为${MODE_LABELS[nextMode]}`;
      cycleBtn.setAttribute('title', label);
      cycleBtn.setAttribute('aria-label', label);
    }
    const switcher = document.getElementById('theme-switcher');
    if (switcher) {
      switcher.querySelectorAll('[data-theme-mode]').forEach((btn) => {
        const active = btn.dataset.themeMode === mode;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
      });
    }
  }

  function applyTheme(mode, persist) {
    const safeMode = VALID_MODES.includes(mode) ? mode : 'auto';
    const resolved = resolveTheme(safeMode);
    root.dataset.themeMode = safeMode;
    root.dataset.theme = resolved;
    updateThemeColorMeta(resolved);
    if (persist) writeStoredMode(safeMode);
    syncThemeControls(safeMode, resolved);
    return { mode: safeMode, resolved };
  }

  function readRailCollapsed() {
    try {
      return window.localStorage.getItem(RAIL_STORAGE_KEY) === '1';
    } catch (_err) {
      return false;
    }
  }

  function applyRailCollapsed(collapsed, persist) {
    root.classList.toggle('g-rail-collapsed', !!collapsed);
    if (persist) {
      try {
        window.localStorage.setItem(RAIL_STORAGE_KEY, collapsed ? '1' : '0');
      } catch (_err) {
        /* 忽略存储失败 */
      }
    }
    const toggleBtn = document.getElementById('btn-rail-toggle');
    if (toggleBtn) {
      const label = collapsed ? '展开导航栏' : '收起导航栏';
      toggleBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
      toggleBtn.setAttribute('title', label);
      toggleBtn.setAttribute('aria-label', label);
    }
  }

  // 首帧零闪烁同步初始化
  const initialMode = readStoredMode();
  applyTheme(initialMode, false);
  applyRailCollapsed(readRailCollapsed(), false);

  window.DafeiyuTheme = {
    getMode: () => root.dataset.themeMode || 'auto',
    getResolved: () => root.dataset.theme || resolveTheme('auto'),
    setMode: (mode) => applyTheme(mode, true),
    isRailCollapsed: () => root.classList.contains('g-rail-collapsed'),
    setRailCollapsed: (c) => applyRailCollapsed(!!c, true),
  };

  function bindTopbarScroll() {
    let ticking = false;
    const syncScroll = () => {
      ticking = false;
      const topbar = document.querySelector('.topbar');
      if (topbar) topbar.classList.toggle('is-scrolled', window.scrollY > 8);
    };
    const onScroll = () => {
      if (!ticking) {
        ticking = true;
        window.requestAnimationFrame(syncScroll);
      }
    };
    window.addEventListener('scroll', onScroll, { passive: true });
    syncScroll();
  }

  function bindRipple() {
    document.addEventListener('pointerdown', (ev) => {
      if (ev.button !== 0 && ev.pointerType === 'mouse') return;
      if (reduceMotionQuery && reduceMotionQuery.matches) return;
      const target = ev.target && ev.target.closest ? ev.target.closest(RIPPLE_SELECTOR) : null;
      if (!target || target.disabled || target.getAttribute('aria-disabled') === 'true') return;

      const rect = target.getBoundingClientRect();
      if (!rect.width || !rect.height) return;

      if (!target.classList.contains('md3-ripple-host')) {
        target.classList.add('md3-ripple-host');
      }

      const x = ev.clientX - rect.left;
      const y = ev.clientY - rect.top;
      const maxX = Math.max(x, rect.width - x);
      const maxY = Math.max(y, rect.height - y);
      const radius = Math.hypot(maxX, maxY);
      const size = Math.ceil(radius * 2);

      const wave = document.createElement('span');
      wave.className = 'md3-ripple-wave';
      wave.setAttribute('aria-hidden', 'true');
      wave.style.width = `${size}px`;
      wave.style.height = `${size}px`;
      wave.style.left = `${x - radius}px`;
      wave.style.top = `${y - radius}px`;
      target.appendChild(wave);

      let cleaned = false;
      const cleanup = () => {
        if (cleaned) return;
        cleaned = true;
        if (wave.parentNode) wave.parentNode.removeChild(wave);
      };
      wave.addEventListener('animationend', cleanup, { once: true });
      window.setTimeout(cleanup, 560);
    }, { passive: true });
  }

  function initDomBindings() {
    const mode = root.dataset.themeMode || readStoredMode();
    syncThemeControls(mode, resolveTheme(mode));
    applyRailCollapsed(root.classList.contains('g-rail-collapsed'), false);

    const railBtn = document.getElementById('btn-rail-toggle');
    if (railBtn) {
      railBtn.addEventListener('click', () => {
        applyRailCollapsed(!root.classList.contains('g-rail-collapsed'), true);
      });
    }

    const cycleBtn = document.getElementById('btn-theme-cycle');
    if (cycleBtn) {
      cycleBtn.addEventListener('click', () => {
        const cur = root.dataset.themeMode || 'auto';
        const next = VALID_MODES[(VALID_MODES.indexOf(cur) + 1) % VALID_MODES.length];
        applyTheme(next, true);
      });
    }

    const switcher = document.getElementById('theme-switcher');
    if (switcher) {
      switcher.addEventListener('click', (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest('[data-theme-mode]') : null;
        if (!btn) return;
        applyTheme(btn.dataset.themeMode, true);
      });
    }

    if (darkQuery) {
      const onSchemeChange = () => {
        if ((root.dataset.themeMode || 'auto') === 'auto') {
          applyTheme('auto', false);
        }
      };
      if (typeof darkQuery.addEventListener === 'function') {
        darkQuery.addEventListener('change', onSchemeChange);
      } else if (typeof darkQuery.addListener === 'function') {
        darkQuery.addListener(onSchemeChange);
      }
    }

    bindTopbarScroll();
    bindRipple();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initDomBindings, { once: true });
  } else {
    initDomBindings();
  }
})();
