'use strict';

// Local-file validation only. No browser, network, rendering or UI automation.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');

const runDirectory = path.resolve(process.argv[2] || path.join(__dirname, '..', 'artifacts', 'analysis01', 'full'));
const reportPath = path.join(runDirectory, 'report.html');
const html = fs.readFileSync(reportPath, 'utf8');
const report = JSON.parse(fs.readFileSync(path.join(runDirectory, 'statistics', 'report.json'), 'utf8'));
const diagnostics = JSON.parse(fs.readFileSync(path.join(runDirectory, 'diagnostics.json'), 'utf8'));
const manifest = JSON.parse(fs.readFileSync(path.join(runDirectory, 'manifest.json'), 'utf8'));
const dataMatch = html.match(/<script id="analysis-data" type="application\/json">([\s\S]*?)<\/script>/);
assert.ok(dataMatch, 'Embedded report JSON must exist');
const data = JSON.parse(dataMatch[1]);
const scripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
    .filter(match => !match[0].startsWith('<script id="analysis-data"'));
assert.equal(scripts.length, 1, 'Exactly one local executable script expected');
assert.doesNotMatch(html, /<script[^>]+\bsrc\s*=/i, 'Viewer must not fetch external scripts');

const temporaryDirectory = fs.mkdtempSync(path.join(os.tmpdir(), 'analysis01-check-'));
try {
    const scriptPath = path.join(temporaryDirectory, 'viewer.js');
    fs.writeFileSync(scriptPath, scripts[0][1], 'utf8');
    const check = spawnSync(process.execPath, ['--check', scriptPath], {encoding: 'utf8'});
    assert.equal(check.status, 0, check.stderr || check.stdout);
} finally {
    fs.rmSync(temporaryDirectory, {recursive: true, force: true});
}

const scopes = new Set(['overall', 'discovery', 'validation', 'followup']);
const sources = new Set(['all', 'tick', 'sina']);
const groups = ['early_only', 'early_only_held', 'early_only_faded', 'early_only_broken', 'midday_first',
    'late_first', 'early_late', 'early_other', 'other_first', 'none', 'all'];
const groupSet = new Set(groups);
const shared = 'scope source threshold horizon group group_a group_b'.split(' ');
const fields = {
    summaries: [...shared, ...'cohort group_rows group_stocks group_dates n coverage_pct mean median positive_pct'.split(' ')],
    contrasts: [...shared, ...'n_a n_b paired_days difference_pp ci_low_pp ci_high_pp ci_status mean_a_paired_days mean_b_paired_days'.split(' ')],
    matched: [...shared, ...'eligible_a eligible_b overlap_a overlap_b overlap_strata valid_a valid_b mean_a mean_b difference_pp coverage_a_pct coverage_b_pct a_weight_with_both_outcomes_pct'.split(' ')],
    intraday: [...shared, ...'metric group_rows n coverage_pct mean median positive_pct'.split(' ')],
};
for (const name of Object.keys(fields)) {
    const expected = report[name].filter(row => scopes.has(row.scope) && sources.has(row.source))
        .filter(row => !['summaries', 'intraday'].includes(name) || groupSet.has(row.group))
        .filter(row => name !== 'intraday' || row.metric === 'event_to_close')
        .map(row => Object.fromEntries(fields[name].filter(key => Object.hasOwn(row, key)).map(key => [key, row[key]])));
    assert.deepEqual(data[name], expected, `${name}: embedded values must equal the source projection exactly`);
}
const expectedDiagnostics = Object.fromEntries(Object.entries(diagnostics).filter(([key]) =>
    ['totals', 'exclusions', 'quality_eligible_days', 'file_error_count'].includes(key) || key.startsWith('outcome_reasons_')));
assert.deepEqual(data.diagnostics, expectedDiagnostics);
assert.equal(data.metadata.status, manifest.status);
assert.equal(data.metadata.stocks, diagnostics.stocks_completed ?? manifest.stocks_completed);
assert.equal(data.metadata.universe, manifest.specification.universe_count);
assert.equal(data.metadata.pilot, Boolean(manifest.specification.pilot));
assert.equal(data.metadata.finished_utc, manifest.finished_utc);
assert.deepEqual(data.metadata.bootstrap, report.bootstrap);
const insightsPath = path.join(runDirectory, 'insights.json');
if (fs.existsSync(insightsPath)) assert.deepEqual(data.insights, JSON.parse(fs.readFileSync(insightsPath, 'utf8')));

class Element {
    constructor(tagName, id = '') {
        this.tagName = tagName;
        this.id = id;
        this.children = [];
        this._text = '';
        this.value = '';
        this.hidden = false;
        this.listeners = {};
    }
    set textContent(value) { this._text = String(value); this.children = []; }
    get textContent() { return this._text + this.children.map(child => child.textContent ?? String(child)).join(''); }
    append(...elements) { this.children.push(...elements); }
    replaceChildren(...elements) { this._text = ''; this.children = [...elements]; }
    addEventListener(name, callback) { (this.listeners[name] ||= []).push(callback); }
    dispatch(name) { for (const callback of this.listeners[name] || []) callback({target: this}); }
    set innerHTML(_) { throw new Error('Report should render data as text, never dynamic HTML'); }
}
const elements = new Map();
for (const match of html.matchAll(/<([a-z][a-z0-9]*)\b[^>]*\bid="([^"]+)"[^>]*>/gi)) {
    assert.ok(!elements.has(match[2]), `Duplicate element id ${match[2]}`);
    const element = new Element(match[1], match[2]);
    element.hidden = /\bhidden\b/.test(match[0]);
    elements.set(match[2], element);
}
elements.get('analysis-data').textContent = dataMatch[1];
for (const match of html.matchAll(/<select id="([^"]+)"[^>]*>([\s\S]*?)<\/select>/g)) {
    const options = [...match[2].matchAll(/<option value="([^"]+)"([^>]*)>/g)];
    elements.get(match[1]).value = (options.find(option => /\bselected\b/.test(option[2])) || options[0])[1];
}
const sandbox = vm.createContext({document: {
    getElementById(id) { assert.ok(elements.has(id), `Missing DOM id: ${id}`); return elements.get(id); },
    createElement(tag) { return new Element(tag); },
}});
new vm.Script(scripts[0][1], {filename: 'analysis01-inline.js'}).runInContext(sandbox, {timeout: 10000});
const number = value => Number.isFinite(value) ? new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 0}).format(value) : '—';
const pct = (value, signed = false) => Number.isFinite(value) ? (signed && value > 0 ? '+' : '') + value.toFixed(2) + '%' : '—';
const pp = value => Number.isFinite(value) ? (value > 0 ? '+' : '') + value.toFixed(2) + ' 个百分点' : '—';
const rowsOf = id => elements.get(id).children;
const texts = row => row.children.map(cell => cell.textContent);

function verifyDistribution(id, sourceRows) {
    const actualRows = rowsOf(id);
    assert.equal(actualRows.length, groups.length);
    for (let index = 0; index < groups.length; index++) {
        const source = sourceRows.find(row => row.group === groups[index]);
        const actual = texts(actualRows[index]);
        const expected = [number(source?.group_rows ?? 0), number(source?.n ?? 0), pct(source?.coverage_pct),
            pct(source?.mean, true), pct(source?.median, true), pct(source?.positive_pct)];
        assert.deepEqual(actual.slice(1), expected, `${id}/${groups[index]}`);
    }
}
function verifySelection(threshold, scope, source, horizon, cohort) {
    for (const [id, value] of Object.entries({threshold, scope, source, horizon, cohort})) elements.get(id).value = String(value);
    elements.get('cohort').dispatch('change');
    const selected = row => row.threshold === threshold && row.scope === scope && row.source === source;
    const summaries = data.summaries.filter(row => selected(row) && row.horizon === horizon && row.cohort === cohort);
    verifyDistribution('summary-body', summaries);
    verifyDistribution('intraday-body', data.intraday.filter(selected));
    const all = summaries.find(row => row.group === 'all');
    assert.equal(elements.get('valid-samples').textContent, number(all?.n ?? 0));
    assert.equal(elements.get('coverage').textContent, pct(all?.coverage_pct));
    const contrasts = data.contrasts.filter(row => selected(row) && row.horizon === horizon);
    const actualContrasts = rowsOf('contrast-body');
    if (!contrasts.length) assert.match(elements.get('contrast-body').textContent, /没有两组均出现/);
    else {
        assert.equal(actualContrasts.length, contrasts.length);
        contrasts.forEach((row, index) => {
            const actual = texts(actualContrasts[index]);
            assert.equal(actual[1], number(row.n_a) + ' / ' + number(row.n_b));
            assert.equal(actual[2], number(row.paired_days));
            assert.equal(actual[3], pp(row.difference_pp));
        });
    }
    const matched = data.matched.filter(row => selected(row) && row.horizon === horizon);
    const actualMatched = rowsOf('matched-body');
    if (!matched.length) assert.match(elements.get('matched-body').textContent,
        source === 'all' ? /没有可展示/ : /未单独估计该来源/);
    else {
        assert.equal(actualMatched.length, matched.length);
        matched.forEach((row, index) => {
            const actual = texts(actualMatched[index]);
            assert.deepEqual(actual.slice(1), [number(row.valid_a) + ' / ' + number(row.valid_b),
                pct(row.coverage_a_pct) + ' / ' + pct(row.coverage_b_pct),
                number(row.eligible_a - row.overlap_a) + ' / ' + number(row.eligible_b - row.overlap_b),
                pct(row.a_weight_with_both_outcomes_pct), pp(row.difference_pp)]);
        });
    }
    const reasons = diagnostics['outcome_reasons_' + horizon] || {};
    const expectedCounts = Object.values(reasons).sort((a, b) => b - a).map(number);
    assert.deepEqual(rowsOf('reasons-body').map(row => texts(row)[1]), expectedCounts);
    for (const [id, element] of elements) {
        if (id !== 'analysis-data') assert.doesNotMatch(element.textContent, /NaN|undefined|Infinity/, `Invalid display in ${id}`);
    }
}

const defaults = Object.fromEntries(['threshold', 'scope', 'source', 'horizon', 'cohort'].map(id => [id, elements.get(id).value]));
assert.deepEqual(defaults, {threshold: '2', scope: 'validation', source: 'all', horizon: '5', cohort: 'available_horizon'});
verifySelection(2, 'validation', 'all', 5, 'available_horizon');
const defaultEarly = data.summaries.find(row => row.threshold === 2 && row.scope === 'validation'
    && row.source === 'all' && row.horizon === 5 && row.cohort === 'available_horizon' && row.group === 'early_only');
if (!data.metadata.pilot) {
    assert.equal(defaultEarly.n, 16642, 'Prechecked full-run early-only validation sample size');
    assert.ok(Math.abs(defaultEarly.mean - 0.6195025927594869) < 1e-12, 'Prechecked full-run mean rounds to 0.620 at three decimals');
    assert.equal(texts(rowsOf('summary-body')[0])[2], '16,642');
    assert.equal(texts(rowsOf('summary-body')[0])[4], '+0.62%');
}
let combinations = 0;
for (const threshold of [1.5, 2, 3]) for (const scope of scopes) for (const source of sources)
    for (const horizon of [1, 2, 3, 5, 10]) for (const cohort of ['available_horizon', 'all_horizons_complete']) {
        verifySelection(threshold, scope, source, horizon, cohort);
        combinations++;
    }
verifySelection(2, 'discovery', 'sina', 5, 'available_horizon');
assert.equal(elements.get('valid-samples').textContent, '0');
assert.equal(elements.get('coverage').textContent, '—');
assert.equal(texts(rowsOf('summary-body')[0])[2], '0');
assert.equal(texts(rowsOf('summary-body')[0])[4], '—');
assert.match(elements.get('contrast-body').textContent, /没有两组均出现/);
assert.match(elements.get('matched-body').textContent, /未单独估计该来源/);
if (data.insights) {
    assert.equal(elements.get('insights-panel').hidden, false);
    assert.equal(elements.get('insights-title').textContent, data.insights.title);
    assert.equal(elements.get('insights-summary').textContent, data.insights.summary);
    assert.deepEqual(elements.get('insights-findings').children.map(item => item.textContent), data.insights.findings);
}
const result = {
    html: reportPath,
    scope: 'Local source equality, Node syntax check and vm execution with a minimal DOM. No browser or visual validation.',
    embedded_rows_verified: Object.fromEntries(Object.keys(fields).map(name => [name, data[name].length])),
    filter_combinations_verified: combinations,
    default_early_only: {n: defaultEarly.n, mean: defaultEarly.mean},
    empty_discovery_sina_verified: true,
    node_syntax_check: 'passed',
    all_checks_passed: true,
};
fs.writeFileSync(path.join(runDirectory, 'page-validation.json'), JSON.stringify(result, null, 2) + '\n', 'utf8');
console.log(JSON.stringify(result, null, 2));
