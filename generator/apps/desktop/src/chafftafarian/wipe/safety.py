"""safety.py: the refusal layer. Nothing here is a convenience.

`check_device` produces a verdict the GUI renders BEFORE any confirmation
and the root worker re-runs before EVERY pass. Hard refusals (os_disk,
swap) have no override anywhere in the app; soft refusals (mounted, non-
NVMe) are explicitly waived by user choices that ride the wipe config.

Fixes the gaps inherited from secure_wipe.sh: it never checked whether the
target hosted the running OS, umounted silently with `|| true`, and never
re-checked mountedness before later passes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .inventory import DeviceInfo
from .nvme import id_ctrl_command, parse_sanitize_log, sanitize_log_command, single_namespace
from .tools import ToolResult, ToolRunner

# Overridable in unit tests so fake ToolRunners do not depend on host swaps.
PROC_SWAPS = Path("/proc/swaps")

# A device hosting any of these mountpoints is the running OS and is never
# wipeable. /usr, /boot, /etc can be separate partitions on the same disk.
_CRITICAL_MOUNTS = ("/", "/usr", "/boot", "/boot/efi", "/etc", "/var")


@dataclass
class SafetyVerdict:
    ok: bool
    hard_blockers: list[str] = field(default_factory=list)  # never overridable
    soft_blockers: list[str] = field(default_factory=list)  # waived by config
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "hard_blockers": self.hard_blockers,
            "soft_blockers": self.soft_blockers,
            "notes": self.notes,
        }


def parent_disk_of(device_or_part: str) -> str:
    """Best-effort whole-disk kname of a partition or disk path.
    /dev/nvme0n1p2 -> nvme0n1; /dev/sda3 -> sda; /dev/vda -> vda."""
    name = device_or_part.removeprefix("/dev/")
    if name.startswith("nvme"):
        # nvme0n1p2 -> nvme0n1 (only strip a trailing p<digits>)
        idx = name.rfind("p")
        if idx > 0 and name[idx + 1 :].isdigit():
            return name[:idx]
        return name
    if name.startswith(("mmcblk", "md", "loop")):
        base, sep, part = name.rpartition("p")
        return base if sep and part.isdigit() else name
    stripped = name.rstrip("0123456789")
    return stripped if stripped else name


def _source_disks(runner: ToolRunner, source: str) -> set[str]:
    """Resolve actual backing disks. Guesses based on an alias are unsafe."""
    source = source.split("[", 1)[0]
    if not source.startswith("/dev/"):
        return set()
    result = runner.run(["lsblk", "-s", "-n", "-l", "-o", "KNAME,TYPE", source], timeout=10)
    if not result.ok:
        return set()
    disks: set[str] = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) != 2 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", fields[0]):
            return set()
        if fields[1] == "disk":
            disks.add(fields[0])
        elif fields[1] not in ("part", "crypt", "lvm", "mpath", "dm", "md") and not fields[
            1
        ].startswith("raid"):
            return set()
    return disks


def system_disks(runner: ToolRunner) -> tuple[set[str], bool]:
    """Return known system identities and whether the probe was conclusive."""
    knames: set[str] = set()
    verified = True
    for mp in _CRITICAL_MOUNTS:
        result = runner.run(["findmnt", "-n", "-o", "SOURCE", mp], timeout=10)
        sources = result.stdout.strip().splitlines()
        if mp == "/" and (not result.ok or not sources):
            verified = False
        for source in sources:
            if not result.ok or not source.startswith("/dev/"):
                verified = False
                continue
            parents = _source_disks(runner, source)
            verified &= bool(parents)
            knames.update(parents)
    try:
        with open(PROC_SWAPS, encoding="utf-8", errors="replace") as fh:
            swaps = fh.read()
    except OSError:
        return knames, False
    records = swaps.splitlines()
    if not records or records[0].split()[:2] != ["Filename", "Type"]:
        return knames, False
    for line in records[1:]:
        fields = line.split()
        if len(fields) != 5:
            return knames, False
        source, kind = fields[:2]
        if kind == "file":
            if not source.startswith("/") or "\\" in source:
                return knames, False
            result = runner.run(["findmnt", "-n", "-o", "SOURCE", "-T", source], timeout=10)
            if not result.ok or len(result.stdout.strip().splitlines()) != 1:
                return knames, False
            source = result.stdout.strip()
        elif kind != "partition":
            return knames, False
        parents = _source_disks(runner, source)
        if not parents and kind == "partition" and source.startswith("/dev/zram"):
            knames.add(source.removeprefix("/dev/"))
            continue
        verified &= bool(parents)
        knames.update(parents)
    return knames, verified


def _permission_denied(result: ToolResult) -> bool:
    blob = f"{result.stderr}\n{result.stdout}".lower()
    return "permission denied" in blob


def os_disk_knames(runner: ToolRunner) -> set[str]:
    return system_disks(runner)[0]


def system_blockers(dev: DeviceInfo, runner: ToolRunner) -> list[str]:
    protected, verified = system_disks(runner)
    blockers = []
    if not verified:
        blockers.append("System disk or swap identity is unknown. Rescan before continuing.")
    if (
        dev.os_disk
        or dev.kname in protected
        or set(dev.mountpoints()).intersection(_CRITICAL_MOUNTS)
    ):
        blockers.append(f"{dev.path} hosts the running operating system: never wipeable")
    if not dev.mounts_verified:
        blockers.append("Mount information is incomplete. Rescan before continuing.")
    if dev.ambiguous_scope:
        blockers.append("Multiple paths share this drive identity or controller. Scope is unsafe.")
    if dev.is_nvme:
        controller = dev.kname.rpartition("n")[0]
        if any(name.startswith(controller + "n") for name in protected):
            blockers.append("This controller also hosts a system device.")
        identify = runner.run(id_ctrl_command(dev.path), timeout=15)
        log = runner.run(sanitize_log_command(dev.path), timeout=15)
        if _permission_denied(identify) or _permission_denied(log):
            blockers.append(
                "Root privileges are required to inspect NVMe controller capabilities and status."
            )
        else:
            if (
                not re.fullmatch(r"nvme[0-9]+n1", dev.kname)
                or not identify.ok
                or not single_namespace(identify.stdout)
            ):
                blockers.append("A single, unshared NVMe namespace could not be verified.")
            state = parse_sanitize_log(log.stdout if log.ok else "").state
            if state == "in-progress":
                blockers.append(
                    "A sanitize is already in progress. Wait for the controller to finish."
                )
            elif state not in ("success", "never"):
                blockers.append("Controller status is unknown or failed. No action is allowed.")
    if dev.size_bytes <= 0:
        blockers.append(f"{dev.path} reports no usable capacity.")
    if not isinstance(dev.serial, str) or not dev.serial.strip():
        blockers.append(f"{dev.path} has no verifiable hardware serial.")
    return blockers


def matches_identity(dev: DeviceInfo, expected: dict) -> bool:
    return (
        dev.path == expected.get("device")
        and type(expected.get("size_bytes")) is int
        and dev.size_bytes == expected.get("size_bytes")
        and dev.size_bytes > 0
        and isinstance(dev.serial, str)
        and bool(dev.serial.strip())
        and dev.serial == expected.get("serial")
        and dev.model == expected.get("model")
    )


def check_device(
    dev: DeviceInfo,
    runner: ToolRunner,
    *,
    allow_non_nvme: bool = False,
    unmount_planned: bool = False,
) -> SafetyVerdict:
    """Verdict for wiping `dev`. `allow_non_nvme` mirrors the app setting
    (off by default; exists for SATA/USB/loop). `unmount_planned` waives the
    mounted-refusal: the worker will unmount, logged, and re-check."""
    verdict = SafetyVerdict(ok=True)

    if not dev.is_disk:
        verdict.hard_blockers.append(f"{dev.path} is a {dev.type}, not a whole disk")
    verdict.hard_blockers.extend(system_blockers(dev, runner))
    if dev.swap:
        verdict.hard_blockers.append(
            f"{dev.path} has active swap: swapoff it (or its parent) first"
        )

    if dev.mounted and not unmount_planned:
        mounts = ", ".join(dev.mountpoints()) or "unknown mountpoints"
        verdict.soft_blockers.append(f"mounted: {mounts}: unmount first, or let the worker do it")
    if not dev.is_nvme and not allow_non_nvme:
        verdict.soft_blockers.append(
            "not an NVMe device: enable non-NVMe devices in settings (testing path) to waive"
        )

    verdict.ok = not verdict.hard_blockers and not verdict.soft_blockers
    return verdict


def recheck_before_pass(dev: DeviceInfo, runner: ToolRunner, allow_non_nvme: bool) -> SafetyVerdict:
    """The between-passes gate: mountedness is a hard refusal here because
    the unmount already happened: anything mounted appeared since."""
    verdict = SafetyVerdict(ok=True)
    if not dev.is_disk:
        verdict.hard_blockers.append(f"{dev.path} is not a whole disk")
    verdict.hard_blockers.extend(system_blockers(dev, runner))
    if dev.mounted:
        verdict.hard_blockers.append(
            f"{dev.path} has mounts that appeared mid-wipe: {', '.join(dev.mountpoints())}"
        )
    if dev.swap:
        verdict.hard_blockers.append(f"{dev.path} has active swap")
    if not dev.is_nvme and not allow_non_nvme:
        verdict.hard_blockers.append(f"{dev.path} is not NVMe")
    verdict.ok = not verdict.hard_blockers
    return verdict
