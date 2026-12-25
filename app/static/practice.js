/* Simulated trades and all account calculations are owned by the Python service. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const COLORS = {red: '#dc5b63', green: '#159578', orange: '#db924d', purple: '#a267d0', navy: '#485e9c', gray: '#afbac8', grid: '#f0f3f7', text: '#9cabbc'};
  const LAST_ACCOUNT = 'stock-replay-paper-account';
  const LAST_SCREEN = 'stock-replay-paper-screen';
  const state = {frame: null, generation: 0, busy: false, loading: false, playing: false, timer: null, retry: null, draftCode: '', draftName: '', neighbors: null, searchVersion: 0, neighborVersion: 0, accountsVersion: 0, activeHistory: '', creation: null,
    screen: null, screenEpoch: 0, screenStarting: false, screenCancelling: false, screenTimer: null, screenError: '', screenButtons: [], screenPending: null};
  let minuteChart, dailyChart, searchTimer, resizeTimer;
  const finite = (value) => typeof value === 'number' && Number.isFinite(value);
  const format = (value, digits = 2) => finite(value) ? value.toLocaleString('zh-CN', {minimumFractionDigits: digits, maximumFractionDigits: digits}) : '—';
  const signed = (value, suffix = '') => finite(value) ? `${value > 0 ? '+' : ''}${format(value)}${suffix}` : '—';
  const amount = (value) => !finite(value) ? '—' : Math.abs(value) >= 1e8 ? `${format(value / 1e8)}亿` : Math.abs(value) >= 1e4 ? `${format(value / 1e4)}万` : format(value, Number.isInteger(value) ? 0 : 2);
  const text = (id, value) => { $(id).textContent = value; };
  const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  function signedText(id, value, prefix = '', suffix = '') {
    const element = $(id); element.textContent = prefix + signed(value, suffix);
    element.classList.remove('up', 'down', 'neutral');
    if (finite(value)) element.classList.add(value > 0 ? 'up' : value < 0 ? 'down' : 'neutral');
  }
  function uid() {
    if (window.crypto?.randomUUID) return window.crypto.randomUUID();
    if (!window.crypto?.getRandomValues) throw new Error('浏览器不支持安全的请求标识，请使用本机现代浏览器。');
    const bytes = window.crypto.getRandomValues(new Uint8Array(16));
    return [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('');
  }
  function storageGet(key = LAST_ACCOUNT) { try { return localStorage.getItem(key) || ''; } catch (_) { return ''; } }
  function storageSet(id, key = LAST_ACCOUNT) { try { localStorage.setItem(key, id); } catch (_) { /* Account remains on the server. */ } }
  function rememberAccount(id) {
    storageSet(id);
    // Replace the setup query only after a confirmed response, so refresh resumes
    // this account even when the page originally opened with code/date defaults.
    try { window.history.replaceState(null, '', `/practice?account=${encodeURIComponent(id)}`); } catch (_) { /* Storage still allows recovery from the plain practice URL. */ }
  }
  function notice(message = '', error = false) {
    const element = $('practice-notice'); element.hidden = !message; element.textContent = message; element.classList.toggle('error', error);
  }
  async function api(path, options = {}) {
    let response;
    try { response = await fetch(path, {cache: 'no-store', ...options, headers: {'Content-Type': 'application/json', ...(options.headers || {})}}); }
    catch (_) { const error = new Error('无法连接本地服务。请确认服务器仍在运行。'); error.uncertain = options.method === 'POST'; throw error; }
    let payload;
    try { payload = await response.json(); }
    catch (_) { const error = new Error(`服务返回无法读取的结果（${response.status}）。`); error.status = response.status; error.uncertain = options.method === 'POST'; throw error; }
    if (!response.ok) {
      const error = new Error(typeof payload.detail === 'string' ? payload.detail : `请求失败（${response.status}），请检查输入与账户状态。`);
      error.status = response.status; error.uncertain = options.method === 'POST' && response.status >= 500;
      throw error;
    }
    return payload;
  }
  function post(path, body) { return api(path, {method: 'POST', body: JSON.stringify(body)}); }
  function pause() {
    clearTimeout(state.timer); state.timer = null; state.playing = false; updateControls();
  }
  function schedule() {
    clearTimeout(state.timer); state.timer = null;
    if (!state.playing || !state.frame?.can_advance || state.retry || document.hidden) { state.playing = false; updateControls(); return; }
    state.timer = setTimeout(() => advance('step', 1, true), Number($('practice-speed').value));
  }
  function quantity() {
    const value = Number($('practice-quantity').value);
    return Number.isSafeInteger(value) && value > 0 && value <= 100000000 && value % 100 === 0 ? value : null;
  }
  function updateControls() {
    const frame = state.frame, locked = state.busy || state.loading || Boolean(state.retry);
    const advanceAllowed = Boolean(frame?.can_advance) && !frame?.source_changed;
    const orderAllowed = Boolean(frame?.can_trade) && !frame?.source_changed;
    const qty = quantity(), cost = qty !== null && finite(frame?.current_price) ? qty * frame.current_price : null;
    for (const id of ['practice-step', 'practice-step-four']) $(id).disabled = locked || !advanceAllowed;
    $('practice-next-day').disabled = locked || !advanceAllowed || frame?.can_next_day === false;
    // Pausing is local and remains available while an advance request finishes.
    $('practice-play').disabled = !state.playing && (locked || !advanceAllowed);
    $('practice-play').textContent = state.playing ? 'Ⅱ 暂停推进' : '▶ 自动推进';
    $('practice-refresh').disabled = locked || !frame;
    $('practice-buy').disabled = locked || !orderAllowed || qty === null || !finite(cost) || cost > frame.cash + 0.000001;
    $('practice-sell').disabled = locked || !orderAllowed || qty === null || qty > (frame.position?.available || 0);
    $('practice-all-sell').disabled = locked || !frame || (frame.position?.available || 0) < 100;
    $('practice-all-sell').textContent = (frame?.position?.available || 0) > 100000000 ? '单笔最大可卖' : '全部可卖';
    $('practice-quantity').disabled = locked;
    document.querySelectorAll('[data-quantity]').forEach((button) => { button.disabled = locked; });
    $('practice-create').disabled = locked;
    $('practice-resume').disabled = locked || !$('practice-history').value;
    $('practice-retry').disabled = state.busy || state.loading;
    const navigationLocked = locked || !state.draftCode;
    $('practice-stock-prev').disabled = navigationLocked || !state.neighbors?.previous;
    $('practice-stock-next').disabled = navigationLocked || !state.neighbors?.next;
    updateScreenControls(locked);
    text('practice-order-estimate', qty === null ? '数量须为 100 股整数倍，单笔最多 1 亿股' : `预估金额 ${format(cost)} 元`);
    let status = state.busy || state.loading ? '正在处理…' : !frame ? '等待开始' : frame.source_changed ? '源数据已变化 · 只读' : state.retry ? '待核对请求结果' : state.playing ? '自动推进中' : !advanceAllowed ? '已到数据末尾' : '已暂停';
    text('practice-playback-status', status);
    $('practice-minute-chart').dataset.busy = String(locked);
  }
  function showRetry(pending, error) {
    state.retry = pending; pause();
    $('practice-retry-panel').hidden = false;
    text('practice-retry-text', `${error.message} 为避免重复操作，后续操作暂时锁定。点击核对时会使用同一请求标识，不会重复扣款、推进或创建信号练习账户。`);
    updateControls();
  }
  function clearRetry() { state.retry = null; $('practice-retry-panel').hidden = true; }
  async function execute(pending) {
    if (state.busy || state.loading) return;
    state.busy = true; updateControls();
    const generation = state.generation;
    try {
      const frame = await post(pending.path, pending.body);
      if (generation !== state.generation) return;
      clearRetry();
      if (pending.kind === 'create' || pending.kind === 'signal') {
        state.generation += 1;
        state.frame = null;
        resetChartView();
        $('setup-panel').open = false;
      }
      acceptFrame(frame);
      rememberAccount(frame.id);
      notice(pending.kind === 'order' ? `已模拟${pending.body.side === 'buy' ? '买入' : '卖出'} ${format(pending.body.quantity, 0)} 股，账户已保存。` : pending.kind === 'create' ? '新练习已开始。左侧日 K 随右侧当天阶段更新；点击下一阶段继续。' : pending.kind === 'signal' ? `已进入 ${frame.code} ${frame.name || ''} 的日 K 金叉信号，行情截止 ${frame.signal?.signal_time || frame.time}。已创建独立账户，原持仓保留在旧练习。${frame.navigation?.skipped ? `已跳过 ${frame.navigation.skipped} 个信号日无 15:00 数据的信号点。` : ''}` : '');
      if (pending.kind === 'create' || pending.kind === 'signal') { loadAccounts(frame.id); chooseStock(frame.code, frame.name); }
    } catch (error) {
      if (generation !== state.generation) return;
      if (error.uncertain) showRetry(pending, error);
      else {
        clearRetry(); pause(); notice(error.message, true);
        if (error.status === 409 && state.frame && pending.kind !== 'create') {
          try { acceptFrame(await api(`/api/paper/accounts/${encodeURIComponent(state.frame.id)}`)); }
          catch (_) { /* Preserve the last complete frame and the original error. */ }
        }
      }
    } finally {
      state.busy = false; updateControls();
      if (state.playing) schedule();
    }
  }
  async function createPractice(event) {
    event?.preventDefault();
    if (state.busy || state.loading || state.retry) return;
    pause(); closeSearch();
    const code = state.draftCode || (/^\d{6}$/.test($('practice-stock').value.trim()) ? $('practice-stock').value.trim() : '');
    if (!/^\d{6}$/.test(code)) { notice('请先输入六位股票代码，或从搜索结果选择股票。', true); $('practice-stock').focus(); return; }
    const cash = Number($('practice-initial-cash').value);
    if (!finite(cash) || cash < 1000 || cash > 1e9) { notice('初始资金应在 1,000 元至 1,000,000,000 元之间。', true); return; }
    const body = {code, initial_cash: cash, t_plus_one: $('practice-tplus').checked, request_id: uid()};
    const date = $('practice-start-date').value;
    if (date) {
      const stage = $('practice-start-time').value;
      if (stage) body.start_time = `${date} ${stage}:00`;
      else body.start_date = date;
    }
    notice('正在建立独立练习账户，读取当天阶段与此前日 K…');
    await execute({kind: 'create', path: '/api/paper/accounts', body});
  }
  async function advance(action, steps = 1, autoplay = false) {
    if (!autoplay) pause();
    if (state.busy || state.loading || state.retry || !state.frame?.can_advance) return;
    const frame = state.frame;
    await execute({kind: 'advance', path: `/api/paper/accounts/${encodeURIComponent(frame.id)}/advance`, body: {action, steps, expected_version: frame.version, request_id: uid()}});
  }
  async function order(side) {
    pause();
    if (state.busy || state.loading || state.retry || !state.frame?.can_trade) return;
    const qty = quantity();
    if (qty === null) { notice('买卖数量必须是 100 股的正整数倍，单笔最多 1 亿股。', true); return; }
    const frame = state.frame;
    await execute({kind: 'order', path: `/api/paper/accounts/${encodeURIComponent(frame.id)}/orders`, body: {side, quantity: qty, expected_version: frame.version, request_id: uid()}});
  }
  const screenRunning = () => state.screenStarting || state.screenCancelling || ['queued', 'running'].includes(state.screen?.status);
  const screenComplete = () => state.screen?.status === 'completed' && state.screen?.period === 'd';
  const signalCursor = () => state.frame?.signal?.job_id === state.screen?.id ? state.frame.signal.signal_id : '';
  function screenResults() {
    return screenComplete() ? [...(state.screen.results || [])].sort((a, b) => a.signal_time.localeCompare(b.signal_time) || a.code.localeCompare(b.code)) : [];
  }
  function screenNeighbor(direction) {
    if (!screenComplete()) return null;
    const results = screenResults(), index = results.findIndex((item) => item.signal_id === signalCursor());
    return index < 0 ? results[direction === 'next' ? 0 : results.length - 1] : results[index + (direction === 'next' ? 1 : -1)];
  }
  function updateScreenControls(locked) {
    const frame = state.frame, filtering = screenComplete(), running = screenRunning();
    const switchLocked = locked || !frame || frame.source_changed || !filtering;
    $('practice-switch-prev').disabled = switchLocked || !screenNeighbor('previous');
    $('practice-switch-next').disabled = switchLocked || !screenNeighbor('next');
    $('practice-switch-prev').textContent = '← 上一个信号点';
    $('practice-switch-next').textContent = '下一个信号点 →';
    const results = screenResults(), index = results.findIndex((item) => item.signal_id === signalCursor());
    text('practice-navigation-mode', filtering ? `日 K 金叉 · ${index < 0 ? '未选中' : index + 1} / ${results.length} 个信号` : '日 K 金叉信号点');
    text('practice-navigation-caption', filtering ? '每个信号从信号日 15:00 开始独立练习；原持仓保留' : '先筛选日 K 信号，再逐个进入信号日收盘练习');
    $('practice-screen-start').disabled = locked || !frame || frame.source_changed || running;
    $('practice-screen-start').textContent = state.screen ? '按当前截止重新建信号池' : '筛选日 K 金叉信号';
    $('practice-screen-lookback').disabled = running;
    $('practice-screen-cancel').hidden = !running;
    $('practice-screen-cancel').disabled = !state.screen?.id || state.screenStarting || state.screenCancelling;
    $('practice-screen-cancel').textContent = state.screenCancelling ? '正在取消…' : '取消扫描';
    $('practice-screen-recover').hidden = !state.screenPending || !state.screenError || Boolean(state.screen);
    $('practice-screen-recover').disabled = state.screenStarting;
    $('practice-screen-exit').hidden = !state.screen && !state.screenStarting && !state.screenError;
    for (const {button} of state.screenButtons) button.disabled = switchLocked;
  }
  function renderScreen() {
    const job = state.screen, running = screenRunning(), completed = screenComplete();
    if (job) storageSet(['queued', 'running', 'completed'].includes(job.status) ? job.id : '', LAST_SCREEN);
    const status = $('practice-screen-status'), progress = $('practice-screen-progress');
    let summary = '选择历史窗口，逐个信号点练习', message = state.frame ? '可扫描固定历史窗口内的日 K 金叉事件。同一股票的不同信号可分别练习，回放推进后信号池保持不变。' : '先开始练习，再筛选日 K 金叉信号。信号池建立后保持固定，推进回放不会改变信号顺序。';
    if (state.screenStarting) { summary = '正在启动扫描'; message = '正在建立筛选任务…'; }
    else if (job) {
      const cutoff = job.window_start ? `历史窗口 ${job.window_start} 至 ${job.daily_as_of}` : `历史窗口截止 ${job.daily_as_of || '此前已收盘日'}`;
      const scanned = format(job.scanned || 0, 0), total = format(job.total || 0, 0), matched = format(job.matched ?? job.results?.length ?? 0, 0);
      const label = {queued: '等待扫描', running: '扫描中', completed: '筛选完成', cancelled: '扫描已取消', failed: '扫描失败'}[job.status] || '读取任务';
      summary = `${label} · ${matched} 个信号点`;
      message = `${label} · ${scanned} / ${total} 支股票 · ${matched} 个信号点 · 跳过 ${format(job.skipped || 0, 0)} 支。${cutoff}，固定最近 ${job.lookback} 根日 K；按信号日期、股票代码排序。`;
      if (running) message += ' 全市场本地扫描可能需要一些时间，可取消；完成前不启用结果导航，可继续模拟买卖。';
      if (job.skipped) message += ' 跳过包含历史不足或数据异常的股票。';
      if (completed) message += ' 回放推进不改变信号池；每次切入均从信号日收盘开始。';
      if (completed && !job.results?.length) message += ' 暂无金叉信号，可调整历史窗口后重新筛选。';
      if (job.status === 'cancelled') message += ' 未将部分结果设为筛选范围。';
    }
    text('practice-screen-summary', summary); status.textContent = message;
    progress.hidden = !running || !job;
    progress.max = Math.max(1, job?.total || 1); progress.value = Math.min(progress.max, job?.scanned || 0);
    const error = state.screenError || (job?.status === 'failed' ? job.error || '筛选失败，请重试。' : '');
    $('practice-screen-error').hidden = !error; text('practice-screen-error', error);
    const warnings = job?.warnings || [], warningItems = $('practice-screen-warning-items'); warningItems.replaceChildren();
    $('practice-screen-warnings').hidden = !warnings.length;
    text('practice-screen-warning-count', `扫描数据提示 ${format(job?.warning_count ?? warnings.length, 0)} 条`);
    for (const warning of warnings) { const item = document.createElement('p'); item.textContent = String(warning); warningItems.append(item); }
    const body = $('practice-screen-results'); body.replaceChildren(); state.screenButtons = [];
    $('practice-screen-results-wrap').hidden = !completed || !job.results?.length;
    for (const item of screenResults()) {
      const row = body.insertRow(); row.dataset.code = item.code; row.dataset.signalId = item.signal_id; row.classList.toggle('current', item.signal_id === signalCursor());
      const name = row.insertCell(); name.textContent = `${item.code} ${item.name || ''}`;
      for (const value of [item.signal_time, format(item.close), `${format(item.dif, 4)} / ${format(item.dea, 4)}`, format(item.hist, 4)]) row.insertCell().textContent = value || '—';
      const button = document.createElement('button'); button.type = 'button'; button.className = 'button subtle';
      button.textContent = item.signal_id === signalCursor() ? '重新从信号练习' : '从此信号练习'; button.addEventListener('click', () => switchSignal(null, item.signal_id));
      row.insertCell().append(button); state.screenButtons.push({button, signalId: item.signal_id});
    }
    updateScreenControls(state.busy || state.loading || Boolean(state.retry));
  }
  async function switchSignal(direction, signalId = '') {
    pause();
    if (state.busy || state.loading || state.retry || !state.frame || state.frame.source_changed) return;
    if (!screenComplete() || (signalId ? !screenResults().some((item) => item.signal_id === signalId) : !screenNeighbor(direction))) return;
    const frame = state.frame, body = {expected_version: frame.version, request_id: uid(), job_id: state.screen.id};
    if (signalId) body.signal_id = signalId;
    else { body.direction = direction; if (signalCursor()) body.current_signal_id = signalCursor(); }
    await execute({kind: 'signal', path: `/api/paper/accounts/${encodeURIComponent(frame.id)}/signals`, body});
  }
  function scheduleScreen(epoch, delay = 1000) {
    clearTimeout(state.screenTimer); state.screenTimer = null;
    if (epoch !== state.screenEpoch || !['queued', 'running'].includes(state.screen?.status)) return;
    state.screenTimer = setTimeout(() => pollScreen(epoch), delay);
  }
  async function pollScreen(epoch) {
    state.screenTimer = null;
    if (epoch !== state.screenEpoch || !state.screen?.id) return;
    const id = state.screen.id;
    try {
      const job = await api(`/api/paper/screens/${encodeURIComponent(id)}`);
      if (epoch !== state.screenEpoch || state.screen?.id !== id) return;
      state.screen = job; state.screenError = ''; renderScreen(); scheduleScreen(epoch);
    } catch (error) {
      if (epoch !== state.screenEpoch) return;
      if (error.status === 404) {
        state.screen = {...state.screen, status: 'failed', error: '筛选任务已失效，服务可能已重启或清理任务，请重新筛选。'};
        state.screenError = ''; renderScreen(); return;
      }
      state.screenError = `进度读取失败：${error.message} 将自动重试。`; renderScreen(); scheduleScreen(epoch, 2500);
    }
  }
  async function startScreen() {
    if (state.busy || state.loading || state.retry || !state.frame || state.frame.source_changed || screenRunning()) return;
    pause(); clearTimeout(state.screenTimer); state.screenTimer = null;
    const epoch = ++state.screenEpoch, body = {account_id: state.frame.id, period: 'd', lookback: Number($('practice-screen-lookback').value)};
    state.screenPending = {...body, as_of: state.frame.time};
    state.screen = null; state.screenStarting = true; state.screenError = ''; renderScreen();
    try {
      const job = await post('/api/paper/screens', body);
      if (epoch !== state.screenEpoch) { if (['queued', 'running'].includes(job.status)) post(`/api/paper/screens/${encodeURIComponent(job.id)}/cancel`, {}).catch(() => {}); return; }
      state.screen = job; state.screenStarting = false; renderScreen(); scheduleScreen(epoch);
    } catch (error) {
      if (epoch !== state.screenEpoch) return;
      if (error.uncertain) {
        const recovered = await recoverScreenJob(epoch);
        if (recovered || epoch !== state.screenEpoch) return;
      }
      state.screenStarting = false; state.screenError = `无法启动筛选：${error.message}`; renderScreen();
    }
  }
  async function recoverScreenJob(epoch, includeActive = false) {
    const pending = state.screenPending;
    if (!pending) return false;
    try {
      const payload = await api(includeActive ? '/api/paper/screens' : `/api/paper/screens?account_id=${encodeURIComponent(pending.account_id)}`);
      if (epoch !== state.screenEpoch) return false;
      const jobs = (payload.jobs || []).filter((item) => item.period === 'd');
      const job = jobs.find((item) => item.account_id === pending.account_id && item.period === pending.period && item.lookback === pending.lookback && item.as_of === pending.as_of && ['queued', 'running', 'completed'].includes(item.status))
        || (includeActive ? jobs.find((item) => ['queued', 'running'].includes(item.status)) : null);
      if (!job) return false;
      $('practice-screen-lookback').value = String(job.lookback);
      state.screen = job; state.screenStarting = false; state.screenError = ''; renderScreen(); scheduleScreen(epoch); return true;
    } catch (_) { return false; }
  }
  async function recoverScreen() {
    if (!state.screenPending || state.screenStarting) return;
    const epoch = ++state.screenEpoch; state.screenStarting = true; state.screenError = ''; renderScreen();
    const recovered = await recoverScreenJob(epoch, true);
    if (!recovered && epoch === state.screenEpoch) {
      state.screenStarting = false; state.screenError = '暂未找到同一时点、同一条件的扫描任务。可重试恢复或重新筛选。'; renderScreen();
    }
  }
  async function restoreSavedScreen(id) {
    if (!id || !state.frame || state.screen || state.screenStarting) return;
    const epoch = ++state.screenEpoch; state.screenStarting = true; renderScreen();
    try {
      const job = await api(`/api/paper/screens/${encodeURIComponent(id)}`);
      if (epoch !== state.screenEpoch) return;
      if (job.period !== 'd' || (job.status === 'completed' && (job.results || []).some((item) => !item.signal_id))) {
        storageSet('', LAST_SCREEN); state.screenStarting = false; state.screenError = '旧筛选任务不支持日 K 信号点，请重新筛选。'; renderScreen(); return;
      }
      state.screen = job; state.screenPending = {account_id: job.account_id, period: job.period, lookback: job.lookback, as_of: job.as_of};
      $('practice-screen-lookback').value = String(job.lookback);
      state.screenStarting = false; state.screenError = ''; renderScreen(); scheduleScreen(epoch);
    } catch (error) {
      if (epoch !== state.screenEpoch) return;
      if (error.status === 404) storageSet('', LAST_SCREEN);
      state.screenStarting = false;
      state.screenPending = {account_id: state.frame.id, period: 'd', lookback: Number($('practice-screen-lookback').value), as_of: state.frame.time};
      state.screenError = error.status === 404 ? '上次扫描任务已失效，请重新筛选。' : `无法恢复上次扫描：${error.message}`; renderScreen();
    }
  }
  async function cancelScreen() {
    if (!state.screen?.id || !screenRunning() || state.screenCancelling) return;
    clearTimeout(state.screenTimer); state.screenTimer = null;
    const id = state.screen.id, epoch = ++state.screenEpoch;
    state.screenCancelling = true; state.screenError = ''; renderScreen();
    try {
      const job = await post(`/api/paper/screens/${encodeURIComponent(id)}/cancel`, {});
      if (epoch !== state.screenEpoch) return;
      state.screen = job;
    } catch (error) { if (epoch === state.screenEpoch) state.screenError = `取消结果未确认：${error.message} 正在继续核对进度。`; }
    finally { if (epoch === state.screenEpoch) { state.screenCancelling = false; renderScreen(); scheduleScreen(epoch); } }
  }
  function exitScreen() {
    const old = state.screen; ++state.screenEpoch; clearTimeout(state.screenTimer); state.screenTimer = null;
    state.screen = null; state.screenStarting = false; state.screenCancelling = false; state.screenError = ''; state.screenPending = null; renderScreen();
    storageSet('', LAST_SCREEN);
    if (['queued', 'running'].includes(old?.status)) post(`/api/paper/screens/${encodeURIComponent(old.id)}/cancel`, {}).catch(() => {});
  }
  async function restoreAccount(id, quiet = false) {
    if (!id || state.busy || state.loading || state.retry) return;
    pause(); state.loading = true; const token = ++state.generation; updateControls();
    try {
      const frame = await api(`/api/paper/accounts/${encodeURIComponent(id)}`);
      if (token !== state.generation) return;
      const changedAccount = state.frame?.id !== frame.id;
      if (changedAccount) { state.frame = null; resetChartView(); }
      acceptFrame(frame); rememberAccount(frame.id); $('setup-panel').open = false;
      if (!quiet) notice('已恢复保存的账户和回放时点。');
    } catch (error) {
      if (token !== state.generation) return;
      notice(`无法恢复练习：${error.message} 可选择其他练习，或开始新练习。`, true);
      $('setup-panel').open = true;
    } finally { if (token === state.generation) { state.loading = false; updateControls(); } }
  }
  async function loadAccounts(preferred = '') {
    const token = ++state.accountsVersion;
    try {
      const payload = await api('/api/paper/accounts');
      if (token !== state.accountsVersion) return;
      const accounts = payload.accounts || [];
      const options = [new Option(accounts.length ? '选择已保存的练习…' : '暂无练习记录', '')];
      for (const item of accounts) options.push(new Option(`${item.code} ${item.name || ''} · ${item.time || '尚无时点'} · ${String(item.id).slice(0, 8)}`, item.id));
      $('practice-history').replaceChildren(...options);
      const selected = preferred || state.frame?.id || storageGet();
      if (accounts.some((item) => item.id === selected)) $('practice-history').value = selected;
    } catch (_) { if (token === state.accountsVersion) $('practice-history').replaceChildren(new Option('读取失败，可稍后刷新页面', '')); }
    updateControls();
  }
  function closeSearch() { $('practice-search-results').hidden = true; $('practice-stock').setAttribute('aria-expanded', 'false'); }
  async function chooseStock(code, name = '') {
    state.draftCode = code; state.draftName = name; state.neighbors = null;
    $('practice-stock').value = name ? `${code}  ${name}` : code;
    text('practice-draft-stock', `${code}${name ? ' · ' + name : ''}`); closeSearch();
    const token = ++state.neighborVersion; updateControls();
    try {
      const payload = await api(`/api/stocks/${encodeURIComponent(code)}/neighbors`);
      if (token !== state.neighborVersion || code !== state.draftCode) return;
      state.neighbors = payload;
      $('practice-stock-prev').title = payload.previous ? `${payload.previous.code} ${payload.previous.name}` : '已是第一支股票';
      $('practice-stock-next').title = payload.next ? `${payload.next.code} ${payload.next.name}` : '已是最后一支股票';
    } catch (_) { if (token === state.neighborVersion) text('practice-draft-stock', `${code} · 股票索引不可用`); }
    updateControls();
  }
  async function search() {
    const query = $('practice-stock').value.trim(), token = ++state.searchVersion;
    if (!query) { closeSearch(); return; }
    try {
      const payload = await api(`/api/stocks?q=${encodeURIComponent(query)}&limit=20`);
      if (token !== state.searchVersion || query !== $('practice-stock').value.trim()) return;
      const target = $('practice-search-results'); target.replaceChildren();
      for (const stock of payload.stocks || []) {
        const button = document.createElement('button'); button.type = 'button'; button.setAttribute('role', 'option');
        const name = document.createElement('span'), code = document.createElement('span'); name.textContent = stock.name; code.textContent = stock.code;
        button.append(name, code); button.addEventListener('click', () => chooseStock(stock.code, stock.name)); target.append(button);
      }
      if (!target.children.length) { const item = document.createElement('div'); item.className = 'search-empty'; item.textContent = '未找到匹配股票'; target.append(item); }
      target.hidden = false; $('practice-stock').setAttribute('aria-expanded', 'true');
    } catch (_) { if (token === state.searchVersion) closeSearch(); }
  }
  function acceptFrame(frame) {
    if (!frame || !frame.id || !frame.minute || !frame.daily) throw new Error('模拟账户数据不完整，请同步账户后重试。');
    if (state.frame?.id === frame.id && frame.version < state.frame.version) return;
    const previousDate = state.frame?.time?.slice(0, 10), currentDate = frame.time?.slice(0, 10);
    if (previousDate && currentDate !== previousDate) minuteChart?.clear();
    state.frame = frame;
    text('practice-name', frame.name || frame.code); text('practice-code', frame.code);
    text('practice-account-id', `账户 ${String(frame.id).slice(0, 12)} · 自动保存`);
    $('practice-signal-source').hidden = !frame.signal;
    if (frame.signal) {
      text('practice-signal-title', `◆ 日 K 金叉 · ${frame.signal.signal_time} · 信号价 ${format(frame.signal.close)}`);
      text('practice-signal-detail', `${frame.signal.signal_id} · DIF ${format(frame.signal.dif, 4)} / DEA ${format(frame.signal.dea, 4)} · 15 分钟仅回放 · 后续推进保留此信号来源`);
    }
    text('setup-summary', `当前 ${frame.code} ${frame.name || ''} · 新建不会改变此账户`);
    text('practice-equity', format(frame.equity)); text('practice-cash', format(frame.cash));
    text('practice-capital-note', `初始 ${format(frame.initial_cash)} 元`);
    text('practice-position', format(frame.position?.quantity || 0, 0));
    text('practice-available', `可卖 ${format(frame.position?.available || 0, 0)} 股`);
    text('practice-average', frame.position?.quantity ? format(frame.position.average_cost) : '无持仓');
    text('practice-price', `当前 ${format(frame.current_price)}`); text('practice-order-price', format(frame.current_price));
    signedText('practice-unrealized', frame.position?.unrealized_pnl); signedText('practice-realized', frame.realized_pnl, '已实现 ');
    signedText('practice-pnl', frame.total_pnl); signedText('practice-return', frame.total_return_pct, '收益率 ', '%');
    text('practice-clock', frame.time?.slice(0, 16) || '—');
    const auction = ['09:25', '09:30'].includes(frame.time?.slice(11, 16));
    text('practice-clock-label', auction ? '竞价阶段 · 源时刻' : '当前 15 分钟阶段');
    text('practice-order-basis', auction ? '竞价阶段源价格' : '当前阶段收盘');
    text('practice-rule-summary', `100 股整数倍 · ${frame.rules?.t_plus_one ? 'T+1：当日买入后续日期可卖' : 'T+0 练习：允许当日卖出'}`);
    text('practice-price-basis', frame.price_basis || frame.minute.price_basis || '按源数据价格');
    const rows = frame.minute.rows || [], days = frame.daily.rows || [], lastDay = days[days.length - 1];
    const progress = frame.day_progress || {}, shown = progress.shown ?? rows.length, total = progress.total;
    text('practice-minute-range', rows.length ? `${progress.date || currentDate} · ${format(shown, 0)}${finite(total) ? ' / ' + format(total, 0) : ''} 阶段 · ${(rows[0].time || '').slice(11, 16)}—${(rows[rows.length - 1].time || '').slice(11, 16)}` : '暂无可显示的当天阶段');
    text('practice-day-progress', progress.completed ? frame.can_advance ? '当天已完成 · 下一阶段跨日' : '当天已完成 · 已到末尾' : '只显示当天已知阶段');
    const currentDaily = lastDay?.date === currentDate;
    const partial = currentDaily && (lastDay.partial ?? !progress.completed);
    text('practice-daily-state', currentDaily ? partial ? progress.completed ? '当天未完整' : '当天形成中' : '当天已完成' : lastDay ? '历史日 K' : '等待日 K');
    const signalClose = currentDaily && lastDay.source === 'daily_signal_close';
    text('practice-daily-caption', signalClose ? `历史日 K + ${currentDate} 信号日已收盘日 K · 截至 15:00` : currentDaily ? `历史日 K + ${currentDate} 当天聚合 · 截至 ${(lastDay.as_of || frame.time || '').slice(11, 16)}` : lastDay ? `历史截至 ${lastDay.date}` : '暂无可显示的日 K，可继续推进与模拟买卖');
    text('practice-observed-bars', signalClose ? '信号日已收盘 · 日 K 源数据' : currentDaily ? `当天已聚合 ${format(shown, 0)} 阶段 · 常规 ${format(lastDay.observed_bars ?? shown, 0)}${finite(lastDay.expected_bars ?? total) ? ' / ' + format(lastDay.expected_bars ?? total, 0) : ''} · ${partial ? progress.completed ? '数据不完整' : '随推进更新' : '已完成'}` : `${format(days.length, 0)} 个历史交易日`);
    const warningBox = $('practice-warnings'); warningBox.replaceChildren();
    for (const warning of [...new Set(frame.warnings || [])]) { const p = document.createElement('p'); p.textContent = warning; warningBox.append(p); }
    warningBox.hidden = !warningBox.children.length;
    renderTrades(frame.trades || []); renderCharts(); renderScreen(); updateControls();
    $('practice-minute-chart').dataset.account = frame.id;
    $('practice-minute-chart').dataset.time = frame.time || '';
    $('practice-minute-chart').dataset.version = String(frame.version);
    $('practice-minute-chart').dataset.code = frame.code;
    $('practice-minute-chart').dataset.signalId = frame.signal?.signal_id || '';
    $('practice-daily-chart').dataset.time = frame.time || '';
    $('practice-minute-chart').dataset.date = currentDate || '';
    $('practice-minute-chart').dataset.shown = String(shown);
    $('practice-daily-chart').dataset.lastDate = lastDay?.date || '';
    $('practice-daily-chart').dataset.partial = String(Boolean(partial));
    $('practice-daily-chart').dataset.asOf = lastDay?.as_of || frame.time || '';
    if (!frame.can_advance || frame.source_changed) pause();
  }
  function renderTrades(trades) {
    const body = $('practice-trades'); body.replaceChildren();
    text('practice-trade-count', `${format(trades.length, 0)} 笔成交 · 最新在前`);
    if (!trades.length) { const row = body.insertRow(), cell = row.insertCell(); cell.colSpan = 7; cell.className = 'empty-cell'; cell.textContent = '暂未进行模拟买卖'; return; }
    for (const trade of [...trades].reverse()) {
      const row = body.insertRow(); row.dataset.tradeId = String(trade.id);
      const values = [trade.time?.slice(0, 16), '', format(trade.price), format(trade.quantity, 0), format(trade.amount), trade.side === 'sell' ? signed(trade.realized_pnl) : '—', format(trade.cash_after)];
      values.forEach((value, index) => { const cell = row.insertCell(); cell.textContent = value || '—'; if (index === 5 && trade.side === 'sell') cell.className = trade.realized_pnl > 0 ? 'up' : trade.realized_pnl < 0 ? 'down' : 'neutral'; });
      const badge = document.createElement('span'); badge.className = `side-badge ${trade.side}`; badge.textContent = trade.side === 'buy' ? '买入' : '卖出'; row.cells[1].replaceChildren(badge);
    }
  }
  const baseAxis = {axisLine: {show: false}, axisTick: {show: false}, axisLabel: {color: COLORS.text, fontSize: 9}, splitLine: {lineStyle: {color: COLORS.grid}}, axisPointer: {label: {backgroundColor: '#788ba4', fontSize: 10}}};
  function markerSeries(rows, period, side, offset = 0) {
    const groups = new Map(), indexes = new Map(rows.map((row, index) => [period === 'minute' ? row.time : row.date, index + offset]));
    for (const trade of state.frame?.trades || []) {
      if (trade.side !== side) continue;
      const key = period === 'minute' ? trade.time : trade.time.slice(0, 10);
      if (!indexes.has(key)) continue;
      const group = groups.get(key) || {quantity: 0, amount: 0, count: 0};
      group.quantity += trade.quantity; group.amount += trade.price * trade.quantity; group.count++;
      groups.set(key, group);
    }
    const data = [...groups].map(([key, value]) => ({value: [indexes.get(key), value.amount / value.quantity], quantity: value.quantity, tradeCount: value.count, stamp: key}));
    return {name: side === 'buy' ? '模拟买入' : '模拟卖出', type: 'scatter', data, symbol: 'triangle', symbolRotate: side === 'buy' ? 0 : 180, symbolSize: 10, symbolOffset: [0, side === 'buy' ? 16 : -16], itemStyle: {color: side === 'buy' ? COLORS.red : COLORS.green}, label: {show: true, formatter: side === 'buy' ? 'B' : 'S', position: side === 'buy' ? 'bottom' : 'top', color: side === 'buy' ? COLORS.red : COLORS.green, fontSize: 9, distance: 2}, tooltip: {formatter: (params) => `${escape(params.data.stamp)}<br>${side === 'buy' ? '模拟买入' : '模拟卖出'} ${format(params.data.quantity, 0)} 股<br>均价 ${format(params.data.value[1])} · ${params.data.tradeCount} 笔`}, z: 10, clip: false, emphasis: {scale: 1.2}};
  }
  function signalSeries(rows, period, offset = 0) {
    const signal = state.frame?.signal;
    const index = signal && signal.code === state.frame.code && signal.signal_time <= state.frame.time
      ? rows.findIndex((row) => period === 'minute' ? row.time === signal.signal_time : row.date === (signal.date || signal.signal_time.slice(0, 10))) : -1;
    const markerPrice = index < 0 ? null : period === 'minute' ? rows[index].close : signal.close;
    return {name: '日 K 金叉信号', type: 'scatter', data: index >= 0 && finite(markerPrice) ? [{value: [index + offset, markerPrice], signal}] : [],
      symbol: 'diamond', symbolSize: 14, symbolOffset: [0, -27], itemStyle: {color: '#c29134', borderColor: '#fff', borderWidth: 1.5},
      label: {show: true, formatter: '金叉', position: 'top', color: '#a77a27', fontSize: 9, distance: 3},
      tooltip: {formatter: (params) => { const item = params.data.signal; return `${escape(item.signal_id)}<br>日 K 金叉 · ${escape(item.signal_time)}<br>日 K 信号价格 ${format(item.close)}${period === 'minute' ? `<br>15:00 分钟价格 ${format(params.data.value[1])}` : ''}<br>DIF ${format(item.dif, 4)} / DEA ${format(item.dea, 4)}`; }},
      z: 11, clip: false, emphasis: {scale: 1.15}};
  }
  function zoomBounds(option, count) {
    const zoom = option?.dataZoom?.[0] || {};
    const start = finite(zoom.startValue) ? zoom.startValue : Math.round((zoom.start || 0) * Math.max(0, count - 1) / 100);
    const end = finite(zoom.endValue) ? zoom.endValue : Math.round((zoom.end ?? 100) * Math.max(0, count - 1) / 100);
    return {start: Math.max(0, Math.min(count - 1, start)), end: Math.max(0, Math.min(count - 1, end))};
  }
  function chartOption(period, previous) {
    const source = state.frame[period], rows = source.rows || [], indicators = source.indicators || {};
    const minute = period === 'minute', offset = minute ? 0 : Math.max(0, 60 - rows.length);
    const labels = [...Array(offset).fill(''), ...rows.map((row) => minute ? row.time : row.date)];
    const chart = minute ? minuteChart : dailyChart, availableWidth = Math.max(1, chart.getWidth() - 62);
    let plotWidth = availableWidth, start = Math.max(0, labels.length - 60), end = labels.length - 1;
    if (minute) {
      const dailyOption = dailyChart.getOption(), dailyCount = dailyOption.xAxis?.[0]?.data?.length || 60;
      const dailyZoom = zoomBounds(dailyOption, dailyCount);
      const dailyWidth = Math.max(1, dailyChart.getWidth() - 62);
      const pitch = dailyWidth / Math.max(1, dailyZoom.end - dailyZoom.start + 1);
      const visible = Math.max(1, Math.floor(availableWidth / pitch));
      const capacity = Math.max(18, rows.length, state.frame.day_progress?.total || 0, visible);
      labels.push(...Array(capacity - labels.length).fill(''));
      // Fixed blank slots preserve candle spacing as the known prefix grows.
      // They have no timestamps, prices, volume, or indicators.
      plotWidth = Math.min(availableWidth, visible * pitch);
      start = Math.max(0, rows.length - visible); end = start + visible - 1;
    } else if (previous?.xAxis?.[0]?.data?.length) {
      const oldLabels = previous.xAxis[0].data, bounds = zoomBounds(previous, oldLabels.length);
      const span = bounds.end - bounds.start;
      if (bounds.end >= oldLabels.length - 2) {
        start = Math.max(0, end - span);
      } else {
        const first = oldLabels[bounds.start], last = oldLabels[bounds.end];
        // Date anchors survive the server's rolling history window. Blank
        // leading slots are display space and never treated as dates.
        const anchoredStart = first ? labels.findIndex((label) => label && label >= first) : 0;
        let anchoredEnd = -1;
        for (let i = labels.length - 1; i >= 0; i--) { if (labels[i] && labels[i] <= last) { anchoredEnd = i; break; } }
        if (anchoredStart >= 0 && anchoredEnd >= anchoredStart) { start = anchoredStart; end = anchoredEnd; }
        else { start = 0; end = Math.min(labels.length - 1, span); }
      }
    }
    const slots = labels.length, visibleSlots = end - start + 1;
    const pad = (values) => [...Array(offset).fill(null), ...rows.map((_, index) => values[index] ?? null), ...Array(slots - offset - rows.length).fill(null)];
    const lines = $('practice-show-ma').checked ? [['ma5', COLORS.orange], ['ma10', COLORS.purple], ['ma20', COLORS.navy]].map(([key, color]) => ({name: key.toUpperCase(), type: 'line', data: pad(indicators[key] || []), symbol: 'none', connectNulls: false, lineStyle: {width: 1.15, color}, itemStyle: {color}, emphasis: {disabled: true}, animation: false})) : [];
    const node = $(`practice-${period}-chart`);
    node.dataset.pitch = String(plotWidth / visibleSlots); node.dataset.plotWidth = String(plotWidth); node.dataset.visibleSlots = String(visibleSlots);
    const zoomCommon = {xAxisIndex: [0, 1], startValue: start, endValue: end, filterMode: 'filter', minValueSpan: minute ? visibleSlots - 1 : Math.min(8, slots - 1)};
    if (minute) { zoomCommon.maxValueSpan = visibleSlots - 1; zoomCommon.zoomLock = true; }
    return {
      animation: false, textStyle: {fontFamily: 'Microsoft YaHei, Segoe UI, sans-serif'},
      axisPointer: {link: [{xAxisIndex: 'all'}]},
      grid: [{left: 14, width: plotWidth, top: 14, height: '66%'}, {left: 14, width: plotWidth, top: '77%', height: '13%'}],
      tooltip: {trigger: 'axis', confine: true, backgroundColor: 'rgba(255,255,255,.98)', borderColor: '#e4ebf4', borderWidth: 1, padding: 11, extraCssText: 'box-shadow:0 5px 20px #263a4f10;border-radius:6px;', axisPointer: {type: 'cross', lineStyle: {color: '#afbed0', type: 'dashed'}, crossStyle: {color: '#afbed0'}}, formatter(params) {
        const item = params.find((value) => value.seriesType === 'candlestick') || params[0], index = item?.dataIndex - offset, row = rows[index];
        if (!row) return '';
        const pair = (label, value) => `<div style="display:flex;justify-content:space-between;gap:24px;margin-top:4px"><span style="color:#94a2b4">${label}</span><span>${value}</span></div>`;
        const trades = (state.frame.trades || []).filter((trade) => period === 'minute' ? trade.time === row.time : trade.time.slice(0, 10) === row.date);
        return `<div style="font-size:10px;color:#587089;min-width:150px"><b>${escape(period === 'minute' ? row.time : row.date)}${period === 'minute' && ['09:25', '09:30'].includes(row.time?.slice(11, 16)) ? ' · 竞价源时刻' : ''}</b>${pair('开盘 / 收盘', `${format(row.open)} / ${format(row.close)}`)}${pair('最高 / 最低', `${format(row.high)} / ${format(row.low)}`)}${pair('成交量', `${amount(row.volume)} 手`)}${['ma5', 'ma10', 'ma20'].map((key) => pair(key.toUpperCase(), format(indicators[key]?.[index]))).join('')}${trades.length ? '<div style="border-top:1px solid #edf1f6;margin-top:7px;padding-top:5px">' + trades.map((trade) => `${trade.side === 'buy' ? '买入' : '卖出'} ${format(trade.quantity, 0)} 股 @ ${format(trade.price)}`).join('<br>') + '</div>' : ''}</div>`;
      }},
      xAxis: [
        {type: 'category', data: labels, boundaryGap: true, axisLine: {show: false}, axisTick: {show: false}, axisLabel: {show: false}, splitLine: {show: false}, min: 0, max: slots - 1},
        {type: 'category', data: labels, gridIndex: 1, boundaryGap: true, axisLine: {lineStyle: {color: '#edf1f6'}}, axisTick: {show: false}, axisLabel: {color: COLORS.text, fontSize: 8, hideOverlap: true, formatter: (value) => period === 'minute' ? value.slice(11, 16) : value.slice(2)}, splitLine: {show: false}, min: 0, max: slots - 1}
      ],
      yAxis: [{...baseAxis, position: 'right', scale: true, splitNumber: 4}, {...baseAxis, gridIndex: 1, position: 'right', scale: true, splitNumber: 1, min: 0, splitLine: {show: false}, axisLabel: {...baseAxis.axisLabel, fontSize: 8, formatter: amount}}],
      dataZoom: [{type: 'inside', ...zoomCommon, zoomOnMouseWheel: !minute}, {type: 'slider', ...zoomCommon, bottom: 1, height: 12, showDetail: false, showDataShadow: false, borderColor: '#f0f3f7', backgroundColor: '#fafbfd', fillerColor: '#d9e5f345', handleStyle: {color: '#fff', borderColor: '#d8e1ed'}, moveHandleSize: 0}],
      graphic: [{type: 'text', left: 15, top: '73%', style: {text: '成交量 · 手', fill: '#93a3b6', font: '9px Microsoft YaHei'}}],
      series: [{name: period === 'minute' ? '15 分钟 K' : '日 K', type: 'candlestick', data: pad(rows.map((row) => [row.open, row.close, row.low, row.high])).map((value) => value || [null, null, null, null]), itemStyle: {color: '#fff', color0: COLORS.green, borderColor: COLORS.red, borderColor0: COLORS.green, borderWidth: 1.2}, barMaxWidth: 13, large: false, progressive: 0}, ...lines,
        {name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: pad(rows.map((row) => ({value: row.volume, itemStyle: row.close > row.open ? {color: '#fff', borderColor: COLORS.red, borderWidth: 1} : {color: row.close < row.open ? COLORS.green : COLORS.gray}}))), barMaxWidth: 13}, markerSeries(rows, period, 'buy', offset), markerSeries(rows, period, 'sell', offset), signalSeries(rows, period, offset)]
    };
  }
  function resetChartView() { minuteChart?.clear(); dailyChart?.clear(); }
  function renderCharts() {
    if (!state.frame || !window.echarts) return;
    for (const [period, chart, id] of [['daily', dailyChart, 'practice-daily-empty'], ['minute', minuteChart, 'practice-minute-empty']]) {
      const rows = state.frame[period]?.rows || [];
      $(id).hidden = Boolean(rows.length);
      if (rows.length) chart.setOption(chartOption(period, chart.getOption()), true); else chart.clear();
    }
  }
  function bind() {
    $('practice-create-form').addEventListener('submit', createPractice);
    $('practice-stock').addEventListener('input', () => {
      clearTimeout(searchTimer); state.searchVersion++; state.neighborVersion++;
      const value = $('practice-stock').value.trim(); state.draftCode = /^\d{6}$/.test(value) ? value : ''; state.draftName = ''; state.neighbors = null;
      text('practice-draft-stock', state.draftCode || '请从搜索结果选择股票'); updateControls(); searchTimer = setTimeout(search, 180);
    });
    $('practice-stock').addEventListener('keydown', (event) => { if (event.key === 'Escape') closeSearch(); if (event.key === 'Enter' && !$('practice-search-results').hidden) { const first = $('practice-search-results').querySelector('button'); if (first) { event.preventDefault(); first.click(); } } });
    document.addEventListener('click', (event) => { if (!event.target.closest('.stock-input-wrap')) closeSearch(); });
    $('practice-stock-prev').addEventListener('click', () => { const stock = state.neighbors?.previous; if (stock) chooseStock(stock.code, stock.name); });
    $('practice-stock-next').addEventListener('click', () => { const stock = state.neighbors?.next; if (stock) chooseStock(stock.code, stock.name); });
    $('practice-switch-prev').addEventListener('click', () => switchSignal('previous'));
    $('practice-switch-next').addEventListener('click', () => switchSignal('next'));
    $('practice-screen-start').addEventListener('click', startScreen);
    $('practice-screen-cancel').addEventListener('click', cancelScreen);
    $('practice-screen-recover').addEventListener('click', recoverScreen);
    $('practice-screen-exit').addEventListener('click', exitScreen);
    $('practice-history').addEventListener('change', updateControls);
    $('practice-resume').addEventListener('click', () => restoreAccount($('practice-history').value));
    $('practice-refresh').addEventListener('click', () => restoreAccount(state.frame?.id, true));
    $('practice-quantity').addEventListener('input', updateControls);
    document.querySelectorAll('[data-quantity]').forEach((button) => button.addEventListener('click', () => { $('practice-quantity').value = button.dataset.quantity; updateControls(); }));
    $('practice-all-sell').addEventListener('click', () => { const available = Math.min(100000000, state.frame?.position?.available || 0); $('practice-quantity').value = String(Math.floor(available / 100) * 100); updateControls(); });
    $('practice-buy').addEventListener('click', () => order('buy'));
    $('practice-sell').addEventListener('click', () => order('sell'));
    $('practice-step').addEventListener('click', () => advance('step', 1));
    $('practice-step-four').addEventListener('click', () => advance('step', 4));
    $('practice-next-day').addEventListener('click', () => advance('next_day'));
    $('practice-play').addEventListener('click', () => { if (state.playing) pause(); else if (!state.busy && !state.loading && !state.retry && state.frame?.can_advance) { state.playing = true; updateControls(); schedule(); } });
    $('practice-speed').addEventListener('change', () => { if (state.playing) schedule(); });
    $('practice-show-ma').addEventListener('change', renderCharts);
    $('practice-retry').addEventListener('click', () => { if (state.retry) execute(state.retry); });
    document.addEventListener('visibilitychange', () => { if (document.hidden) pause(); });
    window.addEventListener('pagehide', () => { pause(); clearTimeout(state.screenTimer); state.screenTimer = null; });
    window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { dailyChart?.resize(); minuteChart?.resize(); renderCharts(); }, 80); });
  }
  async function init() {
    const savedScreen = storageGet(LAST_SCREEN);
    bind(); updateControls();
    if (!window.echarts) { notice('本地图表组件载入失败，请刷新页面并检查 vendor 文件。', true); return; }
    minuteChart = echarts.init($('practice-minute-chart'), null, {renderer: 'canvas'});
    dailyChart = echarts.init($('practice-daily-chart'), null, {renderer: 'canvas'});
    dailyChart.on('datazoom', () => {
      if (!state.frame?.minute?.rows?.length) return;
      const option = dailyChart.getOption(), count = option.xAxis?.[0]?.data?.length || 60, bounds = zoomBounds(option, count);
      $('practice-daily-chart').dataset.visibleSlots = String(bounds.end - bounds.start + 1);
      $('practice-daily-chart').dataset.pitch = String(Math.max(1, dailyChart.getWidth() - 62) / (bounds.end - bounds.start + 1));
      minuteChart.setOption(chartOption('minute', minuteChart.getOption()), true);
    });
    const query = new URLSearchParams(window.location.search);
    const code = /^\d{6}$/.test(query.get('code') || '') ? query.get('code') : '002624';
    const date = query.get('date') || '';
    if (/^\d{4}-\d{2}-\d{2}$/.test(date)) $('practice-start-date').value = date;
    const time = query.get('time') || '';
    if ([...$('practice-start-time').options].some((option) => option.value === time)) $('practice-start-time').value = time;
    const restoreId = query.get('account') || ((!query.has('code') && !query.has('date')) ? storageGet() : '');
    const tasks = [chooseStock(code), loadAccounts(restoreId)];
    if (restoreId) tasks.push(restoreAccount(restoreId, true));
    await Promise.allSettled(tasks);
    if (savedScreen || state.frame?.signal?.job_id) await restoreSavedScreen(savedScreen || state.frame.signal.job_id);
    updateControls();
  }
  init().catch((error) => { pause(); notice(error.message || '模拟页面初始化失败。', true); });
})();
