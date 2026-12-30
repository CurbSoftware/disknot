// Chafftafarian: mock.js
// Stands in for the QWebChannel bridge when ?mock=1 (or plain browser dev).
// Payload shapes mirror BRIDGE.md 1:1 (the frozen contract) so views built
// against the mock behave identically against Qt. Scenario data is
// synthetic: two NVMe drives (one hosting the OS), one USB stick, one loop
// device, a couple of historical chaff runs.
//
// Signals (same normalisation as api.js applies in Qt):
//   lineReady    {channel:'chaff'|'chaff.log'|'wipe'|'wipe.log'|'tail', text}
//   reportReady  {channel:'chaff.summary'|'wipe.summary'|'wipe.plan'|
//                        'chaff.preflight'|'verify'|'probe', data}
//   stateChanged {busy, kind:'chaff'|'wipe'|null, started, core_version, tools}

const listeners = new Map();

export function on(signal, fn) {
  if (!listeners.has(signal)) listeners.set(signal, []);
  listeners.get(signal).push(fn);
  return () => {
    const arr = listeners.get(signal);
    const i = arr.indexOf(fn);
    if (i >= 0) arr.splice(i, 1);
  };
}

function emit(signal, payload) {
  for (const fn of [...(listeners.get(signal) || [])]) fn(payload);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const now = () => '[' + new Date().toISOString().slice(0, 19).replace('T', ' ') + ']';
const clone = (v) => JSON.parse(JSON.stringify(v));

// ---------------------------------------------------------------------------
// Fixtures
// ---------------------------------------------------------------------------

const TOOLS = {
  nvme: '/usr/sbin/nvme',
  pkexec: '/usr/bin/pkexec',
  lsblk: '/usr/bin/lsblk',
  findmnt: '/usr/bin/findmnt',
  smartctl: '/usr/sbin/smartctl',
  hdparm: '/usr/sbin/hdparm',
  wipefs: '/usr/sbin/wipefs',
  blockdev: '/usr/sbin/blockdev',
};

const BOOTSTRAP = {
  core: { version: '0.2.1', ready: true },
  tools: { ...TOOLS },
  busy: false,
  kind: null,
  root: false,
  in_flatpak: false,
  privileged_probe: false,
  app_settings: { allow_non_nvme: false, default_target: '/srv/chaff' },
  disk: { target: { free_gb: 33.1, used_gb: 48.9, total_gb: 82, tree_bytes: 402653184 } },
};

const DEVICES = [
  {
    kname: 'sda', path: '/dev/sda', type: 'disk', transport: 'usb',
    size_bytes: 32000000000, model: 'SanDisk Ultra USB 3.0 (Live OS)',
    serial: '030112214ABC', is_nvme: false,
    rotational: false, has_reset: false, disk_type: 'usb',
    sanitize: null,
    partitions: [
      { name: 'sda1', mountpoints: ['/'], fstype: 'iso9660', size_bytes: 32000000000 },
    ],
    os_disk: true, mounted: true, swap: false,
  },
  {
    kname: 'nvme0n1', path: '/dev/nvme0n1', type: 'disk', transport: 'nvme',
    size_bytes: 2000398934016, model: 'Samsung SSD 990 PRO 2TB',
    serial: 'S6Z1NJ0R123456', is_nvme: true,
    rotational: false, has_reset: true, disk_type: 'nvme_with_reset',
    sanitize: { supported: true, block_erase: true, crypto_erase: true, overwrite: false },
    partitions: [
      { name: 'nvme0n1p1', mountpoints: ['/mnt/data'], fstype: 'ext4', size_bytes: 2000398934016 },
    ],
    os_disk: false, mounted: true, swap: false,
  },
  {
    kname: 'nvme1n1', path: '/dev/nvme1n1', type: 'disk', transport: 'nvme',
    size_bytes: 1000204886016, model: 'Intel SSD 660p 1TB',
    serial: 'WDF0101ABCDEF', is_nvme: true,
    rotational: false, has_reset: false, disk_type: 'nvme_no_reset',
    sanitize: { supported: false, block_erase: false, crypto_erase: false, overwrite: false },
    partitions: [],
    os_disk: false, mounted: false, swap: false,
  },
  {
    kname: 'sdb', path: '/dev/sdb', type: 'disk', transport: 'sata',
    size_bytes: 2000398934016, model: 'Seagate BarraCuda 2TB HDD',
    serial: 'W6Z1NB0K123456', is_nvme: false,
    rotational: true, has_reset: false, disk_type: 'hdd',
    sanitize: null,
    partitions: [],
    os_disk: false, mounted: false, swap: false,
  },
  {
    kname: 'sdc', path: '/dev/sdc', type: 'disk', transport: 'sata',
    size_bytes: 500107862016, model: 'Crucial MX500 500GB SSD',
    serial: 'S3Z1NB0K123456', is_nvme: false,
    rotational: false, has_reset: false, disk_type: 'ssd',
    sanitize: null,
    partitions: [],
    os_disk: false, mounted: false, swap: false,
  },
  {
    kname: 'loop0', path: '/dev/loop0', type: 'disk', transport: null,
    size_bytes: 1073741824, model: '(loop)', serial: '',
    is_nvme: false,
    rotational: false, has_reset: false, disk_type: 'loop',
    sanitize: null,
    partitions: [],
    os_disk: false, mounted: false, swap: false,
  },
];

const SMART = {
  '/dev/sda': {
    smart: null, smart_error: 'permission', last_sanitize: null, ata: null,
  },
  '/dev/nvme0n1': {
    smart: { passed: true, temperature_c: 48, power_on_hours: 6122,
             firmware: '4B2QJXD7', percentage_used: 41, available_spare: 100, media_errors: 0 },
    smart_error: null,
    last_sanitize: { state: 'never', media_modified: false, percent: 0 },
  },
  '/dev/nvme1n1': {
    smart: { passed: true, temperature_c: 36, power_on_hours: 1404,
             firmware: '731030WD', percentage_used: 3, available_spare: 100, media_errors: 0 },
    smart_error: null,
    last_sanitize: null,
  },
  '/dev/sdb': {
    smart: { passed: true, temperature_c: 32, power_on_hours: 12040,
             firmware: '0001CC43', percentage_used: null, available_spare: null, media_errors: null },
    smart_error: null,
    last_sanitize: null,
    ata: { frozen: false, sanitize_block: false, sanitize_crypto: false,
           security_erase: true, security_erase_enhanced: true },
  },
  '/dev/sdc': {
    smart: { passed: true, temperature_c: 33, power_on_hours: 8801,
             firmware: 'RVT04B6Q', percentage_used: null, available_spare: null, media_errors: null },
    smart_error: null,
    last_sanitize: null,
    ata: { frozen: false, sanitize_block: true, sanitize_crypto: true,
           security_erase: true, security_erase_enhanced: true },
  },
  '/dev/loop0': {
    smart: null, smart_error: 'failed', last_sanitize: null, ata: null,
  },
};

const RUNS = [
  {
    run_id: '20260905_142233_a3f1', root: '/srv/chaff/Chaff_Run_20260905_142233_a3f1',
    created_at: '2026-09-05T14:22:33Z', status: 'completed',
    files: 1284, bytes_written: 6442450944, profile: 'realistic-desktop',
    seed: 1317, verified: 'INTACT', verified_at: '2026-09-05T15:01:44Z',
  },
  {
    run_id: '20260901_091502_77ba', root: '/srv/chaff/Chaff_Run_20260901_091502_77ba',
    created_at: '2026-09-01T09:15:02Z', status: 'completed',
    files: 412, bytes_written: 2147483648, profile: 'storage-test',
    seed: 90210, verified: 'PROBLEMS', verified_at: '2026-09-01T09:40:12Z',
  },
  {
    run_id: '20260828_220001_04cd', root: '/srv/chaff/Chaff_Run_20260828_220001_04cd',
    created_at: '2026-08-28T22:00:01Z', status: 'cancelled',
    files: 96, bytes_written: 402653184, profile: 'office-workstation',
    seed: 0, verified: null, verified_at: null,
  },
];

const LOGS = [
  { engine: 'wipe', name: 'wipe-20260904_101155.log', path: '/var/log/chafftafarian/wipe-20260904_101155.log', size_bytes: 8123, mtime: '2026-09-04T11:02:41Z' },
  { engine: 'chaff', name: 'chaff-20260905_142233.log', path: '/srv/chaff/Chaff_Run_20260905_142233_a3f1/run.log', size_bytes: 64100, mtime: '2026-09-05T15:01:39Z' },
];

const SPEC_DEVICE = [
  { name: 'allow_non_nvme', default: 'false', kind: 'bool', choices: [], group: 'Devices',
    label: 'Allow non-NVMe devices',
    help: 'This switch lets wipe run on SATA, USB, and loop devices. Leave it off unless you are testing.' },
];

// ---------------------------------------------------------------------------
// Simulator state
// ---------------------------------------------------------------------------

const state = { busy: false, kind: null, started: null };
let devices = clone(DEVICES);
let runs = clone(RUNS);
let timers = [];

function setState(patch) {
  Object.assign(state, patch);
  emit('stateChanged', { busy: state.busy, kind: state.kind, started: state.started,
                         core_version: '0.2.1', tools: { ...TOOLS } });
}

const line = (channel, text) => emit('lineReady', { channel, text });
const report = (channel, data) => emit('reportReady', { channel, data });
const at = (ms, fn) => timers.push(setTimeout(fn, ms));
function clearTimers() {
  for (const t of timers) clearTimeout(t);
  timers = [];
}

// -- bootstrap ---------------------------------------------------------------

export async function getBootstrap() {
  return clone(BOOTSTRAP);
}

export async function relaunchAsRoot() {
  return {
    ok: false,
    error: 'Restart with privileges is not available in browser preview.',
  };
}

export async function probePrivileged() {
  return {
    ok: false,
    error: 'Privileged hardware scan is not available in browser preview.',
  };
}

// -- devices -----------------------------------------------------------------

export async function deviceList() {
  return {devices: clone(devices), error:null};
}

export async function deviceDetail(pathOrKname) {
  const d = devices.find((x) =>
    x.path === pathOrKname || x.kname === pathOrKname || x.kname === String(pathOrKname).replace(/^\/dev\//, ''));
  if (!d) return { error: `no device ${pathOrKname}` };
  const extra = SMART[d.path] || { smart: null, smart_error: 'failed', last_sanitize: null };
  return clone({ ...d, ...extra });
}

// -- wipe ----------------------------------------------------------------------

function resolvePlanName(cfg) {
  if (cfg.plan === 'paranoid' || cfg.plan === 'standard' || cfg.plan === 'quick') return cfg.plan;
  return cfg.quick ? 'quick' : 'paranoid';
}

function sanitizeActionFor(dev, requested) {
  if (!dev.is_nvme) {
    const ata = (SMART[dev.path] || {}).ata;
    if (!ata || ata.frozen) return null;
    if (requested === 'sata-secure-erase' && ata.security_erase) return 'sata-secure-erase';
    if (requested === 'sata-crypto' && ata.sanitize_crypto) return 'sata-crypto';
    if (requested === 'sata-block-erase' && ata.sanitize_block) return 'sata-block-erase';
    if (ata.sanitize_block) return 'sata-block-erase';
    if (ata.sanitize_crypto) return 'sata-crypto';
    return null;
  }
  const want = (requested === 'crypto-erase' || requested === 'overwrite' || requested === 'block-erase')
    ? requested : 'block-erase';
  if (want === 'crypto-erase' && dev.sanitize?.crypto_erase) return 'crypto-erase';
  if (want === 'overwrite' && dev.sanitize?.overwrite) return 'overwrite';
  if (want === 'block-erase' && dev.sanitize?.block_erase) return 'block-erase';
  if (dev.sanitize?.block_erase) return 'block-erase';
  if (dev.sanitize?.crypto_erase) return 'crypto-erase';
  if (dev.sanitize?.overwrite) return 'overwrite';
  return null;
}

function sanitizeDetail(action, second) {
  const which = second ? 'a second NVMe Sanitize' : 'NVMe Sanitize';
  if (action === 'crypto-erase') {
    return `This pass will run ${which} (crypto erase). The controller destroys its media encryption key.`;
  }
  if (action === 'overwrite') {
    return `This pass will run ${which} (overwrite). The controller overwrites every block with its sanitize pattern.`;
  }
  if (action === 'sata-block-erase') {
    const w = second ? 'a second ATA sanitize' : 'ATA sanitize';
    return `This pass will run ${w} (block erase) via hdparm. The controller erases every block.`;
  }
  if (action === 'sata-crypto') {
    const w = second ? 'a second ATA sanitize' : 'ATA sanitize';
    return `This pass will run ${w} (crypto scramble) via hdparm. The controller destroys its media encryption key.`;
  }
  if (action === 'sata-secure-erase') {
    return 'This pass will run ATA security erase via hdparm. This sets a temporary password p, then erases. If it is interrupted, the drive may stay locked.';
  }
  return `This pass will run ${which} (block erase). The controller erases every block.`;
}

export async function toolsCatalog() {
  return clone({
    tools: [
      { id: 'shred', name: 'Shred (Random Overwrite)', desc: 'Overwrite entire drive with random data to obliterate prior bits.', applicable_to: ['all'] },
      { id: 'nvme_reset', name: 'NVMe Reset / Hardware Sanitize', desc: 'Issue hardware sanitize (block erase, crypto erase, or overwrite) to the NVMe controller.', applicable_to: ['nvme_with_reset'] },
      { id: 'ata_erase', name: 'ATA Firmware Erase', desc: 'Firmware-level sanitize or security erase via hdparm.', applicable_to: ['ssd', 'hdd'] },
      { id: 'zeros', name: 'Write Zeros (0x00)', desc: 'Overwrite the whole disk with 0x00 bytes.', applicable_to: ['all'] },
      { id: 'ones', name: 'Write Ones (0xFF)', desc: 'Overwrite the whole disk with 0xFF bytes.', applicable_to: ['all'] },
      { id: 'overwrite_x', name: 'Overwrite X Times', desc: 'Loop multiple overwrite passes with configurable patterns.', applicable_to: ['all'] },
      { id: 'chaff_create', name: 'Create Chaff', desc: 'Format a temporary filesystem and fill it with synthetic files. This step alone cannot establish erasure.', applicable_to: ['all'] },
      { id: 'chaff_delete', name: 'Delete Chaff', desc: 'Cleanly delete the generated chaff files and remove temporary filesystem.', applicable_to: ['all'] },
      { id: 'verify', name: 'Verify (Read-Back Sample)', desc: 'Sample blocks across the drive to confirm expected zero pattern.', applicable_to: ['all'] },
    ],
    presets: ['laptop_sale', 'paranoid_6pass', 'nist_800_88_purge', 'quick_wipe', 'chaff_conceal', 'custom'],
  });
}

export async function pipelinePresets(preset, devicePathsJson) {
  const paths = typeof devicePathsJson === 'string' ? JSON.parse(devicePathsJson || '[]') : (devicePathsJson || []);
  const targets = [];
  const globalBlockers = [];

  for (const path of paths) {
    const dev = devices.find((d) => d.path === path || d.kname === path);
    if (!dev) continue;

    const writeEst = Math.round(dev.size_bytes / 200e6) || 1;
    const steps = [];
    const notes = [];
    const diskType = dev.disk_type || (dev.is_nvme ? (dev.has_reset ? 'nvme_with_reset' : 'nvme_no_reset') : (dev.rotational ? 'hdd' : 'ssd'));

    const addStep = (kind, detail, est_s, act = null, options = {}, supported = true, unsupported_reason = null) => {
      steps.push({
        n: steps.length + 1,
        kind,
        detail,
        est_s,
        action: act,
        options,
        supported,
        unsupported_reason,
      });
    };

    if (preset === 'laptop_sale') {
      addStep('shred', 'Overwrite whole drive with random data to shred existing data.', writeEst);
      if (diskType === 'nvme_with_reset') {
        addStep('nvme_reset', 'This pass will run NVMe Sanitize (block erase). The controller erases every block.', null, 'block-erase');
        addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
        addStep('chaff_create', 'Format temporary filesystem and populate synthetic decoy files.', 60);
        addStep('chaff_delete', 'Cleanly delete chaff files and unmount temporary filesystem.', 15);
        addStep('zeros', 'Final overwrite with zeros.', writeEst);
        addStep('verify', 'Read a sample of blocks and check they match zeros.', Math.round(writeEst / 8));
      } else if (diskType === 'nvme_no_reset') {
        notes.push('NVMe Reset not supported on this controller (sanicap=0); using multi-pass overwrite.');
        addStep('ones', 'Overwrite whole disk with 0xFF pattern.', writeEst);
        addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
        addStep('chaff_create', 'Format temporary filesystem and populate synthetic decoy files.', 60);
        addStep('chaff_delete', 'Cleanly delete chaff files and unmount temporary filesystem.', 15);
        addStep('zeros', 'Final overwrite with zeros.', writeEst);
        addStep('verify', 'Read a sample of blocks and check they match zeros.', Math.round(writeEst / 8));
      } else if (diskType === 'hdd') {
        addStep('overwrite_x', 'Loop 3 overwrite passes (random, ones, zeros) for magnetic media.', writeEst * 3, null, { passes: 3, patterns: ['random', 'ones', 'zeros'] });
        addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
        addStep('chaff_create', 'Format temporary filesystem and populate synthetic decoy files.', 60);
        addStep('chaff_delete', 'Cleanly delete chaff files and unmount temporary filesystem.', 15);
        addStep('zeros', 'Final overwrite with zeros.', writeEst);
        addStep('verify', 'Read a sample of blocks and check they match zeros.', Math.round(writeEst / 8));
      } else {
        addStep('ones', 'Overwrite whole disk with 0xFF pattern.', writeEst);
        addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
        addStep('chaff_create', 'Format temporary filesystem and populate synthetic decoy files.', 60);
        addStep('chaff_delete', 'Cleanly delete chaff files and unmount temporary filesystem.', 15);
        addStep('zeros', 'Final overwrite with zeros.', writeEst);
        addStep('verify', 'Read a sample of blocks and check they match zeros.', Math.round(writeEst / 8));
      }
    } else if (preset === 'paranoid_6pass') {
      if (dev.is_nvme && dev.has_reset) {
        addStep('nvme_reset', 'This pass will run NVMe Sanitize (block erase).', null, 'block-erase');
      }
      addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
      addStep('ones', 'Overwrite whole disk with 0xFF.', writeEst);
      addStep('zeros', 'Overwrite whole disk with zeros.', writeEst);
      if (dev.is_nvme && dev.has_reset) {
        addStep('nvme_reset', 'This pass will run a second NVMe Sanitize (block erase).', null, 'block-erase');
      }
      addStep('zeros', 'Final overwrite with zeros.', writeEst);
      addStep('verify', 'Sampled verification of zeros.', Math.round(writeEst / 8));
    } else if (preset === 'nist_800_88_purge') {
      if (dev.is_nvme && dev.has_reset) {
        addStep('nvme_reset', 'This pass will run NVMe Sanitize.', null, 'block-erase');
      } else {
        addStep('shred', 'Overwrite with random pattern.', writeEst);
      }
      addStep('zeros', 'Overwrite with zeros.', writeEst);
      addStep('verify', 'Sampled verification.', Math.round(writeEst / 8));
    } else if (preset === 'quick_wipe') {
      if (dev.is_nvme && dev.has_reset) {
        addStep('nvme_reset', 'This pass will run NVMe Sanitize.', null, 'block-erase');
      } else {
        addStep('zeros', 'Overwrite with zeros.', writeEst);
        addStep('verify', 'Sampled verification of zeros.', Math.round(writeEst / 8));
      }
    } else if (preset === 'chaff_conceal') {
      addStep('zeros', 'Overwrite with zeros.', writeEst);
      addStep('chaff_create', 'Format temporary filesystem and populate synthetic decoy files.', 60);
      addStep('chaff_delete', 'Cleanly delete chaff files and unmount.', 15);
      addStep('zeros', 'Final overwrite with zeros.', writeEst);
      addStep('verify', 'Sampled verification.', Math.round(writeEst / 8));
    } else {
      addStep('zeros', 'Overwrite with zeros.', writeEst);
      addStep('verify', 'Sampled verification.', Math.round(writeEst / 8));
    }

    const devBlockers = [];
    if (dev.os_disk) {
      devBlockers.push('this disk hosts the running operating system');
      globalBlockers.push(`${dev.path}: hosts the running operating system`);
    }
    if (dev.mounted) {
      devBlockers.push('mounted partitions present');
    }
    if (dev.swap) {
      devBlockers.push('swap active on this disk');
    }

    targets.push({
      device: dev.path,
      serial: dev.serial,
      model: dev.model,
      size_bytes: dev.size_bytes,
      disk_type: diskType,
      steps,
      blockers: devBlockers,
      notes,
    });
  }

  return clone({
    preset,
    targets,
    blockers: globalBlockers,
    confirmation: { word: 'DESTROY', devices: targets.map((t) => t.device) },
  });
}

export async function pipelinePlan(config) {
  const cfg = typeof config === 'string' ? JSON.parse(config || '{}') : (config || {});
  const targetsIn = cfg.targets || [];
  const targetsOut = [];
  const globalBlockers = [];
  const unmountPlanned = Boolean(cfg.unmount);

  for (const tIn of targetsIn) {
    const dev = devices.find((d) => d.path === tIn.device || d.kname === tIn.device);
    if (!dev) continue;

    const tBlockers = [];
    if (dev.os_disk) {
      tBlockers.push('this disk hosts the running operating system');
      globalBlockers.push(`${dev.path}: hosts the running operating system`);
    }
    if (dev.mounted && !unmountPlanned) {
      tBlockers.push('mounted partitions present');
    }
    if (dev.swap) {
      tBlockers.push('swap active on this disk');
    }

    const steps = (tIn.steps || []).map((s, idx) => {
      let supported = true;
      let unsupported_reason = null;
      if (s.kind === 'nvme_reset' && (!dev.is_nvme || !dev.has_reset)) {
        supported = false;
        unsupported_reason = dev.is_nvme
          ? 'NVMe controller does not support hardware reset (sanicap=0)'
          : 'NVMe Reset is only supported on NVMe devices';
      }
      if (s.kind === 'ata_erase' && dev.is_nvme) {
        supported = false;
        unsupported_reason = 'ATA erase is only supported on SATA/IDE devices';
      }
      if (!supported && unsupported_reason) {
        tBlockers.push(`Step ${idx + 1} (${s.kind}) unsupported: ${unsupported_reason}`);
      }
      return {
        ...s,
        n: idx + 1,
        supported,
        unsupported_reason,
      };
    });

    targetsOut.push({
      device: dev.path,
      serial: dev.serial,
      model: dev.model,
      size_bytes: dev.size_bytes,
      disk_type: dev.disk_type,
      steps,
      blockers: tBlockers,
      notes: tIn.notes || [],
    });
  }

  return clone({
    preset: cfg.preset || 'custom',
    targets: targetsOut,
    blockers: globalBlockers,
    confirmation: { word: 'DESTROY', devices: targetsOut.map((t) => t.device) },
  });
}

export function wipePlan(config) {
  const cfg = typeof config === 'string' ? JSON.parse(config || '{}') : (config || {});
  const dev = devices.find((x) => x.path === cfg.device || x.kname === cfg.device);
  if (!dev) return { error: `no device ${cfg.device}` };
  const name = resolvePlanName(cfg);
  const action = sanitizeActionFor(dev, cfg.sanitize_action);
  const writeEst = Math.round(dev.size_bytes / 200e6);
  const passes = [];
  const notes = [];
  const add = (kind, detail, est_s, act) => {
    passes.push({ n: passes.length + 1, kind, detail, est_s, action: act || null });
  };
  const extra = SMART[dev.path] || {};
  if (extra.last_sanitize?.state === 'in-progress') {
    notes.push('A sanitize is already in progress. Wait for the controller to finish.');
  }
  if (!dev.is_nvme && extra.ata?.frozen) {
    notes.push('This drive is frozen. Firmware erase is refused. Power-cycle the drive. This app will not suspend the machine to thaw it. Overwrite passes still run.');
  }
  if (action) {
    add('sanitize', sanitizeDetail(action, false), null, action);
  } else if (dev.is_nvme) {
    notes.push('This controller reports no sanitize support. Overwrite passes only. Remapped cells may retain data.');
  } else if (!extra.ata?.frozen) {
    notes.push('This drive has no firmware erase. Overwrite passes only. Remapped cells may retain data.');
  }
  if (name === 'quick') {
    add('zeros', 'This pass will overwrite the whole disk with zeros.', writeEst);
  } else if (name === 'standard') {
    add('zeros', 'This pass will overwrite the whole disk with zeros.', writeEst);
    add('ones', 'This pass will overwrite the whole disk with 0xFF.', writeEst);
  } else {
    add('zeros', 'This pass will overwrite the whole disk with zeros.', writeEst);
    add('ones', 'This pass will overwrite the whole disk with 0xFF.', writeEst);
    add('zeros', 'This pass will overwrite the whole disk with zeros again.', writeEst);
    if (action) add('sanitize', sanitizeDetail(action, true), null, action);
    add('zeros', 'This pass will overwrite the whole disk with zeros. The drive is left zeroed.', writeEst);
  }
  if (cfg.verify) {
    add('verify', 'This pass will read a sample of blocks and check they match zeros.', 120);
  }
  const blockers = [];
  if (dev.os_disk) blockers.push('this disk hosts the running operating system');
  if (dev.mounted && !cfg.unmount) blockers.push('mounted partitions present');
  if (dev.swap) blockers.push('swap active on this disk');
  if (!dev.is_nvme && !BOOTSTRAP.app_settings.allow_non_nvme) {
    blockers.push('not an NVMe device (enable in settings to override)');
  }
  const firmware = dev.is_nvme ? !!dev.sanitize?.supported : !!(extra.ata && extra.ata.firmware_supported !== false && (extra.ata.sanitize_block || extra.ata.sanitize_crypto || extra.ata.security_erase));
  return { device: dev.path, model: dev.model, size_bytes: dev.size_bytes,
           passes, notes, blockers, sanitize_supported: firmware,
           confirmation: { word: 'DESTROY', device: dev.path } };
}

export async function wipeStart(config) {
  const cfg = typeof config === 'string' ? JSON.parse(config || '{}') : (config || {});
  if (state.busy) return { ok: false, error: 'busy' };

  // Multi-target pipeline
  if (cfg.targets && cfg.targets.length) {
    const plan = await pipelinePlan(clone(cfg));
    if (plan.error) return { ok: false, error: plan.error };
    if (plan.blockers.length) return { ok: false, error: plan.blockers.join('; ') };
    const targetDevs = plan.targets.map((t) => t.device);
    const confWord = (cfg.confirm_word || '').toUpperCase();
    const confDevs = cfg.confirm_devices || (cfg.confirm_device ? [cfg.confirm_device] : []);
    if (confWord !== 'DESTROY' || new Set(confDevs).size !== targetDevs.length || !targetDevs.every((d) => confDevs.includes(d))) {
      return { ok: false, error: 'confirmation mismatch' };
    }

    setState({ busy: true, kind: 'wipe', started: new Date().toISOString() });
    line('wipe.log', `${now()} [START] pipeline wipe of ${targetDevs.join(', ')} (${plan.targets.length} targets)`);

    let cancelled = false;
    mock.abortWipe = () => {
      cancelled = true;
      line('wipe.log', `${now()} [WARN] cancel requested: finishing at the next checkpoint`);
    };

    let globalPassNo = 1;
    const donePasses = [];
    const allPassesCount = plan.targets.reduce((acc, t) => acc + (t.steps?.length || 0), 0);

    for (let tIdx = 0; tIdx < plan.targets.length; tIdx++) {
      if (cancelled) break;
      const target = plan.targets[tIdx];
      line('wipe', JSON.stringify({
        event: 'target_start',
        target_index: tIdx + 1,
        targets_total: plan.targets.length,
        device: target.device,
      }));
      line('wipe.log', `${now()} TARGET ${tIdx + 1}/${plan.targets.length}: ${target.device}`);

      for (const step of (target.steps || [])) {
        if (cancelled) break;
        const passNum = globalPassNo++;
        line('wipe', JSON.stringify({
          event: 'pass_start',
          passno: passNum,
          kind: step.kind,
          detail: step.detail,
        }));
        line('wipe.log', `${now()} PASS ${passNum}/${allPassesCount} [${target.device}]: ${step.detail}`);

        const isSanitize = step.kind === 'nvme_reset' || step.kind === 'ata_erase' || step.kind === 'sanitize';
        const numTicks = isSanitize ? 8 : 12;
        for (let i = 1; i <= numTicks; i++) {
          if (cancelled) break;
          await sleep(isSanitize ? 50 : 30);
          line('wipe', JSON.stringify({
            event: isSanitize ? 'sanitize_progress' : 'pass_progress',
            passno: passNum,
            percent: Math.round((i / numTicks) * 100),
            bytes_done: Math.round((i / numTicks) * target.size_bytes),
            throughput_bps: 240e6,
          }));
        }
        if (!cancelled) {
          donePasses.push(passNum);
          line('wipe.log', `${now()} PASS ${passNum}/${allPassesCount} done`);
        }
      }

      if (!cancelled) {
        line('wipe', JSON.stringify({
          event: 'target_done',
          target_index: tIdx + 1,
          device: target.device,
        }));
        line('wipe.log', `${now()} TARGET ${tIdx + 1} COMPLETED: ${target.device}`);
      }
    }

    clearTimers();
    setState({ busy: false, kind: null, started: null });
    const summary = {
      ok: !cancelled,
      cancelled,
      devices: targetDevs,
      passes_total: allPassesCount,
      passes_done: cancelled ? 'partial' : allPassesCount,
      duration_s: 312,
    };
    line('wipe', JSON.stringify({
      event: 'done',
      ok: !cancelled,
      cancelled,
      passes_total: allPassesCount,
      passes_done: donePasses,
    }));
    line('wipe.log', `${now()} [DONE] ${cancelled ? 'cancelled' : 'pipeline wipe complete'}`);
    report('wipe.summary', summary);
    return { ok: true, error: null };
  }

  // Legacy single-device wipe
  const plan = wipePlan(clone(cfg));
  if (plan.error) return { ok: false, error: plan.error };
  if (plan.blockers.length) return { ok: false, error: plan.blockers.join('; ') };
  if (cfg.confirm_word !== 'DESTROY' || cfg.confirm_device !== cfg.device) {
    return { ok: false, error: 'confirmation mismatch' };
  }

  setState({ busy: true, kind: 'wipe', started: new Date().toISOString() });
  line('wipe.log', `${now()} [START] wipe of ${cfg.device} (${plan.passes.length} passes)`);

  let cancelled = false;
  mock.abortWipe = () => {
    cancelled = true;
    line('wipe.log', `${now()} [WARN] cancel requested: finishing at the next checkpoint`);
  };

  for (const p of plan.passes) {
    if (cancelled) break;
    line('wipe', JSON.stringify({ event: 'pass_start', pass: p.n, kind: p.kind }));
    line('wipe.log', `${now()} PASS ${p.n}/${plan.passes.length}: ${p.detail}`);
    const steps = p.kind === 'sanitize' ? 12 : 20;
    for (let i = 1; i <= steps; i++) {
      if (cancelled) break;
      await sleep(p.kind === 'sanitize' ? 90 : 45);
      line('wipe', JSON.stringify({
        event: p.kind === 'sanitize' ? 'sanitize_progress' : 'pass_progress',
        passno: p.n, pct: Math.round((i / steps) * 100),
        bytes_done: Math.round((i / steps) * plan.size_bytes),
        throughput_bps: 212e6,
      }));
    }
    if (cancelled) break;
    line('wipe.log', `${now()} PASS ${p.n}/${plan.passes.length} done`);
  }

  clearTimers();
  setState({ busy: false, kind: null, started: null });
  const summary = { ok: !cancelled, cancelled, device: cfg.device,
                    passes_total: plan.passes.length,
                    passes_done: cancelled ? 'partial' : plan.passes.length,
                    duration_s: 4188 };
  line('wipe.log', `${now()} [DONE] ${cancelled ? 'cancelled' : 'wipe complete'}`);
  report('wipe.summary', summary);
  return { ok: true, error: null };
}

export async function wipeAbort() {
  if (state.kind !== 'wipe') return { ok: false, error: 'not running' };
  if (mock.abortWipe) mock.abortWipe();
  return { ok: true, error: null };
}

// -- chaff ---------------------------------------------------------------------

function mockSize(input) {
  const units = { B: 1, KB: 1e3, MB: 1e6, GB: 1e9, TB: 1e12,
                  KIB: 1024, MIB: 1024 ** 2, GIB: 1024 ** 3, TIB: 1024 ** 4 };
  const match = String(input).trim().match(/^(\d+(?:\.\d+)?)\s*([a-z]+)?$/i);
  return match ? Math.floor(Number(match[1]) * units[(match[2] || 'B').toUpperCase()]) : NaN;
}

export function chaffPreflight(config) {
  const cfg = typeof config === 'string' ? JSON.parse(config || '{}') : (config || {});
  const target = cfg.target || {};
  const free = 35560353792;
  const reserve = mockSize(target.reserve);
  const available = free - reserve;
  const requested = target.mode === 'fill_until_reserve' ? available :
    target.mode === 'percent_free' ? Math.floor(available * Number(target.percent) / 100) :
    mockSize(target.amount);
  if (!target.path || !Number.isFinite(available) || !(requested > 0 && requested <= available)) {
    return { ok: false, error: 'Check the target directory, amount and reserve.' };
  }
  return {
    ok: true, target_path: target.path, requested_bytes: requested,
    free_bytes: free, projected_remaining_bytes: available - requested,
    estimated_file_count: Math.ceil(requested / 131072),
    formats: Object.keys(cfg.file_types || { txt: true, csv: true }), warnings: [],
  };
}

export async function chaffStart(config) {
  const cfg = typeof config === 'string' ? JSON.parse(config || '{}') : (config || {});
  if (state.busy) return { ok: false, error: 'busy' };
  const preview = chaffPreflight(cfg);
  if (!preview.ok) return preview;
  setState({ busy: true, kind: 'chaff', started: new Date().toISOString() });

  let cancelled = false;
  mock.abortChaff = () => { cancelled = true; };

  const totalBytes = preview.requested_bytes;
  let done = 0, files = 0;
  line('chaff.log', `${now()} [START] run seed=${cfg.seed || 0} profile=${cfg.profile || 'realistic-desktop'}`);
  while (done < totalBytes && !cancelled) {
    await sleep(120);
    const chunk = Math.ceil(totalBytes / 60);
    done = Math.min(totalBytes, done + chunk);
    files += 3;
    line('chaff', JSON.stringify({
      event: 'progress', bytes_written: done, target_bytes: totalBytes,
      files, current_file: `Documents/${files} Quarterly Summary.txt`,
      free_bytes: 35560353792 - done, throughput_bps: 268e6,
    }));
  }
  setState({ busy: false, kind: null, started: null });
  const summary = { ok: !cancelled, cancelled, status: cancelled ? 'cancelled' : 'completed',
                    run_root: `${preview.target_path}/Chaff_Run_20260908_101010_beef`,
                    files_created: files, bytes_written: done, seed: cfg.seed ?? 0,
                    manifest_path: `${preview.target_path}/Chaff_Run_20260908_101010_beef/.chaff-manifest.json` };
  line('chaff.log', `${now()} [DONE] ${files} files, ${(done / 1024 ** 2).toFixed(1)} MiB`);
  report('chaff.summary', summary);
  return { ok: true, error: null };
}

export async function chaffCancel() {
  if (state.kind !== 'chaff') return { ok: false, error: 'not running' };
  if (mock.abortChaff) mock.abortChaff();
  return { ok: true, error: null };
}
export async function chaffPause() { line('chaff.log', `${now()} [INFO] pause requested`); return { ok: true, error: null }; }
export async function chaffResume() { line('chaff.log', `${now()} [INFO] resume`); return { ok: true, error: null }; }

// -- runs / verify / cleanup -------------------------------------------------

export async function runsList() {
  return clone(runs);
}

export async function runInspect(path) {
  const r = runs.find((x) => x.root === path) || runs[0];
  return clone({ ...r, largest: [
    { path: 'Projects/Meridian/data/payload-004.dat', size_bytes: 4294967296 },
    { path: 'Departments/Finance/2024 model.xlsx', size_bytes: 18874368 },
  ] });
}

export async function verifyStart(path) {
  line('chaff.log', `${now()} [STAGE] verifying ${path}`);
  await sleep(900);
  report('verify', { run_root: path, mode: 'full',
                     counts: { INTACT: 1284, MISSING: 0, SIZE_MISMATCH: 0,
                               HASH_MISMATCH: 0, UNREADABLE: 0 },
                     ok: true, duration_s: 2344.2 });
  return { ok: true, error: null };
}

export async function runCleanup(path, action) {
  runs = runs.filter((r) => r.root !== path);
  report('cleanup', { run_root: path, action, ok: true });
  return { ok: true, error: null };
}

// -- logs ------------------------------------------------------------------------

export async function logsList() { return clone(LOGS); }

export async function logRead(path) {
  return { path, text: `${now()} [INFO] log fixture for ${path}\n`.repeat(40) };
}

let tailTimer = null;
export async function tailStart(path) {
  tailStop();
  tailTimer = setInterval(() => {
    line('tail', `${now()} [INFO] tailing ${path}`);
  }, 2000);
}
export async function tailStop() {
  if (tailTimer) { clearInterval(tailTimer); tailTimer = null; }
}

// -- settings ----------------------------------------------------------------------

export async function settingsGet() {
  return { specs: { device: clone(SPEC_DEVICE) },
           values: { device: { allow_non_nvme: 'false' } } };
}

export async function settingsSave(values) {
  const device = (values && values.device) || values || {};
  if (device.allow_non_nvme != null) {
    const on = device.allow_non_nvme === true || device.allow_non_nvme === 'true';
    BOOTSTRAP.app_settings.allow_non_nvme = on;
  }
  return { ok: true, errors: [] };
}

// -- misc --------------------------------------------------------------------------

export async function pickDirectory() { return '/srv/chaff'; }
export async function openPath() {}
export async function revealFile() {}
export async function viewReady() {}

// hook surface the simulators use for aborts
const mock = { abortWipe: null, abortChaff: null };
