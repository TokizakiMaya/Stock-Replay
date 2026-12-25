/* Exercise the actual practice controller with a deterministic local DOM/API.
 * This verifies asynchronous UI state, not browser layout or real matching. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {execFileSync} = require('node:child_process');
const root = path.resolve(__dirname, '..');
const scriptPath = path.join(root, 'app/static/practice.js');
const source = fs.readFileSync(scriptPath, 'utf8');
const html = fs.readFileSync(path.join(root, 'app/static/practice.html'), 'utf8');
const clone = (value) => JSON.parse(JSON.stringify(value));
const realCandle = (value) => Array.isArray(value) && value.every((price) => Number.isFinite(price));
const blankValue = (value) => value === null || (Array.isArray(value) && value.every((price) => price === null));

class Classes {
  constructor(node) { this.node = node; }
  values() { return new Set(this.node.className.split(/\s+/).filter(Boolean)); }
  add(...names) { const values = this.values(); names.forEach((n) => values.add(n)); this.node.className = [...values].join(' '); }
  remove(...names) { const values = this.values(); names.forEach((n) => values.delete(n)); this.node.className = [...values].join(' '); }
  contains(name) { return this.values().has(name); }
  toggle(name, force) { const on = force === undefined ? !this.contains(name) : force; if (on) this.add(name); else this.remove(name); return on; }
}
class Element {
  constructor(tag = 'div', attrs = {}) {
    this.tagName = tag.toUpperCase(); this.attrs = {...attrs}; this.id = attrs.id || '';
    this.className = attrs.class || ''; this.classList = new Classes(this); this.children = [];
    this.parentElement = null; this.listeners = new Map(); this._text = ''; this._value = attrs.value || '';
    this.disabled = 'disabled' in attrs; this.hidden = 'hidden' in attrs; this.checked = 'checked' in attrs;
    this.open = 'open' in attrs; this.dataset = {};
    for (const [key, value] of Object.entries(attrs)) if (key.startsWith('data-')) this.dataset[key.slice(5).replace(/-([a-z])/g, (_, a) => a.toUpperCase())] = value;
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(''); }
  set value(value) { this._value = String(value); }
  get value() { return this._value; }
  get options() { return this.children.filter((node) => node.tagName === 'OPTION'); }
  get cells() { return this.children.filter((node) => node.tagName === 'TD' || node.tagName === 'TH'); }
  append(...nodes) { for (let node of nodes) { if (typeof node === 'string') { const text = new Element('#text'); text.textContent = node; node = text; } node.parentElement = this; this.children.push(node); } }
  replaceChildren(...nodes) { this._text = ''; this.children = []; this.append(...nodes); }
  insertRow() { const row = new Element('tr'); this.append(row); return row; }
  insertCell() { const cell = new Element('td'); this.append(cell); return cell; }
  addEventListener(type, listener) { if (!this.listeners.has(type)) this.listeners.set(type, []); this.listeners.get(type).push(listener); }
  emit(type, extras = {}) { const event = {type, target: this, preventDefault() {}, ...extras}; return (this.listeners.get(type) || []).map((listener) => listener(event)); }
  click() { if (!this.disabled) this.emit('click'); }
  focus() { this.focused = true; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return this.attrs[key] ?? null; }
  closest(selector) { for (let node = this; node; node = node.parentElement) if (selector.startsWith('.') && node.classList.contains(selector.slice(1))) return node; return null; }
  querySelector(selector) { for (const node of this.children) { if (node.tagName.toLowerCase() === selector) return node; const nested = node.querySelector(selector); if (nested) return nested; } return null; }
}
class Option extends Element { constructor(text, value) { super('option', {value: String(value ?? text)}); this.textContent = text; } }
function attributes(text) {
  const attrs = {};
  for (const match of text.matchAll(/([\w-]+)(?:\s*=\s*"([^"]*)")?/g)) attrs[match[1]] = match[2] || '';
  return attrs;
}
function dom() {
  const nodes = new Map();
  for (const match of html.matchAll(/<([a-z][\w-]*)\b([^>]*\bid="[^"]+"[^>]*)>/g)) {
    const attrs = attributes(match[2]); assert(!nodes.has(attrs.id), `duplicate DOM id ${attrs.id}`);
    nodes.set(attrs.id, new Element(match[1], attrs));
  }
  for (const match of html.matchAll(/<select\b([^>]*)>([\s\S]*?)<\/select>/g)) {
    const node = nodes.get(attributes(match[1]).id); if (!node) continue;
    for (const option of match[2].matchAll(/<option\b([^>]*)>([^<]*)<\/option>/g)) {
      const attrs = attributes(option[1]); const child = new Option(option[2], 'value' in attrs ? attrs.value : option[2]); node.append(child);
      if (node.options.length === 1 || 'selected' in attrs) node.value = child.value;
    }
  }
  const shortcuts = [...html.matchAll(/<button\b([^>]*data-quantity="[^"]+"[^>]*)>/g)].map((match) => new Element('button', attributes(match[1])));
  const document = new Element('document'); document.hidden = false;
  document.getElementById = (id) => { assert(nodes.has(id), `controller uses unknown id ${id}`); return nodes.get(id); };
  document.createElement = (tag) => new Element(tag);
  document.querySelectorAll = (selector) => { assert.equal(selector, '[data-quantity]'); return shortcuts; };
  return {document, nodes};
}
function row(time, price = 10, volume = 100) {
  return {time, date: time.slice(0, 10), open: price, high: price + .1, low: price - .1, close: price, volume, amount: price * volume * 100};
}
function chart(rows) { return {rows, indicators: Object.fromEntries(['ma5', 'ma10', 'ma20'].map((key) => [key, rows.map((r) => r.close)]))}; }
function updateDaily(account) {
  const rows = account.minute.rows, date = account.time.slice(0, 10);
  const aggregate = {time: date, date, open: rows[0].open, close: rows.at(-1).close,
    high: Math.max(...rows.map((r) => r.high)), low: Math.min(...rows.map((r) => r.low)),
    volume: rows.reduce((sum, r) => sum + r.volume, 0), amount: rows.reduce((sum, r) => sum + r.amount, 0)};
  Object.assign(aggregate, {partial: !account.day_progress.completed, complete: account.day_progress.completed,
    as_of: account.time, observed_bars: rows.length, expected_bars: account.day_progress.total});
  account.daily = chart([...account.daily.rows.filter((r) => r.date < date), aggregate]);
}
function fixture(id = 'account-1', code = '002624') {
  const minute = [row('2025-09-02 09:30:00')];
  const daily = [row('2025-09-01', 9.9)];
  const account = {id, code, name: '测试股票', version: 0, time: minute.at(-1).time, current_price: 10, initial_cash: 100000, cash: 100000,
    equity: 100000, realized_pnl: 0, total_pnl: 0, total_return_pct: 0,
    position: {quantity: 0, available: 0, average_cost: null, market_value: 0, unrealized_pnl: 0},
    minute: chart(minute), daily: chart(daily), trades: [], warnings: [], can_advance: true, can_next_day: true, can_trade: true,
    day_progress: {date: '2025-09-02', shown: 1, total: 4, first_time: '2025-09-02 09:30:00', last_time: '2025-09-02 15:00:00', completed: false},
    source_changed: false, rules: {t_plus_one: true}, price_basis: '不复权'};
  updateDaily(account); return account;
}
class Server {
  constructor() { this.accounts = new Map(); this.jobs = new Map(); this.unavailableCodes = new Set(); this.calls = []; this.idempotency = new Map(); this.once = null; this.nextId = 1; this.nextJob = 1; this.inFlight = 0; this.maxInFlight = 0; this.hold = null; }
  async fetch(url, options = {}) {
    const method = options.method || 'GET', body = options.body ? JSON.parse(options.body) : null;
    const call = {url, method, body}; this.calls.push(call);
    if (method === 'POST') { this.inFlight++; this.maxInFlight = Math.max(this.maxInFlight, this.inFlight); }
    try {
      if (this.hold && method === 'POST') { const hold = this.hold; this.hold = null; await hold.promise; }
      if (this.once && this.once.matches(call)) { const once = this.once; this.once = null; return await once.run(call, this); }
      return this.respond(call);
    } finally { if (method === 'POST') this.inFlight--; }
  }
  response(body, status = 200) { return {ok: status >= 200 && status < 300, status, json: async () => clone(body)}; }
  respond(call) {
    const {url, method, body} = call;
    if (url.includes('/neighbors')) return this.response({previous: {code: '002623', name: '前一股票'}, next: {code: '002625', name: '下一股票'}});
    if (url.startsWith('/api/stocks?q=')) return this.response({stocks: [{code: '002625', name: '下一股票'}]});
    if (url === '/api/paper/accounts' && method === 'GET') return this.response({accounts: [...this.accounts.values()].map(({id, code, name, time}) => ({id, code, name, time}))});
    if (url === '/api/paper/screens' && method === 'POST') {
      const account = this.accounts.get(body.account_id);
      const job = {id: `screen-${this.nextJob++}`, status: 'queued', account_id: account.id, as_of: account.time, daily_as_of: '2025-09-01', period: body.period,
        lookback: body.lookback, scanned: 0, total: 4, matched: 0, skipped: 0, results: [], error: null};
      this.jobs.set(job.id, job); return this.response(job);
    }
    if ((url === '/api/paper/screens' || url.startsWith('/api/paper/screens?account_id=')) && method === 'GET') {
      const accountId = url.includes('?') ? decodeURIComponent(url.split('=')[1]) : '';
      return this.response({jobs: [...this.jobs.values()].filter((job) => !accountId || job.account_id === accountId).reverse()});
    }
    const screen = url.match(/^\/api\/paper\/screens\/([^/]+)(?:\/(cancel))?$/);
    if (screen) {
      const job = this.jobs.get(screen[1]); if (!job) return this.response({detail: '任务不存在'}, 404);
      if (screen[2] === 'cancel' && !['completed', 'failed'].includes(job.status)) job.status = 'cancelled';
      return this.response(job);
    }
    if (method === 'POST' && this.idempotency.has(body.request_id)) return this.response(this.accounts.get(this.idempotency.get(body.request_id)));
    if (url === '/api/paper/accounts' && method === 'POST') {
      const account = fixture(`account-${this.nextId++}`, body.code); account.cash = account.equity = account.initial_cash = body.initial_cash; account.rules.t_plus_one = body.t_plus_one;
      if (body.start_time) { account.time = body.start_time; account.minute = chart([row(body.start_time)]); }
      updateDaily(account);
      this.accounts.set(account.id, account); this.idempotency.set(body.request_id, account.id); return this.response(account);
    }
    const match = url.match(/^\/api\/paper\/accounts\/([^/]+)(?:\/(orders|advance|switch|signals))?$/);
    if (match) {
      const account = this.accounts.get(match[1]); if (!account) return this.response({detail: '账户不存在'}, 404);
      if (method === 'GET') return this.response(account);
      if (body.expected_version !== account.version) return this.response({detail: '账户版本已变化'}, 409);
      if (match[2] === 'signals') {
        const job = this.jobs.get(body.job_id);
        if (!job || job.status !== 'completed') return this.response({detail: '信号池尚未完成'}, 400);
        const ordered = [...job.results].sort((a, b) => a.signal_time.localeCompare(b.signal_time) || a.code.localeCompare(b.code));
        const index = ordered.findIndex((item) => item.signal_id === body.current_signal_id);
        const candidates = body.signal_id ? ordered.filter((item) => item.signal_id === body.signal_id)
          : body.direction === 'next' ? ordered.slice(index < 0 ? 0 : index + 1) : ordered.slice(0, index < 0 ? ordered.length : index).reverse();
        const event = candidates.find((item) => !this.unavailableCodes.has(item.signal_id));
        if (!event) return this.response({detail: '后续信号日均缺少15:00数据或已到信号池边界'}, 400);
        const target = fixture(`account-${this.nextId++}`, event.code);
        target.time = event.signal_time; target.start_time = event.signal_time;
        target.minute = chart(['09:30', '09:45', '10:00', '15:00'].map((time) => row(`${event.date} ${time}:00`, event.close)));
        target.daily = chart([]); target.day_progress = {date: event.date, shown: 4, total: 4, completed: true}; updateDaily(target);
        target.current_price = event.close; target.initial_cash = target.cash = target.equity = account.initial_cash; target.rules = clone(account.rules);
        target.signal = {...clone(event), job_id: body.job_id}; target.navigation = {from_code: account.code, skipped: candidates.indexOf(event)};
        this.accounts.set(target.id, target); this.idempotency.set(body.request_id, target.id); return this.response(target);
      }
      if (match[2] === 'switch') {
        let code = body.code || String(Number(account.code) + (body.direction === 'next' ? 1 : -1)).padStart(6, '0');
        let skipped = 1;
        if (body.codes) {
          const codes = [...body.codes].sort(), index = codes.indexOf(account.code);
          const candidates = body.direction === 'next' ? codes.slice(index < 0 ? 0 : index + 1) : codes.slice(0, index < 0 ? codes.length : index).reverse();
          code = candidates.find((item) => !this.unavailableCodes.has(item)); skipped = candidates.indexOf(code);
          if (!code) return this.response({detail: '筛选范围内后续股票在当前时点均无数据'}, 400);
        }
        const target = fixture(`account-${this.nextId++}`, code);
        target.time = account.time; target.minute = clone(account.minute); target.day_progress = clone(account.day_progress); target.daily = clone(account.daily);
        target.initial_cash = target.cash = target.equity = account.initial_cash; target.rules = clone(account.rules);
        target.navigation = {from_code: account.code, skipped};
        this.accounts.set(target.id, target); this.idempotency.set(body.request_id, target.id); return this.response(target);
      }
      if (match[2] === 'orders') {
        const amount = body.quantity * account.current_price;
        if (body.side === 'buy') {
          account.cash -= amount; account.position.quantity += body.quantity; account.position.average_cost = account.current_price;
          if (!account.rules.t_plus_one) account.position.available += body.quantity;
        } else { account.cash += amount; account.position.quantity -= body.quantity; account.position.available -= body.quantity; }
        account.trades.push({id: `trade-${account.trades.length + 1}`, time: account.time, side: body.side, quantity: body.quantity, price: account.current_price, amount, realized_pnl: 0, cash_after: account.cash});
        account.position.market_value = account.position.quantity * account.current_price;
      } else if (match[2] === 'advance') {
        const slots = ['09:30', '09:45', '10:00', '15:00'];
        const nextDay = () => {
          const oldDay = account.time.slice(0, 10), date = new Date(oldDay + 'T00:00:00Z');
          date.setUTCDate(date.getUTCDate() + 1);
          account.daily = chart([...account.daily.rows.filter((r) => r.date < oldDay), row(oldDay)]);
          account.time = date.toISOString().slice(0, 10) + ' 09:30:00';
          account.minute = chart([row(account.time)]); account.position.available = account.position.quantity;
        };
        if (body.action === 'next_day') nextDay();
        else for (let i = 0; i < body.steps; i++) {
          const currentSlot = slots.indexOf(account.time.slice(11, 16));
          if (currentSlot >= slots.length - 1) nextDay();
          else { account.time = account.time.slice(0, 10) + ' ' + slots[currentSlot + 1] + ':00'; account.minute = chart([...account.minute.rows, row(account.time)]); }
        }
        const day = account.time.slice(0, 10);
        account.day_progress = {date: day, shown: account.minute.rows.length, total: 4, first_time: day + ' 09:30:00', last_time: day + ' 15:00:00', completed: account.time.slice(11, 16) === '15:00'};
        updateDaily(account);
      }
      account.version++; this.idempotency.set(body.request_id, account.id); return this.response(account);
    }
    throw new Error(`Unexpected mock API call ${method} ${url}`);
  }
  deferPost() { let release; const promise = new Promise((resolve) => { release = resolve; }); this.hold = {promise}; return release; }
  postCalls(kind) { return this.calls.filter((call) => call.method === 'POST' && (!kind || call.url.endsWith(kind))); }
}
async function settle() { for (let i = 0; i < 12; i++) { await Promise.resolve(); await new Promise((resolve) => setImmediate(resolve)); } }
async function environment({server = new Server(), search = '', storage = new Map()} = {}) {
  const {document, nodes} = dom(), charts = new Map(), timers = new Map(), window = new Element('window');
  window.location = {search}; let nextTimer = 1;
  server.nextRequest = server.nextRequest || 1;
  window.crypto = {randomUUID: () => `request-${server.nextRequest++}`};
  window.history = {replaceState: (_state, _title, url) => { window.location.search = url.slice(url.indexOf('?')); }};
  const echarts = {init(node) { const instance = {option: {}, width: node.id.includes('daily') ? 1000 : 333, listeners: new Map(),
    setOption(value) { this.option = value; }, getOption() { return this.option; }, clear() { this.option = {}; }, resize() {}, getWidth() { return this.width; },
    on(name, callback) { this.listeners.set(name, callback); }, emit(name) { this.listeners.get(name)?.(); }}; charts.set(node.id, instance); return instance; }};
  window.echarts = echarts;
  const context = vm.createContext({window, document, echarts, Option, URLSearchParams, console,
    fetch: server.fetch.bind(server), localStorage: {getItem: (key) => storage.get(key) || null, setItem: (key, value) => storage.set(key, value)},
    setTimeout: (callback, ms) => { const id = nextTimer++; timers.set(id, {callback, ms}); return id; }, clearTimeout: (id) => timers.delete(id)});
  vm.runInContext(source, context, {filename: scriptPath}); await settle();
  return {server, document, nodes, charts, timers, window, storage,
    node: (id) => nodes.get(id), click(id) { nodes.get(id).click(); }, input(id, value) { nodes.get(id).value = String(value); nodes.get(id).emit('input'); },
    submit() { nodes.get('practice-create-form').emit('submit'); },
    runTimer() { const item = timers.entries().next().value; if (item) { timers.delete(item[0]); item[1].callback(); return true; } return false; }};
}
const tests = [];
function test(name, run) { tests.push({name, run}); }
async function created(options = {}) { const env = await environment(options); env.submit(); await settle(); assert.equal(env.node('practice-minute-chart').dataset.account, 'account-1'); return env; }

test('create double-submit is one account and keeps exact cash cents', async () => {
  const env = await environment({search: '?code=002624&date=2025-09-02'});
  assert.equal(env.node('practice-initial-cash').attrs.step, '0.01');
  env.input('practice-initial-cash', '100000.25');
  const release = env.server.deferPost(); env.submit(); env.submit(); await settle();
  assert.equal(env.server.postCalls().length, 1); assert.equal(env.node('practice-create').disabled, true);
  assert.equal(env.node('practice-start-time').value, '');
  assert.equal(env.server.postCalls()[0].body.start_date, '2025-09-02');
  assert.equal(env.server.postCalls()[0].body.start_time, undefined);
  release(); await settle(); assert.equal(env.server.accounts.size, 1);
  assert.equal(env.node('practice-cash').textContent, '100,000.25');
  assert.equal(env.window.location.search, '?account=account-1');
  assert.equal(env.storage.get('stock-replay-paper-account'), 'account-1');
});
test('buy accounting, T+1 restriction, per-order upper limit and marker prefixes', async () => {
  const env = await created(); env.click('practice-buy'); env.click('practice-buy'); await settle();
  assert.equal(env.server.postCalls('/orders').length, 1);
  assert.equal(env.node('practice-cash').textContent, '99,000.00'); assert.equal(env.node('practice-position').textContent, '100');
  assert.equal(env.node('practice-available').textContent, '可卖 0 股'); assert.equal(env.node('practice-sell').disabled, true);
  assert.equal(env.node('practice-trades').children.length, 1);
  const frame = env.server.accounts.get('account-1');
  for (const [id, data] of [['practice-minute-chart', frame.minute], ['practice-daily-chart', frame.daily]]) {
    const chart = env.charts.get(id).option;
    assert.equal(chart.series[0].data.filter(realCandle).length, data.rows.length);
    assert.equal(chart.xAxis[0].data.filter(Boolean).at(-1), id.includes('minute') ? frame.time : '2025-09-02');
    assert(chart.xAxis[0].data.filter(Boolean).every((time) => id.includes('minute') ? time.slice(0, 10) === frame.time.slice(0, 10) && time <= frame.time : time <= frame.time.slice(0, 10)));
    const marker = chart.series.find((s) => s.name === '模拟买入').data;
    assert.equal(marker.length, 1);
    assert.equal(chart.xAxis[0].data[marker[0].value[0]], id.includes('minute') ? frame.time : frame.time.slice(0, 10));
  }
  assert.equal(env.node('practice-daily-chart').dataset.lastDate, '2025-09-02');
  assert.match(env.node('practice-clock-label').textContent, /竞价阶段/);
  env.input('practice-quantity', '100000100'); assert.equal(env.node('practice-buy').disabled, true);
  assert.equal(env.node('practice-quantity').attrs.max, '100000000');
  env.input('practice-quantity', '100'); env.click('practice-next-day'); await settle();
  assert.equal(env.node('practice-available').textContent, '可卖 100 股'); assert.equal(env.node('practice-sell').disabled, false);
  assert.equal(env.charts.get('practice-daily-chart').option.series.find((s) => s.name === '模拟买入').data.length, 1);
  env.click('practice-sell'); await settle(); assert.equal(env.node('practice-position').textContent, '0');
});
test('refresh restores from localStorage or successful create account URL', async () => {
  const first = await created({search: '?code=002624&date=2025-09-02'}); first.click('practice-buy'); await settle();
  const plain = await environment({server: first.server, storage: first.storage});
  assert.equal(plain.node('practice-position').textContent, '100'); assert.equal(plain.node('practice-minute-chart').dataset.version, '1');
  const query = await environment({server: first.server, search: first.window.location.search});
  assert.equal(query.node('practice-position').textContent, '100'); assert.equal(query.node('practice-minute-chart').dataset.account, 'account-1');
  assert.equal(first.server.postCalls().length, 2, 'restoring must not create or buy again');
});
test('400 preserves account and 409 refreshes the latest version', async () => {
  const env = await created();
  env.server.once = {matches: (c) => c.url.endsWith('/orders'), run: (_c, server) => server.response({detail: '可用资金不足'}, 400)};
  env.click('practice-buy'); await settle();
  assert.equal(env.node('practice-cash').textContent, '100,000.00'); assert.equal(env.node('practice-minute-chart').dataset.version, '0');
  assert.match(env.node('practice-notice').textContent, /可用资金不足/); assert.equal(env.node('practice-retry-panel').hidden, true);
  env.server.accounts.get('account-1').version = 4;
  env.click('practice-buy'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.version, '4'); assert.match(env.node('practice-notice').textContent, /版本已变化/);
  assert.equal(env.server.accounts.get('account-1').trades.length, 0);
});
test('uncertain mutation locks actions and retries the same request only once', async () => {
  const env = await created();
  env.server.once = {matches: (c) => c.url.endsWith('/orders'), run: (call, server) => { server.respond(call); throw new Error('response lost after committed buy'); }};
  env.click('practice-buy'); await settle();
  assert.equal(env.node('practice-retry-panel').hidden, false); assert.equal(env.node('practice-step').disabled, true);
  assert.equal(env.node('practice-buy').disabled, true); assert.equal(env.node('practice-create').disabled, true);
  assert.equal(env.server.accounts.get('account-1').trades.length, 1);
  const firstBody = env.server.postCalls('/orders')[0].body;
  env.click('practice-buy'); env.click('practice-step'); assert.equal(env.server.postCalls('/orders').length, 1);
  env.click('practice-retry'); await settle();
  assert.deepEqual(env.server.postCalls('/orders')[1].body, firstBody);
  assert.equal(env.server.accounts.get('account-1').trades.length, 1);
  assert.equal(env.node('practice-cash').textContent, '99,000.00'); assert.equal(env.node('practice-retry-panel').hidden, true);
});
test('uncertain creation retries the same id instead of creating another account', async () => {
  const env = await environment();
  env.server.once = {matches: (c) => c.url === '/api/paper/accounts' && c.method === 'POST', run: (call, server) => { server.respond(call); throw new Error('response lost'); }};
  env.submit(); await settle(); assert.equal(env.server.accounts.size, 1);
  env.submit(); assert.equal(env.server.postCalls().length, 1);
  env.click('practice-retry'); await settle(); assert.equal(env.server.accounts.size, 1);
  assert.equal(env.server.postCalls()[0].body.request_id, env.server.postCalls()[1].body.request_id);
  assert.equal(env.node('practice-minute-chart').dataset.account, 'account-1');
});
test('autoplay never overlaps requests and pauses on visibility and explicit pause', async () => {
  const env = await created(); env.click('practice-play'); assert.equal(env.timers.size, 1);
  const release = env.server.deferPost(); env.runTimer(); await settle();
  assert.equal(env.server.postCalls('/advance').length, 1); assert.equal(env.timers.size, 0);
  env.click('practice-step'); assert.equal(env.server.postCalls('/advance').length, 1);
  env.document.hidden = true; env.document.emit('visibilitychange'); release(); await settle();
  assert.equal(env.timers.size, 0); assert.equal(env.node('practice-play').textContent, '▶ 自动推进');
  assert.equal(env.server.maxInFlight, 1);
  env.document.hidden = false; env.click('practice-play'); assert.equal(env.timers.size, 1);
  const releaseSecond = env.server.deferPost(); env.runTimer(); await settle();
  assert.equal(env.node('practice-play').disabled, false, 'local pause stays available during the request');
  env.click('practice-play'); assert.equal(env.timers.size, 0); releaseSecond(); await settle();
  assert.equal(env.timers.size, 0); assert.equal(env.node('practice-play').textContent, '▶ 自动推进');
});
test('changing the draft stock does not change active charts, account or holdings', async () => {
  const env = await created(); env.click('practice-buy'); await settle();
  env.click('practice-stock-next'); await settle();
  assert.match(env.node('practice-draft-stock').textContent, /002625/);
  assert.equal(env.node('practice-code').textContent, '002624'); assert.equal(env.node('practice-position').textContent, '100');
  assert.equal(env.node('practice-minute-chart').dataset.account, 'account-1');
  assert.equal(env.server.accounts.size, 1);
});
test('failed account switch preserves the active frame and remembered account', async () => {
  const env = await created(); env.node('practice-history').value = 'missing'; env.node('practice-history').emit('change');
  env.click('practice-resume'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.account, 'account-1');
  assert.equal(env.window.location.search, '?account=account-1');
  assert.match(env.node('practice-notice').textContent, /无法恢复练习/);
});
test('daily history zoom uses date anchors when its rolling window shifts', async () => {
  const server = new Server(), frame = fixture();
  const rows = [];
  for (let i = 0; i < 100; i++) { const date = new Date(Date.UTC(2025, 0, 1 + i)); rows.push(row(date.toISOString().slice(0, 10))); }
  frame.daily = chart(rows); server.accounts.set(frame.id, frame);
  const env = await environment({server, search: '?account=account-1'});
  const instance = env.charts.get('practice-daily-chart');
  instance.option.dataZoom[0].startValue = 25; instance.option.dataZoom[0].endValue = 60;
  const left = rows[25].time, right = rows[60].time;
  const shifted = [...rows.slice(10), ...Array.from({length: 10}, (_, i) => row(new Date(Date.UTC(2025, 0, 101 + i)).toISOString().slice(0, 10)))];
  frame.daily = chart(shifted); frame.version++;
  env.click('practice-refresh'); await settle();
  const option = instance.option;
  assert.equal(option.xAxis[0].data[option.dataZoom[0].startValue], left);
  assert.equal(option.xAxis[0].data[option.dataZoom[0].endValue], right);
  assert.equal(option.dataZoom[0].startValue, 15); assert.equal(option.dataZoom[0].endValue, 50);
});
test('automatic first stage and explicit 09:25/09:30 preserve real source times', async () => {
  for (const time of ['09:25', '09:30', '09:45']) {
    const env = await environment({search: `?code=002624&date=2025-09-02&time=${time}`});
    env.submit(); await settle();
    const body = env.server.postCalls()[0].body;
    assert.equal(body.start_time, `2025-09-02 ${time}:00`); assert.equal(body.start_date, undefined);
    assert.equal(env.node('practice-minute-chart').dataset.time, body.start_time);
    assert.equal(env.charts.get('practice-minute-chart').option.xAxis[0].data[0], body.start_time);
    assert.equal(env.node('practice-clock-label').textContent.includes('竞价'), time !== '09:45');
  }
  const env = await environment(); env.node('practice-start-time').value = '09:30'; env.submit(); await settle();
  assert.equal(env.server.postCalls()[0].body.start_date, undefined);
  assert.equal(env.server.postCalls()[0].body.start_time, undefined, 'time alone must not invent a date');
});
test('next stage grows only this day and automatically crosses after its final stage', async () => {
  const env = await created();
  const dailyChart = env.charts.get('practice-daily-chart'), minuteChart = env.charts.get('practice-minute-chart');
  for (const time of ['09:45', '10:00', '15:00']) {
    env.click('practice-step'); await settle();
    assert.equal(env.node('practice-minute-chart').dataset.time, `2025-09-02 ${time}:00`);
    assert(minuteChart.option.xAxis[0].data.filter(Boolean).every((label) => label.startsWith('2025-09-02')));
    assert(dailyChart.option.xAxis[0].data.filter(Boolean).every((day) => day <= '2025-09-02'));
  }
  assert.equal(minuteChart.option.series[0].data.filter(realCandle).length, 4);
  assert.match(env.node('practice-day-progress').textContent, /当天已完成/);
  minuteChart.option.dataZoom[0].startValue = 0; minuteChart.option.dataZoom[0].endValue = 1;
  env.click('practice-step'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.time, '2025-09-03 09:30:00');
  assert.equal(minuteChart.option.series[0].data.filter(realCandle).length, 1);
  assert.equal(minuteChart.option.xAxis[0].data[0], '2025-09-03 09:30:00');
  assert.equal(minuteChart.option.dataZoom[0].startValue, 0); assert(minuteChart.option.dataZoom[0].endValue > 3);
  assert.equal(dailyChart.option.xAxis[0].data.at(-1), '2025-09-03');
  assert.match(env.node('practice-daily-caption').textContent, /2025-09-03 当天聚合/);
});
test('next day jumps to its first real stage and can_next_day differs from step availability', async () => {
  const env = await created(); env.click('practice-step'); await settle(); env.click('practice-next-day'); await settle();
  const current = env.server.accounts.get('account-1');
  assert.equal(current.time, '2025-09-03 09:30:00');
  assert.equal(env.charts.get('practice-minute-chart').option.xAxis[0].data.filter(Boolean).length, 1);
  assert.equal(env.charts.get('practice-daily-chart').option.xAxis[0].data.at(-1), '2025-09-03');
  current.can_next_day = false; current.version++; env.click('practice-refresh'); await settle();
  assert.equal(env.node('practice-next-day').disabled, true); assert.equal(env.node('practice-step').disabled, false);
});
test('without prior daily history the current aggregate and trading remain usable', async () => {
  const server = new Server(), frame = fixture(); frame.daily = chart([]); updateDaily(frame); server.accounts.set(frame.id, frame);
  const env = await environment({server, search: '?account=account-1'});
  assert.equal(env.node('practice-daily-empty').hidden, true);
  assert.equal(env.node('practice-daily-chart').dataset.lastDate, '2025-09-02');
  assert.equal(env.node('practice-minute-empty').hidden, true);
  assert.equal(env.node('practice-buy').disabled, false); assert.equal(env.node('practice-step').disabled, false);
  assert.equal(env.charts.get('practice-daily-chart').option.series[0].data.filter(realCandle).length, 1);
  env.click('practice-buy'); await settle(); assert.equal(env.node('practice-position').textContent, '100');
});

test('one, two and three minute candles retain daily pitch with only empty future slots', async () => {
  const env = await created(), minute = env.charts.get('practice-minute-chart'), daily = env.charts.get('practice-daily-chart');
  const initialPitch = Number(env.node('practice-minute-chart').dataset.pitch);
  for (let known = 1; known <= 3; known++) {
    if (known > 1) { env.click('practice-step'); await settle(); }
    const option = minute.option, labels = option.xAxis[0].data;
    assert.equal(labels.filter(Boolean).length, known);
    assert(labels.length >= 18);
    assert.equal(Number(env.node('practice-minute-chart').dataset.pitch), initialPitch);
    assert.equal(Number(env.node('practice-daily-chart').dataset.pitch), initialPitch);
    assert.equal(option.xAxis[0].min, 0); assert.equal(option.xAxis[0].max, labels.length - 1);
    assert.equal(option.series[0].data.filter(realCandle).length, known);
    for (const series of option.series.filter((s) => s.type !== 'scatter')) {
      assert.equal(series.data.length, labels.length);
      assert(series.data.slice(known).every(blankValue), `${series.name} leaked into blank slots`);
    }
    assert(labels.slice(known).every((label) => label === ''));
    assert.equal(option.tooltip.formatter([{seriesType: 'candlestick', dataIndex: known}]), '');
  }
  const left = daily.option, offset = left.series[0].data.findIndex(realCandle);
  assert.equal(left.xAxis[0].data.length, 60); assert.equal(offset, 58);
  assert(left.series.filter((s) => s.type !== 'scatter').every((s) => s.data.slice(0, offset).every(blankValue)));
  assert.equal(left.tooltip.formatter([{seriesType: 'candlestick', dataIndex: 0}]), '');
  assert.match(left.tooltip.formatter([{seriesType: 'candlestick', dataIndex: 59}]), /2025-09-02/);
  assert.match(left.tooltip.formatter([{seriesType: 'candlestick', dataIndex: 59}]), /300 手/);
});

test('daily zoom and browser resize recompute the minute spacing', async () => {
  const env = await created(), minute = env.charts.get('practice-minute-chart'), daily = env.charts.get('practice-daily-chart');
  daily.option.dataZoom[0].startValue = 30; daily.option.dataZoom[0].endValue = 59; daily.emit('datazoom');
  const expected = (daily.width - 62) / 30;
  assert.equal(Number(env.node('practice-minute-chart').dataset.pitch), expected);
  assert.equal(Number(env.node('practice-daily-chart').dataset.pitch), expected);
  assert.equal(minute.option.dataZoom[0].endValue + 1, Math.floor((minute.width - 62) / expected));
  daily.width = 1150; minute.width = 383; env.window.emit('resize'); env.runTimer(); await settle();
  const resized = (1150 - 62) / 30;
  assert.equal(Number(env.node('practice-minute-chart').dataset.pitch), resized);
  assert.equal(Number(env.node('practice-daily-chart').dataset.pitch), resized);
  assert.equal(minute.option.grid[0].width, Math.floor((383 - 62) / resized) * resized);
  assert.equal(minute.option.grid[0].top, daily.option.grid[0].top);
  assert.equal(minute.option.grid[1].top, daily.option.grid[1].top);
});

test('the current daily candle updates in place from visible stages and its status completes', async () => {
  const env = await created(), daily = env.charts.get('practice-daily-chart');
  assert.equal(env.node('practice-daily-chart').dataset.partial, 'true');
  for (let known = 1; known <= 4; known++) {
    if (known > 1) { env.click('practice-step'); await settle(); }
    assert.deepEqual(clone(daily.option.series[0].data.at(-1)), [10, 10, 9.9, 10.1]);
    assert.equal(daily.option.series.find((s) => s.name === '成交量').data.at(-1).value, known * 100);
    assert.equal(daily.option.xAxis[0].data.filter((day) => day === '2025-09-02').length, 1);
    assert.equal(env.node('practice-daily-chart').dataset.asOf, env.node('practice-minute-chart').dataset.time);
    assert.match(env.node('practice-observed-bars').textContent, new RegExp(`已聚合 ${known} 阶段 · 常规 ${known} / 4`));
  }
  assert.equal(env.node('practice-daily-chart').dataset.partial, 'false');
  assert.equal(env.node('practice-daily-state').textContent, '当天已完成');
  env.click('practice-next-day'); await settle();
  assert.equal(daily.option.xAxis[0].data.filter((day) => day === '2025-09-02').length, 1);
  assert.equal(daily.option.xAxis[0].data.at(-1), '2025-09-03');
  assert.equal(env.node('practice-daily-chart').dataset.partial, 'true');
});

test('the combined panel places daily first and retains both charts and order controls', async () => {
  assert(html.indexOf('id="practice-daily-chart"') < html.indexOf('id="practice-minute-chart"'));
  assert.match(html, /class="panel combined-panel"/);
  const css = fs.readFileSync(path.join(root, 'app/static/practice.css'), 'utf8');
  assert.match(css, /\.combined-panel \.dual-charts\{[^}]*grid-template-columns:minmax\(0,3fr\) minmax\(0,1fr\)/);
  const env = await created();
  assert.equal(env.node('practice-buy').disabled, false);
  env.node('practice-show-ma').checked = false; env.node('practice-show-ma').emit('change');
  for (const chart of env.charts.values()) assert.equal(chart.option.series.some((s) => s.name === 'MA5'), false);
  env.node('practice-show-ma').checked = true; env.node('practice-show-ma').emit('change');
  for (const chart of env.charts.values()) assert.equal(chart.option.series.some((s) => s.name === 'MA5'), true);
});

test('a finished source day with missing stages never claims a complete daily candle', async () => {
  const server = new Server(), frame = fixture();
  frame.day_progress.completed = true; frame.daily.rows.at(-1).partial = true;
  frame.daily.rows.at(-1).observed_bars = 0; frame.daily.rows.at(-1).expected_bars = 16;
  server.accounts.set(frame.id, frame);
  const env = await environment({server, search: '?account=account-1'});
  assert.equal(env.node('practice-daily-chart').dataset.partial, 'true');
  assert.equal(env.node('practice-daily-state').textContent, '当天未完整');
  assert.match(env.node('practice-observed-bars').textContent, /已聚合 1 阶段 · 常规 0 \/ 16 · 数据不完整/);
});

test('bundled ECharts renders sparse candles and preserves measured pixel spacing', async () => {
  const echarts = require(path.join(root, 'app/static/vendor/echarts.min.js'));
  const env = await created(), dailyMock = env.charts.get('practice-daily-chart'), minuteMock = env.charts.get('practice-minute-chart');
  const daily = echarts.init(null, null, {renderer: 'svg', ssr: true, width: dailyMock.width, height: 430});
  const minute = echarts.init(null, null, {renderer: 'svg', ssr: true, width: minuteMock.width, height: 430});
  try {
    for (let count = 1; count <= 3; count++) {
      if (count > 1) { env.click('practice-step'); await settle(); }
      daily.setOption(dailyMock.option, true); minute.setOption(minuteMock.option, true);
      assert.match(daily.renderToSVGString(), /<svg/); assert.match(minute.renderToSVGString(), /<svg/);
      const leftPitch = daily.convertToPixel({xAxisIndex: 0}, 59) - daily.convertToPixel({xAxisIndex: 0}, 58);
      const rightPitch = minute.convertToPixel({xAxisIndex: 0}, 1) - minute.convertToPixel({xAxisIndex: 0}, 0);
      assert(Math.abs(leftPitch - rightPitch) < 0.001, `unequal actual pitch ${leftPitch} / ${rightPitch}`);
      assert(Math.abs(rightPitch - Number(env.node('practice-minute-chart').dataset.pitch)) < 0.001);
    }
    dailyMock.option.dataZoom[0].startValue = 30; dailyMock.option.dataZoom[0].endValue = 59; dailyMock.emit('datazoom');
    daily.setOption(dailyMock.option, true); minute.setOption(minuteMock.option, true);
    const leftPitch = daily.convertToPixel({xAxisIndex: 0}, 59) - daily.convertToPixel({xAxisIndex: 0}, 58);
    const rightPitch = minute.convertToPixel({xAxisIndex: 0}, 1) - minute.convertToPixel({xAxisIndex: 0}, 0);
    assert(Math.abs(leftPitch - rightPitch) < 0.001);
  } finally { daily.dispose(); minute.dispose(); }
});

function signalEvent(code, date, price = 10) {
  return {signal_id: code + '_d_' + date.replaceAll('-', ''), code, name: '金叉样本', period: 'd',
    signal_time: date + ' 15:00:00', date, close: price, dif: .2, dea: .1, hist: .2};
}
async function completeScreen(env, events = [signalEvent('002625', '2025-09-01', 12), signalEvent('002623', '2025-09-01', 11), signalEvent('002625', '2025-08-29', 10)]) {
  env.node('practice-screen-lookback').value = '5';
  env.click('practice-screen-start'); await settle();
  const job = [...env.server.jobs.values()].at(-1);
  Object.assign(job, {status: 'completed', scanned: 4, matched: events.length, skipped: 1, results: events});
  env.runTimer(); await settle(); return job;
}

test('daily-only controls keep signal navigation disabled until a completed pool exists', async () => {
  const empty = await environment(); assert.equal(empty.node('practice-switch-next').disabled, true); assert.equal(empty.node('practice-screen-start').disabled, true);
  const env = await created();
  assert.equal(env.node('practice-switch-next').disabled, true); assert.equal(env.node('practice-switch-prev').disabled, true);
  assert.equal(env.node('practice-switch-next').textContent, '下一个信号点 →');
  assert.match(env.node('practice-navigation-caption').textContent, /先筛选日 K 信号/);
  assert.equal(env.nodes.has('practice-screen-period'), false);
  assert.doesNotMatch(html, /最新一根仍|距今 K 线|最新价格/);
  await completeScreen(env);
  assert.equal(env.server.postCalls('/screens')[0].body.period, 'd');
  assert.equal(env.node('practice-switch-next').disabled, false);
});

test('signal double-click creates one independent account at signal close and preserves old holdings', async () => {
  const env = await created(); env.click('practice-buy'); await settle(); await completeScreen(env);
  const old = clone(env.server.accounts.get('account-1')), release = env.server.deferPost();
  env.click('practice-switch-next'); env.click('practice-switch-next'); await settle();
  assert.equal(env.server.postCalls('/signals').length, 1); assert.equal(env.node('practice-buy').disabled, true);
  assert.equal(env.server.postCalls('/signals')[0].body.direction, 'next');
  assert.equal(env.server.postCalls('/signals')[0].body.current_signal_id, undefined);
  release(); await settle();
  assert.equal(env.server.accounts.size, 2); assert.deepEqual(env.server.accounts.get('account-1'), old);
  assert.equal(env.node('practice-code').textContent, '002625'); assert.equal(env.node('practice-position').textContent, '0');
  assert.equal(env.node('practice-minute-chart').dataset.time, '2025-08-29 15:00:00');
  assert.equal(env.node('practice-minute-chart').dataset.signalId, '002625_d_20250829');
  assert.equal(env.node('practice-cash').textContent, '100,000.00');
  assert.equal(env.window.location.search, '?account=account-2'); assert.match(env.node('practice-draft-stock').textContent, /002625/);
  assert.match(env.node('practice-notice').textContent, /行情截止 2025-08-29 15:00:00/);
  assert.match(env.node('practice-notice').textContent, /原持仓保留/);
  assert.equal(env.node('practice-signal-source').hidden, false);
  assert.match(env.node('practice-signal-detail').textContent, /002625_d_20250829/);
});

test('failed and uncertain signal entry preserve state and retry the same request exactly once', async () => {
  const env = await created(); await completeScreen(env);
  env.server.once = {matches: (c) => c.url.endsWith('/signals'), run: (_c, server) => server.response({detail: '信号日缺少15:00数据'}, 400)};
  env.click('practice-switch-next'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.account, 'account-1'); assert.match(env.node('practice-notice').textContent, /缺少15:00/);
  env.server.once = {matches: (c) => c.url.endsWith('/signals'), run: (c, server) => { server.respond(c); throw new Error('signal reply lost'); }};
  env.click('practice-switch-next'); await settle();
  assert.equal(env.server.accounts.size, 2); assert.equal(env.node('practice-retry-panel').hidden, false);
  assert.equal(env.node('practice-switch-prev').disabled, true); assert.equal(env.node('practice-screen-start').disabled, true);
  env.click('practice-retry'); await settle();
  assert.equal(env.server.accounts.size, 2); assert.equal(env.node('practice-minute-chart').dataset.account, 'account-2');
  const calls = env.server.postCalls('/signals'); assert.deepEqual(calls[1].body, calls[2].body);
});

test('scan pauses autoplay and reports event counts without activating partial results', async () => {
  const env = await created(); env.click('practice-play');
  env.click('practice-screen-start'); env.click('practice-screen-start'); await settle();
  assert.equal(env.server.postCalls('/screens').length, 1); assert.equal(env.node('practice-play').textContent, '▶ 自动推进');
  assert.deepEqual(env.server.postCalls('/screens')[0].body, {account_id: 'account-1', period: 'd', lookback: 1});
  const job = env.server.jobs.get('screen-1'); Object.assign(job, {status: 'running', scanned: 2, matched: 1, skipped: 1,
    warnings: ['<script>untrusted local warning</script>'], warning_count: 1, results: [signalEvent('002625', '2025-09-01')]});
  env.runTimer(); await settle();
  assert.match(env.node('practice-screen-status').textContent, /2 \/ 4 支股票 · 1 个信号点/);
  assert.equal(Number(env.node('practice-screen-progress').value), 2); assert.equal(env.node('practice-screen-results-wrap').hidden, true);
  assert.equal(env.node('practice-switch-next').disabled, true); assert.equal(env.node('practice-screen-start').disabled, true);
  assert.equal(env.node('practice-screen-warning-items').children[0].textContent, '<script>untrusted local warning</script>');
  assert.equal(env.node('practice-buy').disabled, false); env.click('practice-buy'); await settle();
  assert.equal(env.node('practice-position').textContent, '100'); assert.equal(env.server.postCalls('/advance').length, 0);
  env.click('practice-screen-cancel'); await settle();
  assert.equal(env.node('practice-screen-start').disabled, false); assert.equal(env.node('practice-screen-progress').hidden, true);
  assert.equal(env.node('practice-screen-results-wrap').hidden, true); assert.match(env.node('practice-screen-status').textContent, /未将部分结果/);
  assert.equal(env.timers.size, 0);
});

test('events sort by signal date then code and navigate same-stock distinct dates without wrapping', async () => {
  const env = await created(); const job = await completeScreen(env);
  assert.deepEqual(env.node('practice-screen-results').children.map((row) => row.dataset.signalId), ['002625_d_20250829', '002623_d_20250901', '002625_d_20250901']);
  env.click('practice-switch-next'); await settle();
  assert.equal(env.server.postCalls('/signals')[0].body.job_id, job.id);
  assert.equal(env.node('practice-switch-prev').disabled, true); assert.match(env.node('practice-navigation-mode').textContent, /1 \/ 3/);
  env.click('practice-switch-next'); await settle();
  assert.equal(env.server.postCalls('/signals')[1].body.current_signal_id, '002625_d_20250829');
  assert.equal(env.node('practice-code').textContent, '002623');
  env.click('practice-switch-next'); await settle();
  assert.equal(env.node('practice-code').textContent, '002625'); assert.equal(env.node('practice-minute-chart').dataset.time, '2025-09-01 15:00:00');
  assert.equal(env.node('practice-switch-next').disabled, true); assert.equal(env.node('practice-switch-prev').disabled, false);
  env.click('practice-switch-prev'); await settle(); assert.equal(env.node('practice-minute-chart').dataset.signalId, '002623_d_20250901');
  assert.equal(env.server.postCalls('/screens').length, 1);
  env.click('practice-screen-exit');
  assert.equal(env.node('practice-switch-prev').disabled, true); assert.equal(env.node('practice-switch-next').disabled, true);
});

test('advancing retains the fixed pool and signal cursor and allows restarting the same signal independently', async () => {
  const env = await created(); await completeScreen(env); env.click('practice-switch-next'); await settle();
  env.click('practice-buy'); await settle(); env.click('practice-step'); await settle();
  const advancedId = env.node('practice-minute-chart').dataset.account, advanced = clone(env.server.accounts.get(advancedId));
  assert.equal(env.node('practice-minute-chart').dataset.time, '2025-08-30 09:30:00');
  assert.match(env.node('practice-navigation-mode').textContent, /1 \/ 3/); assert.equal(env.node('practice-switch-next').disabled, false);
  assert.match(env.node('practice-screen-status').textContent, /回放推进不改变信号池/); assert.doesNotMatch(env.node('practice-screen-summary').textContent, /过期/);
  assert.match(env.node('practice-signal-title').textContent, /2025-08-29 15:00:00/);
  const button = env.node('practice-screen-results').children[0].cells.at(-1).children[0];
  assert.equal(button.textContent, '重新从信号练习'); assert.equal(button.disabled, false); button.click(); await settle();
  assert.equal(env.server.postCalls('/signals').at(-1).body.signal_id, '002625_d_20250829');
  assert.equal(env.node('practice-minute-chart').dataset.time, '2025-08-29 15:00:00');
  assert.notEqual(env.node('practice-minute-chart').dataset.account, advancedId);
  assert.deepEqual(env.server.accounts.get(advancedId), advanced); assert.equal(env.node('practice-position').textContent, '0');
  env.click('practice-switch-next'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.signalId, '002623_d_20250901');
});

test('signal markers align to their real daily and 15:00 categories and coexist with buy markers', async () => {
  const env = await created(); await completeScreen(env); env.click('practice-switch-next'); await settle(); env.click('practice-buy'); await settle();
  for (const [id, label] of [['practice-daily-chart', '2025-08-29'], ['practice-minute-chart', '2025-08-29 15:00:00']]) {
    const option = env.charts.get(id).option, marker = option.series.find((s) => s.name === '日 K 金叉信号');
    assert.equal(marker.symbol, 'diamond'); assert.equal(marker.data.length, 1);
    assert.equal(option.xAxis[0].data[marker.data[0].value[0]], label);
    assert.equal(marker.data[0].value[1], 10); assert.equal(option.series.find((s) => s.name === '模拟买入').data.length, 1);
  }
  env.click('practice-step'); await settle();
  assert.equal(env.charts.get('practice-minute-chart').option.series.find((s) => s.name === '日 K 金叉信号').data.length, 0);
  assert.equal(env.charts.get('practice-daily-chart').option.series.find((s) => s.name === '日 K 金叉信号').data.length, 1);
});

test('signal-day source captions and minute marker preserve each sources own price', async () => {
  const env = await created(); await completeScreen(env); env.click('practice-switch-next'); await settle();
  const frame = env.server.accounts.get(env.node('practice-minute-chart').dataset.account);
  frame.daily.rows.at(-1).source = 'daily_signal_close';
  frame.minute.rows.at(-1).close = 8; frame.current_price = 8; frame.version++;
  env.click('practice-refresh'); await settle();
  assert.match(env.node('practice-daily-caption').textContent, /信号日已收盘日 K/);
  assert.doesNotMatch(env.node('practice-daily-caption').textContent, /当天聚合/);
  assert.equal(env.node('practice-observed-bars').textContent, '信号日已收盘 · 日 K 源数据');
  const minute = env.charts.get('practice-minute-chart').option.series.find((s) => s.name === '日 K 金叉信号');
  const daily = env.charts.get('practice-daily-chart').option.series.find((s) => s.name === '日 K 金叉信号');
  assert.equal(minute.data[0].value[1], 8); assert.equal(daily.data[0].value[1], 10);
  assert.match(minute.tooltip.formatter({data: minute.data[0]}), /日 K 信号价格 10.00<br>15:00 分钟价格 8.00/);
});

test('late polling cannot revive cancelled pools and missing tasks permit rescreening', async () => {
  const env = await created(); env.click('practice-screen-start'); await settle();
  let release; const delayed = new Promise((resolve) => { release = resolve; });
  env.server.once = {matches: (c) => c.method === 'GET' && c.url.endsWith('/screen-1'), run: async (_c, server) => {
    const result = server.response({...server.jobs.get('screen-1'), status: 'completed', matched: 1, results: [signalEvent('002625', '2025-09-01')]}); await delayed; return result;
  }};
  env.runTimer(); await settle(); env.click('practice-screen-cancel'); await settle(); release(); await settle();
  assert.match(env.node('practice-screen-summary').textContent, /已取消/); assert.equal(env.node('practice-screen-results-wrap').hidden, true);
  env.click('practice-screen-start'); await settle(); env.server.jobs.delete('screen-2'); env.runTimer(); await settle();
  assert.match(env.node('practice-screen-error').textContent, /任务已失效/); assert.equal(env.timers.size, 0); assert.equal(env.node('practice-screen-start').disabled, false);
  env.click('practice-screen-start'); await settle(); env.click('practice-screen-exit'); await settle();
  assert.equal(env.server.jobs.get('screen-3').status, 'cancelled'); assert.equal(env.timers.size, 0);
});

test('lost scan-start replies recover the same task without launching a duplicate', async () => {
  const env = await created();
  env.server.once = {matches: (c) => c.url === '/api/paper/screens', run: (c, server) => { server.respond(c); throw new Error('screen reply lost'); }};
  env.click('practice-screen-start'); await settle();
  assert.equal(env.server.jobs.size, 1); assert.equal(env.server.postCalls('/screens').length, 1);
  assert.match(env.node('practice-screen-summary').textContent, /等待扫描/); assert.equal(env.node('practice-screen-cancel').disabled, false);
  assert.equal(env.node('practice-screen-error').hidden, true); assert.equal(env.timers.size, 1);
  env.click('practice-screen-cancel'); await settle();
  env.server.once = {matches: (c) => c.url === '/api/paper/screens', run: (_c, server) => server.response({detail: '没有可用的历史日K'}, 400)};
  env.click('practice-screen-start'); await settle();
  assert.match(env.node('practice-screen-error').textContent, /没有可用/); assert.equal(env.node('practice-screen-start').disabled, false);
});

test('refresh restores the saved pool and persistent signal cursor after advancing', async () => {
  const first = await created(); await completeScreen(first); first.click('practice-switch-next'); await settle(); first.click('practice-step'); await settle();
  const resumed = await environment({server: first.server, storage: first.storage});
  assert.match(resumed.node('practice-navigation-mode').textContent, /1 \/ 3/); assert.equal(resumed.node('practice-switch-next').disabled, false);
  assert.equal(resumed.node('practice-minute-chart').dataset.signalId, '002625_d_20250829');
  resumed.click('practice-switch-next'); await settle();
  assert.equal(resumed.server.postCalls('/signals').at(-1).body.current_signal_id, '002625_d_20250829');
  assert.equal(resumed.node('practice-minute-chart').dataset.signalId, '002623_d_20250901');
  assert.equal(resumed.server.postCalls('/screens').length, 1);
});

test('refresh restores a running scan and rejects stale task IDs or legacy minute screens', async () => {
  const first = await created(); first.click('practice-screen-start'); await settle();
  assert.equal(first.storage.get('stock-replay-paper-screen'), 'screen-1');
  const resumed = await environment({server: first.server, storage: first.storage});
  assert.equal(resumed.node('practice-screen-cancel').disabled, false); assert.equal(resumed.timers.size, 1);
  resumed.click('practice-screen-exit'); await settle(); first.storage.set('stock-replay-paper-screen', 'missing');
  const expired = await environment({server: first.server, storage: first.storage});
  assert.match(expired.node('practice-screen-error').textContent, /已失效/); assert.equal(expired.node('practice-screen-start').disabled, false);
  assert.equal(first.storage.get('stock-replay-paper-screen'), '');
  first.server.jobs.set('legacy', {id: 'legacy', period: '15m', status: 'completed', results: []}); first.storage.set('stock-replay-paper-screen', 'legacy');
  const legacy = await environment({server: first.server, storage: first.storage});
  assert.match(legacy.node('practice-screen-error').textContent, /旧筛选任务/); assert.equal(legacy.node('practice-switch-next').disabled, true);
});

test('busy recovery shows another account daily pool cutoff and allows cancellation', async () => {
  const env = await created();
  env.server.jobs.set('other-task', {id: 'other-task', account_id: 'other-account', period: 'd', lookback: 5,
    as_of: '2025-09-01 15:00:00', daily_as_of: '2025-08-29', status: 'running', scanned: 2, total: 9, matched: 1, skipped: 0, results: [signalEvent('999999', '2025-08-29')]});
  env.server.once = {matches: (c) => c.url === '/api/paper/screens' && c.method === 'POST', run: (_c, server) => server.response({detail: '已有扫描正在运行'}, 400)};
  env.click('practice-screen-start'); await settle(); env.click('practice-screen-recover'); await settle();
  assert.match(env.node('practice-screen-status').textContent, /历史窗口截止 2025-08-29/);
  assert.equal(env.node('practice-screen-results-wrap').hidden, true); assert.equal(env.node('practice-screen-cancel').disabled, false);
  env.click('practice-screen-cancel'); await settle(); assert.equal(env.server.jobs.get('other-task').status, 'cancelled');
});

test('result prices and indicators belong to each event and direct clicks send signal IDs', async () => {
  const env = await created(); await completeScreen(env);
  const rows = env.node('practice-screen-results').children;
  assert.equal(rows[0].cells[2].textContent, '10.00'); assert.equal(rows[2].cells[2].textContent, '12.00');
  assert.equal(rows[0].cells[3].textContent, '0.2000 / 0.1000');
  rows[2].cells.at(-1).children[0].click(); await settle();
  assert.equal(env.server.postCalls('/signals').at(-1).body.signal_id, '002625_d_20250901');
  assert.equal(env.server.postCalls('/signals').at(-1).body.code, undefined);
  env.click('practice-screen-exit'); await completeScreen(env, []);
  assert.equal(env.node('practice-switch-next').disabled, true); assert.equal(env.node('practice-switch-prev').disabled, true);
  assert.match(env.node('practice-screen-status').textContent, /暂无金叉信号/);
});

test('server skips events without signal-day 15:00 data and navigation continues from the returned signal', async () => {
  const env = await created(); await completeScreen(env); env.server.unavailableCodes.add('002625_d_20250829');
  env.click('practice-switch-next'); await settle();
  const call = env.server.postCalls('/signals')[0];
  assert.equal(call.body.job_id, 'screen-1'); assert.equal(call.body.direction, 'next'); assert.equal(call.body.codes, undefined);
  assert.equal(env.node('practice-minute-chart').dataset.signalId, '002623_d_20250901'); assert.match(env.node('practice-notice').textContent, /跳过 1 个/);
  assert.match(env.node('practice-navigation-mode').textContent, /2 \/ 3/);
  env.click('practice-switch-next'); await settle(); assert.equal(env.node('practice-minute-chart').dataset.signalId, '002625_d_20250901');
  assert.equal(env.node('practice-switch-next').disabled, true);
  env.click('practice-switch-prev'); await settle(); env.click('practice-switch-prev'); await settle();
  assert.equal(env.node('practice-minute-chart').dataset.signalId, '002623_d_20250901'); assert.match(env.node('practice-notice').textContent, /信号池边界/);
});

(async () => {
  execFileSync(process.execPath, ['--check', scriptPath]);
  const results = [];
  for (const item of tests) { await item.run(); results.push({name: item.name, passed: true}); console.log('PASS ' + item.name); }
  const report = {scope: 'Actual practice.js in Node vm with deterministic DOM/API mocks, plus bundled ECharts SVG rendering and pixel-spacing checks; no browser or network.', tests_passed: results.length, results};
  const output = path.join(root, 'artifacts/practice-page-validation.json'); fs.mkdirSync(path.dirname(output), {recursive: true}); fs.writeFileSync(output, JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify({tests_passed: results.length, report: output}));
})().catch((error) => { console.error(error.stack); process.exitCode = 1; });
