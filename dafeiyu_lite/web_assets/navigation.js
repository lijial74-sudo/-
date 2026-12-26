/* Native modal keeps tab focus inside the palette and restores it on dismissal. */
(() => {
  const dialog = $('quick-nav');
  const input = $('quick-query');
  const results = $('quick-results');
  const keywords = {
    overview: '配额 状态 网关 时区 运行', models: '模型 接口 API 凭据 路由',
    cognition: '地图 地址 位置', persona: '性格 设定', stickers: '表情 图片',
    memories: '记忆 消息 历史', integrations: '插件 拓展 Spotify Steam B站 天气 百科',
    guardrails: '安全 限流', sandbox: '对话 测试 聊天', changelog: '版本 更新',
  };
  const entries = Object.entries(TAB_TITLES).map(([tab, title]) => ({
    tab, title, icon: document.querySelector(`.nav-item[data-tab="${tab}"] svg`),
    search: [title, tab, keywords[tab]].join(' ').toLowerCase(),
  }));
  let index = 0;

  function select(i) {
    const nodes = results.children;
    if (!nodes.length) {
      input.removeAttribute('aria-activedescendant');
      return;
    }
    index = (i + nodes.length) % nodes.length;
    for (const el of nodes) el.setAttribute('aria-selected', String(el === nodes[index]));
    input.setAttribute('aria-activedescendant', nodes[index].id);
    nodes[index].scrollIntoView({ block: 'nearest' });
  }

  function render() {
    const query = input.value.trim().toLowerCase();
    results.replaceChildren();
    for (const entry of entries.filter(x => x.search.includes(query))) {
      const row = document.createElement('div');
      row.id = 'jump-' + entry.tab;
      row.dataset.jump = entry.tab;
      row.setAttribute('role', 'option');
      row.append(entry.icon.cloneNode(true), entry.title);
      if (entry.tab === state.activeTab) {
        const tag = document.createElement('small');
        tag.textContent = '当前页面';
        row.append(tag);
      }
      results.append(row);
    }
    $('quick-empty').hidden = !!results.childElementCount;
    results.scrollTop = 0;
    select(0);
  }

  function jump(row) {
    if (!row) return;
    dialog.close();
    if (row.dataset.jump !== state.activeTab) switchTab(row.dataset.jump);
    $('page-title').focus({preventScroll: true});
  }

  function open() {
    if ($('backdrop').classList.contains('open') || document.querySelector('[role="dialog"].open')) return;
    input.value = '';
    dialog.showModal();
    render();
    input.focus();
  }

  $('btn-quick-nav').addEventListener('click', open);
  $('quick-close').addEventListener('click', () => dialog.close());
  input.addEventListener('input', render);
  results.addEventListener('click', e => jump(e.target.closest('[data-jump]')));
  dialog.addEventListener('click', e => {
    if (e.target === dialog) dialog.close();
  });
  document.addEventListener('keydown', e => {
    if (e.isComposing) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (!e.repeat) dialog.open ? dialog.close() : open();
    } else if (dialog.open && e.target === input) {
      if (e.key === 'Enter') {
        e.preventDefault();
        jump(results.children[index]);
      } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        select(index + (e.key === 'ArrowDown' ? 1 : -1));
      }
    }
  });
})();
