// Disknot: views/sanitize.js
// EXIT 02 · SANITIZE. Multi-drive pipeline, modular disk tools,
// predefined sequence presets (e.g. laptop selling), arming & execution.
// Payload shapes: BRIDGE.md (pipelinePresets, pipelinePlan, wipeStart, wipeAbort).

import { planBlockers, protectedReason, readDevices, sameDrive } from '../drive-state.js';
import { api } from '../api.js';
import { state, bus } from '../shell.js';
import {
  chip, card, btn, pageHeader, sectionHead, emptyState, raw, esc,
} from '../components/ui.js';
import { logStream } from '../components/progress.js';
import * as edu from '../content.js';

const fmtDur = (s) => (s == null ? 'unknown' : s >= 5400 ? `~${Math.round(s / 3600)} h` : `~${Math.round(s / 60)} min`);

const STEP_KIND_CHIP = {
  shred: 'warn',
  nvme_reset: 'ok',
  ata_erase: 'ok',
  zeros: 'idle',
  ones: 'idle',
  overwrite_x: 'warn',
  chaff_create: 'ok',
  chaff_delete: 'idle',
  wipe_partitions: 'warn',
  verify: 'warn',
  sanitize: 'ok',
};

export async function render(root) {
  const subs = [];
  let devices = [];
  let generation = 0;
  let active = false;
  let reviewing = false;
  const previousSelection = state.pendingDriveIdentities || [];
  state.pendingDriveIdentities = null;

  // Determine selected drives
  let selectedPaths = state.pendingDevices && state.pendingDevices.length
    ? [...state.pendingDevices]
    : (state.pendingDevice ? [state.pendingDevice] : []);

  state.pendingDevices = null;
  state.pendingDevice = null;

  let currentPreset = 'quick_wipe';
  let pipelinePlan = null;
  let unmountOpt = false;
  let wipePartsOpt = false;

  const partitionEligible = (d) => d && !d.os_disk && !d.mounted && !d.swap;

  function syncPartitionStep() {
    if (!pipelinePlan || !pipelinePlan.targets) return;
    for (const t of pipelinePlan.targets) {
      const dev = devices.find((d) => d.path === t.device);
      const want = wipePartsOpt && partitionEligible(dev);
      t.steps = (t.steps || []).filter((s) => s.kind !== 'wipe_partitions');
      if (want) {
        t.steps.unshift({
          n: 1, kind: 'wipe_partitions',
          detail: edu.TOOL_DOES.wipe_partitions,
          est_s: 1, action: null, options: {},
          supported: true, unsupported_reason: null,
        });
      }
      t.steps.forEach((s, i) => { s.n = i + 1; });
    }
  }

  function updatePartitionOption() {
    const el = $('#sn-wipe-parts');
    if (!el) return;
    const eligible = devices.some(
      (d) => selectedPaths.includes(d.path) && partitionEligible(d));
    el.disabled = !eligible;
    if (!eligible) wipePartsOpt = false;
    el.checked = wipePartsOpt;
  }

  root.innerHTML = `
    ${pageHeader({ exit: '02', title: 'Sanitize', lede: edu.copy.sanitizeLede,
                   coords: 'PERMANENT DATA LOSS' })}
    <fieldset id="sn-review" class="sn-review"><legend class="sr-only">Drive selection and review</legend>
    <div class="card-grid" style="grid-template-columns:1fr">
      <div id="sn-drives-picker"></div>
    </div>
    <div style="margin-top:1rem" id="sn-preset-bar"></div>
    <div id="sn-pipeline-cards" style="margin-top:1rem;display:flex;flex-direction:column;gap:1.2rem"></div>
    <div id="sn-safety" style="margin-top:1.5rem"></div>
    </fieldset>
    <section class="section" id="sn-run-section" tabindex="-1" hidden style="margin-top:1.5rem">
      ${sectionHead({ num: 'W', title: 'Worker status', meta: '' })}
      <div id="sn-target-badge" style="margin-bottom:0.8rem"></div>
      <div id="sn-progress"></div>
      ${btn({ label: 'Request cancellation', kind: 'danger', id: 'sn-cancel-pipe', disabled: true })}
      <p class="fact" role="status" id="sn-cancel-state"></p>
      <div id="sn-next" hidden style="margin-top:0.8rem"></div>
      <div id="sn-log" style="margin-top:0.8rem"></div>
    </section>
  `;

  const $ = (sel) => root.querySelector(sel);
  const stream = logStream($('#sn-log'));

  function renderDrivesPicker() {
    const selectable = devices.filter((d) => !protectedReason(d));
    const osDisks = devices.filter(protectedReason);

    const checkItems = selectable.map((d) => {
      const isSel = selectedPaths.includes(d.path);
      return `
        <label class="sn-drive">
          <input type="checkbox" data-path="${esc(d.path)}"${isSel ? ' checked' : ''} class="sn-drv-chk">
          <span class="mono" style="font-weight:600">${esc(d.path)}</span>
          <span class="micro">${esc(d.model || d.kname)} · ${edu.fmtBytes(d.size_bytes)} · Serial ${esc(d.serial || "unknown")}</span>
          <span class="grow"></span>
          ${chip(isSel ? 'ok' : 'idle', edu.diskTypeLabel(d))}
        </label>`;
    }).join('');

    const osItems = osDisks.map((d) => `
      <div class="sn-drive locked">
        <input type="checkbox" disabled aria-label="Locked ${esc(d.path)}">
        <span class="mono" style="font-weight:600">${esc(d.path)}</span>
        <span class="micro">${esc(d.model || d.kname)} (${edu.fmtBytes(d.size_bytes)})</span>
        <span class="grow"></span>
        <span class="chip err"><span class="dot"></span>${esc(protectedReason(d).toUpperCase())} · LOCKED</span>
      </div>`).join('');

    $('#sn-drives-picker').innerHTML = card({
      num: '01', title: 'Select drives', eyebrow: 'TARGETS',
      children: `
        <p class="fact">Only select drives whose contents can be permanently erased. <span id="sn-count" role="status"></span></p>
        <div style="display:flex;flex-direction:column;gap:0.4rem;margin:0.8rem 0">
          ${checkItems || '<p class="dim">No selectable drives.</p>'}
          ${osItems}
        </div>
        <label style="display:flex;gap:0.5rem;align-items:center;margin-top:0.6rem;cursor:pointer">
          <input type="checkbox" id="sn-unmount-all"${unmountOpt ? ' checked' : ''}> Allow the worker to unmount selected partitions
        </label>
        <label style="display:flex;gap:0.5rem;align-items:center;margin-top:0.4rem;cursor:pointer">
          <input type="checkbox" id="sn-wipe-parts"${wipePartsOpt ? ' checked' : ''}>
          Delete partition tables first on unmounted drives
        </label>
        <p class="fhint">${esc(edu.OPTION_DOES.partitions)}</p>
      `,
    });

    root.querySelectorAll('.sn-drv-chk').forEach((chk) => {
      chk.addEventListener('change', async (e) => {
        const p = e.target.dataset.path;
        if (e.target.checked) {
          if (!selectedPaths.includes(p)) selectedPaths.push(p);
        } else {
          selectedPaths = selectedPaths.filter((x) => x !== p);
        }
        // Permissions for the previous set must not silently transfer.
        unmountOpt = wipePartsOpt = false;
        $('#sn-unmount-all').checked = false;
        updatePartitionOption();
        $('#sn-count').textContent = selectedPaths.length + ' selected.';
        await loadPreset(currentPreset);
      });
    });

    $('#sn-unmount-all')?.addEventListener('change', (e) => {
      unmountOpt = e.target.checked;
      buildPlan();
    });

    $('#sn-wipe-parts')?.addEventListener('change', (e) => {
      wipePartsOpt = e.target.checked;
      buildPlan();
    });

    $('#sn-count').textContent = selectedPaths.length + ' selected.';
    updatePartitionOption();
  }

  function renderPresetBar() {
    const presetsList = [
      { id: 'paranoid_6pass', label: 'Multiple passes' },
      { id: 'nist_800_88_purge', label: 'Controller or overwrite' },
      { id: 'quick_wipe', label: 'Quick Wipe' },
      { id: 'custom', label: 'Custom Sequence' },
    ];

    const buttons = presetsList.map((pr) => `
      <button type="button" data-preset="${pr.id}" aria-pressed="${currentPreset === pr.id}" class="${currentPreset === pr.id ? 'on' : ''}">${pr.label}</button>
    `).join('');

    $('#sn-preset-bar').innerHTML = card({
      num: '02', title: 'Choose a plan', eyebrow: 'PREDEFINED OR CUSTOM STEPS',
      children: `
        <div class="seg" id="sn-preset-seg" style="flex-wrap:wrap">
          ${buttons}
        </div>
        <p class="fhint" style="margin-top:0.6rem">${esc(edu.PRESET_DOES[currentPreset] || '')}</p>
        <p class="fhint">ATA firmware erase and temporary disk file steps are unavailable. Use Chaff for a separate folder of synthetic files.</p>
      `,
    });

    $('#sn-preset-seg')?.addEventListener('click', async (e) => {
      const b = e.target.closest('button[data-preset]');
      if (!b || active) return;
      currentPreset = b.dataset.preset;
      renderPresetBar();
      $('#sn-preset-seg button[aria-pressed=true]')?.focus();
      await loadPreset(currentPreset);
    });
  }

  function pendingReview() {
    reviewing = true;
    $('#sn-safety').innerHTML = '<p role="status">Checking drive identities and required steps…</p>';
    return ++generation;
  }

  function reviewFailure(message) {
    reviewing = false;
    pipelinePlan = { targets: [], error: message };
    renderPipelineCards();
    renderSafety();
  }

  async function loadPreset(presetName) {
    if (active) return;
    const request = pendingReview();
    pipelinePlan = null;
    renderPipelineCards();
    if (!selectedPaths.length) {
      reviewFailure('Select a drive to review its steps.');
      return;
    }
    try {
      const raw = await api.pipelinePresets(presetName, JSON.stringify(selectedPaths));
      if (request !== generation) return;
      const proposed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!proposed?.targets?.length || proposed.error) {
        reviewFailure(proposed?.error || 'No plan returned. Rescan the drives.');
        return;
      }
      pipelinePlan = proposed;
      if (presetName === 'custom') {
        for (const target of proposed.targets) target.steps = [];
      }
      await buildPlan();
    } catch {
      if (request === generation) reviewFailure('Could not load the selected plan. Rescan the drives.');
    }
  }

  function renderPipelineCards() {
    const container = $('#sn-pipeline-cards');
    if (!container) return;
    if (!pipelinePlan || !pipelinePlan.targets || !pipelinePlan.targets.length) {
      container.innerHTML = card({
        num: '03', title: 'Pipeline Steps', eyebrow: 'NO TARGETS',
        children: '<p class="dim">Select one or more drives above to configure sanitization steps.</p>',
      });
      return;
    }

    container.innerHTML = pipelinePlan.targets.map((t, tIdx) => {
      const dev = devices.find((d) => d.path === t.device) || {};
      const typeLabel = edu.diskTypeLabel(dev);

      const stepsHtml = (t.steps || []).map((s, sIdx) => {
        const chipKind = STEP_KIND_CHIP[s.kind] || 'idle';
        const badge = chip(chipKind, s.kind.toUpperCase().replace('_', ' '));
        const pinned = s.kind === 'wipe_partitions';
        const unsuppWarn = !s.supported && s.unsupported_reason
          ? `<span class="micro" style="color:var(--danger)">${esc(s.unsupported_reason)}</span>`
          : '';

        return `
          <div class="sn-step">
            <span class="mono" style="font-weight:700">#${s.n}</span>
            ${badge}
            <div style="display:flex;flex-direction:column;flex:1">
              <span class="fact" style="margin:0">${esc(s.detail)}</span>
              ${unsuppWarn}
            </div>
            <span class="micro">${fmtDur(s.est_s)}</span>
            <div style="display:flex;gap:0.2rem">
              <button type="button" class="btn ghost btn-step-up" data-tidx="${tIdx}" data-sidx="${sIdx}" ${sIdx === 0 || pinned || t.steps[sIdx - 1]?.kind === 'wipe_partitions' ? 'disabled' : ''} title="Move Step Up" aria-label="Move Step Up · ${sIdx+1} · ${esc(t.device)}">▲</button>
              <button type="button" class="btn ghost btn-step-dn" data-tidx="${tIdx}" data-sidx="${sIdx}" ${sIdx === t.steps.length - 1 || pinned ? 'disabled' : ''} title="Move Step Down" aria-label="Move Step Down · ${sIdx+1} · ${esc(t.device)}">▼</button>
              <button type="button" class="btn danger btn-step-del" data-tidx="${tIdx}" data-sidx="${sIdx}" ${pinned ? 'disabled' : ''} title="Remove Step" aria-label="Remove Step · ${sIdx+1} · ${esc(t.device)}">✕</button>
            </div>
          </div>
        `;
      }).join('');

      // Add Step Options
      const isNvmeWithReset = dev.disk_type === 'nvme_with_reset' || (dev.is_nvme && dev.has_reset);

      const addOptions = [
        '<option value="">+ Add Step to this Drive...</option>',
        '<option value="shred">Shred (Random Overwrite)</option>',
        isNvmeWithReset
          ? '<option value="nvme_reset">NVMe Reset / Hardware Sanitize</option>'
          : '<option value="nvme_reset" disabled>NVMe Reset (Not supported on this drive)</option>',
        '<option value="zeros">Write Zeros (0x00)</option>',
        '<option value="ones">Write Ones (0xFF)</option>',
        '<option value="overwrite_x">Overwrite X Times (Multi-pass)</option>',
        '<option value="verify">Verify (Sampled Read-Back)</option>',
      ].join('');

      return card({
        num: `03.${tIdx + 1}`,
        title: `${t.device} · ${t.model || 'Disk'}`,
        eyebrow: `${typeLabel.toUpperCase()} · ${edu.fmtBytes(t.size_bytes)}`,
        right: raw(chip('ok', `${t.steps.length} STEPS`)),
        children: `
          <div style="margin-bottom:0.8rem">
            ${stepsHtml || '<p class="dim">No steps configured for this drive.</p>'}
          </div>
          <div style="display:flex;align-items:center;gap:0.8rem">
            <select class="finput sn-add-step-select" aria-label="Add a step to ${esc(t.device)}" data-tidx="${tIdx}" style="max-width:320px">
              ${addOptions}
            </select>
          </div>
        `,
      });
    }).join('');

    // Attach step control listeners
    container.querySelectorAll('.btn-step-up').forEach((b) => {
      b.addEventListener('click', (e) => {
        const tIdx = Number(b.dataset.tidx);
        const sIdx = Number(b.dataset.sidx);
        if (active || reviewing || !pipelinePlan?.targets?.[tIdx]) return;
        const steps = pipelinePlan.targets[tIdx].steps;
        if (sIdx > 0) {
          const temp = steps[sIdx - 1];
          steps[sIdx - 1] = steps[sIdx];
          steps[sIdx] = temp;
          currentPreset = 'custom';
          renderPresetBar();
          buildPlan();
        }
      });
    });

    container.querySelectorAll('.btn-step-dn').forEach((b) => {
      b.addEventListener('click', (e) => {
        const tIdx = Number(b.dataset.tidx);
        const sIdx = Number(b.dataset.sidx);
        if (active || reviewing || !pipelinePlan?.targets?.[tIdx]) return;
        const steps = pipelinePlan.targets[tIdx].steps;
        if (sIdx < steps.length - 1) {
          const temp = steps[sIdx + 1];
          steps[sIdx + 1] = steps[sIdx];
          steps[sIdx] = temp;
          currentPreset = 'custom';
          renderPresetBar();
          buildPlan();
        }
      });
    });

    container.querySelectorAll('.btn-step-del').forEach((b) => {
      b.addEventListener('click', (e) => {
        const tIdx = Number(b.dataset.tidx);
        const sIdx = Number(b.dataset.sidx);
        pipelinePlan.targets[tIdx].steps.splice(sIdx, 1);
        currentPreset = 'custom';
        renderPresetBar();
        buildPlan();
      });
    });

    container.querySelectorAll('.sn-add-step-select').forEach((sel) => {
      sel.addEventListener('change', (e) => {
        const kind = e.target.value;
        if (!kind) return;
        const tIdx = Number(sel.dataset.tidx);
        if (active || reviewing || !pipelinePlan?.targets?.[tIdx]) return;
        const steps = pipelinePlan.targets[tIdx].steps;
        steps.push({
          n: steps.length + 1,
          kind: kind,
          detail: edu.TOOL_DOES[kind] || `Execute ${kind}`,
          supported: true,
        });
        currentPreset = 'custom';
        renderPresetBar();
        buildPlan();
      });
    });
  }

  async function buildPlan() {
    if (active || !pipelinePlan?.targets?.length) return;
    const request = pendingReview();
    syncPartitionStep();
    try {
      const raw = await api.pipelinePlan(JSON.stringify({
        targets: pipelinePlan.targets, preset: currentPreset, unmount: unmountOpt,
      }));
      if (request !== generation) return;
      const reviewed = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!reviewed?.targets?.length || reviewed.error) {
        reviewFailure(reviewed?.error || 'Could not review the plan. Rescan the drives.');
        return;
      }
      pipelinePlan = reviewed;
      reviewing = false;
      renderPipelineCards();
      renderSafety();
    } catch {
      if (request === generation) reviewFailure('The review failed. Rescan the drives.');
    }
  }

  function renderSafety() {
    const blockers = planBlockers(pipelinePlan, selectedPaths, devices);
    const targets = pipelinePlan?.targets || [];
    const summary = targets.map((t) =>
      `<li><strong>${esc(t.device)}</strong> · ${esc(t.model || 'Unknown model')} · ${edu.fmtBytes(t.size_bytes)} · Serial ${esc(t.serial || 'unknown')}</li>`
    ).join('');
    $('#sn-safety').innerHTML = card({
      num: '04', title: 'Review before erasing', eyebrow: 'PERMANENT DATA LOSS',
      right: raw(chip(blockers.length ? 'err' : 'warn', blockers.length ? 'BLOCKED' : 'REVIEW REQUIRED')),
      children: `
        <div role="status">${blockers.map((b) =>
          `<p class="fact" style="color:var(--danger)">${esc(b)}</p>`).join('')}</div>
        <ul class="sn-targets">${summary}</ul>
        ${blockers.length ? '' : `
          <p class="fact" id="sn-warning">These steps can permanently erase all data on the drives above. Check the serial numbers and your backups. The system may request administrator permission for the worker.</p>
          <label for="sn-confirm-word">Type <strong>DESTROY</strong> to confirm</label>
          <div class="confirmbox">
            <input class="finput" id="sn-confirm-word" aria-describedby="sn-warning" autocomplete="off" maxlength="7" spellcheck="false">
            ${btn({ label: 'Erase selected drives', kind: 'danger', id: 'sn-confirm-go', disabled: true })}
          </div>
        `}
      `,
    });

    const word = $('#sn-confirm-word');
    const go = $('#sn-confirm-go');
    if (!word || !go) return;
    const canStart = () => !active && !reviewing && !state.busy && word.value === 'DESTROY'
      && !planBlockers(pipelinePlan, selectedPaths, devices).length && go === $('#sn-confirm-go');
    word.addEventListener('input', () => { go.disabled = !canStart(); });
    go.addEventListener('click', async () => {
      if (!canStart()) return;
      active = state.awaitingWipe = true;
      liveProgress = { currentTarget: 1 };
      go.disabled = true;
      word.value = '';
      $('#sn-review').disabled = true;
      $('#sn-run-section').hidden = false;
      $('#sn-run-section').focus();
      $('#sn-cancel-state').textContent = 'Waiting for the worker to acknowledge the request.';
      $('#sn-next').hidden = true;
      stream.clear();
      let ack;
      try {
        const result = await api.wipeStart(JSON.stringify({
          targets: pipelinePlan.targets,
          confirm_word: 'DESTROY',
          confirm_devices: [...selectedPaths],
          unmount: unmountOpt,
        }));
        ack = typeof result === 'string' ? JSON.parse(result) : result;
      } catch {
        ack = {error: 'The worker did not acknowledge the request. Check its status before retrying.'};
      }
      if (ack?.ok !== true) {
        if (state.busy && state.kind === 'wipe') {
          $('#sn-cancel-state').textContent = 'Worker status uncertain. Hardware may remain active.';
          $('#sn-cancel-pipe').disabled = false;
          return;
        }
        active = state.awaitingWipe = false;
        $('#sn-cancel-state').textContent = '';
        $('#sn-review').disabled = false;
        reviewFailure(ack?.error || 'The worker refused to start. Rescan the drives.');
        stream.append('[REFUSED] ' + (ack?.error || 'Request refused.'));
        return;
      }
      if (!active) return;
      $('#sn-cancel-pipe').disabled = false;
      $('#sn-cancel-state').textContent = 'Leave Disknot open. A hardware operation can continue after cancellation.';
      stream.append('[INFO] Waiting for the worker. Check any system authorization prompt.');
      renderExecutionProgress(0, 0, {});
    });
  }

  function renderExecutionProgress(targetIdx, passNo, progMap) {
    const targets = pipelinePlan ? (pipelinePlan.targets || []) : [];
    const targetBadgeEl = $('#sn-target-badge');
    if (targetBadgeEl) {
      if (targets.length > 1) {
        targetBadgeEl.innerHTML = `<span class="chip ok">TARGET ${targetIdx || 1} OF ${targets.length}</span>`;
      } else {
        targetBadgeEl.innerHTML = '';
      }
    }

    let allPasses = [];
    targets.forEach((t) => {
      (t.steps || []).forEach((s) => allPasses.push({ ...s, device: t.device }));
    });

    $('#sn-progress').innerHTML = allPasses.map((p, idx) => {
      const passNum = idx + 1;
      const pct = progMap.done?.includes(passNum) ? 100 : (progMap[passNum] ?? 0);
      return `
        <div class="plane">
          <div class="plane-top">
            <span class="plane-label">[${esc(p.device)}] PASS ${passNum} · ${esc(p.kind.toUpperCase())}: ${esc(p.detail)}</span>
            <span class="plane-pct">${Math.round(pct)}%</span>
          </div>
          <div class="plane-track"><i style="width:${Math.round(pct)}%"></i></div>
        </div>`;
    }).join('');
  }

  $('#sn-cancel-pipe').addEventListener('click', async () => {
    const cancel = $('#sn-cancel-pipe');
    if (cancel.disabled || !active) return;
    cancel.disabled = true;
    const result = await api.wipeAbort().catch(() => null);
    if (!active) return;
    $('#sn-cancel-state').textContent = result?.ok
      ? 'Cancellation requested. Wait for the worker to confirm. Hardware operations may continue.'
      : 'Cancellation was not confirmed. Check the log or retry.';
    cancel.disabled = Boolean(result?.ok);
  });

  let liveProgress = { currentTarget: 1 };
  subs.push(bus.on('line', (l) => {
    if (l.channel === 'wipe.log') {
      if ($('#sn-run-section').hidden) $('#sn-run-section').hidden = false;
      stream.append(l.text);
      return;
    }
    if (l.channel !== 'wipe') return;
    let ev;
    try { ev = JSON.parse(l.text); } catch { return; }

    if (ev.event === 'target_start') {
      liveProgress.currentTarget = ev.target_index;
      renderExecutionProgress(ev.target_index, 0, liveProgress);
    } else if (ev.event === 'pass_start') {
      liveProgress[ev.passno] = 0;
      renderExecutionProgress(liveProgress.currentTarget, ev.passno, liveProgress);
    } else if (ev.event === 'pass_progress' || ev.event === 'sanitize_progress') {
      liveProgress[ev.passno] = ev.percent ?? 0;
      renderExecutionProgress(liveProgress.currentTarget, ev.passno, liveProgress);
    } else if (ev.event === 'verify_progress') {
      liveProgress[ev.passno] = (ev.checked / ev.of) * 100;
      renderExecutionProgress(liveProgress.currentTarget, ev.passno, liveProgress);
    } else if (ev.event === 'done') {
      liveProgress.done = ev.passes_done || [];
      renderExecutionProgress(liveProgress.currentTarget, 0, liveProgress);
    }
  }));

  subs.push(bus.on('report', ({ channel, data }) => {
    if (channel !== 'wipe.summary') return;
    active = state.awaitingWipe = false;
    $('#sn-cancel-pipe').disabled = true;
    $('#sn-cancel-state').textContent = '';
    const ok = data.ok === true;
    const canc = data.cancelled;
    stream.append(`[DONE] ${canc ? 'Pipeline cancelled by user' : (ok ? 'Pipeline completed successfully' : 'Pipeline ended with issues')}`);
    const next = $('#sn-next');
    if (next) {
      next.hidden = false;
      next.innerHTML = card({
        num: 'N', title: canc ? 'Remaining steps cancelled' : (ok ? 'Review complete' : 'Completion unverified'), eyebrow: 'STATUS',
        children: `<p class="fact">${canc ? 'The worker stopped. Erased data cannot be restored.' : (ok ? 'The worker confirmed the selected steps. Review the results below.' : 'Hardware may still be running. Review the worker log before disconnecting the drive.')}</p>`,
      });
    }
  }));

  // Bootstrap data
  const scan = await readDevices(api);
  devices = scan.devices;
  if (scan.error) {
    root.innerHTML = emptyState({ code: '02', headline: 'Could not list disks', guidance: scan.error });
    return () => subs.forEach((off) => off());
  }
  const stale = selectedPaths.some((path) => {
    const drive = devices.find((d) => d.path === path);
    const expected = previousSelection.find((d) => d.path === path);
    return protectedReason(drive) || !expected || !sameDrive(drive, expected);
  });
  if (stale) selectedPaths = [];
  renderDrivesPicker();
  renderPresetBar();
  if (stale) reviewFailure('Drive selection changed. Check the serial numbers and select again.');
  else await loadPreset(currentPreset);

  return () => { generation++; subs.forEach((off) => off()); };
}
