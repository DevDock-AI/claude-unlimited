// Runs the real static/app.js against a stub DOM and prints what a grok and a
// codex profile render as. No build, no network: `node tests/js/dashboard_render.js`.
// Prints one JSON object; tests/test_dashboard_grok_ui.py asserts on it.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.resolve(__dirname, '..', '..', 'claude_unlimited');
const en = JSON.parse(fs.readFileSync(path.join(root, 'locales', 'en.json'), 'utf8'));
const src = fs.readFileSync(path.join(root, 'static', 'app.js'), 'utf8');

const els = {};
function makeEl(id) {
  const classes = new Set();
  const base = {
    id, dataset: {}, style: { setProperty() {} }, textContent: '', innerHTML: '', value: '',
    firstChild: { textContent: '' }, children: [],
    classList: {
      add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      toggle: (c, on) => { (on === undefined ? !classes.has(c) : on) ? classes.add(c) : classes.delete(c); },
      contains: (c) => classes.has(c),
    },
    addEventListener() {}, setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    querySelector: () => makeEl('q'), querySelectorAll: () => [], appendChild() {}, remove() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 0, height: 0 }),
    replaceChildren() {}, closest: () => null, focus() {}, click() {},
  };
  return base;
}
const document = {
  getElementById: (id) => (els[id] = els[id] || makeEl(id)),
  querySelector: () => ({ content: 'csrf', getAttribute: () => '', addEventListener() {} }),
  querySelectorAll: () => [],
  createElement: () => makeEl('created'),
  addEventListener() {}, documentElement: makeEl('html'), body: makeEl('body'),
};
const calls = [];
let responses = {};
const sandbox = {
  document, console,
  window: { addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
            innerWidth: 1200, location: { pathname: '/', search: '', href: '' }, history: { pushState() {}, replaceState() {} } },
  navigator: { language: 'en', clipboard: {} }, localStorage: { getItem: () => null, setItem() {} },
  history: { pushState() {}, replaceState() {} }, location: { pathname: '/', search: '', href: '' },
  setInterval() { return 0; }, setTimeout() { return 0; }, clearTimeout() {}, clearInterval() {},
  MutationObserver: class { observe() {} disconnect() {} }, requestAnimationFrame() {}, AbortController, URLSearchParams, Intl, Date, Math, JSON,
  fetch: async (url, opts = {}) => {
    calls.push({ url, method: opts.method || 'GET', body: opts.body || null });
    const hit = responses[url];
    return { ok: !!hit, status: hit ? 200 : 404, json: async () => hit || { error: 'offline' } };
  },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
process.on('unhandledRejection', () => {});
vm.runInContext(src, sandbox, { filename: 'app.js' });
const run = (code) => vm.runInContext(code, sandbox);
const text = (html) => String(html).replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();

(async () => {
  run(`_strings = ${JSON.stringify(en)}`);
  const modelMap = {
    mapping: [
      { claude_model: 'claude-opus-5-5', claude_label: 'Opus 5.5', model: 'grok-x', reasoning_effort: 'high' },
      { claude_model: 'claude-haiku-5-5', claude_label: 'Haiku 5.5', model: 'grok-y', reasoning_effort: 'low' }],
    selectable_models: [{ id: 'grok-x', label: 'Grok X' }, { id: 'grok-y', label: 'Grok Y' }],
    claude_selectable_models: [{ id: 'claude-opus-5-5', label: 'Opus 5.5' }, { id: 'claude-haiku-5-5', label: 'Haiku 5.5' },
                               { id: 'claude-sonnet-5-5', label: 'Sonnet 5.5' }, { id: 'claude-fable-5-5', label: 'Fable 5.5' }],
    reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
    defaults: [{ claude_model: 'claude-fable-5-5', model: 'grok-y', effort: 'medium' }],
  };
  responses = { '/api/grok/model-map': modelMap, '/api/settings': { settings: {} } };

  const grok = { id: 'g1', name: 'Grok A', kind: 'grok', auth_mode: 'grok_subscription', plan: 'SuperGrok Lite',
    enabled: true, status_word: 'exhausted', state: 'exhausted', priority: 1, switch_threshold: 98, automatic: true,
    usage_5h_percent: 100, usage_5h_resets_at: null, usage_window_label: 'weekly', usage_7d_percent: null,
    codex_model: 'grok-x', codex_reasoning_effort: 'high', live_agents: 0 };
  const codex = { ...grok, id: 'c1', name: 'Codex A', kind: 'codex', auth_mode: 'chatgpt_subscription', plan: 'plus',
    codex_model: null, codex_reasoning_effort: null, max_concurrency: 3, background_max_concurrency: 1 };
  run(`_lastProfiles = ${JSON.stringify([grok, codex])}`);

  const out = {};
  const dayFormat = { day: 'numeric', month: 'short' };
  out.stats_labels = {
    day: run("statsAxisLabel('2026-12-26', 'day')"),
    week: run("statsAxisLabel('2026-12-26', 'week')"),
    month: run("statsAxisLabel('2026-12-01', 'month')"),
    hour: run("statsAxisLabel('2026-12-26T14:00:00-05:00', 'hour')"),
  };
  out.expected_stats_labels = {
    day: new Date(2026, 11, 26).toLocaleDateString(undefined, dayFormat),
    week: new Date(2026, 11, 26).toLocaleDateString(undefined, dayFormat),
    month: new Date(2026, 11, 1).toLocaleDateString(undefined, { month: 'short' }),
    hour: '14:00',
  };
  out.grok_card = text(run(`renderProfileCard(${JSON.stringify(grok)})`));
  out.codex_card = text(run(`renderProfileCard(${JSON.stringify(codex)})`));
  // A key billed per token shows its token limit in the table, never a percentage.
  const key = { ...grok, name: 'Key', auth_mode: 'api_key', plan: null, usage_5h_percent: null, token_threshold: null, tokens_total: 0, cost_usd_total: null };
  out.threshold_cells = {};
  for (const [name, p] of Object.entries({
    gemini: { ...key, kind: 'gemini', token_threshold: 2000000 }, gemini_unset: { ...key, kind: 'gemini' },
    api: { ...key, kind: 'api', token_threshold: 2000000 }, grok })) {
    const html = run(`renderProfileTableRow(${JSON.stringify(p)})`);
    out.threshold_cells[name] = text(html.match(/data-action="threshold"[^>]*>([\s\S]*?)<svg/)[1]);
  }
  out.grok_badge_no_plan = text(run(`planBadge(${JSON.stringify({ ...grok, plan: null })})`));

  run(`openProfileDetailModal('g1')`);
  out.grok_detail = {
    sub: els.pd_sub.textContent, status: els.pd_status_tag.textContent, bars: text(els.pd_bars.innerHTML),
    grok_fields: els.pd_grok_fields.style.display, codex_fields: els.pd_codex_fields.style.display,
    model: els.pd_grok_model.dataset.value, effort: els.pd_grok_reasoning.dataset.value,
    model_help: text(els.pd_grok_model_help.innerHTML), concurrency_fields: els.pd_concurrency_fields.style.display,
  };
  els.pd_grok_model.dataset.value = 'grok-y';
  els.pd_grok_reasoning.dataset.value = '';
  els.pd_name_input.value = 'Grok A';
  els.pd_priority_val.textContent = '1';
  els.pd_threshold_val.textContent = '98';
  responses['/api/profiles/g1'] = { profile: grok };
  calls.length = 0;
  await run(`saveProfileDetail()`);
  out.grok_detail_save = JSON.parse((calls.find((c) => c.method === 'PATCH') || {}).body || 'null');

  // The sort list is built before the texts arrive and has to follow each language.
  const sort = els.profileSortSelect;
  const sortValue = { textContent: '' };
  sort.querySelector = () => sortValue;
  sort.dataset.value = 'usage';
  out.profile_sort = {};
  for (const code of ['es', 'en']) {
    responses[`/api/locales/${code}`] = { strings: JSON.parse(fs.readFileSync(path.join(root, 'locales', `${code}.json`), 'utf8')) };
    await run(`setLanguage('${code}', { persist: false })`);
    out.profile_sort[code] = { list: sort._cuOptions.map((o) => o.label), closed: sortValue.textContent };
  }

  run(`openProfileDetailModal('c1')`);
  out.codex_detail = {
    sub: els.pd_sub.textContent, bars: text(els.pd_bars.innerHTML),
    grok_fields: els.pd_grok_fields.style.display, codex_fields: els.pd_codex_fields.style.display,
    concurrency_fields: els.pd_concurrency_fields.style.display,
    slots: [els.pd_max_concurrency_input.value, els.pd_background_max_concurrency_input.value].map(String),
  };
  els.pd_name_input.value = 'Codex A';
  els.pd_max_concurrency_input.value = '4';
  els.pd_background_max_concurrency_input.value = '';
  responses['/api/profiles/c1'] = { profile: codex };
  calls.length = 0;
  await run(`saveProfileDetail()`);
  out.codex_detail_save = JSON.parse((calls.find((c) => c.method === 'PATCH') || {}).body || 'null');

  // Every action behind the confirm dialog, refused: the stub answers 404 to all of them.
  delete responses['/api/profiles/c1'];   // an earlier step may have answered for it
  run(`openProfileDetailModal('c1')`);
  const showToast = sandbox.showToast;
  out.refused = {};
  for (const action of ['removeProfileFromDetail', 'resetAllProfiles', 'regeneratePlaceholderToken', 'killProcess']) {
    out.refused[action] = [];
    sandbox.showToast = (...args) => out.refused[action].push(args);
    run(`${action}()`);
    els.confirm_input.value = els.confirm_input.dataset.expected;
    await run('submitConfirmModal()').catch(() => {});
  }
  sandbox.showToast = showToast;

  // One table: the Codex list and the Grok list merge by claude_model.
  responses['/api/codex/model-map'] = {
    mapping: [
      { claude_model: 'claude-opus-5-5', openai_model: 'gpt-x', reasoning_effort: 'high', claude_effort: null },
      { claude_model: 'claude-sonnet-5-5', openai_model: 'gpt-y', reasoning_effort: 'low', claude_effort: null }],
    selectable_models: ['gpt-x', 'gpt-y'], reasoning_efforts: ['low', 'high'],
    claude_selectable_models: modelMap.claude_selectable_models, claude_efforts: [],
    defaults: [{ claude_model: 'claude-fable-5-5', model: 'gpt-y', effort: 'low' }], unmapped: [],
  };
  const grokCols = () => [...els.parityRows.innerHTML.matchAll(/id="parity_(gmodel|geffort)_(\d+)" data-value="([^"]*)"/g)].map((m) => `${m[1]}_${m[2]}=${m[3]}`);
  await run(`loadModelParity()`);
  out.map_rows = grokCols();
  out.map_headers = { model: els.parityGrokModelTh.style.display, effort: els.parityGrokEffortTh.style.display };
  out.map_codex_only_row = run(`collectParity()`).map((r) => r.claude_model);
  out.map_collected = run(`collectGrokMap()`);
  run(`onAddParityRow()`);
  out.map_after_add = run(`collectGrokMap()`);
  run(`_parityRows = _parityRows.slice(0, 2); _parityRows[1].grok_model = ''`);
  calls.length = 0;
  await run(`saveModelParity()`);
  out.map_save = calls.filter((c) => c.method === 'PATCH').map((c) => JSON.parse(c.body));
  calls.length = 0;
  await run(`resetModelParity()`);
  out.map_reset = calls.filter((c) => c.method === 'PATCH').map((c) => JSON.parse(c.body));

  run(`_lastProfiles = ${JSON.stringify([codex])}`);
  run(`renderParityRows()`);
  out.map_rows_without_grok = grokCols();
  out.map_headers_without_grok = els.parityGrokModelTh.style.display;
  calls.length = 0;
  await run(`saveModelParity()`);
  out.map_save_without_grok = calls.filter((c) => c.method === 'PATCH').map((c) => Object.keys(JSON.parse(c.body)));
  run(`_lastProfiles = ${JSON.stringify([grok, codex])}`);

  responses['/api/settings'] = { settings: {} };
  calls.length = 0;
  els.grokCliToggle.classList.add('off');
  await run(`toggleGrokCli()`);
  out.cli_toggle = calls.filter((c) => c.method === 'PATCH').map((c) => JSON.parse(c.body));
  out.cli_toggle_off_class = els.grokCliToggle.classList.contains('off');

  // "Only my user account": a switch, or a disabled one with the reason beside it.
  const only = document.getElementById('onlyMyUserToggle');
  const onlyAttrs = {};
  only.setAttribute = (k, v) => { onlyAttrs[k] = v; };
  only.getAttribute = (k) => onlyAttrs[k] ?? null;
  only.removeAttribute = (k) => { delete onlyAttrs[k]; };
  out.only_my_user = {};
  for (const supported of [true, false]) {
    run(`renderOnlyMyUser(false, ${supported})`);
    calls.length = 0;
    await run(`toggleOnlyMyUser()`);
    out.only_my_user[supported ? 'supported' : 'unsupported'] = {
      disabled: onlyAttrs['aria-disabled'] ?? null,
      note: els.onlyMyUserUnsupported.style.display,
      sent: calls.filter((c) => c.method === 'PATCH').map((c) => JSON.parse(c.body)),
      on: !only.classList.contains('off'),
    };
  }

  run(`_lastProfiles = ${JSON.stringify([grok])}`);
  await run(`refreshCodexCreditsVisibility()`);
  out.visible_with_grok = { cli: els.grokCliSection.style.display };
  run(`_lastProfiles = ${JSON.stringify([codex])}`);
  await run(`refreshCodexCreditsVisibility()`);
  out.visible_without_grok = { cli: els.grokCliSection.style.display };

  const unknown = { key: 'unpriced', cost_usd: null, share: 0, requests: 2, tokens: 200, uncosted_events: 2 };
  const zero = { key: 'zero', cost_usd: 0, share: 0, requests: 1, tokens: 100, uncosted_events: 0 };
  const mixed = { key: 'mixed', cost_usd: 1, share: 100, requests: 3, tokens: 300, uncosted_events: 2 };
  const statsUrl = '/api/usage/stats?range=1m';
  responses[statsUrl] = {
    totals: mixed, by_model: [mixed, zero, unknown], by_project: [unknown],
    by_profile: [unknown], by_requested_model: [unknown],
  };
  await run('loadStats()');
  out.stats_mixed = text(run('_lastLiveHtml.statsBody'));
  responses[statsUrl] = { totals: unknown, by_model: [unknown] };
  await run('delete _lastLiveHtml.statsBody; loadStats()');
  out.stats_unpriced = text(run('_lastLiveHtml.statsBody'));

  console.log(JSON.stringify(out, null, 2));
})().catch((e) => { console.error(e); process.exit(1); });
