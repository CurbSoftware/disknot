// Chafftafarian: views/chaff.js
// EXIT 03 · CHAFF. Configure a run, preflight it, generate, watch it fill.
// Payload shapes: BRIDGE.md (chaffPreflight, chaffStart, chaff/chaff.log
// channels, chaff.summary report).

import { api } from '../api.js';
import { state, bus } from '../shell.js';
import {
  chip, kv, card, btn, pageHeader, raw, esc,
} from '../components/ui.js';
import { logStream } from '../components/progress.js';
import * as edu from '../content.js';

const PROFILES = ['realistic-desktop', 'office-workstation', 'personal-computer',
                  'developer-workstation', 'balanced', 'storage-test', 'mixed'];
const LAYOUTS = ['realistic', 'simple', 'flat'];
const DEFAULT_AMOUNT = '16 MiB';
// Another view may mount while the bridge is still answering.
let pendingStart = false;
const COMPLETIONS = ['keep', 'delete', 'trash'];

const fmtBytes = (n) => {
  if (n == null) return '·';
  let f = Number(n);
  for (const u of ['B', 'KiB', 'MiB', 'GiB', 'TiB']) {
    if (f < 1024 || u === 'TiB') return u === 'B' ? `${f}${u}` : `${f.toFixed(1)}${u}`;
    f /= 1024;
  }
  return `${n}B`;
};
const fmtInt = (n) => (n == null ? '·' : Number(n).toLocaleString());

// -- tiny form DSL ------------------------------------------------------------

function field(label, inner, hint = '') {
  const control = inner.match(/<(?:input|select) [^>]*id="([^"]+)"/)?.[1];
  return `<div class="ffield"><label${control ? ` for="${control}"` : ''}>${esc(label)}</label>${inner}` +
    (hint ? `<span class="fhint">${esc(hint)}</span>` : '') + `</div>`;
}
const textInput = (id, value, placeholder = '') =>
  `<input class="finput" id="${id}" type="text" value="${esc(value)}" placeholder="${esc(placeholder)}" spellcheck="false">`;
const select = (id, options, current) =>
  `<select class="finput" id="${id}">${options.map((o) =>
    `<option value="${esc(o)}"${o === current ? ' selected' : ''}>${esc(o)}</option>`).join('')}</select>`;

export async function render(root) {
  const subs = [];
  const boot = state.bootstrap || {};
  const form = {
    target: boot.app_settings?.default_target || '',
    mode: 'exact', amount: DEFAULT_AMOUNT, percent: '1', reserve: '2 GB',
    profile: 'realistic-desktop', layout: 'realistic', seed: '0',
    completion: 'keep', types: '',
  };
  let approved = null;
  let revision = 0;
  let checking = false;
  let picking = false;
  let disposed = false;
  let running = false;
  let finished = false;

  root.innerHTML = `
    ${pageHeader({ exit: '03', title: 'Chaff', lede: edu.copy.chaffLede,
                   coords: 'SYNTHETIC' })}
    <div class="card-grid" style="grid-template-columns:minmax(0, 1fr)">
      <div id="ch-form"></div>
      <div id="ch-preflight" role="status" aria-live="polite"></div>
      <div id="ch-edu"></div>
    </div>
    <section class="section" id="ch-run-section" hidden>
      <div class="section-head">
        <span class="section-num" aria-hidden="true">R</span>
        <h2>Generation</h2>
        <span class="micro" id="ch-run-meta">·</span>
        <span class="grow"></span>
        <span id="ch-controls"></span>
      </div>
      <div id="ch-progress"></div>
      <div class="runstats" id="ch-stats" style="margin-top:0.8rem"></div>
      <div id="ch-log" style="margin-top:0.8rem"></div>
    </section>
    <section class="section" id="ch-summary-section" hidden>
      <div class="section-head">
        <span class="section-num" aria-hidden="true">S</span>
        <h2>Run summary</h2>
      </div>
      <div id="ch-summary"></div>
    </section>
  `;

  const $ = (sel) => root.querySelector(sel);
  const formEl = $('#ch-form'), preflightEl = $('#ch-preflight'), eduEl = $('#ch-edu');
  const stream = logStream($('#ch-log'));

  // -- form ----------------------------------------------------------------

  function renderForm() {
    const amountField = form.mode === 'exact'
      ? field('Amount', textInput('ch-amount', form.amount, DEFAULT_AMOUNT),
        'This field is the size to write. Units: B, KiB, MiB, GiB, TiB.')
      : form.mode === 'percent_free'
        ? field('Percent of free', textInput('ch-percent', form.percent, '1'),
          'Choose the share of free space above the reserve. Even 1% can be large.')
        : '';
    const reserveField = field('Reserve', textInput('ch-reserve', form.reserve, '2 GB'),
      edu.reserveMeaning.body);
    formEl.innerHTML = card({
      num: '01', title: 'Job', eyebrow: 'WHAT TO GENERATE AND WHERE',
      children: `<div class="fgrid">
        ${field('Target directory',
          `<div style="display:flex;gap:0.5rem">
             ${textInput('ch-target', form.target, '/srv/chaff')}
             ${btn({ label: 'Browse', id: 'ch-pick', attrs: 'aria-label="Browse"', tip: 'Choose where run folders are created' })}
           </div>`,
          'Choose an existing folder for a new Chaff_Run_* directory.')}
        ${field('Amount mode', `<div class="seg" id="ch-mode" role="group" aria-label="Amount mode">
          ${['exact', 'percent_free', 'fill_until_reserve'].map((m) =>
            `<button type="button" data-mode="${m}" aria-pressed="${m === form.mode}" class="${m === form.mode ? 'on' : ''}">${m.replaceAll('_', ' ')}</button>`).join('')}
        </div>`, edu.MODE_DOES[form.mode])}
        ${amountField}
        ${reserveField}
        ${field('Profile', select('ch-profile', PROFILES, form.profile),
          edu.PROFILE_DOES[form.profile] || 'This profile picks the mix of file types.')}
        ${field('Layout', select('ch-layout', LAYOUTS, form.layout),
          edu.LAYOUT_DOES[form.layout] || '')}
        ${field('Seed', textInput('ch-seed', form.seed, '0'), edu.seedDeterminism.body)}
        ${field('Types override', textInput('ch-types', form.types, 'txt,csv,json'),
          'This optional comma list overrides the profile format mix.')}
        ${field('Completion', select('ch-completion', COMPLETIONS, form.completion),
          edu.COMPLETION_DOES[form.completion] || '')}
      </div>
      <p class="fact">Preflight checks space and tries to create and remove a small test file in the selected folder.</p>
      <div style="margin-top:1rem;display:flex;gap:0.6rem">
        ${btn({ label: 'Preflight', id: 'ch-preflight-btn', attrs: 'aria-label="Preflight"', tip: 'Check the folder and preview the size before generating files.' })}
        ${btn({ label: 'Generate', kind: 'primary', id: 'ch-start', attrs: 'aria-label="Generate"', disabled: true, tip: 'Check these settings with Preflight before starting.' })}
      </div>`,
    });

    $('#ch-mode')?.addEventListener('click', (e) => {
      const b = e.target.closest('button[data-mode]');
      if (!b || b.dataset.mode === form.mode || locked()) return;
      form.mode = b.dataset.mode;
      invalidate();
      renderForm();
      [...$('#ch-mode').querySelectorAll('button')].find(el => el.dataset.mode === form.mode)?.focus();
    });
    $('#ch-pick').addEventListener('click', async () => {
      if (locked() || picking) return;
      picking = true;
      invalidate();
      const request = revision;
      try {
        const picked = await api.pickDirectory(form.target);
        if (request !== revision || locked() || typeof picked !== 'string' || !picked) return;
        form.target = picked;
        $('#ch-target').value = picked;
      } catch (error) {
        if (!disposed && request === revision) refuse(error?.message || 'Could not choose a directory.');
      } finally {
        picking = false;
        if (!disposed) syncControls();
      }
    });
    for (const key of Object.keys(form)) {
      const input = $(`#ch-${key}`);
      if (key === 'mode' || !input) continue;
      const dropdown = ['profile', 'layout', 'completion'].includes(key);
      input.value = form[key];
      input.addEventListener(dropdown ? 'change' : 'input', () => {
        if (locked()) return;
        form[key] = input.value;
        invalidate();
        if (dropdown) {
          renderForm();
          $(`#ch-${key}`).focus();
        }
      });
    }
    $('#ch-preflight-btn').addEventListener('click', doPreflight);
    $('#ch-start').addEventListener('click', doStart);
    syncControls();
  }

  function locked() {
    return disposed || state.busy || state.awaitingWipe || pendingStart || running;
  }

  function syncControls() {
    const disabled = locked();
    for (const selector of ['input', 'select', 'button']) {
      for (const control of formEl.querySelectorAll(selector)) control.disabled = disabled;
    }
    $('#ch-pick').disabled = disabled || picking;
    $('#ch-preflight-btn').disabled = disabled || checking || picking;
    $('#ch-start').disabled = disabled || checking || picking || !approved;
  }

  // Include autofill and host edits that may not fire input events.
  function currentForm() {
    const values = { ...form };
    for (const key of Object.keys(values)) {
      const input = $(`#ch-${key}`);
      if (key !== 'mode' && input) values[key] = input.value;
    }
    return values;
  }

  function invalidate() {
    revision++;
    approved = null;
    checking = false;
    showPreflightCard();
    syncControls();
  }

  function configJson() {
    const file_types = form.types.trim()
      ? Object.fromEntries(form.types.split(',').map((t) => [t.trim(), true]))
      : undefined;
    return {
      target: {
        path: form.target, mode: form.mode,
        amount: form.mode === 'exact' ? form.amount : undefined,
        percent: form.mode === 'percent_free' ? form.percent : undefined,
        reserve: form.reserve,
      },
      profile: form.profile, seed: Number(form.seed) || 0,
      directory_layout: form.layout, completion: form.completion,
      ...(file_types ? { file_types } : {}),
    };
  }

  // -- preflight -----------------------------------------------------------

  function showPreflightCard() {
    preflightEl.innerHTML = card({
      num: '02', title: 'Preflight', eyebrow: 'NOT RUN YET',
      children: '<p class="fact">Review the estimated size before choosing Generate. Changes require a new check.</p>',
    });
  }

  function refuse(message) {
    approved = null;
    preflightEl.innerHTML = card({
      num: '02', title: 'Preflight', eyebrow: 'REFUSED',
      children: `<p class="dim mono">${esc(message)}</p>`,
    });
    syncControls();
  }

  // Python's Path drops redundant separators and dot components. Keep '..'
  // untouched because the preceding directory may be a symlink.
  function pathKey(path) {
    return JSON.stringify([path.startsWith('/'), ...path.split('/').filter(p => p && p !== '.')]);
  }

  async function doPreflight() {
    if (locked() || checking || picking) return;
    Object.assign(form, currentForm());
    approved = null;
    if (!form.target.trim()) return refuse('Choose a target directory first.');
    if (!/^\d+$/.test(form.seed.trim()) || !Number.isSafeInteger(Number(form.seed))) {
      return refuse('Enter a whole number of zero or more for the seed.');
    }
    if (form.mode === 'percent_free' && !(Number(form.percent) > 0 && Number(form.percent) <= 100)) {
      return refuse('Enter a percentage greater than 0 and at most 100.');
    }
    const request = ++revision;
    const fields = JSON.stringify(form);
    const config = JSON.stringify(configJson());
    checking = true;
    syncControls();
    preflightEl.innerHTML = card({
      num: '02', title: 'Preflight', eyebrow: 'CHECKING…',
      children: '<p class="dim">Checking the selected folder and free space.</p>' });
    let out;
    try {
      out = await api.chaffPreflight(JSON.parse(config));
    } catch (error) {
      out = { ok: false, error: error?.message };
    }
    if (disposed || request !== revision) return;
    checking = false;
    if (locked() || fields !== JSON.stringify(currentForm())) return invalidate();
    if (out?.ok !== true || out.error || typeof out.target_path !== 'string' ||
        !out.target_path || pathKey(out.target_path) !== pathKey(form.target) ||
        !Number.isSafeInteger(out.free_bytes) || out.free_bytes < out.requested_bytes ||
        !Number.isSafeInteger(out.requested_bytes) || out.requested_bytes <= 0 ||
        !Array.isArray(out.formats) || !Array.isArray(out.warnings)) {
      return refuse(out?.error || 'The check did not return a valid size and folder. Try Preflight again.');
    }
    const rows = [
      ['TARGET', raw(`<span class="mono">${esc(out.target_path)}</span>`)],
      ['REQUESTED', raw(`<span class="mono">${fmtBytes(out.requested_bytes)}</span>`)],
      ['FREE NOW', raw(`<span class="mono">${fmtBytes(out.free_bytes)}</span>`)],
      ['RESERVE', raw(`<span class="mono">${esc(form.reserve)}</span>`)],
      ['EST FILES', raw(`<span class="mono">${fmtInt(out.estimated_file_count)}</span>`)],
      ['FORMATS', raw(`<span class="mono">${esc(out.formats.join(' · ') || '·')}</span>`)],
    ];
    if (out.projected_remaining_bytes != null) {
      rows.push(['ABOVE RESERVE AFTER', raw(`<span class="mono">${fmtBytes(out.projected_remaining_bytes)}</span>`)]);
    }
    preflightEl.innerHTML = card({
      num: '02', title: 'Preflight', eyebrow: 'WHAT THE ENGINE SEES',
      right: raw(chip(out.warnings.length ? 'warn' : 'ok', out.warnings.length ? 'NOTES' : 'CLEAR')),
      children: kv(rows) + out.warnings.map((w) =>
        `<p class="micro" style="color:var(--amber)">${esc(w)}</p>`).join(''),
    });
    approved = { fields, config };
    syncControls();
  }

  eduEl.innerHTML = card({
      num: '03', title: 'Ground rules', eyebrow: 'ONCE',
    children: `
      <p class="fact"><strong>${esc(edu.seedDeterminism.headline)}.</strong> ${esc(edu.seedDeterminism.body)}</p>
      <p class="fact"><strong>${esc(edu.reserveMeaning.headline)}.</strong> ${esc(edu.reserveMeaning.body)}</p>
      <p class="fact">${esc(edu.chaffDisclaimer.headline)}. ${esc(edu.chaffDisclaimer.body)}</p>`,
  });

  // -- run panel -----------------------------------------------------------

  const runSection = $('#ch-run-section'), runMeta = $('#ch-run-meta');
  const progressEl = $('#ch-progress'), statsEl = $('#ch-stats'), controlsEl = $('#ch-controls');

  function renderControls() {
    controlsEl.innerHTML =
      btn({ label: 'Pause', id: 'ch-pause' }) +
      btn({ label: 'Resume', id: 'ch-resume' }) +
      btn({ label: 'Cancel', kind: 'danger', id: 'ch-cancel', attrs: 'aria-label="Cancel"', tip: 'Stop the run; partial files are kept for inspection' });
    $('#ch-pause').onclick = () => api.chaffPause();
    $('#ch-resume').onclick = () => api.chaffResume();
    $('#ch-cancel').onclick = () => api.chaffCancel();
  }

  function renderProgress(ev) {
    const pct = ev.target_bytes ? (ev.bytes_written / ev.target_bytes) * 100 : 0;
    progressEl.innerHTML =
      `<div class="plane"><div class="plane-top"><span class="plane-label">${esc(ev.current_file || '')}</span>` +
      `<span class="micro">${fmtBytes(ev.throughput_bps)}/S</span>` +
      `<span class="plane-pct">${pct.toFixed(1)}%</span></div>` +
      `<div class="plane-track"><i style="width:${Math.min(100, pct)}%"></i></div></div>`;
    statsEl.innerHTML = `
      <div><span class="rs-num">${fmtInt(ev.files)}</span><span class="rs-label">files</span></div>
      <div><span class="rs-num">${fmtBytes(ev.bytes_written)}</span><span class="rs-label">written</span></div>
      <div><span class="rs-num">${fmtBytes(ev.target_bytes)}</span><span class="rs-label">target</span></div>
      <div><span class="rs-num">${fmtBytes(ev.free_bytes)}</span><span class="rs-label">free now</span></div>`;
  }

  function showRunning() {
    if (!running) {
      running = true;
      finished = false;
      runSection.hidden = false;
      runMeta.textContent = 'RUNNING';
      renderControls();
      syncControls();
    }
  }

  async function doStart() {
    if (locked() || checking || picking || !approved) return;
    if (approved.fields !== JSON.stringify(currentForm())) return invalidate();
    // Consume a single approval, sending exactly the reviewed bridge payload.
    const config = approved.config;
    pendingStart = true;
    finished = false;
    invalidate();
    $('#ch-summary-section').hidden = true;
    stream.clear();
    statsEl.innerHTML = '';
    progressEl.innerHTML = '';
    controlsEl.innerHTML = '';
    runSection.hidden = false;
    runMeta.textContent = 'STARTING…';
    let ack;
    try {
      ack = await api.chaffStart(JSON.parse(config));
    } catch (error) {
      ack = { ok: false, error: error?.message };
    } finally {
      pendingStart = false;
    }
    // Notify the currently mounted view, even if the original one is gone.
    bus.emit('chaff-start-settled', ack);
  }

  subs.push(bus.on('chaff-start-settled', (ack) => {
    if (!finished) {
      if (ack?.ok !== true || ack.error) {
        const reason = ack?.error || 'The generator did not confirm the start.';
        refuse(reason);
        if (!running) {
          runSection.hidden = false;
          runMeta.textContent = 'REFUSED';
          stream.append(`[ERROR] ${reason}`);
        }
      } else {
        showRunning();
      }
    }
    syncControls();
  }));

  subs.push(bus.on('line', (l) => {
    if (finished || (!running && !pendingStart)) return;
    if (l.channel === 'chaff') {
      try {
        const event = JSON.parse(l.text);
        if (event.bytes_written != null && event.files != null) renderProgress(event);
      } catch {}
    } else if (l.channel === 'chaff.log') {
      stream.append(l.text);
    }
  }));

  subs.push(bus.on('report', ({ channel, data }) => {
    if (channel !== 'chaff.summary') return;
    finished = true;
    running = false;
    controlsEl.innerHTML = '';
    syncControls();
    runMeta.textContent = data.cancelled ? 'CANCELLED' : (data.ok ? 'COMPLETE' : 'FAILED');
    $('#ch-run-section').hidden = false;
    const sec = $('#ch-summary-section');
    sec.hidden = false;
    $('#ch-summary').innerHTML = card({
      num: 'S', title: data.ok ? 'Run complete' : (data.cancelled ? 'Run cancelled' : 'Run failed'),
      eyebrow: (data.run_root || '').toUpperCase(),
      right: raw(chip(data.ok ? 'ok' : 'warn', data.status?.toUpperCase() || '')),
      children: kv([
        ['FILES', raw(`<span class="mono">${fmtInt(data.files_created)}</span>`)],
        ['WRITTEN', raw(`<span class="mono">${fmtBytes(data.bytes_written)}</span>`)],
        ['DURATION', raw(`<span class="mono">${(data.duration_s || 0).toFixed(1)}s</span>`)],
        ['THROUGHPUT', raw(`<span class="mono">${fmtBytes(data.throughput_bps)}/S</span>`)],
        ['MANIFEST', raw(`<span class="mono">${esc(data.manifest_path || 'none')}</span>`)],
      ]) + (data.error ? `<p class="micro" style="color:var(--danger)">${esc(data.error)}</p>` : '') +
        (data.warnings || []).map((w) => `<p class="micro" style="color:var(--amber)">${esc(w)}</p>`).join(''),
    });
  }));

  subs.push(bus.on('state', (s) => {
    if ((s.busy || s.awaitingWipe) && (approved || checking || picking)) invalidate();
    if (s.busy && s.kind === 'chaff' && !finished) showRunning();
    if (!s.busy && running) {
      running = false;
      controlsEl.innerHTML = '';
      runMeta.textContent = 'FINISHING…';
    }
    syncControls();
  }));

  renderForm();
  showPreflightCard();
  if (state.busy && state.kind === 'chaff') showRunning();

  return () => {
    disposed = true;
    revision++;
    subs.forEach((off) => off());
  };
}
