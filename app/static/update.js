/* A local background job continues independently of the browser tab. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const base = '/api/kline-update';
  const activeStatuses = new Set(['queued', 'running', 'cancelling']);
  const statusNames = {queued: '等待开始', running: '正在更新', cancelling: '正在停止', completed: '更新完成', partial: '部分失败', failed: '更新失败', cancelled: '已停止', interrupted: '服务中断'};
  const syncStatusNames = {...statusNames, running: '正在同步', completed: '同步完成', partial: '部分未同步', failed: '同步失败'};
  const state = {config: null, positions: null, positionsStale: false, positionsGeneration: 0, positionTimer: null, jobs: [], current: null, pending: false, uncertainMutation: false, refreshing: false, pollTimer: null, generation: 0, syncError: false};
  const positionPollInterval = 25000;
  const text = (id, value) => { $(id).textContent = value == null ? '—' : String(value); };
  const count = (value) => Number.isFinite(Number(value)) ? Number(value).toLocaleString('zh-CN') : '0';
  const active = (job) => !!job && activeStatuses.has(job.status);
  const isSync = (job) => job?.mode === 'sync' || job?.period === 'both';
  const periodName = (period) => period === 'both' ? '日 K + 15 分钟' : period === '15m' ? '15 分钟' : '日 K';
  const jobStatus = (job) => isSync(job) && ['failed', 'partial'].includes(job.status) && job.results?.some((result) => result.partial_sync && result.committed) ? '部分同步 · 待续接' : (isSync(job) ? syncStatusNames : statusNames)[job.status] || job.status;
  const availableFor = (job) => !!state.config?.project_available && (isSync(job) ? ['d', '15m'] : [job.period]).every((period) => state.config?.dependencies?.[period]?.available);

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(base + path, {cache: 'no-store', ...options, signal: controller.signal, headers: {'Content-Type': 'application/json', ...(options.headers || {})}});
      let value;
      try { value = await response.json(); } catch (_) { throw new Error('服务返回异常（' + response.status + '），请确认本地服务正在运行。'); }
      if (!response.ok) throw new Error(typeof value.detail === 'string' ? value.detail : '请求失败（' + response.status + '）');
      return value;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('服务响应超时，请检查本地服务。');
      throw error;
    } finally { clearTimeout(timeout); }
  }

  function notice(message = '', error = false) {
    text('notice', message);
    $('notice').hidden = !message;
    $('notice').classList.toggle('error', error);
  }

  function controls() {
    const running = state.jobs.some(active) || active(state.current);
    const available = availableFor({period: 'both'});
    const all = $('scope').value === 'all';
    $('update-fields').disabled = !state.config || running || state.pending || state.uncertainMutation;
    $('start-update').disabled = !available || running || state.pending || state.uncertainMutation;
    $('start-update').firstElementChild.textContent = state.pending ? '正在提交…' : state.uncertainMutation ? '正在核对后台任务…' : running ? '已有行情任务运行中' : all ? '一键同步全部本地股票' : '一键同步所选股票';
    $('codes-field').hidden = all;
    $('codes').required = !all;
    text('scope-summary', all ? '全部本地股票' : '指定股票');
    text('scope-note', all ? '本地已收录 ' + count(state.config?.local_stock_count) + ' 只股票，同步其中接口支持的股票，不会自动扩展列表。' : '输入需要同时同步两个周期的六位股票代码。');
    const missing = ['d', '15m'].filter((period) => !state.config?.dependencies?.[period]?.available).map(periodName);
    text('provider-note', !state.config ? '正在检查两个行情接口…' : !state.config.project_available ? '未找到本地行情项目，请查看下方接口信息。' : missing.length ? missing.join('、') + '接口尚未就绪，请查看下方接口信息。' : '日 K 与 15 分钟接口已就绪');
    $('provider-note').classList.toggle('error', !available && !!state.config);
    $('cancel').hidden = !active(state.current);
    $('cancel').disabled = state.pending || state.uncertainMutation || state.current?.status === 'cancelling';
    text('cancel', state.current?.status === 'cancelling' ? '正在停止…' : isSync(state.current) ? '停止同步' : '停止更新');
    $('retry').hidden = !state.current || active(state.current) || !(state.current.failed > 0 || state.current.processed < state.current.total);
    text('retry', isSync(state.current) ? '继续未同步与未完成股票' : state.current && state.current.processed < state.current.total ? '继续失败与未完成股票' : '重试失败股票');
    $('retry').disabled = running || state.pending || state.uncertainMutation || !state.current || !availableFor(state.current);
    $('job-history').disabled = state.pending || !state.jobs.length;
    $('refresh').disabled = state.refreshing || state.pending;
  }

  function positionRange(min, max, indexed) {
    if (!indexed) return '待核验';
    if (!min && !max) return '暂无已确认位置';
    if (!min || !max) return '部分截至 ' + (max || min);
    return min === max ? min : min + ' — ' + max;
  }

  function renderPositions(data) {
    if (data) state.positions = data;
    const positions = state.positions?.positions || {};
    const indexing = state.positions?.indexing || {};
    const indexed = Math.max(0, Number(positions.indexed) || 0);
    const total = Math.max(indexed, Number(positions.total ?? state.config?.local_stock_count) || 0);
    const incomplete = indexed < total || !state.positions;
    const scanning = indexing.status === 'running';
    const failed = indexing.status === 'failed';
    text('sync-target', state.positions?.sync_target || state.config?.sync_target || '等待服务确认');
    text('positions-coverage', '已核验 ' + count(indexed) + ' / ' + count(total) + ' 只股票');
    text('daily-position', positionRange(positions.daily_min, positions.daily_max, indexed));
    text('minute-position', positionRange(positions.minute_min, positions.minute_max, indexed));
    text('synced-position', positionRange(positions.synced_min, positions.synced_max, indexed));
    text('unsynced-count', !indexed || positions.unsynced == null ? '待核验' : count(positions.unsynced) + ' 只');
    text('index-status', state.positionsStale ? '状态待刷新' : failed ? '核验未完成' : scanning ? '正在扫描' : incomplete ? '尚未全部核验' : total ? '全部已核验' : '暂无本地股票');
    $('index-status').className = 'status-badge ' + (state.positionsStale || failed ? 'partial' : scanning || incomplete ? 'running' : 'completed');
    $('index-progress').max = total || 1;
    $('index-progress').value = Math.min(total, scanning ? Math.max(indexed, Number(indexing.processed) || 0) : indexed);
    text('index-message', indexing.message || (scanning ? '正在后台扫描已有数据，核验结果会自动刷新。' : incomplete ? '等待完成已有数据核验。' : '已完成已有股票数据核验。'));
    text('positions-note', state.positionsStale ? '连接暂时中断，以上是上次核验结果，正在自动重连。' : failed ? '核验未完成，以上日期仅代表已核验部分；未同步数量也包含待核验股票。请查看核验提示或刷新状态。' : incomplete || scanning ? '以上日期仅代表已核验部分；未同步数量也包含待核验股票，不能据此判断全部股票已同步。' : '截止范围表示不同股票的最早与最晚位置；已核验不等于已同步，未同步股票可通过一键同步继续处理。');
    if (positions.cached) text('positions-note', '截止位置缓存，每股同步前核验。' + $('positions-note').textContent);
    $('positions-note').classList.toggle('warning', state.positionsStale || failed || incomplete || Number(positions.unsynced) > 0);
  }

  function renderConfig(config) {
    state.config = config;
    text('project-dir', config.project_dir || '尚未配置');
    text('connection-status', config.project_available ? '已找到本地行情项目' : '未找到本地行情项目，请检查服务配置中的项目路径。');
    $('connection-status').classList.toggle('error', !config.project_available);
    for (const [period, prefix] of [['d', 'daily'], ['15m', 'minute']]) {
      text(prefix + '-output', config.output_dirs?.[period] || '—');
      text(prefix + '-provider', periodName(period) + '：' + (config.dependencies?.[period]?.message || '接口状态未知'));
      $(prefix + '-provider').classList.toggle('error', !config.dependencies?.[period]?.available);
    }
    $('config-notes').replaceChildren(...(config.notes || []).map((value) => { const item = document.createElement('li'); item.textContent = value; return item; }));
    ++state.positionsGeneration;
    state.positionsStale = false;
    renderPositions({positions: config.positions, indexing: config.indexing, sync_target: config.sync_target});
    controls();
  }

  function renderHistory() {
    const selected = state.current?.id;
    const options = state.jobs.map((job) => {
      const option = document.createElement('option');
      option.value = job.id;
      option.textContent = String(job.created_at || '').replace('T', ' ').slice(0, 19) + ' · ' + periodName(isSync(job) ? 'both' : job.period) + ' · ' + count(job.total) + ' 只 · ' + jobStatus(job);
      option.selected = selected === job.id;
      return option;
    });
    if (!options.length) { const option = document.createElement('option'); option.textContent = '暂无任务记录'; option.value = ''; options.push(option); }
    $('job-history').replaceChildren(...options);
  }

  function remember(job) {
    const index = state.jobs.findIndex((item) => item.id === job.id);
    if (index >= 0) state.jobs[index] = job;
    else state.jobs.unshift(job);
  }

  function resultValues(result, job) {
    const sync = isSync(job);
    const status = sync && result.partial_sync && result.committed ? '部分同步 / 待续接' : (sync ? {updated: '同步成功', empty: '已核验无新增', failed: '未同步 / 失败'} : {updated: '已更新', empty: '无新数据', failed: '失败'})[result.status] || result.status;
    const daily = result.daily_latest || result.periods?.d?.latest || (!sync && job.period === 'd' ? result.latest : null);
    const minute = result.minute_latest || result.periods?.['15m']?.latest || (!sync && job.period === '15m' ? result.latest : null);
    const coverage = typeof result.coverage === 'string' ? result.coverage : result.coverage?.message;
    const details = [...new Set([result.error, result.message, coverage].filter(Boolean))].join(' · ');
    const rows = result.periods ? '日 ' + count(result.periods.d?.rows) + ' / 分 ' + count(result.periods['15m']?.rows) : result.status === 'failed' && !result.committed ? '—' : count(result.rows);
    return [result.code, status, daily || '—', minute || '—', sync ? result.synced_through || '未确认' : '旧单周期任务', rows, details || (result.status === 'empty' ? sync ? '两个周期已核验，本次无新增记录' : '所选区间未返回记录' : '—')];
  }

  function renderJob(job) {
    state.current = job;
    $('job-empty').hidden = !!job;
    $('job-detail').hidden = !job;
    text('job-status', job ? jobStatus(job) : '尚无任务');
    $('job-status').className = 'status-badge' + (job ? ' ' + job.status : '');
    if (!job) { renderHistory(); controls(); return; }
    remember(job);
    const sync = isSync(job);
    const total = Math.max(0, Number(job.total) || 0);
    const processed = Math.max(0, Number(job.processed) || 0);
    const percent = total ? Math.min(100, Math.floor(processed / total * 100)) : 0;
    text('progress-count', count(processed) + ' / ' + count(total));
    text('progress-percent', percent + '%');
    $('job-progress').max = total || 1;
    $('job-progress').value = processed;
    text('job-range', sync ? '日 K + 15 分钟 · 目标 ' + (job.target_date || job.end || '自动确定') : periodName(job.period) + ' · ' + job.start + ' — ' + job.end);
    text('current-code', active(job) && job.current_code ? '当前股票 ' + job.current_code + (job.current_period ? ' · ' + periodName(job.current_period) : '') : job.finished_at ? '结束于 ' + String(job.finished_at).replace('T', ' ').slice(0, 19) : jobStatus(job));
    for (const key of ['succeeded', 'empty', 'failed']) text(key, count(job[key]));
    text('succeeded-label', sync ? '同步成功' : '已更新');
    text('empty-label', sync ? '已核验无新增' : '无新数据');
    text('failed-label', sync ? '待续接 / 失败' : '失败');
    text('job-message', job.message || (active(job) ? '正在拉取并核验行情，刷新或离开网页不会取消任务。' : '本次任务已结束。'));
    const results = Array.isArray(job.results) ? job.results : [];
    $('view-klines').hidden = !(job.succeeded > 0 || job.empty > 0 || results.some((result) => result.committed));
    const firstUsable = results.find((result) => (['updated', 'empty'].includes(result.status) || result.committed) && /^[0-9]{6}$/.test(result.code));
    $('view-klines').href = firstUsable ? '/?code=' + firstUsable.code + '&period=' + encodeURIComponent(sync ? 'd' : job.period) : '/';
    const shown = results.slice(-200);
    text('results-count', results.length > shown.length ? '显示最近 ' + shown.length + ' / ' + count(results.length) + ' 条' : count(results.length) + ' 条结果');
    const rows = shown.map((result) => {
      const row = document.createElement('tr');
      resultValues(result, job).forEach((value, index) => { const cell = document.createElement('td'); cell.textContent = value; if (index === 1) cell.className = 'result-' + result.status; row.append(cell); });
      return row;
    });
    if (!rows.length) { const row = document.createElement('tr'); const cell = document.createElement('td'); cell.colSpan = 7; cell.className = 'empty-cell'; cell.textContent = '股票处理完成后，两个周期的结果将在这里显示'; row.append(cell); rows.push(row); }
    $('results').replaceChildren(...rows);
    text('job-logs', Array.isArray(job.logs) && job.logs.length ? job.logs.join('\n') : '暂无日志');
    renderHistory();
    controls();
  }

  async function loadJobs(preferLatest = false) {
    const generation = state.generation;
    const data = await api('/jobs');
    if (generation !== state.generation) return;
    state.jobs = Array.isArray(data.jobs) ? data.jobs : [];
    const selected = !preferLatest && state.jobs.find((job) => job.id === state.current?.id);
    const job = selected || state.jobs.find(active) || state.jobs[0] || null;
    if (job) {
      const detail = await api('/jobs/' + encodeURIComponent(job.id));
      if (generation === state.generation) { state.uncertainMutation = false; renderJob(detail); }
    } else { state.uncertainMutation = false; renderJob(null); }
  }

  async function loadPositions() {
    const generation = ++state.positionsGeneration;
    try {
      const data = await api('/positions');
      if (generation === state.positionsGeneration) { state.positionsStale = false; renderPositions(data); }
    } catch (error) {
      if (generation === state.positionsGeneration) { state.positionsStale = true; renderPositions(); }
      throw error;
    }
  }

  function schedulePositionPoll() {
    clearTimeout(state.positionTimer);
    state.positionTimer = setTimeout(async () => {
      if (state.refreshing || !state.config) { schedulePositionPoll(); return; }
      try { await loadPositions(); }
      catch (_) { /* loadPositions marks the cached panel stale until recovery. */ }
      schedulePositionPoll();
    }, positionPollInterval);
  }

  function schedulePoll() {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(async () => {
      if (state.pending || state.refreshing) { schedulePoll(); return; }
      if (!state.config) { await refresh(); return; }
      try { await loadJobs(); if (state.syncError) { notice(); state.syncError = false; } }
      catch (error) { notice('状态同步失败：' + error.message + ' 将自动重连；任务可能仍在后台运行。', true); state.syncError = true; }
      schedulePoll();
    }, state.jobs.some(active) || active(state.current) ? 1500 : 6000);
  }

  async function refresh() {
    if (state.refreshing || state.pending) return;
    state.refreshing = true;
    clearTimeout(state.positionTimer);
    controls();
    try { renderConfig(await api('/config')); await loadJobs(); notice(); state.syncError = false; }
    catch (error) { notice(error.message, true); state.syncError = true; }
    finally { state.refreshing = false; controls(); schedulePoll(); schedulePositionPoll(); }
  }

  async function mutate(path, body) {
    if (state.pending || state.uncertainMutation) return;
    state.pending = true;
    state.generation++;
    clearTimeout(state.pollTimer);
    controls();
    notice();
    try { renderJob(await api(path, {method: 'POST', body: JSON.stringify(body || {})})); await loadJobs(); }
    catch (error) {
      state.uncertainMutation = true;
      notice(error.message + ' 已重新核对后台任务，请查看任务记录。', true);
      try { await loadJobs(true); } catch (_) { notice(error.message + ' 暂时无法确认后台任务，请恢复连接后点击“刷新状态”。', true); state.syncError = true; }
    } finally {
      state.pending = false;
      controls();
      schedulePoll();
    }
  }

  $('update-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if (state.pending || $('start-update').disabled) return;
    const scope = $('scope').value;
    const codes = scope === 'all' ? [] : [...new Set($('codes').value.trim().split(/[\s,，;；]+/).filter(Boolean))];
    if (scope === 'selected' && (!codes.length || codes.some((code) => !/^[0-9]{6}$/.test(code)))) { notice('请输入六位股票代码，多只股票可用逗号、空格或换行分隔。', true); $('codes').focus(); return; }
    mutate('/sync', {scope, codes});
  });
  $('scope').addEventListener('change', controls);
  $('refresh').addEventListener('click', refresh);
  $('cancel').addEventListener('click', () => { if (state.current && active(state.current) && !$('cancel').disabled) mutate('/jobs/' + encodeURIComponent(state.current.id) + '/cancel'); });
  $('retry').addEventListener('click', () => { if (state.current && !active(state.current) && !$('retry').disabled) mutate('/jobs/' + encodeURIComponent(state.current.id) + '/retry'); });
  $('job-history').addEventListener('change', async () => {
    const id = $('job-history').value;
    if (!id) return;
    const generation = ++state.generation;
    try { const job = await api('/jobs/' + encodeURIComponent(id)); if (generation === state.generation) { renderJob(job); notice(); } }
    catch (error) { if (generation === state.generation) notice(error.message, true); }
  });
  window.addEventListener('pageshow', (event) => { if (event.persisted) refresh(); });
  const code = new URLSearchParams(window.location.search).get('code');
  if (code && /^[0-9]{6}$/.test(code)) { $('codes').value = code; $('scope').value = 'selected'; $('scope-settings').open = true; }
  refresh();
})();
