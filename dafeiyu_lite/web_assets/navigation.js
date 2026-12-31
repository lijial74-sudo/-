/* Native modal keeps tab focus inside the palette and restores it on dismissal. */
(() => {
  const dialog = $('quick-nav');
  const input = $('quick-query');
  const results = $('quick-results');
  // 只索引固定入口，不读取表单、对话、凭据或个人记忆。
  const keywords = {
    overview: '状态 网关 运行 首页', models: '引擎 模型 管理', cognition: '认知 陪伴',
    notebook: '日记 当日日记 手账 手帐 每日回忆', persona: '性格 设定 提示词 markdown 模板 人设',
    stickers: '表情包 图片 贴纸', memories: '记忆 历史', integrations: '插件 扩展 拓展',
    guardrails: '安全 合规', sandbox: '对话 测试 聊天', changelog: '版本 更新 日志',
    rsi: '递归 自我改进 沙箱 自修 体检 补丁 账本 code-rsi',
  };
  const pages = Object.entries(COVER_COPY).map(([tab, [title]]) => ({
    tab, title, search: [title, tab, keywords[tab]].join(' ').toLowerCase(),
  }));
  const shortcuts = [
    ['overview', '推理记录与送达详情', 'inference-history', '延迟 token 日志 秒 队列'],
    ['overview', '订阅配额', 'quota-title', '额度 余量 双池'],
    ['overview', '两地时间', 'btn-edit-spacetime', '时区 时间差'],
    ['models', '模型调度', 'models-subtabs', '主模型 智能 调度模式', 'dispatch'],
    ['models', '高级调度参数', 'dispatch-advanced-fold', '分档 思考强度 任务档位 难度 阈值', 'dispatch'],
    ['models', '低额度自动省电', 'dispatch-saver-card', '节省 省电', 'dispatch'],
    ['models', '容灾路由', 'dispatch-failover-card', '备用 故障 切换 回退 脉搏', 'dispatch'],
    ['models', '决策与联网', 'models-subtabs', '联网审核 decision 搜索 质检', 'review'],
    ['models', '向量检索', 'btn-vec-rebuild', 'embedding 索引 向量模型', 'review'],
    ['models', 'API 接入凭据', 'models-subtabs', 'ai studio 密钥 key 接口', 'credentials'],
    ['notebook', '日记与词典', 'book-notes-tab', '当日日记 手账 手帐 回忆 每日回忆 黑话 小词典 口头禅 称呼 自动学习', 'notes'],
    ['notebook', '提醒与关心', 'book-tasks-tab', '待办 任务 问候 取消', 'tasks'],
    ['cognition', '初识日期与会话共享', 'life-bond', '第一次 认识 相识 年龄 生日 纪念 群聊 私聊 记忆互通 隔离'],
    ['cognition', '生活与互动', 'life-interact-bar', '投喂 心情 精力 饱腹感 陪伴 冷却'],
    ['cognition', '地址与位置', 'cog-maps-ready-badge', '地图 驻地 经纬度 天气'],
    ['cognition', '回复风格', 'cog-tune-reply-len', '语气 长度 话痨'],
    ['memories', '聊天记录', 'hist-search', '对话 历史 搜索消息'],
    ['cognition', '大肥鱼眼中的你', 'btn-cog-save-imp', '印象 手账'],
    ['memories', '上下文与记忆整理', 'mem-rolling-summary', '长窗口 摘要 自动整理'],
    ['memories', '记忆图谱', 'mem-graph-summary-badge', '海马体 实体档案'],
    ['memories', '记忆备份', 'mem-bak-summary-badge', '导出 导入 恢复'],
    ['memories', '持久化记忆', 'mem-count-badge', '长期记忆 分级'],
    ['guardrails', '请求限流', 'gr-max-hour', '速率 上限'],
    ['guardrails', 'QQ 官方接口', 'gr-qq-private-ms', '私聊 群聊 回复 正在输入'],
    ['integrations', '已安装的拓展', 'int-catalog-filters', '已安装 插件 连接'],
    ['changelog', 'GitHub 仓库同步', 'updater-title', '自动同步 自动更新 自动部署 回滚 升级'],
    ['rsi', '有限自我改进与 24 小时巡检', 'rsi-card-title', '递归自我改进 有限 完全 元策略 巡检 体检 门禁'],
    ['rsi', '有限自我改进方案（逐条审批）', 'rsi-proposals-title', '提案 方案 同意 测试 上线 回滚 bug 新功能'],
    ['rsi', '建议与问题箱（聊天收集与提交）', 'rsi-feedback-title', '建议 问题 反馈 聊天 收集 吐槽 愿望'],
    ['rsi', '沙箱基准实验与账本审计', 'rsi-advanced-title', 'ledger m0 m1 统计 发现 diff'],
  ].map(([tab, title, target, aliases, subtab]) => ({
    tab, title, target, subtab, search: [title, aliases, COVER_COPY[tab][0]].join(' ').toLowerCase(),
  }));
  for (const [id, name] of Object.entries({
    spotify: 'Spotify', steam: 'Steam', bilibili: '哔哩哔哩 B站', weather: '天气与空气质量',
    wiki_moegirl: '萌娘百科与维基百科', x_watcher: 'X 推文提醒',
  })) {
    shortcuts.push({
      tab: 'integrations', title: name, target: 'catalog-search', plugin: id,
      search: [name, id, pluginNotes[id]].join(' ').toLowerCase(),
    });
  }
  shortcuts.push({
    tab: 'overview',
    title: '2027 新年彩蛋 · 大肥鱼大闹后台',
    badge: '互动彩蛋',
    action: () => window.NewYear2027?.play?.(),
    search: '2027 新年彩蛋 大肥鱼大闹后台 新年 2027 彩蛋 大闹后台 烟花 过年 重播'.toLowerCase(),
  });
  let index = 0;
  let matches = [];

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
    const terms = query.split(/\s+/);
    matches = query ? [...pages, ...shortcuts]
      .filter(entry => terms.every(term => entry.search.includes(term)))
      .sort((a, b) => Number(b.title.toLowerCase().includes(query)) - Number(a.title.toLowerCase().includes(query)))
      : pages;
    results.replaceChildren();
    matches.forEach((entry, i) => {
      const row = document.createElement('div');
      row.id = 'jump-' + i;
      row.dataset.jump = i;
      row.setAttribute('role', 'option');
      const icon = document.querySelector(`.nav-item[data-tab="${entry.tab}"] svg`);
      if (icon) row.append(icon.cloneNode(true));
      row.append(entry.title);
      if (entry.badge || entry.target || entry.tab === state.activeTab) {
        const tag = document.createElement('small');
        tag.textContent = entry.badge || (entry.target ? COVER_COPY[entry.tab][0] : '当前页面');
        row.append(tag);
      }
      results.append(row);
    });
    $('quick-empty').hidden = !!results.childElementCount;
    results.scrollTop = 0;
    select(0);
  }

  function jump(row) {
    const entry = row && matches[Number(row.dataset.jump)];
    if (!entry) return;
    if (typeof entry.action === 'function') {
      dialog.close();
      entry.action();
      return;
    }
    const {tab, subtab, target, plugin} = entry;
    dialog.close();
    if (state.activeTab !== tab) switchTab(tab, {subtab});
    else if (tab === 'models' && subtab) switchModelsSubtab(subtab);
    else if (tab === 'notebook' && subtab) $('book-' + subtab + '-tab').click();
    if (tab === 'integrations' && target) {
      const filter = plugin ? 'available' : 'installed';
      document.querySelector(`[data-int-filter="${filter}"]`).click();
      if (plugin) {
        $('catalog-search').value = plugin;
        renderIntegrationCatalog(state.intCatalog);
      }
    }

    const el = $(target || 'page-title');
    workspaceSections.reveal(el);
    for (let p = el; p; p = p.parentElement) {
      if (p.tagName === 'DETAILS') p.open = true;
    }
    const focus = el?.getClientRects().length ? el : $('page-title');
    // 聚焦标题或现有控件，不自动触发任何开关、保存或安装。
    const anchor = focus.matches('details') ? focus.querySelector('summary') : focus;
    if (anchor.tabIndex === -1 && !anchor.hasAttribute('tabindex')) anchor.tabIndex = -1;
    anchor.focus({preventScroll: true});
    if (anchor.id === 'page-title') window.scrollTo(0, 0);
    else anchor.scrollIntoView({block: anchor.offsetHeight > innerHeight / 2 ? 'start' : 'center'});
  }

  function open() {
    if ($('backdrop').classList.contains('open') || document.querySelector('[role="dialog"].open,dialog[open]')) return;
    $('console-controls').open = false;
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
