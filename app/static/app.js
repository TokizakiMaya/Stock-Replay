/* Local chart presentation. All price indicators and replay accounting come from Python. */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const colors = {red: '#e6575d', green: '#159978', blue: '#5b8ee6', yellow: '#d7a720', orange: '#db924d', purple: '#a267d0', navy: '#485e9c', teal: '#3b9c91', gray: '#b0bac7', grid: '#f0f3f6', text: '#98a4b2'};
  const state = {code: '002624', name: '完美世界', tab: 'daily', period: 'd', daily: null, neighbors: null, stockVersion: 0, klineVersion: 0, loadingKline: false, selectedKey: '', dates: [], frame: null, generation: 0, searchVersion: 0, replayQueue: Promise.resolve(), pollTimer: null, controlsPending: 0, loadingReplay: false, loadingStock: false, range: 120, selectedDate: '', replayDate: '', dragging: false, lastVersion: -1};
  let dailyChart, replayChart, searchTimer, resizeTimer;
  const finite = (value) => typeof value === 'number' && Number.isFinite(value);
  const num = (value, digits = 2) => finite(value) ? value.toLocaleString('zh-CN', {minimumFractionDigits: digits, maximumFractionDigits: digits}) : '—';
  const signed = (value, suffix = '') => finite(value) ? `${value > 0 ? '+' : ''}${num(value)}${suffix}` : '—';
  const short = (value) => !finite(value) ? '—' : Math.abs(value) >= 1e8 ? `${num(value / 1e8)}亿` : Math.abs(value) >= 1e4 ? `${num(value / 1e4)}万` : num(value, value % 1 ? 2 : 0);
  const escape = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]));
  const text = (id, value) => { $(id).textContent = value; };
  const colorClass = (element, value) => { element.classList.remove('up', 'down', 'neutral'); if (finite(value)) element.classList.add(value > 0 ? 'up' : value < 0 ? 'down' : 'neutral'); };

  async function api(path, options = {}) {
    const response = await fetch(path, {cache: 'no-store', ...options, headers: {'Content-Type': 'application/json', ...(options.headers || {})}});
    let data;
    try { data = await response.json(); } catch (_) { throw new Error(`服务返回异常（${response.status}）`); }
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `请求失败（${response.status}）`);
    return data;
  }
  function notify(message = '', error = false) {
    const element = $('notice');
    element.hidden = !message;
    element.textContent = message;
    element.classList.toggle('error', error);
  }
  function showWarnings(items) {
    const element = $('data-warnings');
    const unique = [...new Set((items || []).filter(Boolean))];
    element.replaceChildren(...unique.map((item) => { const p = document.createElement('p'); p.textContent = item; return p; }));
    element.hidden = !unique.length;
  }
  function chartMessage(id, message, description = '', loading = false) {
    const element = $(id);
    element.hidden = false;
    element.replaceChildren();
    const icon = document.createElement('span'); icon.className = loading ? 'spinner' : 'empty-symbol'; icon.textContent = loading ? '' : '◷';
    const title = document.createElement('strong'); title.textContent = message;
    const sub = document.createElement('small'); sub.textContent = description;
    element.append(icon, title, sub);
  }
  function updateQuote(summary, date, replay = false) {
    const row = summary || {};
    text('stock-name', state.name || state.code); text('stock-code', state.code);
    text('quote-price', num(row.close)); colorClass($('quote-price'), row.change);
    text('quote-change', `${signed(row.change)}  ${signed(row.change_pct, '%')}`); colorClass($('quote-change'), row.change);
    text('quote-context', replay ? `${date || '—'} · ${state.frame ? state.frame.time : '等待载入'} 回放` : state.period === '15m' ? `${date || '—'} · 15分钟K线 · 涨跌较前一根` : `${date || '—'} · 历史收盘`);
    for (const key of ['open', 'high', 'low']) { text(`quote-${key}`, num(row[key])); colorClass($(`quote-${key}`), null); }
    text('quote-volume', short(row.volume)); text('quote-amount', short(row.amount));
    text('amount-label', replay ? '成交额（估）' : '成交额');
    text('last-stat-label', replay ? '均价（估）' : state.period === '15m' ? 'K线周期' : '换手率');
    text('quote-extra', replay ? num(row.average) : state.period === '15m' ? '15 分钟' : finite(row.turnover_pct) ? `${num(row.turnover_pct)}%` : '—');
  }
  function selectedDailyRow() {
    if (!state.daily?.rows.length) return null;
    return state.daily.rows.find((row) => (row.time || row.date) === state.selectedKey) || state.daily.rows[state.daily.rows.length - 1];
  }
  function updateDailyDetails(index) {
    const data = state.daily;
    if (!data || index < 0 || index >= data.rows.length || state.tab !== 'daily') return;
    const row = data.rows[index];
    updateQuote(row, row.time || row.date);
    for (const key of ['ma5', 'ma10', 'ma20', 'ma30']) text(key, num(data.indicators?.[key]?.[index]));
    if (dailyChart && dailyChart.getOption().series?.length) {
      dailyChart.setOption({graphic: dailyIndicatorGraphics(index)});
    }
  }
  function resetQuoteForReplay() {
    updateQuote(null, $('replay-date').value, true);
    for (const id of ['replay-latest', 'replay-average', 'replay-reference']) text(id, '—');
  }
  function clearPoll() { clearTimeout(state.pollTimer); state.pollTimer = null; }
  function serial(operation) {
    const result = state.replayQueue.then(operation);
    state.replayQueue = result.catch(() => {});
    return result;
  }
  function discardSession(id) {
    if (!id) return;
    serial(() => api(`/api/replays/${encodeURIComponent(id)}`, {method: 'DELETE'})).catch(() => {});
  }
  function invalidateReplay() {
    clearPoll();
    const old = state.frame;
    state.generation += 1;
    state.frame = null;
    state.lastVersion = -1;
    state.loadingReplay = false;
    state.dragging = false;
    if (old) discardSession(old.id);
    $('comparison-panel').hidden = true;
    $('trades-body').replaceChildren();
    if (replayChart) { replayChart.dispatchAction({type: 'hideTip'}); replayChart.clear(); }
    text('replay-time', '09:25:00'); text('replay-count', '0 条成交'); text('playback-status', '尚未载入');
    $('replay-progress').value = '0'; updateProgressPaint(); updateControls();
    return state.generation;
  }
  function setTab(tab) {
    if (state.tab === 'replay' && tab === 'daily' && state.frame?.status === 'playing') control('pause', undefined, true);
    state.tab = tab;
    for (const name of ['daily', 'replay']) {
      $(`${name}-panel`).hidden = name !== tab;
      $(`tab-${name}`).classList.toggle('active', name === tab);
      $(`tab-${name}`).setAttribute('aria-selected', String(name === tab));
    }
    $('view-label').replaceChildren();
    const dot = document.createElement('span'); dot.className = 'tiny-dot';
    $('view-label').append(dot, document.createTextNode(tab === 'daily' ? ' 历史行情' : ' 交易时间回放'));
    if (tab === 'daily') {
      clearPoll();
      if (state.daily) { updateDailyDetails(Math.max(0, state.daily.rows.indexOf(selectedDailyRow()))); showWarnings(state.daily.warnings); } else { updateQuote(null, ''); showWarnings([]); }
      requestAnimationFrame(() => dailyChart?.resize());
    } else {
      if (!replayChart && window.echarts) replayChart = echarts.init($('replay-chart'), null, {renderer: 'canvas'});
      if (state.frame) { displayFrame(state.frame); schedulePoll(); } else resetQuoteForReplay();
      requestAnimationFrame(() => { replayChart?.resize(); if (state.frame) renderReplay(state.frame); });
    }
  }
  function updateNavigation() {
    const busy = state.loadingStock || state.loadingKline || state.loadingReplay;
    $('stock-prev').disabled = busy || !state.neighbors?.previous;
    $('stock-next').disabled = busy || !state.neighbors?.next;
    $('stock-prev').title = state.neighbors?.previous ? `${state.neighbors.previous.code} ${state.neighbors.previous.name}` : '已是第一支股票';
    $('stock-next').title = state.neighbors?.next ? `${state.neighbors.next.code} ${state.neighbors.next.name}` : '已是最后一支股票';
    text('stock-position', state.neighbors ? `${state.neighbors.index ?? '—'} / ${state.neighbors.total.toLocaleString()}` : '—');
    $('period-daily').disabled = state.loadingStock;
    $('period-15m').disabled = state.loadingStock;
  }
  function updatePeriodLabels() {
    const minute = state.period === '15m';
    $('practice-selected').hidden = !minute;
    for (const [id, period] of [['period-daily', 'd'], ['period-15m', '15m']]) {
      $(id).classList.toggle('active', state.period === period);
      $(id).setAttribute('aria-pressed', String(state.period === period));
    }
    text('period-description', minute ? '每根代表 15 分钟 · MA 周期按根计算' : '每根代表一个交易日 · MA 周期按根计算');
    const labels = minute ? {60: '近 60 根', 120: '近 120 根', 250: '近 250 根', all: '全部'} : {60: '近 60 日', 120: '近 120 日', 250: '近一年', all: '全部'};
    document.querySelectorAll('[data-range]').forEach((button) => { button.textContent = labels[button.dataset.range]; });
    $('daily-chart').setAttribute('aria-label', minute ? '15分钟K线、成交量与TRIX图' : '日K、成交量与TRIX图');
    $('daily-chart').dataset.period = state.period;
  }
  async function loadKlines(preferredDate = '') {
    const version = ++state.klineVersion, code = state.code, period = state.period;
    state.loadingKline = true; state.daily = null; state.selectedDate = ''; state.selectedKey = '';
    updatePeriodLabels(); updateNavigation();
    $('daily-date').value = ''; $('daily-date').disabled = true; $('replay-selected').disabled = true;
    text('daily-range', '—'); text('kline-price-basis', '正在读取价格口径');
    for (const key of ['ma5', 'ma10', 'ma20', 'ma30']) text(key, '—');
    dailyChart?.dispatchAction({type: 'hideTip'}); dailyChart?.clear();
    $('daily-chart').dataset.renderedPeriod = ''; $('daily-chart').dataset.code = '';
    if (state.tab === 'daily') { updateQuote(null, ''); showWarnings([]); }
    chartMessage('daily-loading', period === '15m' ? '正在整理 15 分钟 K 线' : '正在整理历史日 K', '按时间合并本地行情记录', true);
    try {
      const result = await api(`/api/stocks/${encodeURIComponent(code)}/klines?period=${period}`);
      if (version !== state.klineVersion || code !== state.code || period !== state.period) return;
      state.daily = result; state.name = result.name || state.name || code;
      text('stock-name', state.name);
      text('kline-price-basis', result.price_basis || '源数据价格 · 复权口径未确认');
      const rows = result.rows || [];
      if (!rows.length) { chartMessage('daily-loading', '没有可用的 K 线数据', '请切换周期或选择其他股票'); return; }
      let index = rows.length - 1;
      if (preferredDate) { for (let i = rows.length - 1; i >= 0; i--) { if (rows[i].date === preferredDate) { index = i; break; } } }
      state.selectedDate = rows[index].date; state.selectedKey = rows[index].time || rows[index].date;
      $('daily-date').value = state.selectedDate; $('daily-date').min = rows[0].date; $('daily-date').max = rows[rows.length - 1].date;
      $('daily-date').disabled = false; $('replay-selected').disabled = false;
      renderDaily();
      if (preferredDate && state.selectedDate === preferredDate) focusKlineDate(preferredDate, false);
      $('daily-loading').hidden = true;
      if (state.tab === 'daily') { updateDailyDetails(index); showWarnings(result.warnings); }
    } catch (error) {
      if (version !== state.klineVersion || code !== state.code || period !== state.period) return;
      state.daily = null;
      text('kline-price-basis', '当前周期暂无可用数据');
      chartMessage('daily-loading', period === '15m' ? '15 分钟行情载入失败' : '日 K 行情载入失败', error.message);
      if (state.tab === 'daily') notify(error.message, true);
    } finally {
      if (version === state.klineVersion && code === state.code) { state.loadingKline = false; updateNavigation(); }
    }
  }
  async function changePeriod(period) {
    if (state.loadingStock || !['d', '15m'].includes(period)) return;
    if (period === state.period && state.daily) return;
    const date = state.selectedDate;
    state.period = period; notify();
    await loadKlines(date);
  }
  function focusKlineDate(date, message = true) {
    const rows = state.daily?.rows || [];
    const first = rows.findIndex((row) => row.date === date);
    if (first < 0) { if (message) notify('所选日期没有当前周期的 K 线，请选择其他交易日'); return false; }
    let last = first;
    while (last + 1 < rows.length && rows[last + 1].date === date) last++;
    state.selectedDate = date; state.selectedKey = rows[last].time || rows[last].date;
    $('daily-date').value = date;
    updateDailyDetails(last);
    dailyChart.dispatchAction({type: 'dataZoom', startValue: Math.max(0, first - 80), endValue: Math.min(rows.length - 1, last + 25)});
    if (message) notify();
    return true;
  }
  async function selectStock(code, name = '') {
    const requestedDate = $('replay-date').value || state.replayDate;
    const token = ++state.stockVersion;
    invalidateReplay();
    state.loadingStock = true;
    state.code = code; state.name = name || code; state.neighbors = null; state.dates = []; state.replayDate = '';
    $('stock-search').value = ''; closeSearch(); notify(); showWarnings([]);
    updateQuote(null, '', state.tab === 'replay');
    $('replay-date').value = ''; $('replay-date').disabled = true; $('load-replay').disabled = true;
    $('available-dates').disabled = true;
    $('available-dates').replaceChildren(new Option('正在查找成交归档…', ''));
    text('date-availability', '正在查找本地成交记录');
    chartMessage('replay-empty', '选择一天，让行情重新开始', '载入后从首笔成交前开始，按交易时间回放');
    updateNavigation();
    const results = await Promise.allSettled([
      loadKlines(),
      api(`/api/stocks/${encodeURIComponent(code)}/replay-dates`),
      api(`/api/stocks/${encodeURIComponent(code)}/neighbors`)
    ]);
    if (token !== state.stockVersion || state.code !== code) return;
    state.loadingStock = false;
    if (results[2].status === 'fulfilled') state.neighbors = results[2].value;
    else text('stock-position', '索引不可用');
    if (results[1].status === 'fulfilled') {
      state.dates = results[1].value.dates || [];
      const dates = [...state.dates].reverse();
      $('available-dates').replaceChildren(new Option('选择成交归档日期', ''), ...dates.map((date) => new Option(date, date)));
      const preferred = requestedDate || (state.dates.includes('2025-09-01') ? '2025-09-01' : state.dates[state.dates.length - 1]);
      $('replay-date').value = preferred || state.selectedDate || '';
      $('available-dates').value = state.dates.includes(preferred) ? preferred : '';
      text('date-availability', state.dates.length ? `${state.dates.length.toLocaleString()} 个归档日期 · 载入时核验个股记录` : '未找到成交归档，可输入日期尝试载入');
    } else {
      $('replay-date').value = requestedDate || state.selectedDate || '';
      $('available-dates').replaceChildren(new Option('日期索引不可用', ''));
      text('date-availability', results[1].reason.message);
    }
    $('replay-date').disabled = false; $('load-replay').disabled = false; $('available-dates').disabled = false;
    text('stock-name', state.name); text('stock-code', state.code);
    updateNavigation();
    if (state.tab === 'replay') { resetQuoteForReplay(); if ($('replay-date').value) await createReplay($('replay-date').value); }
  }
  const gridAxis = {axisLine: {show: false}, axisTick: {show: false}, axisLabel: {color: colors.text, fontSize: 10}, splitLine: {lineStyle: {color: colors.grid}}, axisPointer: {label: {backgroundColor: '#61738c', fontSize: 10}}};
  function line(name, data, color, xAxisIndex = 0, extra = {}) {
    return {name, type: 'line', xAxisIndex, yAxisIndex: xAxisIndex, data, symbol: 'none', showSymbol: false, connectNulls: false, animation: false, lineStyle: {width: 1.4, color}, itemStyle: {color}, emphasis: {disabled: true}, ...extra};
  }
  function dailyTooltip(params) {
    if (!params.length || !state.daily) return '';
    const index = params[0].dataIndex; const row = state.daily.rows[index];
    if (!row) return '';
    const item = (label, value, color = '#6c7a8c') => `<div style="display:flex;justify-content:space-between;gap:26px;margin-top:5px"><span style="color:#9aa6b5">${label}</span><b style="font-weight:500;color:${color}">${value}</b></div>`;
    return `<div style="font-size:11px;min-width:170px"><b style="color:#485b73">${escape(row.time || row.date)}</b>${item('开盘 / 收盘', `${num(row.open)} / ${num(row.close)}`)}${item('最高 / 最低', `${num(row.high)} / ${num(row.low)}`)}${item(state.period === '15m' ? '较前一根涨跌幅' : '涨跌幅', signed(row.change_pct, '%'), row.change >= 0 ? colors.red : colors.green)}${item('成交量', `${short(row.volume)} 手`)}${item('成交额', `${short(row.amount)} 元`)}${['ma5', 'ma10', 'ma20', 'ma30'].map((key, i) => item(key.toUpperCase(), num(state.daily.indicators?.[key]?.[index]), [colors.orange, colors.purple, colors.navy, colors.teal][i])).join('')}${['vma5', 'vma10', 'vma20'].map((key, i) => item(`量 MA ${[5, 10, 20][i]}`, short(state.daily.indicators?.[key]?.[index]), [colors.orange, colors.purple, colors.navy][i])).join('')}${item('TRIX (12)', num(state.daily.indicators?.trix?.[index]), colors.orange)}${item('TRMA (20)', num(state.daily.indicators?.trma?.[index]), colors.purple)}<div style="margin-top:9px;color:#acb6c2;font-size:9px">双击蜡烛，回放当天</div></div>`;
  }
  function dailyIndicatorGraphics(index) {
    const indicators = state.daily?.indicators || {};
    const narrow = dailyChart && dailyChart.getWidth() < 550;
    return [
      {id: 'volume-label', type: 'text', left: 15, top: '57%', style: {text: narrow ? '成交量' : '成交量 · 手', fill: '#7a8b9e', font: '11px Microsoft YaHei'}},
      ...['vma5', 'vma10', 'vma20'].map((key, i) => ({id: key, type: 'text', left: (narrow ? 72 : 116) + i * (narrow ? 83 : 109), top: '57%', style: {text: `${[5, 10, 20][i]}: ${short(indicators[key]?.[index])}`, fill: [colors.orange, colors.purple, colors.navy][i], font: '10px Segoe UI'}})),
      {id: 'trix-label', type: 'text', left: 15, top: '78%', style: {text: 'TRIX (12, 20)', fill: '#7a8b9e', font: '11px Segoe UI'}},
      {id: 'trix-value', type: 'text', left: 116, top: '78%', style: {text: `TRIX: ${num(indicators.trix?.[index])}`, fill: colors.orange, font: '10px Segoe UI'}},
      {id: 'trma-value', type: 'text', left: 210, top: '78%', style: {text: `TRMA: ${num(indicators.trma?.[index])}`, fill: colors.purple, font: '10px Segoe UI'}}
    ];
  }
  function renderDaily() {
    if (!state.daily || !dailyChart) return;
    const rows = state.daily.rows; const dates = rows.map((row) => row.time || row.date); const indicators = state.daily.indicators || {};
    const end = rows.length - 1; const start = state.range === 'all' ? 0 : Math.max(0, rows.length - state.range);
    const baseX = {type: 'category', data: dates, boundaryGap: true, ...gridAxis, splitLine: {show: false}, axisLabel: {...gridAxis.axisLabel, formatter: (value) => state.period === '15m' ? `${value.slice(5, 10)}\n${value.slice(11, 16)}` : value, hideOverlap: true}, axisPointer: {snap: true, label: {backgroundColor: '#61738c'}}};
    dailyChart.setOption({animation: false, backgroundColor: '#fff', textStyle: {fontFamily: 'Segoe UI, Microsoft YaHei, sans-serif'},
      tooltip: {trigger: 'axis', confine: true, backgroundColor: 'rgba(255,255,255,.97)', borderColor: '#e8edf4', borderWidth: 1, padding: 13, extraCssText: 'box-shadow:0 5px 25px #24385015;border-radius:7px;', formatter: dailyTooltip, axisPointer: {type: 'cross', lineStyle: {color: '#a5b5c9', type: 'dashed'}, crossStyle: {color: '#a5b5c9'}}},
      axisPointer: {link: [{xAxisIndex: 'all'}]},
      grid: [{left: 54, right: 24, top: 12, height: state.period === '15m' ? '49%' : '51%'}, {left: 54, right: 24, top: '62%', height: '13%'}, {left: 54, right: 24, top: '83%', height: '10%'}],
      xAxis: [{...baseX, gridIndex: 0}, {...baseX, gridIndex: 1, axisLabel: {show: false}}, {...baseX, gridIndex: 2, axisLabel: {show: false}}],
      yAxis: [{...gridAxis, scale: true, splitNumber: 4, axisLabel: {...gridAxis.axisLabel, formatter: (value) => num(value)}}, {...gridAxis, gridIndex: 1, scale: false, splitNumber: 2, axisLabel: {...gridAxis.axisLabel, formatter: short}}, {...gridAxis, gridIndex: 2, scale: true, splitNumber: 2, axisLabel: {...gridAxis.axisLabel, formatter: (value) => num(value)}, splitLine: {lineStyle: {color: colors.grid, type: 'dashed'}}}],
      dataZoom: [{type: 'inside', xAxisIndex: [0, 1, 2], startValue: start, endValue: end, minValueSpan: 12, filterMode: 'filter'}, {type: 'slider', xAxisIndex: [0, 1, 2], startValue: start, endValue: end, bottom: 2, height: 17, showDetail: false, showDataShadow: false, borderColor: '#f0f3f7', backgroundColor: '#f8fafc', fillerColor: '#dfe7f550', handleStyle: {color: '#fff', borderColor: '#cbd7e6'}, moveHandleSize: 0, textStyle: {color: colors.text}}],
      graphic: dailyIndicatorGraphics(end),
      series: [{name: state.period === '15m' ? '15 分钟 K' : '日 K', type: 'candlestick', large: false, progressive: 0, data: rows.map((row) => [row.open, row.close, row.low, row.high]), itemStyle: {color: '#fff', color0: colors.green, borderColor: colors.red, borderColor0: colors.green, borderWidth: 1}, emphasis: {itemStyle: {borderWidth: 1.7}}, barMaxWidth: 15},
        ...['ma5', 'ma10', 'ma20', 'ma30'].map((key, i) => line(key.toUpperCase(), indicators[key] || [], [colors.orange, colors.purple, colors.navy, colors.teal][i])),
        {name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: rows.map((row) => ({value: row.volume, itemStyle: row.close > row.open ? {color: '#fff', borderColor: colors.red, borderWidth: 1} : {color: row.close < row.open ? colors.green : colors.gray}})), barMaxWidth: 15},
        ...['vma5', 'vma10', 'vma20'].map((key, i) => line(key.toUpperCase(), indicators[key] || [], [colors.orange, colors.purple, colors.navy][i], 1)),
        line('TRIX', indicators.trix || [], colors.orange, 2), line('TRMA', indicators.trma || [], colors.purple, 2)]
    }, {notMerge: true});
    text('daily-range', `${dates[0] || '—'} — ${dates[dates.length - 1] || '—'} · ${rows.length.toLocaleString()} ${state.period === '15m' ? '根 15 分钟 K 线' : '个交易日'}`);
    $('daily-chart').dataset.renderedPeriod = state.period;
    $('daily-chart').dataset.code = state.code;
  }
  function dailyIndexFromEvent(event) {
    if (state.loadingKline || state.tab !== 'daily' || !state.daily) return -1;
    const x = event.offsetX, y = event.offsetY;
    if (!finite(x) || !finite(y) || !dailyChart.containPixel({gridIndex: 0}, [x, y])) return -1;
    const index = Math.round(dailyChart.convertFromPixel({xAxisIndex: 0}, x));
    return Number.isInteger(index) && index >= 0 && index < state.daily.rows.length ? index : -1;
  }
  function prepareDailyChart() {
    dailyChart.on('updateAxisPointer', (event) => {
      const info = event.axesInfo?.find((axis) => axis.axisDim === 'x');
      if (info) updateDailyDetails(Number(info.value));
    });
    // Handle the main plot surface once: thin candles and graphics rebuilt by
    // hover must not make selecting a trading date depend on a shape hit-test.
    const surface = dailyChart.getZr();
    surface.on('click', (event) => {
      const row = state.daily?.rows[dailyIndexFromEvent(event)];
      if (row) { state.selectedDate = row.date; state.selectedKey = row.time || row.date; $('daily-date').value = row.date; }
    });
    surface.on('dblclick', (event) => {
      const row = state.daily?.rows[dailyIndexFromEvent(event)];
      if (row) createReplay(row.date, true);
    });
    surface.on('globalout', () => { if (state.daily) updateDailyDetails(state.daily.rows.indexOf(selectedDailyRow())); });
  }
  function replayDomain(frame) {
    const reference = frame.reference;
    let low = finite(reference) ? reference : Infinity;
    let high = finite(reference) ? reference : -Infinity;
    for (const point of frame.points || []) {
      for (const value of [point.price, point.average]) {
        if (finite(value)) { low = Math.min(low, value); high = Math.max(high, value); }
      }
    }
    if (!Number.isFinite(low)) return {min: 0, max: 1};
    if (finite(reference) && reference > 0) {
      const spread = Math.max(reference * .005, Math.abs(high - reference) * 1.1, Math.abs(reference - low) * 1.1);
      return {min: reference - spread, max: reference + spread};
    }
    const padding = Math.max((high - low) * .1, Math.abs(high) * .005, .01);
    return {min: low - padding, max: high + padding};
  }
  function timeAtCoordinate(x, frame) {
    const fixed = frame.axis?.ticks?.find((tick) => Math.abs(tick[0] - x) < .01);
    if (fixed) return fixed[1];
    const all = [...(frame.points || []), ...(frame.minutes || [])];
    const match = all.find((point) => Math.abs(point.x - x) < .02);
    if (match) return match.time;
    const ticks = frame.axis?.ticks || [];
    const combined = ticks.find((tick) => tick[1].includes('11:30') && tick[1].includes('13:00'));
    const origin = ticks.find((tick) => tick[1] === '09:25') || [0, '09:25'];
    let seconds = Math.round((x - origin[0]) * 60 + 9 * 3600 + 25 * 60);
    if (combined && x > combined[0]) seconds += 90 * 60;
    return `${String(Math.floor(seconds / 3600)).padStart(2, '0')}:${String(Math.floor(seconds % 3600 / 60)).padStart(2, '0')}`;
  }
  function replayTooltip(params) {
    const frame = state.frame;
    if (!frame || !params?.length) return '';
    const first = params.find((param) => Array.isArray(param.value)) || params[0];
    const x = first.value?.[0];
    if (!finite(x)) return '';
    const entries = params.filter((param) => Array.isArray(param.value) && finite(param.value[1]));
    return `<div style="min-width:140px;font-size:11px"><b style="color:#485b73">${escape(timeAtCoordinate(x, frame))}</b>${entries.map((param) => `<div style="display:flex;justify-content:space-between;gap:25px;margin-top:6px"><span style="color:${typeof param.color === 'string' ? escape(param.color) : '#7a8b9e'}">${escape(param.seriesName)}</span><b style="font-weight:500">${/买盘|卖盘|中性/.test(param.seriesName) ? `${short(param.value[1])} 手` : num(param.value[1])}</b></div>`).join('')}</div>`;
  }
  function replayIndicatorGraphics(frame) {
    const minute = frame.minutes?.[frame.minutes.length - 1];
    return [{type: 'text', left: 15, top: '58%', style: {text: '成交量 · 手', fill: '#7a8b9e', font: '11px Microsoft YaHei'}}, {type: 'text', left: 117, top: '58%', style: {text: '买盘', fill: colors.red, font: '10px Microsoft YaHei'}}, {type: 'text', left: 158, top: '58%', style: {text: '卖盘', fill: colors.green, font: '10px Microsoft YaHei'}}, {type: 'text', left: 198, top: '58%', style: {text: '中性', fill: colors.gray, font: '10px Microsoft YaHei'}}, {type: 'text', left: 15, top: '79%', style: {text: 'RSI', fill: '#7a8b9e', font: '11px Segoe UI'}},
      ...[['rsi6', '6', colors.orange], ['rsi12', '12', colors.purple], ['rsi24', '24', colors.navy]].map(([key, label, color], i) => ({type: 'text', left: 62 + i * 88, top: '79%', style: {text: `${label}: ${num(minute?.[key])}`, fill: color, font: '10px Segoe UI'}}))];
  }
  function replayTimeGraphics(axis) {
    const width = replayChart.getWidth();
    const plotWidth = Math.max(1, width - 118);
    const opening = axis.ticks.find((tick) => tick[1] === '09:30');
    const labels = axis.ticks.filter((tick) => tick[1] !== '09:25' && tick[0] >= (opening?.[0] ?? axis.min));
    const span = Math.max(1, axis.max - axis.min);
    return labels.map(([x, label], i) => {
      const estimatedWidth = label.length * 5.7;
      const center = 54 + (x - axis.min) / span * plotWidth;
      const left = i === 0 ? 54 : Math.max(54, Math.min(width - 64 - estimatedWidth, center - estimatedWidth / 2));
      return {type: 'text', left, top: '54%', silent: true, style: {text: label, fill: colors.text, font: '10px Segoe UI'}};
    });
  }
  function renderReplay(frame) {
    if (!replayChart) return;
    const domain = replayDomain(frame); const axis = frame.axis || {min: 0, max: 245, ticks: [[0, '09:25'], [5, '09:30'], [125, '11:30 / 13:00'], [245, '15:00']]};
    const baseX = {...gridAxis, type: 'value', min: axis.min, max: axis.max, interval: 5, splitLine: {show: false}, axisLabel: {show: false}, axisPointer: {label: {backgroundColor: '#61738c', formatter: (params) => timeAtCoordinate(params.value, frame)}}};
    const points = frame.points || []; const minutes = frame.minutes || [];
    const latestX = points.length ? points[points.length - 1].x : null;
    const baseline = finite(frame.reference) ? {silent: true, symbol: ['none', 'none'], label: {show: false}, lineStyle: {color: '#b6c2d0', type: 'dashed', width: 1}, data: [{yAxis: frame.reference}]} : undefined;
    const openingX = axis.ticks.find((tick) => tick[1] === '09:30')?.[0];
    const preSession = finite(openingX) && axis.min < openingX ? {silent: true, itemStyle: {color: '#f7f9fc'}, data: [[{xAxis: axis.min}, {xAxis: openingX}]]} : undefined;
    replayChart.dispatchAction({type: 'hideTip'});
    replayChart.setOption({animation: false, backgroundColor: '#fff', textStyle: {fontFamily: 'Segoe UI, Microsoft YaHei, sans-serif'},
      tooltip: {trigger: 'axis', confine: true, backgroundColor: 'rgba(255,255,255,.97)', borderColor: '#e8edf4', padding: 12, extraCssText: 'box-shadow:0 5px 25px #24385015;border-radius:7px;', formatter: replayTooltip, axisPointer: {type: 'cross', lineStyle: {color: '#adbbcd', type: 'dashed'}, crossStyle: {color: '#adbbcd'}}},
      axisPointer: {link: [{xAxisIndex: 'all'}]},
      grid: [{left: 54, right: 64, top: 13, height: '50%'}, {left: 54, right: 64, top: '63%', height: '13%'}, {left: 54, right: 64, top: '84%', height: '11%'}],
      xAxis: [{...baseX, gridIndex: 0}, {...baseX, gridIndex: 1, axisLabel: {show: false}}, {...baseX, gridIndex: 2, axisLabel: {show: false}}],
      yAxis: [{...gridAxis, min: domain.min, max: domain.max, interval: (domain.max - domain.min) / 4, splitNumber: 4, axisLabel: {...gridAxis.axisLabel, formatter: (value) => num(value), color: (value) => !finite(frame.reference) ? colors.text : value > frame.reference + .0001 ? colors.red : value < frame.reference - .0001 ? colors.green : colors.text}},
        {...gridAxis, gridIndex: 1, min: 0, splitNumber: 2, axisLabel: {...gridAxis.axisLabel, formatter: short}},
        {...gridAxis, gridIndex: 2, min: 0, max: 100, interval: 50, axisLabel: {...gridAxis.axisLabel, formatter: (value) => String(value)}, splitLine: {lineStyle: {color: colors.grid, type: 'dashed'}}},
        {...gridAxis, gridIndex: 0, position: 'right', min: domain.min, max: domain.max, interval: (domain.max - domain.min) / 4, splitNumber: 4, splitLine: {show: false}, axisLabel: {...gridAxis.axisLabel, formatter: (value) => finite(frame.reference) && frame.reference > 0 ? signed(Math.abs(value - frame.reference) < .000001 ? 0 : (value / frame.reference - 1) * 100, '%') : '—', color: (value) => !finite(frame.reference) ? colors.text : value > frame.reference + .0001 ? colors.red : value < frame.reference - .0001 ? colors.green : colors.text}}],
      graphic: [...replayIndicatorGraphics(frame), ...replayTimeGraphics(axis)],
      series: [line('成交价格', points.map((point) => [point.x, point.price]), colors.blue, 0, {symbol: points.length === 1 ? 'circle' : 'none', showSymbol: points.length === 1, symbolSize: 5, lineStyle: {color: colors.blue, width: 1.6}, areaStyle: {color: {type: 'linear', x: 0, y: 0, x2: 0, y2: 1, colorStops: [{offset: 0, color: '#6b9de91c'}, {offset: 1, color: '#6b9de901'}]}}, markLine: baseline, markArea: preSession}),
        line('均价（估）', points.map((point) => [point.x, point.average]), colors.yellow),
        ...[['buy', '买盘', colors.red], ['sell', '卖盘', colors.green], ['neutral', '中性', colors.gray]].map(([key, name, color]) => ({name, type: 'bar', stack: 'volume', xAxisIndex: 1, yAxisIndex: 1, data: minutes.map((minute) => [minute.x, minute[key]]), itemStyle: {color}, barMaxWidth: 5, barGap: '0%', animation: false, emphasis: {disabled: true}})),
        ...[['rsi6', 'RSI 6', colors.orange], ['rsi12', 'RSI 12', colors.purple], ['rsi24', 'RSI 24', colors.navy]].map(([key, name, color]) => line(name, minutes.map((minute) => [minute.x, minute[key]]), color, 2))]
    }, {notMerge: true, lazyUpdate: false});
    // Every frame replaces every series. A rewind cannot retain future graphics or tooltip data.
    $('replay-chart').dataset.visiblePoints = String(points.length);
    $('replay-chart').dataset.latestX = latestX === null ? '' : String(latestX);
  }
  function updateProgressPaint() {
    const percent = Number($('replay-progress').value) / 10;
    $('replay-progress').style.background = `linear-gradient(to right,#6a8fc7 ${percent}%,#dfe6f0 ${percent}%)`;
  }
  function updateControls() {
    updateNavigation();
    const disabled = !state.frame || state.loadingReplay;
    for (const id of ['replay-reset', 'step-prev', 'play-toggle', 'step-next', 'replay-end', 'replay-speed', 'replay-progress', 'seek-time', 'seek-button']) $(id).disabled = disabled;
    const playing = state.frame?.status === 'playing';
    text('play-icon', playing ? 'Ⅱ' : '▶'); text('play-label', playing ? '暂停' : state.frame?.status === 'completed' ? '重播' : '播放');
    $('play-toggle').setAttribute('aria-label', playing ? '暂停回放' : '播放回放');
    if (state.frame) { $('step-prev').disabled = state.frame.cursor <= 0; $('step-next').disabled = state.frame.status === 'completed'; }
  }
  function renderTrades(trades) {
    const tbody = $('trades-body'); const fragment = document.createDocumentFragment();
    for (const trade of trades || []) {
      const row = document.createElement('tr');
      for (const value of [trade.time, num(trade.price), num(trade.volume, trade.volume % 1 ? 2 : 0)]) { const cell = document.createElement('td'); cell.textContent = value; row.append(cell); }
      const cell = document.createElement('td'); const pill = document.createElement('span');
      pill.className = `side-pill ${trade.side === 'buy' ? 'up' : trade.side === 'sell' ? 'down' : 'neutral'}`;
      pill.textContent = trade.side === 'buy' ? '买盘' : trade.side === 'sell' ? '卖盘' : '中性'; cell.append(pill); row.append(cell); fragment.append(row);
    }
    if (!trades?.length) { const row = document.createElement('tr'); const cell = document.createElement('td'); cell.colSpan = 4; cell.className = 'empty-cell'; cell.textContent = '当前时刻尚无成交记录'; row.append(cell); fragment.append(row); }
    tbody.replaceChildren(fragment);
  }
  function renderComparison(comparison) {
    $('comparison-panel').hidden = !comparison;
    $('comparison-body').replaceChildren();
    if (!comparison) return;
    const labels = {open: '开盘', high: '最高', low: '最低', close: '收盘', volume: '成交量（手）', amount: '成交额（元，回放为估算）'};
    for (const [key, label] of Object.entries(labels)) {
      const a = comparison.historical?.[key], b = comparison.replayed?.[key];
      const difference = finite(a) && finite(b) ? b - a : null;
      const row = document.createElement('tr');
      [label, num(a, key === 'volume' ? 0 : 2), num(b, key === 'volume' ? 0 : 2), finite(difference) ? signed(difference) : '—'].forEach((value, i) => { const cell = document.createElement('td'); cell.textContent = value; if (i === 3 && Math.abs(difference || 0) > .00001) cell.className = 'diff'; row.append(cell); });
      $('comparison-body').append(row);
    }
  }
  function displayFrame(frame) {
    if (state.tab !== 'replay') return;
    updateQuote(frame.summary, frame.date, true);
    text('replay-latest', num(frame.summary?.close)); text('replay-average', num(frame.summary?.average)); text('replay-reference', num(frame.reference));
    text('replay-time', frame.time || '09:25:00'); text('playback-status', frame.status === 'playing' ? '正在回放' : frame.status === 'completed' ? '回放完成' : '已暂停');
    text('replay-count', `${Number(frame.cursor).toLocaleString()} / ${Number(frame.total).toLocaleString()} 条`);
    const compressedLunch = frame.axis?.ticks?.some((tick) => tick[1].includes('11:30') && tick[1].includes('13:00'));
    text('timeline-caption', compressedLunch ? '交易时间轴 · 自动跳过午休' : '交易时间轴 · 按源记录时段回放');
    if (!state.dragging) { $('replay-progress').value = String(Math.round((frame.progress || 0) * 1000)); updateProgressPaint(); }
    $('replay-speed').value = String(frame.speed);
    $('replay-empty').hidden = true;
    renderReplay(frame); renderTrades(frame.trades); renderComparison(frame.comparison);
    showWarnings(frame.warnings); updateControls();
  }
  function acceptFrame(frame, token, id) {
    if (token !== state.generation || (id && frame.id !== id) || (state.frame && state.frame.id !== frame.id) || frame.version < state.lastVersion) return false;
    state.frame = frame; state.lastVersion = frame.version;
    displayFrame(frame); return true;
  }
  async function createReplay(date, navigateOnSuccess = false) {
    if (!date || !/^\d{4}-\d{2}-\d{2}$/.test(date)) { notify('请先选择一个有效的交易日'); return; }
    if (state.loadingStock) return;
    const token = invalidateReplay(); const code = state.code;
    state.replayDate = date; state.loadingReplay = true; notify();
    $('replay-date').value = date; $('available-dates').value = state.dates.includes(date) ? date : '';
    $('load-replay').disabled = true; $('load-replay').textContent = '载入中…';
    chartMessage('replay-empty', '正在载入当日成交', `${date} · ${state.name || code}`, true);
    if (state.tab === 'replay') resetQuoteForReplay();
    updateControls();
    try {
      const frame = await serial(() => token !== state.generation ? null : api('/api/replays', {method: 'POST', body: JSON.stringify({code, date})}));
      if (!frame) return;
      if (token !== state.generation) { discardSession(frame.id); return; }
      state.loadingReplay = false;
      state.frame = frame; state.lastVersion = frame.version;
      if (navigateOnSuccess) setTab('replay'); else displayFrame(frame);
      updateControls();
      notify();
    } catch (error) {
      if (token !== state.generation) return;
      chartMessage('replay-empty', '这一天暂时无法回放', error.message);
      notify(`${date}：${error.message}。可尝试其他成交归档日期，或继续查看日 K。`, true);
    } finally {
      if (token === state.generation) { state.loadingReplay = false; $('load-replay').disabled = false; $('load-replay').textContent = '载入行情'; updateControls(); }
    }
  }
  function schedulePoll() {
    clearPoll();
    if (!state.frame || state.frame.status !== 'playing' || state.tab !== 'replay' || document.hidden || state.controlsPending || state.dragging) return;
    const token = state.generation, id = state.frame.id;
    state.pollTimer = setTimeout(async () => {
      state.pollTimer = null;
      try {
        const frame = await serial(() => token !== state.generation || state.controlsPending ? null : api(`/api/replays/${encodeURIComponent(id)}/frame`));
        if (frame) acceptFrame(frame, token, id);
      } catch (error) {
        if (token === state.generation) { notify(`回放连接中断：${error.message}`, true); if (state.frame) { state.frame.status = 'paused'; updateControls(); } }
      } finally { if (token === state.generation) schedulePoll(); }
    }, 200);
  }
  async function control(action, value, quiet = false) {
    if (!state.frame) return;
    clearPoll();
    const token = state.generation, id = state.frame.id;
    state.controlsPending += 1;
    try {
      const frame = await serial(async () => {
        if (token !== state.generation || state.frame?.id !== id) return null;
        return api(`/api/replays/${encodeURIComponent(id)}/control`, {method: 'POST', body: JSON.stringify(value === undefined ? {action} : {action, value})});
      });
      if (frame && acceptFrame(frame, token, id) && !quiet) notify();
    } catch (error) { if (token === state.generation) notify(error.message, true); }
    finally { state.controlsPending -= 1; if (token === state.generation) { updateControls(); schedulePoll(); } }
  }
  function closeSearch() { $('search-results').hidden = true; $('stock-search').setAttribute('aria-expanded', 'false'); }
  async function searchStocks(query) {
    const version = ++state.searchVersion;
    try {
      const result = await api(`/api/stocks?q=${encodeURIComponent(query)}`);
      if (version !== state.searchVersion || $('stock-search').value.trim() !== query) return;
      const element = $('search-results'); element.replaceChildren();
      for (const stock of result.stocks || []) {
        const button = document.createElement('button'); button.type = 'button'; button.className = 'search-result'; button.setAttribute('role', 'option');
        const name = document.createElement('span'); name.textContent = stock.name || stock.code;
        const code = document.createElement('span'); code.textContent = stock.code;
        button.append(name, code); button.addEventListener('click', () => selectStock(stock.code, stock.name)); element.append(button);
      }
      if (!element.children.length) { const empty = document.createElement('div'); empty.className = 'search-no-result'; empty.textContent = '未找到匹配股票'; element.append(empty); }
      element.hidden = false; $('stock-search').setAttribute('aria-expanded', 'true');
    } catch (error) { if (version === state.searchVersion) notify(error.message, true); }
  }
  function bindEvents() {
    $('tab-daily').addEventListener('click', () => setTab('daily'));
    $('period-daily').addEventListener('click', () => changePeriod('d'));
    $('period-15m').addEventListener('click', () => changePeriod('15m'));
    for (const [id, key] of [['stock-prev', 'previous'], ['stock-next', 'next']]) {
      $(id).addEventListener('click', () => {
        const stock = state.neighbors?.[key];
        if (stock && !$(id).disabled) selectStock(stock.code, stock.name);
      });
    }
    $('tab-replay').addEventListener('click', () => { setTab('replay'); if (!state.frame && !state.loadingReplay && !state.loadingStock && $('replay-date').value) createReplay($('replay-date').value); });
    $('stock-search').addEventListener('input', () => { clearTimeout(searchTimer); state.searchVersion += 1; const query = $('stock-search').value.trim(); if (!query) { closeSearch(); return; } searchTimer = setTimeout(() => searchStocks(query), 200); });
    $('stock-search').addEventListener('keydown', (event) => {
      if (event.key === 'Escape') closeSearch();
      if (event.key === 'ArrowDown') { event.preventDefault(); $('search-results').querySelector('button')?.focus(); }
      if (event.key === 'Enter') { const query = $('stock-search').value.trim(); if (/^\d{6}$/.test(query)) selectStock(query); else $('search-results').querySelector('button')?.click(); }
    });
    $('search-results').addEventListener('keydown', (event) => { const target = event.target; if (event.key === 'ArrowDown') { event.preventDefault(); target.nextElementSibling?.focus(); } if (event.key === 'ArrowUp') { event.preventDefault(); if (target.previousElementSibling) target.previousElementSibling.focus(); else $('stock-search').focus(); } if (event.key === 'Escape') { closeSearch(); $('stock-search').focus(); } });
    document.addEventListener('click', (event) => { if (!event.target.closest('.search-wrap')) closeSearch(); });
    document.querySelectorAll('[data-range]').forEach((button) => button.addEventListener('click', () => {
      state.range = button.dataset.range === 'all' ? 'all' : Number(button.dataset.range);
      document.querySelectorAll('[data-range]').forEach((item) => item.classList.toggle('active', item === button));
      if (state.daily) { const count = state.daily.rows.length; dailyChart.dispatchAction({type: 'dataZoom', startValue: state.range === 'all' ? 0 : Math.max(0, count - state.range), endValue: count - 1}); }
    }));
    $('daily-date').addEventListener('change', () => focusKlineDate($('daily-date').value));
    $('practice-selected').addEventListener('click', () => {
      const query = new URLSearchParams({code: state.code});
      if (state.selectedDate) query.set('date', state.selectedDate);
      window.location.assign(`/practice?${query}`);
    });
    $('replay-selected').addEventListener('click', () => createReplay($('daily-date').value || state.selectedDate, true));
    $('load-replay').addEventListener('click', () => createReplay($('replay-date').value));
    $('available-dates').addEventListener('change', () => { if ($('available-dates').value) { $('replay-date').value = $('available-dates').value; createReplay($('available-dates').value); } });
    $('replay-date').addEventListener('change', () => {
      $('available-dates').value = state.dates.includes($('replay-date').value) ? $('replay-date').value : '';
      if ((state.frame || state.loadingReplay) && state.replayDate !== $('replay-date').value) {
        invalidateReplay(); resetQuoteForReplay();
        $('load-replay').disabled = false; $('load-replay').textContent = '载入行情';
        chartMessage('replay-empty', '载入所选交易日', `${$('replay-date').value} · 点击「载入行情」开始`);
      }
    });
    $('play-toggle').addEventListener('click', async () => {
      const token = state.generation;
      const id = state.frame?.id;
      if (state.frame?.status === 'completed') await control('reset');
      if (token === state.generation && id === state.frame?.id) control(state.frame?.status === 'playing' ? 'pause' : 'play');
    });
    $('replay-reset').addEventListener('click', () => control('reset'));
    $('step-prev').addEventListener('click', () => control('step', -1)); $('step-next').addEventListener('click', () => control('step', 1));
    $('replay-end').addEventListener('click', () => control('end'));
    $('replay-speed').addEventListener('change', () => control('speed', Number($('replay-speed').value)));
    $('replay-progress').addEventListener('input', () => { state.dragging = true; clearPoll(); updateProgressPaint(); });
    $('replay-progress').addEventListener('change', () => { state.dragging = false; control('progress', Number($('replay-progress').value) / 1000); });
    $('seek-button').addEventListener('click', () => { let time = $('seek-time').value; if (/^\d{2}:\d{2}$/.test(time)) time += ':00'; if (!time) notify('请输入回放时间'); else control('seek', time); });
    $('seek-time').addEventListener('keydown', (event) => { if (event.key === 'Enter') $('seek-button').click(); });
    document.addEventListener('visibilitychange', () => { if (document.hidden) { clearPoll(); if (state.frame?.status === 'playing') control('pause', undefined, true); } });
    window.addEventListener('resize', () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { dailyChart?.resize(); replayChart?.resize(); if (state.tab === 'replay' && state.frame) renderReplay(state.frame); else if (state.daily) updateDailyDetails(state.daily.rows.indexOf(selectedDailyRow())); }, 100); });
    window.addEventListener('pagehide', () => { if (state.frame) fetch(`/api/replays/${encodeURIComponent(state.frame.id)}`, {method: 'DELETE', keepalive: true}).catch(() => {}); });
  }
  async function init() {
    bindEvents(); updateControls();
    if (!window.echarts) { notify('本地图表组件未找到，请检查 static/vendor/echarts.min.js', true); chartMessage('daily-loading', '图表组件未能载入', '请确认项目静态资源安装完整'); return; }
    dailyChart = echarts.init($('daily-chart'), null, {renderer: 'canvas'});
    prepareDailyChart();
    api('/api/status').then((status) => {
      const okay = status.history_available || status.history_15m_available;
      $('connection-dot').className = `status-dot ${okay ? 'online' : 'offline'}`;
      text('connection-status', okay ? '本地数据已连接' : '数据路径待配置');
      if (status.warnings?.length) notify(status.warnings.join('；'));
    }).catch((error) => { $('connection-dot').className = 'status-dot offline'; text('connection-status', '本地服务未连接'); notify(error.message, true); });
    const query = new URLSearchParams(window.location.search);
    const requestedCode = query.get('code');
    const code = /^[0-9]{6}$/.test(requestedCode || '') ? requestedCode : '002624';
    state.period = query.get('period') === '15m' ? '15m' : 'd';
    await selectStock(code, code === '002624' ? '完美世界' : '');
  }
  init().catch((error) => { notify(`页面载入失败：${error.message}`, true); chartMessage('daily-loading', '页面载入失败', error.message); });
})();
