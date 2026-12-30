/* 私聊手账子页。仅在用户打开时读取，不把任务内容放进总览或浏览器存储。 */
window.FishReminders = ({node, action}) => {
  const cycle = {once: '单次', daily: '每天', weekdays: '工作日', weekly: '每周'};
  const types = {reminder: '提醒', care: '约定问候', auto: '自动关心'};
  let snapshot = null;
  let editing = null;
  let draftVersion = '';
  let requestId = 0;
  let pending = false;
  let history = false;

  function feedback(text, error = false) {
    const box = $('task-feedback');
    box.textContent = text;
    box.hidden = !text;
    box.classList.toggle('is-error', error);
  }

  function setDraft(task) {
    editing = task?.id || null;
    draftVersion = task ? snapshot.revision : '';
    $('task-heading').textContent = task ? '修改 #' + task.id : '约个时间';
    $('task-instruction').textContent = task ? '修改时间和内容，重复提醒请保留周期。' : '像在 QQ 里一样，告诉我时间和事情。';
    $('task-value').value = task ? task.edit_time + ' ' + task.content : '';
    $('task-submit').textContent = task ? '保存修改' : '添加提醒';
    $('task-discard').hidden = !task;
    $('task-samples').hidden = !!task;
    $('task-hint').textContent = task ? '保存后按当前主人时区计算，覆盖已推迟的时间。' : '点击示例可填入。工作日指周一至周五。';
    feedback('');
    if (task) {
      $('task-heading').scrollIntoView({block: 'center'});
      $('task-value').focus({preventScroll: true});
    }
  }

  function renderTask(task) {
    const area = node('article', 'task-item', '');
    const heading = node('div', 'book-row', '');
    const title = node('strong', '', task.content);
    const status = node('span', 'badge', task.label);
    if (task.overdue) status.classList.add('task-due');
    const tag = '#' + task.id + ' · ' + types[task.kind] + ' · ' + cycle[task.repeat];
    heading.append(node('span', 'muted tabular', tag), status);
    const when = node('time', 'tabular', task.due + (task.timezone !== snapshot.timezone ? ' · ' + task.timezone : ''));
    area.append(heading, title, when);
    if (task.attempted && task.state === 'pending' && !task.busy) {
      area.append(node('small', 'muted', 'QQ 主动消息未获确认，等下次私聊。'));
    }
    if (task.delivered) {
      const how = task.via === 'reply' ? '随私聊回复' : '主动私信';
      area.append(node('small', 'muted', '上次 QQ 回执 · ' + task.delivered + ' · ' + how));
    }
    const controls = node('div', 'book-chips', '');
    const id = task.id;
    if (history) {
      controls.append(action('删除记录', () => confirmAction(task, 'delete'), 'btn btn-ghost btn-sm'));
    } else if (!task.busy) {
      if (task.kind !== 'auto') controls.append(action('修改', () => setDraft(task)));
      controls.append(action('推迟 10 分钟', () => change({op: 'snooze', id, value: '10分钟'})));
      if (task.repeat !== 'once') {
        controls.append(action('跳过本次', () => change({op: 'skip', id})));
      }
      if (task.kind !== 'auto') {
        controls.append(action(task.repeat === 'once' ? '完成' : '完成并结束',
          () => task.repeat === 'once' ? change({op: 'complete', id}) : confirmAction(task, 'complete')));
      }
      controls.append(action('取消', () => confirmAction(task, 'cancel'), 'btn btn-ghost btn-sm'));
    }
    area.append(controls);
    $('task-list').append(area);
  }

  function filter(ended) {
    history = ended;
    for (const [key, active] of [['task-open', !history], ['task-history', history]]) {
      $(key).classList.toggle('active', active);
      $(key).setAttribute('aria-pressed', String(active));
    }
    const tasks = snapshot.tasks.filter(t => ['done', 'cancelled'].includes(t.state) === history);
    $('task-count').textContent = tasks.length + ' 项';
    $('task-list').replaceChildren();
    tasks.forEach(renderTask);
    if (!tasks.length) {
      const empty = node('div', 'book-paper task-empty', '');
      empty.append(node('strong', '', history ? '还没有已结束的提醒' : '暂时没有待办'),
        node('p', 'muted', history ? '完成或取消的事项会放在这里。' : '有要记的事？点一个示例试试。'));
      $('task-list').append(empty);
    }
    $('task-foot').textContent = history ? '最多保留最近结束的 30 项。删除记录不会撤回已发的 QQ 消息。'
      : '在 QQ 私聊发「提醒列表」查编号，再发「推迟提醒 1 10分钟」或「完成提醒 1」。';
  }

  function render(data) {
    snapshot = data;
    $('task-content').hidden = !data.bound;
    if (!data.bound) {
      $('task-status').textContent = '请先绑定 QQ 私聊主人。';
      $('task-list').replaceChildren();
      setDraft(null);
      return;
    }
    $('task-status').textContent = data.ready ? 'QQ 已连接 · 仅发给主人私聊' : 'QQ 当前未连接，提醒保留在本地。';
    $('task-zone').textContent = data.timezone || '请先设置主人时区';
    $('task-push').disabled = !data.authorized;
    $('task-push').checked = data.authorized && data.push_enabled;
    $('task-care').checked = data.care_enabled;
    $('task-mode').textContent = !data.authorized
      ? '管理员尚未确认 QQ 官方主动消息权限。到点后会在你下次正常私聊、回复有空位时提醒，不能保证准时。'
      : data.push_enabled
        ? '到点后尝试主动发送。没有收到 QQ 确认时，等下次正常私聊再提醒。QQ 回执不代表已读。'
        : '到点后等你下次正常私聊再提醒。若 QQ 账号有主动消息权限且接收方同意，可开启主动私信。';
    filter(history);
  }

  async function load() {
    const current = ++requestId;
    try {
      const data = await api('/api/reminders');
      if (current === requestId) render(data);
    } catch (e) {
      if (current !== requestId) return;
      $('task-content').hidden = true;
      $('task-status').textContent = '提醒未同步，请刷新日记。';
      showToast(e.message, 'err');
    }
  }

  async function change(payload, revision = snapshot?.revision) {
    if (pending || !snapshot?.bound) return;
    pending = true;
    ++requestId;
    $('task-content').inert = true;
    try {
      const response = await api('/api/reminders', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({...payload, revision}),
      });
      if (['create', 'edit'].includes(payload.op) || (editing && editing === payload.id)) {
        setDraft(null);
        history = false;
      }
      feedback(response.message);
    } catch (e) {
      feedback(e.message, true);
    } finally {
      await load();
      pending = false;
      $('task-content').inert = false;
    }
  }

  async function confirmAction(task, op) {
    const version = snapshot.revision;
    const label = {cancel: '取消提醒', delete: '删除记录', complete: '结束重复提醒'}[op];
    const sure = await askConfirm({
      title: label + ' #' + task.id + '？',
      desc: op === 'delete' ? '将删除本地记录，此操作无法撤销。' : '该项将移至已结束，之后不会再提醒。',
      okText: label,
    });
    if (sure) await change({op, id: task.id}, version);
  }

  function settings() {
    change({op: 'options', push_enabled: $('task-push').checked, care_enabled: $('task-care').checked});
  }

  $('task-open').addEventListener('click', () => filter(false));
  $('task-history').addEventListener('click', () => filter(true));
  $('task-discard').addEventListener('click', () => setDraft(null));
  $('task-push').addEventListener('change', settings);
  $('task-care').addEventListener('change', settings);
  $('task-value').addEventListener('input', () => { draftVersion = snapshot?.revision; });
  for (const sample of $('task-samples').querySelectorAll('button')) {
    sample.addEventListener('click', () => {
      $('task-value').value = sample.textContent;
      draftVersion = snapshot.revision;
      $('task-value').focus();
    });
  }
  $('task-form').addEventListener('submit', event => {
    event.preventDefault();
    change({op: editing ? 'edit' : 'create', id: editing, value: $('task-value').value.trim()},
      draftVersion || snapshot?.revision);
  });

  return {load};
};
