// Offline UI state regression: actual ui.js against a minimal DOM, no browser/API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const staticRoot = path.join(__dirname, '../ledgerlens/static');
class Element {
  constructor() { this.value = ''; this.textContent = ''; this.hidden = false; this.disabled = false; }
  append() {}
  replaceChildren() {}
  setAttribute() {}
  replaceWith(replacement) { elements[this.id] = replacement; }
}
const html = fs.readFileSync(path.join(staticRoot, 'index.html'), 'utf8');
const elements = Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], Object.assign(new Element(), {id: m[1]})]));
let interval, unavailable = false;
let backend = {job: {state: 'idle', message: ''}, items: [], batches: [], pending: 0, posted: 0};
const requests = [];
const storage = new Map([['ebk_app_settings', 'preserved-user-settings']]);
const context = vm.createContext({
  document: {getElementById: id => elements[id], createElement: () => new Element()},
  location: {hash: ''}, history: {replaceState() {}}, URLSearchParams,
  localStorage: {setItem: (key, value) => storage.set(key, value),getItem:key=>storage.get(key),removeItem:key=>storage.delete(key)},
  setTimeout, clearTimeout,
  setInterval: callback => { interval = callback; },
  confirm: () => true, alert: message => { throw Error(message); },
  fetch: async (url, options) => {
    if (unavailable) throw Error('synthetic offline');
    if (url.startsWith('/ll/month?')) return {ok:true,json:async()=>({note:{month:new URL(url,'http://localhost').searchParams.get('month'),text:'',revision:0},totals:{income:50000,expense:7500,net:42500}})};
    if (url === '/ll/ez-session') return {ok: true, json: async () => ({token:'synthetic-token',user:{id:'test'}})};
    if (url === '/ll/publish') return {ok:true, json:async()=>({posted_now:1})};
    if (url === '/ll/ai/cancel') {
      requests.push(JSON.parse(options.body));
      backend.job = {state: 'cancelled', message: '已取消本地检查'};
    }
    return {ok: true, json: async () => structuredClone(backend)};
  },
});
const flush = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  vm.runInContext(fs.readFileSync(path.join(staticRoot, 'month.js'), 'utf8'), context);
  vm.runInContext(fs.readFileSync(path.join(staticRoot, 'ui.js'), 'utf8'), context);
  await flush();
  assert.equal(elements.autoReview.disabled, false);
  assert.equal(elements.cancelAI.hidden, true);

  backend.job = {id: 'test-job', state: 'running', message: '审核第 1/1 批', elapsed_seconds: 72, remaining_seconds: 228};
  await vm.runInContext('refresh()', context);
  assert.equal(elements.autoReview.disabled, true);
  assert.equal(elements.upload.disabled, true);
  assert.equal(elements.cancelAI.hidden, false);
  assert.match(elements.job.textContent, /72 秒/);
  assert.match(elements.job.textContent, /228 秒/);

  unavailable = true;
  interval(); await flush();
  assert.match(elements.job.textContent, /正在重连/);
  assert.equal(elements.autoReview.disabled, true);
  unavailable = false;
  backend.job = {state: 'done', message: '检查已返回'};
  interval(); await flush();
  assert.equal(elements.autoReview.disabled, false);
  assert.equal(elements.upload.disabled, false);
  assert.equal(elements.cancelAI.hidden, true);
  assert.equal(elements.job.textContent, '检查已返回');

  backend.job = {id: 'cancel-me', state: 'running', message: '检查中'};
  await vm.runInContext('refresh()', context);
  await elements.cancelAI.onclick();
  assert.deepEqual(requests, [{job_id: 'cancel-me'}]);
  assert.equal(elements.autoReview.disabled, false);
  assert.equal(elements.cancelAI.hidden, true);
  assert.match(elements.job.textContent, /已取消/);

  backend.job = {state: 'error', message: 'AI 检查超时，已解除锁定'};
  await vm.runInContext('refresh()', context);
  assert.equal(elements.autoReview.disabled, false);
  assert.equal(elements.upload.disabled, false);
  assert.equal(elements.cancelAI.hidden, true);
  vm.runInContext(`state.items=[
    {id:'unreviewed',state:'pending',approval_source:'',review_policy:'',raw:{amount_cents:100}},
    {id:'question',state:'pending',approval_source:'',review_policy:'combined-review-v2',raw:{amount_cents:100}},
    {id:'bank-copy',state:'resolved',approval_source:'ai',review_policy:'combined-review-v2',raw:{amount_cents:100}}
  ];`, context);
  elements.filter.value='pending';
  assert.equal(vm.runInContext("visible().map(i=>i.id).join(',')", context), 'question');
  elements.filter.value='awaiting_ai';
  assert.equal(vm.runInContext("visible().map(i=>i.id).join(',')", context), 'unreviewed');
  elements.filter.value='automatic';
  assert.equal(vm.runInContext("visible().map(i=>i.id).join(',')", context), 'bank-copy');
  const initialFrame=elements.ezframe;
  await elements.dashboardTab.onclick();
  const firstFrame=elements.ezframe;
  assert.notEqual(firstFrame, initialFrame, 'Opening dashboard must destroy old in-memory stores');
  assert.match(firstFrame.src, /^\/desktop\?ll_view=.+#\/$/);
  assert.equal(storage.get('ebk_app_settings'), 'preserved-user-settings');
  firstFrame.contentWindow={location:{hash:'#/transaction/list?dateType=7'}};
  await elements.dashboardRefresh.onclick();
  assert.notEqual(elements.ezframe, firstFrame);
  assert.notEqual(elements.ezframe.src.split('#')[0], firstFrame.src.split('#')[0]);
  assert.match(elements.ezframe.src, /#\/transaction\/list\?dateType=7$/);
  const beforePublish=elements.ezframe;
  context.alert=()=>{};
  await elements.publish.onclick();
  assert.notEqual(elements.ezframe, beforePublish);
  assert.equal(elements.ezframe.src, undefined, 'After writes no stale dashboard should remain loaded');
  await elements.dashboardTab.onclick();
  const beforeFailure=elements.ezframe;
  unavailable=true;
  await assert.rejects(()=>vm.runInContext('openDashboard()',context), /synthetic offline/);
  assert.notEqual(elements.ezframe, beforeFailure);
  assert.equal(elements.ezframe.src, undefined);
  assert.match(elements.dashboardStatus.textContent,/看板加载失败/);
  assert.equal(elements.dashboardRefresh.disabled,false);
  console.log('UI job states, joint-review filters, and dashboard cache lifecycle passed.');
})().catch(error => { console.error(error); process.exitCode = 1; });
