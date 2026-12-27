'use strict';
const $ = id => document.getElementById(id);
const KINDS = {
  expense: '支出',
  income: '收入',
  refund: '退款（关联原消费）',
  rebate: '返现 / AA / 押金退回',
  transfer: '转账（不计收支）',
  excluded: '不计收支',
  duplicate: '重复（不计）',
};
const STATES = {
  pending: '待确认', deferred: '已暂缓', approved: '待写入', posted: '已入账',
  resolved: '已处理', sending: '写入中', uncertain: '写入待核对'
};
const PLATFORMS = { wechat: '微信', alipay: '支付宝', cmb: '招商银行' };
const money = n => (n / 100).toFixed(2);
let state, selected, busy = false;
let dashboardRoute = '#/', dashboardRevision = 0;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-LedgerLens': '1' },
    body: JSON.stringify(body),
  });
  const value = await response.json();
  if (!response.ok) throw Error(value.error || '操作未完成');
  return value;
}
async function guarded(fn) {
  if (busy) return;
  busy = true;
  try { await fn(); }
  catch (error) { alert(error.message); }
  finally { busy = false; }
}
function categoryList(kind) {
  const tax = state?.taxonomy || { expense: ['餐饮', '交通', '居住', '购物', '上贡', '人情', '工作垫付', '其他'], income: ['工资', '其他收入'] };
  return kind === 'income' ? tax.income : tax.expense;
}
function initialCategory(item) {
  const list = categoryList(item.kind);
  if (list.includes(item.display_category)) return item.display_category;
  if (list.includes(item.category)) return item.category;
  if (list.includes(item.suggested_category)) return item.suggested_category;
  return list[0];
}
function setOptions(select, values, current) {
  select.replaceChildren();
  for (const value of values) {
    const option = el('option', value);
    option.value = value;
    select.append(option);
  }
  select.value = values.includes(current) ? current : values[0];
}
async function refresh(keep = false) {
  state = await api('/ll/state');
  const pending = Math.max(0, (state.pending || 0) - (state.awaiting_ai || 0));
  $('notice').textContent = state.incomplete
    ? `待确认 ${pending} 笔 · 待写入 ${state.unsynced || 0} 笔。确认后点“写入月报”。`
    : `当前账单已处理完 · 已入账 ${state.posted || 0} 笔。`;
  $('count').textContent = pending ? `待确认 ${pending}` : '没有待确认';
  $('publish').disabled = state.job.state === 'running' || !state.items.some(i => i.state === 'approved');
  renderJob();
  renderList();
  renderBatches();
  if (!keep) renderDetail();
}
function renderJob() {
  const running = state.job.state === 'running';
  let message = state.job.message || '';
  if (running) message += ` · 已等待 ${state.job.elapsed_seconds || 0} 秒，最多再等 ${state.job.remaining_seconds || 0} 秒`;
  $('job').textContent = message;
  $('cancelAI').hidden = !running;
  $('autoReview').disabled = running;
  $('autoReview').textContent = running ? 'AI 检查中…' : 'AI 初审全部待确认';
  $('upload').disabled = running;
}
function awaitingAI(item) {
  return item.state === 'pending' && item.approval_source !== 'human' && item.review_policy !== 'combined-review-v2';
}
function visible() {
  const term = $('search').value.toLowerCase();
  const filter = $('filter').value;
  return state.items.filter(item => {
    const statusMatch = filter === 'all' ? true
      : filter === 'pending' ? item.state === 'pending' && !awaitingAI(item)
      : filter === 'awaiting_ai' ? awaitingAI(item)
      : filter === 'automatic' ? item.approval_source === 'ai' && ['approved', 'posted', 'resolved'].includes(item.state)
      : filter === 'posted' ? item.state === 'posted'
      : item.state === filter;
    if (!statusMatch) return false;
    if (!term) return true;
    return JSON.stringify(item.raw).toLowerCase().includes(term)
      || item.id.toLowerCase().includes(term)
      || money(item.raw.amount_cents).includes(term);
  });
}
function renderList() {
  const rows = visible();
  $('list').replaceChildren();
  if (!rows.some(item => item.id === selected)) selected = rows[0]?.id;
  if (!rows.length) $('list').append(el('p', '没有符合条件的记录。', 'empty'));
  for (const item of rows.slice(0, 500)) {
    const button = el('button');
    button.className = item.id === selected ? 'active' : '';
    const line = el('div', undefined, 'line');
    line.append(el('span', item.raw.counterparty || item.raw.type, 'name'), el('strong', '¥' + money(item.raw.amount_cents)));
    const category = item.display_category && item.display_category !== '其他' ? ' · ' + item.display_category : '';
    button.append(line, el('p', `${item.raw.datetime.slice(0, 10)} · ${PLATFORMS[item.raw.platform] || item.raw.platform}${category}`, 'small'));
    button.onclick = () => { selected = item.id; renderList(); renderDetail(); };
    $('list').append(button);
  }
}
function renderBatches() {
  $('batches').replaceChildren();
  $('batches').append(el('p', `已导入 ${state.batches.length} 批原始账单。AI 只辅助，最终以你的确认为准。`, 'small'));
  if (state.awaiting_ai) $('batches').append(el('p', `${state.awaiting_ai} 笔还没跑新版 AI；这不等于有疑点。`, 'small'));
}
function field(label, node, wide = false) {
  const wrap = el('label', label, wide ? 'wide' : '');
  wrap.append(node);
  return wrap;
}
function renderDetail() {
  const panel = $('detail');
  panel.replaceChildren();
  const item = state.items.find(x => x.id === selected);
  if (!item) { panel.append(el('p', '没有待处理记录。')); return; }
  const r = item.raw;
  panel.append(el('h2', r.counterparty || r.type));
  const facts = el('dl', undefined, 'facts');
  for (const [key, value] of [
    ['金额', '¥' + money(r.amount_cents)],
    ['日期', r.time_precision === 'date' ? r.datetime.slice(0, 10) + '（仅记账日期）' : r.datetime],
    ['来源', PLATFORMS[r.platform] || r.platform],
    ['类型', r.type + ' / ' + r.direction],
    ['状态', r.status],
    ['商品', r.description],
    ['支付方式', r.method],
  ]) facts.append(el('dt', key), el('dd', value));
  panel.append(facts);

  const visibleHints = (item.hints || []).filter(h => !h.startsWith('首次接入逐笔确认')).slice(0, 2);
  for (const hint of visibleHints) panel.append(el('p', hint, 'hint'));

  const form = el('div', undefined, 'form');
  const kind = el('select');
  for (const [value, label] of Object.entries(KINDS)) {
    const option = el('option', label); option.value = value; kind.append(option);
  }
  kind.value = item.kind;

  const category = el('select');
  const target = el('select');
  const note = el('textarea');
  note.rows = 2;
  note.value = item.note || '';
  note.placeholder = '说明一下原因，方便以后回看';

  const categoryField = field('分类', category);
  const targetField = field('关联原消费 / 保留记录', target, true);
  const noteField = field('说明', note, true);
  form.append(field('记账类型', kind), categoryField, targetField, noteField);

  function adjust() {
    const income = kind.value === 'income';
    const isExpense = ['expense', 'rebate'].includes(kind.value);
    categoryField.hidden = !(isExpense || income);
    noteField.hidden = !['transfer', 'excluded', 'duplicate', 'rebate'].includes(kind.value);
    targetField.hidden = !['refund', 'duplicate'].includes(kind.value);
    if (!categoryField.hidden) setOptions(category, categoryList(kind.value), initialCategory({ ...item, kind: kind.value }));
    target.replaceChildren();
    const empty = el('option', '请选择已确认的记录'); empty.value = ''; target.append(empty);
    for (const other of state.items) {
      if (other.id === item.id || !['approved', 'posted', 'resolved'].includes(other.state)) continue;
      if (kind.value === 'refund' && other.kind !== 'expense') continue;
      if (kind.value === 'duplicate') {
        const validKind = ['expense', 'income', 'transfer'].includes(other.kind)
          || (r.platform === 'cmb' && r.direction === '收入' && other.kind === 'refund');
        if (!validKind || other.raw.amount_cents !== r.amount_cents) continue;
      }
      const option = el('option', `${other.raw.datetime.slice(0, 10)} · ${other.raw.counterparty} · ¥${money(other.raw.amount_cents)}`);
      option.value = other.id;
      target.append(option);
    }
    target.value = item.target || '';
  }
  kind.onchange = adjust;
  adjust();
  panel.append(form);

  const buttons = el('div', undefined, 'buttons');
  for (const [action, label, cls] of [['confirm', '确认', 'primary'], ['edit', '只保存修改', ''], ['defer', '暂缓', '']]) {
    const button = el('button', label, cls);
    button.disabled = state.job.state === 'running' || ['posted', 'resolved', 'sending', 'uncertain'].includes(item.state);
    button.onclick = () => guarded(async () => {
      const payload = { id: item.id, action, kind: kind.value, note: note.value };
      if (!categoryField.hidden) payload.category = category.value;
      if (!targetField.hidden) payload.target = target.value;
      await api('/ll/decision', payload);
      await refresh();
    });
    buttons.append(button);
  }
  panel.append(buttons);

  const details = el('details', undefined, 'advanced compact');
  details.append(el('summary', '原始字段与确认依据'));
  if (item.review_reason) details.append(el('p', item.review_reason, 'hint'));
  details.append(el('pre', JSON.stringify(r.raw, null, 2)));
  panel.append(details);
}

$('filter').onchange = $('search').oninput = () => { renderList(); renderDetail(); };
$('upload').onclick = () => guarded(async () => {
  const files = [];
  for (const platform of ['wechat', 'alipay', 'cmb']) {
    const file = $(platform).files[0];
    if (!file) continue;
    if (file.size > 15 * 1024 * 1024) throw Error('单个文件不能超过 15 MB');
    const content = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result.split(',')[1]);
      reader.onerror = reject;
      reader.readAsDataURL(file);
    });
    files.push({ platform, name: file.name, content });
  }
  if (!files.length) throw Error('请先选择账单');
  const result = await api('/ll/upload', { files, ai: $('ai').checked });
  $('wechat').value = $('alipay').value = $('cmb').value = '';
  await refresh();
  alert(`新增 ${result.added} 笔，已存在 ${result.skipped} 笔。`);
});
$('publish').onclick = () => guarded(async () => {
  let result;
  try { result = await api('/ll/publish', {}); }
  finally { invalidateDashboard(); }
  await refresh();
  alert(`写入月报 ${result.posted_now} 笔。`);
});
$('autoReview').onclick = () => guarded(async () => {
  if (confirm('将调用已配置的 API 初审待确认记录，可能产生费用。继续？')) {
    await api('/ll/ai', {});
    await refresh();
  }
});
$('cancelAI').onclick = () => guarded(async () => {
  if (confirm('取消后恢复人工确认，迟到结果不会采用。继续？')) {
    await api('/ll/ai/cancel', { job_id: state.job.id });
    await refresh();
  }
});

function showTab(id) {
  for (const tab of ['review', 'dashboard', 'archives']) $(tab).hidden = tab !== id;
  for (const [button, name] of [['reviewTab', 'review'], ['dashboardTab', 'dashboard'], ['archiveTab', 'archives']]) {
    if ($(button).classList) $(button).classList.toggle('active', name === id);
  }
}
function invalidateDashboard() {
  const old = $('ezframe');
  try {
    const route = old.contentWindow?.location.hash;
    if (route?.startsWith('#/')) dashboardRoute = route;
  } catch { /* A frame still loading may not expose its location. */ }
  const frame = el('iframe');
  frame.id = 'ezframe';
  frame.title = 'ezBookkeeping 统计看板';
  old.replaceWith(frame);
  return frame;
}
async function openDashboard(monthChanged = false) {
  const frame = invalidateDashboard();
  $('dashboardRefresh').disabled = true;
  $('dashboardStatus').textContent = '正在重新加载…';
  try {
    if (!monthChanged) await MonthPanel.load();
    if (monthChanged || MonthPanel.current() !== MonthPanel.today) dashboardRoute = MonthPanel.route();
    await refresh(true);
    const session = await api('/ll/ez-session');
    localStorage.setItem('ebk_user_token', session.token);
    localStorage.setItem('ebk_user_info', JSON.stringify(session.user));
    showTab('dashboard');
    frame.src = `/desktop?ll_view=${Date.now()}-${++dashboardRevision}${dashboardRoute}`;
    $('dashboardStatus').textContent = '每次进入都会重新读取已入账数据；账户余额不代表真实资产。';
  } catch (error) {
    $('dashboardStatus').textContent = '看板加载失败，请点“刷新”重试。';
    throw error;
  } finally {
    $('dashboardRefresh').disabled = false;
  }
}
async function renderArchives() {
  const data = await api('/ll/archives');
  $('archiveRoot').textContent = '保存位置：' + data.root;
  $('archiveList').replaceChildren();
  if (!data.archives.length) $('archiveList').append(el('p', '还没有保存的账单。'));
  const statuses = { imported: '已导入', failed: '导入失败，原件保留', unfinished: '未完成导入', damaged: '存档异常' };
  for (const archive of data.archives) {
    const card = el('article', undefined, 'archive-card');
    card.append(el('h2', statuses[archive.status] || archive.status));
    card.append(el('p', archive.saved_at ? new Date(archive.saved_at).toLocaleString() : '上传时间未知', 'small'));
    if (archive.added !== null && archive.added !== undefined) card.append(el('p', `新增 ${archive.added} 笔，跳过 ${archive.skipped} 笔。`, 'small'));
    for (const file of archive.files) {
      const box = el('div', undefined, 'archive-file');
      box.append(el('strong', file.name));
      box.append(el('p', `${PLATFORMS[file.platform] || '未知来源'} · ${file.count === null ? '未解析' : file.count + ' 笔'}${file.start ? ' · ' + file.start + ' 至 ' + file.end : ''}`));
      box.append(el('p', file.path, 'small'));
      card.append(box);
    }
    const open = el('button', '打开所在文件夹');
    open.onclick = () => guarded(() => api('/ll/archive/open', { id: archive.id }));
    card.append(open);
    $('archiveList').append(card);
  }
}
$('reviewTab').onclick = () => { showTab('review'); refresh().catch(error => alert(error.message)); };
$('archiveTab').onclick = () => guarded(async () => { showTab('archives'); await renderArchives(); });
$('archiveRefresh').onclick = () => guarded(renderArchives);
$('dashboardTab').onclick = $('dashboardRefresh').onclick = () => guarded(() => openDashboard());
MonthPanel.bind(next => guarded(async () => {
  try { await MonthPanel.load(next); await openDashboard(true); }
  catch (error) { MonthPanel.error(error); $('monthPicker').value = MonthPanel.current(); throw error; }
}));
(async () => {
  try {
    const key = new URLSearchParams(location.hash.slice(1)).get('key');
    if (key) { await api('/ll/session', { key }); history.replaceState(null, '', '/'); }
    await refresh();
    setInterval(() => {
      if (state?.job.state === 'running' && !busy) {
        refresh(true).then(() => { if (state.job.state !== 'running') renderDetail(); })
          .catch(() => { $('job').textContent = '暂时无法获取检查状态，正在重连；已保存数据会保留。'; });
      }
    }, 3000);
  } catch (error) { $('notice').textContent = error.message; }
})();
