/* 只在主人打开日记时读取内容，不随总览轮询，也不写入浏览器存储。 */
window.FishNotebook = (() => {
  const labels = { term: '黑话', nickname: '称呼', phrase: '口头禅' };
  let snapshot = null;
  let requestId = 0;
  let activeTab = 'notes';
  let reminders;
  let pending = false;
  let draftVersion = '';

  function node(tag, cls, text) {
    const element = document.createElement(tag);
    element.className = cls;
    element.textContent = text;
    return element;
  }

  function action(text, handler, style = 'btn btn-secondary btn-sm') {
    const button = node('button', style, text);
    button.type = 'button';
    button.addEventListener('click', handler);
    return button;
  }

  function updateForm() {
    const kind = $('book-kind').value;
    const term = $('book-term');
    const meaning = $('book-meaning');
    term.maxLength = kind === 'nickname' ? 20 : 30;
    term.minLength = kind === 'nickname' ? 1 : 2;
    term.placeholder = { term: '例如 充电', nickname: '私聊时怎么称呼你', phrase: '例如 没毛病呀' }[kind];
    meaning.hidden = meaning.disabled = kind !== 'term';
    $('book-form-hint').textContent = {
      term: '同名黑话会更新含义。', nickname: '只保留一个称呼，群聊不变。', phrase: '只在聊天时参考语气。',
    }[kind];
  }

  function fill(kind, term, meaning = '') {
    $('book-kind').value = kind;
    $('book-term').value = term;
    $('book-meaning').value = meaning;
    draftVersion = snapshot.revision;
    updateForm();
    (kind === 'term' ? $('book-meaning') : $('book-term')).focus();
  }

  function render(data) {
    snapshot = data;
    $('book-content').hidden = !data.bound;
    $('book-status').textContent = data.bound ? '仅限已绑定的主人私聊' : '请先绑定 QQ 私聊主人，再打开日记。';
    $('book-days').replaceChildren();
    $('book-story-meta').replaceChildren();
    $('book-story-body').replaceChildren();
    $('book-story-wrap').hidden = true;
    $('book-quotes-head').hidden = true;
    $('book-lines').replaceChildren();
    $('book-words').replaceChildren();
    $('book-suggestions').replaceChildren();
    if (!data.bound) {
      $('book-form').reset();
      draftVersion = '';
      updateForm();
      return;
    }
    $('book-words-enabled').checked = data.words_enabled;
    const currentDay = data.page?.day || data.today || '';
    $('book-day').value = currentDay;
    for (const day of data.days.slice(0, 7)) {
      const btn = action(day.slice(5).replace('-', '/'), () => load(day), 'filter-pill');
      btn.title = day;
      btn.setAttribute('aria-pressed', String(day === data.page?.day));
      btn.classList.toggle('active', day === data.page?.day);
      $('book-days').append(btn);
    }
    const story = data.page?.story || null;
    const entries = data.page?.entries || [];
    const genBtn = $('book-generate');
    if (genBtn) {
      genBtn.disabled = !currentDay;
      genBtn.textContent = story ? '重新写一篇' : '写当日日记';
      genBtn.className = story ? 'btn btn-secondary btn-sm' : 'btn btn-primary btn-sm';
    }
    if (story) {
      $('book-title').textContent = story.title;
      $('book-story-wrap').hidden = false;
      $('book-story-meta').append(
        node('span', 'tabular muted', story.day),
        node('span', 'badge book-src-badge', story.mode === 'fallback' ? '离线整理' : '大肥鱼执笔'),
        node('span', 'muted', story.source_turn_count > 0 ? '主线 · ' + story.source_turn_count + ' 条互动' : '主线 · 等主人消息'),
      );
      const cleanStory = typeof window.qqFacePlainText === 'function' ? window.qqFacePlainText(story.story) : story.story;
      for (const para of cleanStory.split(/\n+/).map(s => s.trim()).filter(Boolean)) {
        $('book-story-body').append(node('p', '', para));
      }
    } else {
      $('book-title').textContent = entries.length ? data.page.title : '留给下一件小事';
    }
    $('book-quotes-head').hidden = !(story && entries.length);
    for (const entry of entries) {
      const block = node('div', 'book-line', '');
      const row = node('div', 'book-row', '');
      const remove = action('移除', () => confirmDelete('remove_entry', entry.id), 'btn btn-ghost btn-sm');
      remove.setAttribute('aria-label', '移除 ' + entry.time + ' 的日记片段');
      row.append(node('time', 'tabular', entry.time), remove);
      const cleanText = typeof window.qqFacePlainText === 'function' ? window.qqFacePlainText(entry.text) : entry.text;
      block.append(row, node('p', '', '你说「' + cleanText + '」'));
      $('book-lines').append(block);
    }
    if (!story && data.page?.closing) $('book-lines').append(node('p', 'muted', data.page.closing));
    if (!story && !entries.length) {
      $('book-lines').append(node('p', 'muted', '这页还是空白。和大肥鱼聊聊刚刚发生的事，或点「写当日日记」记下这一天吧。'));
    }

    $('book-count').textContent = data.words.length + ' / 100';
    const extractBtn = $('book-extract-btn');
    const extractDesc = $('book-extract-desc');
    if (data.memory_extracted) {
      const cnt = Number(data.memory_extracted_count || 0);
      extractDesc.textContent = `已完成一次性历史记忆提炼（共写入 ${cnt} 条，已锁定不再重复消耗额度）。`;
      extractBtn.hidden = true;
      extractBtn.disabled = true;
    } else {
      extractDesc.textContent = '想把老记忆里的专属黑话、称呼和口头禅补进来？可从私聊长期记忆一次性提炼（仅支持一次）。';
      extractBtn.hidden = false;
      extractBtn.disabled = false;
      extractBtn.textContent = '从记忆提炼（仅一次）';
    }
    if (data.suggestions.length) {
      $('book-suggestions').append(node('span', 'muted', '常说的短句，点选后保存为口头禅'));
      for (const phrase of data.suggestions) {
        $('book-suggestions').append(action(phrase, () => fill('phrase', phrase), 'filter-pill'));
      }
    }
    const sourceLabels = { memory: '记忆提炼', auto: '自动学习' };
    for (const word of data.words) {
      const row = node('div', 'book-item', '');
      const copy = node('div', 'book-copy', '');
      const meta = node('div', 'book-copy-meta', '');
      meta.append(node('small', 'muted', labels[word.kind]));
      if (sourceLabels[word.source]) {
        meta.append(node('span', 'badge book-src-badge', sourceLabels[word.source]));
      }
      copy.append(meta, node('strong', '', word.term));
      if (word.meaning) copy.append(node('p', '', word.meaning));
      const buttons = node('div', 'row', '');
      if (word.kind !== 'phrase') {
        buttons.append(action('修改', () => {
          fill(word.kind, word.term, word.meaning);
          if (word.kind === 'term') $('book-meaning').select();
        }));
      }
      buttons.append(action('删除', () => confirmDelete('remove_word', word.id), 'btn btn-ghost btn-sm'));
      row.append(copy, buttons);
      $('book-words').append(row);
    }
    if (!data.words.length) $('book-words').append(node('p', 'muted', '还没有词条。试试写下第一句黑话。'));
  }

  async function load(day = $('book-day').value) {
    const id = ++requestId;
    try {
      const data = await api('/api/notebook' + (day ? '?day=' + encodeURIComponent(day) : ''));
      if (id === requestId) render(data);
    } catch (e) {
      if (id !== requestId) return;
      $('book-content').hidden = true;
      $('book-status').textContent = '日记未同步，请刷新。';
      showToast(e.message, 'err');
    }
  }

  async function change(payload, revision = snapshot?.revision) {
    if (pending || !snapshot?.bound) return;
    pending = true;
    ++requestId;
    $('book-content').inert = true;
    try {
      const response = await api('/api/notebook', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...payload, revision}),
      });
      if (payload.op === 'save') {
        $('book-form').reset();
        draftVersion = '';
        updateForm();
      }
      showToast(response.message, 'ok');
    } catch (e) {
      showToast(e.message, 'err');
    } finally {
      await load();
      pending = false;
      $('book-content').inert = false;
    }
  }

  async function generateStory() {
    if (pending || !snapshot?.bound) return;
    const targetDay = $('book-day').value || snapshot.page?.day || snapshot.today || '';
    if (!targetDay) return;
    const version = snapshot.revision;
    pending = true;
    ++requestId;
    const btn = $('book-generate');
    btn.disabled = true;
    btn.textContent = '正在写日记…';
    $('book-content').inert = true;
    try {
      const response = await api('/api/notebook/diary/generate', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({day: targetDay, revision: version}),
      });
      showToast(response.message, 'ok');
    } catch (e) {
      showToast(e.message, 'err');
    } finally {
      await load(targetDay);
      pending = false;
      $('book-content').inert = false;
    }
  }

  async function extractFromMemories() {
    if (pending || !snapshot?.bound || snapshot.memory_extracted) return;
    const version = snapshot.revision;
    const sure = await askConfirm({
      title: '从历史私聊记忆提炼词条（仅一次）？',
      desc: '只读取你已绑定私聊的长期记忆，提炼出的黑话、称呼和口头禅会直接写入词典并标明「记忆提炼」，不满意可随时删改。提炼完成后将永久锁定，不再重复执行。',
      okText: '开始提炼',
    });
    if (!sure) return;
    pending = true;
    ++requestId;
    const btn = $('book-extract-btn');
    btn.disabled = true;
    btn.textContent = '提炼中…';
    $('book-content').inert = true;
    try {
      const response = await api('/api/notebook/extract-memories', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({revision: version}),
      });
      showToast(response.message, 'ok');
    } catch (e) {
      showToast(e.message, 'err');
    } finally {
      await load();
      pending = false;
      $('book-content').inert = false;
    }
  }

  async function confirmDelete(op, id) {
    const diary = op === 'remove_entry';
    const version = snapshot.revision;
    const sure = await askConfirm({
      title: diary ? '从日记中移除这句话？' : '删除这个词条？',
      desc: diary ? '原始对话不变，当天若有其他合适的短句，会自动补入。' : '下次私聊不再参考这个词条，原聊天记录不变。',
      okText: diary ? '移除' : '删除',
    });
    if (sure) await change({op, id}, version);
  }

  function loadCurrent() {
    return activeTab === 'tasks' ? reminders.load() : load();
  }

  function init() {
    reminders = window.FishReminders({node, action});
    const tabs = ['notes', 'tasks'];
    function selectTab(name) {
      activeTab = name;
      for (const tab of tabs) {
        const button = $('book-' + tab + '-tab');
        button.classList.toggle('active', tab === name);
        button.setAttribute('aria-selected', String(tab === name));
        button.tabIndex = tab === name ? 0 : -1;
        $('book-' + tab + '-panel').hidden = tab !== name;
      }
      loadCurrent();
    }
    for (const tab of tabs) {
      const button = $('book-' + tab + '-tab');
      button.addEventListener('click', () => selectTab(tab));
      button.addEventListener('keydown', e => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
        e.preventDefault();
        const dest = e.key === 'Home' ? 'notes' : e.key === 'End' ? 'tasks' : tabs[1 - tabs.indexOf(tab)];
        selectTab(dest);
        $('book-' + dest + '-tab').focus();
      });
    }
    $('book-refresh').addEventListener('click', loadCurrent);
    $('book-latest').addEventListener('click', () => load(''));
    $('book-generate').addEventListener('click', generateStory);
    $('book-day').addEventListener('change', () => load());
    $('book-kind').addEventListener('change', updateForm);
    $('book-words-enabled').addEventListener('change', () => change({
      op: 'options',
      words_enabled: $('book-words-enabled').checked,
    }));
    $('book-extract-btn').addEventListener('click', extractFromMemories);
    $('book-form').addEventListener('input', () => { draftVersion = snapshot?.revision; });
    $('book-form').addEventListener('submit', e => {
      e.preventDefault();
      change({op: 'save', kind: $('book-kind').value, term: $('book-term').value,
        meaning: $('book-meaning').value}, draftVersion || snapshot?.revision);
    });
  }

  return {
    init,
    load(tab) {
      if ((tab === 'tasks' || tab === 'notes') && tab !== activeTab) {
        $('book-' + tab + '-tab').click();
      } else {
        return loadCurrent();
      }
    },
  };
})();
