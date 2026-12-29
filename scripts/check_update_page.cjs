/* Exercise the actual sync controller and its HTML contract without downloads. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../app/static/update.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../app/static/update.html'), 'utf8');
const htmlIds = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
assert.equal(new Set(htmlIds).size, htmlIds.length, 'HTML IDs must be unique');
assert(!htmlIds.some((id) => ['period', 'start', 'end'].includes(id)), 'Daily sync must not require period or date inputs');
assert.match(html, /<option value="all" selected>/);
const clone = (value) => JSON.parse(JSON.stringify(value));
class Element {
  constructor() { this.children = []; this.listeners = {}; this.value = ''; this.hidden = false; this.disabled = false; this.textContent = ''; this.classList = {toggle() {}}; }
  get firstElementChild() { return this.children[0]; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  emit(type) { return this.listeners[type]?.({target: this, preventDefault() {}}); }
  focus() {}
}
function job(overrides = {}) {
  return {id: 'existing', mode: 'sync', period: 'both', status: 'partial', created_at: '2026-12-28T16:00:00+08:00',
    start: null, end: '2026-12-28', target_date: '2026-12-28', total: 3, processed: 3, succeeded: 1, failed: 1, empty: 1,
    results: [{code: '002624', status: 'updated', rows: 17, daily_latest: '2026-12-28', minute_latest: '2026-12-28 15:00:00', synced_through: '2026-12-28',
      periods: {d: {rows: 1, latest: '2026-12-28'}, '15m': {rows: 16, latest: '2026-12-28 15:00:00'}}},
      {code: '000001', status: 'empty', rows: 0, daily_latest: '2026-12-25', minute_latest: '2026-12-25 15:00:00', synced_through: '2026-12-25', message: '休市或停牌无新增记录，两个周期已核验'},
      {code: '600000', status: 'failed', rows: 1, daily_latest: '2026-12-28', minute_latest: '2026-12-24 15:00:00', synced_through: null, error: '分钟数据未覆盖缺口', coverage: {message: '接口窗口不足'}}],
    message: '两只股票已核验，一只需要继续同步', logs: ['First log', 'Second log'], ...overrides};
}
function fixture(jobs = [], search = '') {
  const nodes = new Map();
  const get = (id) => { assert(htmlIds.includes(id), 'Controller referenced a missing HTML ID: ' + id); if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  get('start-update').append(new Element(), new Element());
  get('codes').value = ''; get('scope').value = 'all';
  const config = {project_available: true, project_dir: 'D:/stock_tool',
    output_dirs: {d: 'local_data/kline_updates/d', '15m': 'local_data/kline_updates/15m'},
    dependencies: {d: {available: true, message: 'Ready'}, '15m': {available: true, message: 'Ready'}},
    default_start: '2026-11-28', default_end: '2026-12-27', local_stock_count: 3, sync_target: '2026-12-28',
    positions: {cached: true, indexed: 1, total: 3, daily_min: '2026-12-24', daily_max: '2026-12-25', minute_min: '2026-12-24', minute_max: '2026-12-25', synced_min: '2026-12-24', synced_max: '2026-12-25', unsynced: 1},
    indexing: {status: 'running', processed: 1, total: 3, message: '扫描中'}, notes: []};
  const backend = {jobs, config, requests: [], custom: null};
  const timers = new Map(); let nextTimer = 0;
  const fetch = async (url, options = {}) => {
    const route = url.replace('/api/kline-update', ''); const method = options.method || 'GET';
    const body = options.body ? JSON.parse(options.body) : undefined;
    backend.requests.push({route, method, body});
    if (backend.custom) { const response = await backend.custom(route, method, body); if (response) return response; }
    let result;
    if (route === '/config') result = backend.config;
    else if (route === '/positions') result = {positions: backend.config.positions, indexing: backend.config.indexing, sync_target: backend.config.sync_target};
    else if (route === '/jobs' && method === 'GET') result = {jobs: backend.jobs};
    else if (route === '/sync' && method === 'POST') {
      result = job({id: 'created', status: 'running', ...body, total: body.codes.length || 3, processed: 0, succeeded: 0, failed: 0, empty: 0, results: [], current_code: '002624', current_period: '15m'});
      backend.jobs.unshift(result);
    } else if (route.endsWith('/cancel')) {
      result = backend.jobs.find((item) => route.includes(item.id)); result.status = 'cancelled';
    } else if (route.endsWith('/retry')) {
      result = job({id: 'retried', status: 'running', processed: 0, succeeded: 0, failed: 0, empty: 0, results: []}); backend.jobs.unshift(result);
    } else result = backend.jobs.find((item) => route === '/jobs/' + item.id);
    assert(result, 'Unexpected API request ' + route);
    return {ok: true, status: 200, json: async () => clone(result)};
  };
  vm.runInNewContext(source, {
    document: {getElementById: get, createElement: () => new Element()},
    window: {location: {search}, addEventListener() {}}, URLSearchParams, AbortController, fetch,
    setTimeout: (callback, delay) => { const id = ++nextTimer; timers.set(id, {callback, delay}); return id; },
    clearTimeout: (id) => timers.delete(id), console,
  }, {filename: 'update.js'});
  return {get, backend, async poll() {
    const pending = [...timers].find(([, item]) => item.delay < 20000); assert(pending, 'Expected a status polling timer');
    timers.delete(pending[0]); await pending[1].callback();
  }, async pollPositions() {
    const pending = [...timers].find(([, item]) => item.delay === 25000); assert(pending, 'Expected a separate 25-second positions timer');
    timers.delete(pending[0]); await pending[1].callback();
  }, jobPollDelay() {
    return [...timers.values()].find((item) => item.delay < 20000)?.delay;
  }};
}
async function settle() { for (let i = 0; i < 50; i++) await Promise.resolve(); }
(async () => {
  const first = fixture(); await settle();
  assert.equal(first.get('start-update').disabled, false);
  assert.equal(first.get('start-update').firstElementChild.textContent, '一键同步全部本地股票');
  assert.equal(first.get('codes-field').hidden, true);
  assert.equal(first.get('sync-target').textContent, '2026-12-28');
  assert.equal(first.get('positions-coverage').textContent, '已核验 1 / 3 只股票');
  assert.equal(first.get('index-status').textContent, '正在扫描');
  assert.match(first.get('positions-note').textContent, /仅代表已核验部分/);
  assert.match(first.get('positions-note').textContent, /截止位置缓存，每股同步前核验/);
  assert.equal(first.get('daily-position').textContent, '2026-12-24 — 2026-12-25');
  assert.equal(first.get('unsynced-count').textContent, '1 只');
  first.get('update-form').emit('submit');
  first.get('update-form').emit('submit'); await settle();
  const posted = first.backend.requests.filter((request) => request.method === 'POST');
  assert.equal(posted.length, 1, 'Double submit must produce one request');
  assert.equal(posted[0].route, '/sync');
  assert.deepEqual(posted[0].body, {scope: 'all', codes: []});
  assert.equal(first.get('start-update').disabled, true);
  assert.equal(first.get('update-fields').disabled, true);
  assert.equal(first.get('cancel').hidden, false);
  assert.equal(first.get('job-status').textContent, '正在同步');
  assert.match(first.get('current-code').textContent, /002624.*15 分钟/);
  first.get('cancel').emit('click'); await settle();
  assert.equal(first.get('start-update').disabled, false);
  assert.equal(first.get('retry').hidden, false, 'Cancelled unfinished stocks remain resumable');

  const selected = fixture(); await settle();
  selected.get('scope').value = 'selected'; selected.get('scope').emit('change');
  assert.equal(selected.get('codes-field').hidden, false);
  selected.get('codes').value = '../bad'; selected.get('update-form').emit('submit'); await settle();
  assert.equal(selected.backend.requests.filter((request) => request.method === 'POST').length, 0);
  assert.equal(selected.get('notice').hidden, false);
  selected.get('codes').value = '002624 000001,002624' + String.fromCharCode(10) + '600000，600000';
  selected.get('update-form').emit('submit'); await settle();
  assert.deepEqual(selected.backend.requests.find((request) => request.method === 'POST').body, {scope: 'selected', codes: ['002624', '000001', '600000']});
  const linked = fixture([], '?code=600000'); await settle();
  assert.equal(linked.get('scope').value, 'selected');
  assert.equal(linked.get('codes').value, '600000');
  assert.equal(linked.get('scope-settings').open, true);

  const existing = fixture([job()]); await settle();
  assert.equal(existing.get('job-status').textContent, '部分未同步');
  assert.equal(existing.get('results').children.length, 3);
  assert.equal(existing.get('retry').hidden, false);
  assert.equal(existing.get('results').children[0].children[2].textContent, '2026-12-28');
  assert.equal(existing.get('results').children[0].children[3].textContent, '2026-12-28 15:00:00');
  assert.equal(existing.get('results').children[0].children[4].textContent, '2026-12-28');
  assert.equal(existing.get('results').children[0].children[5].textContent, '日 1 / 分 16');
  assert.equal(existing.get('results').children[1].children[1].textContent, '已核验无新增');
  assert.match(existing.get('results').children[1].children[6].textContent, /停牌/);
  assert.equal(existing.get('results').children[2].children[4].textContent, '未确认');
  assert.match(existing.get('results').children[2].children[6].textContent, /分钟数据未覆盖缺口.*接口窗口不足/);
  assert.equal(existing.get('view-klines').href, '/?code=002624&period=d');
  assert.equal(existing.get('job-logs').textContent, ['First log', 'Second log'].join(String.fromCharCode(10)));
  existing.get('retry').emit('click'); await settle();
  assert.equal(existing.get('job-status').textContent, '正在同步');
  assert.equal(existing.get('start-update').disabled, true);

  const partial = fixture([job({status: 'failed', succeeded: 0, empty: 0, failed: 1, total: 1, processed: 1,
    results: [{code: '000001', status: 'failed', partial_sync: true, committed: true, synced_through: '2026-12-25',
      daily_latest: '2026-12-25', minute_latest: '2026-12-25 15:00:00', rows: 17,
      message: '已共同更新至2026-12-25，尾部等待日 K 接口，重试将继续同步'}]})]); await settle();
  assert.equal(partial.get('job-status').textContent, '部分同步 · 待续接');
  assert.equal(partial.get('results').children[0].children[1].textContent, '部分同步 / 待续接');
  assert.equal(partial.get('results').children[0].children[4].textContent, '2026-12-25');
  assert.equal(partial.get('results').children[0].children[5].textContent, '17');
  assert.match(partial.get('results').children[0].children[6].textContent, /尾部等待/);
  assert.equal(partial.get('view-klines').hidden, false);
  assert.equal(partial.get('view-klines').href, '/?code=000001&period=d');
  assert.equal(partial.get('retry').hidden, false);

  const minutes = fixture([job({mode: null, period: '15m', status: 'completed', failed: 0, results: [{code: '000001', status: 'updated', rows: 1, latest: '2026-12-25 15:00:00', coverage: {message: '新浪本次返回 5000 根'}}]})]); await settle();
  assert.equal(minutes.get('job-status').textContent, '更新完成');
  assert.equal(minutes.get('results').children[0].children[2].textContent, '—');
  assert.equal(minutes.get('results').children[0].children[3].textContent, '2026-12-25 15:00:00');
  assert.equal(minutes.get('results').children[0].children[4].textContent, '旧单周期任务');
  assert.match(minutes.get('results').children[0].children[6].textContent, /新浪本次返回 5000 根/);
  assert.equal(minutes.get('view-klines').href, '/?code=000001&period=15m');

  const unavailable = fixture([job()]); await settle();
  unavailable.backend.config.dependencies['15m'].available = false;
  await unavailable.get('refresh').emit('click'); await settle();
  assert.equal(unavailable.get('start-update').disabled, true, 'Sync requires both providers');
  assert.equal(unavailable.get('retry').disabled, true);
  assert.match(unavailable.get('provider-note').textContent, /15 分钟接口尚未就绪/);
  unavailable.get('retry').emit('click'); await settle();
  assert.equal(unavailable.backend.requests.filter((request) => request.method === 'POST').length, 0);
  unavailable.backend.jobs = [job({mode: null, period: 'd'})];
  await unavailable.get('refresh').emit('click'); await settle();
  assert.equal(unavailable.get('retry').disabled, false, 'Legacy daily retry needs only its own provider');

  const positions = fixture(); await settle();
  positions.backend.config.positions = {indexed: 0, total: 3, unsynced: 0};
  await positions.pollPositions();
  assert.equal(positions.get('daily-position').textContent, '待核验');
  assert.equal(positions.get('unsynced-count').textContent, '待核验', 'An empty index must not imply all stocks are synchronized');
  positions.backend.config.positions = {indexed: 3, total: 3, daily_min: '2026-12-28', daily_max: '2026-12-28', minute_min: '2026-12-25', minute_max: '2026-12-28', synced_min: '2026-12-25', synced_max: '2026-12-28', unsynced: 1};
  positions.backend.config.indexing = {status: 'completed', processed: 3, total: 3};
  await positions.pollPositions();
  assert.equal(positions.get('positions-coverage').textContent, '已核验 3 / 3 只股票');
  assert.equal(positions.get('index-status').textContent, '全部已核验');
  assert.equal(positions.get('synced-position').textContent, '2026-12-25 — 2026-12-28');
  assert.match(positions.get('positions-note').textContent, /已核验不等于已同步/);
  assert.equal(positions.backend.requests.filter((request) => request.route === '/config').length, 1, 'Polling should use the lightweight positions endpoint');
  positions.backend.config.indexing = {status: 'failed', processed: 1, total: 3, message: '文件不可读取'};
  await positions.pollPositions();
  assert.equal(positions.get('index-status').textContent, '核验未完成');
  assert.match(positions.get('positions-note').textContent, /核验未完成/);

  const lost = fixture(); await settle();
  lost.backend.custom = async (route, method) => {
    if (route === '/sync' && method === 'POST') { lost.backend.jobs = [job({status: 'running'})]; throw new Error('Response lost'); }
  };
  lost.get('update-form').emit('submit'); await settle();
  assert.equal(lost.get('start-update').disabled, true);
  assert.equal(lost.get('job-status').textContent, '正在同步');
  assert.equal(lost.backend.requests.filter((request) => request.method === 'POST').length, 1);

  const unknown = fixture(); await settle();
  unknown.backend.custom = async () => { throw new Error('Offline after submission'); };
  unknown.get('update-form').emit('submit'); await settle();
  assert.equal(unknown.get('start-update').disabled, true, 'Do not allow another POST while a lost response remains unresolved');
  unknown.get('update-form').emit('submit'); await settle();
  assert.equal(unknown.backend.requests.filter((request) => request.method === 'POST').length, 1);
  unknown.backend.custom = null; await unknown.poll();
  assert.equal(unknown.get('start-update').disabled, false);

  const network = fixture(); await settle();
  network.backend.custom = async () => { throw new Error('Offline'); };
  await network.poll();
  await network.pollPositions();
  assert.equal(network.get('notice').hidden, false);
  assert.equal(network.get('index-status').textContent, '状态待刷新');
  network.backend.custom = null; await network.poll(); await network.pollPositions();
  assert.equal(network.get('notice').hidden, true);
  assert.equal(network.get('index-status').textContent, '正在扫描');

  const stale = fixture([job({id: 'old', status: 'completed'}), job({id: 'new', status: 'completed'})]); await settle();
  let resolveOld;
  stale.backend.custom = (route) => route === '/jobs/old' ? new Promise((resolve) => { resolveOld = resolve; }) : null;
  const poll = stale.poll(); await settle();
  stale.get('job-history').value = 'new'; await stale.get('job-history').emit('change'); await settle();
  resolveOld({ok: true, status: 200, json: async () => job({id: 'old', status: 'running'})}); await poll;
  assert.equal(stale.get('job-status').textContent, '同步完成');
  assert.equal(stale.get('start-update').disabled, false);

  const stalePositions = fixture(); await settle();
  let resolvePositions;
  stalePositions.backend.custom = (route) => route === '/positions' ? new Promise((resolve) => { resolvePositions = resolve; }) : null;
  const pendingPositions = stalePositions.pollPositions(); await settle();
  stalePositions.backend.config.positions = {indexed: 3, total: 3, synced_min: '2026-12-28', synced_max: '2026-12-28', unsynced: 0};
  stalePositions.backend.config.indexing = {status: 'completed', processed: 3, total: 3};
  await stalePositions.get('refresh').emit('click'); await settle();
  resolvePositions({ok: true, status: 200, json: async () => ({positions: {indexed: 0, total: 3}, indexing: {status: 'running'}, sync_target: '2026-12-27'})});
  await pendingPositions;
  assert.equal(stalePositions.get('index-status').textContent, '全部已核验');
  assert.equal(stalePositions.get('sync-target').textContent, '2026-12-28');

  const quickJobs = fixture([job({status: 'running'})]); await settle();
  assert.equal(quickJobs.jobPollDelay(), 1500);
  for (let i = 0; i < 4; i++) await quickJobs.poll();
  assert.equal(quickJobs.backend.requests.filter((request) => request.route === '/positions').length, 0,
    'Frequent job updates must not request the position overview');
  assert.equal(quickJobs.backend.requests.filter((request) => request.route === '/jobs').length, 5);
  let releaseSlowPositions;
  quickJobs.backend.custom = (route) => route === '/positions' ? new Promise((resolve) => { releaseSlowPositions = resolve; }) : null;
  const slowPositions = quickJobs.pollPositions(); await settle();
  quickJobs.backend.jobs[0].processed = 1;
  await quickJobs.poll();
  assert.equal(quickJobs.get('progress-count').textContent, '1 / 3', 'A slow overview must not hold up job progress');
  releaseSlowPositions({ok: true, status: 200, json: async () => ({positions: quickJobs.backend.config.positions, indexing: quickJobs.backend.config.indexing})});
  await slowPositions;
  quickJobs.backend.config.positions = {...quickJobs.backend.config.positions, indexed: 3, total: 3, synced_max: '2026-12-28'};
  await quickJobs.get('refresh').emit('click'); await settle();
  assert.equal(quickJobs.get('positions-coverage').textContent, '已核验 3 / 3 只股票', 'Manual refresh must refresh overview immediately through config');
  assert.equal(quickJobs.backend.requests.filter((request) => request.route === '/config').length, 2);
  console.log('Update page checks passed: dual-period sync, cached positions, independent polling, result coverage, legacy jobs, cancel/retry, dependency checks, duplicate protection, reconnection and stale responses.');
})().catch((error) => { console.error(error); process.exitCode = 1; });
