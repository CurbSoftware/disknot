// Both Qt and the offline preview use the same non-destructive scan contract.
// Accept a legacy list so older bridges still display their device inventory.
export async function readDevices(api) {
  try {
    const response = await api.deviceList();
    const scan = typeof response === 'string' ? JSON.parse(response) : response;
    const devices = Array.isArray(scan) ? scan : scan?.devices;
    if (scan?.error) return { devices: [], error: String(scan.error) };
    if (!Array.isArray(devices) || !devices.length) {
      return { devices: [], error: 'Disk scan returned nothing.' };
    }
    if (devices.some((d) => !d?.path || !d.kname)
        || new Set(devices.map((d) => d.path)).size !== devices.length) {
      return { devices: [], error: 'Ambiguous drive list. Rescan before continuing.' };
    }
    return { devices, error: null };
  } catch {
    return { devices: [], error: 'Disk scan failed. Check permissions and rescan.' };
  }
}

export function protectedReason(d) {
  if (!d || d.system_verified === false) return 'System drive unverified';
  if (d.os_disk) return 'OS disk';
  if (d.mounts_verified === false) return 'Mount information incomplete';
  if (d.ambiguous_scope) return 'Shared drive or controller';
  if (d.swap) return 'Active swap';
  if (!Number.isSafeInteger(d.size_bytes) || d.size_bytes <= 0) return 'Unknown capacity';
  if (!d.serial?.trim()) return 'Unknown serial';
  return '';
}

export function sameDrive(d, target) {
  return !protectedReason(d) && (target.device ?? target.path) === d.path
    && d.serial === target.serial && d.model === target.model
    && d.size_bytes === target.size_bytes;
}

export function planBlockers(plan, selected, inventory) {
  if (plan?.error) return [String(plan.error)];
  if (!plan || !Array.isArray(plan.targets) || !plan.targets.length) return ['Select a drive to review its steps.'];
  if (plan.targets.length !== selected.length || new Set(selected).size !== selected.length) {
    return ['The selected drives changed. Rescan before continuing.'];
  }
  const specific = new Set(plan.targets.flatMap((t) => t.blockers || []));
  const blockers = new Set((plan.blockers || []).filter((message) => !specific.has(message)));
  for (const [index, target] of plan.targets.entries()) {
    const drive = inventory.find((d) => d.path === selected[index]);
    if (!sameDrive(drive, target)) blockers.add('Drive identity changed. Rescan before continuing.');
    for (const message of target.blockers || []) blockers.add(target.device + ' · ' + message);
    if (!target.steps?.length) blockers.add('Every drive needs a reviewed step.');
    for (const step of target.steps || []) {
      if (!step.kind || step.supported !== true) blockers.add(step.unsupported_reason || 'Unsupported step.');
    }
  }
  return [...blockers];
}
