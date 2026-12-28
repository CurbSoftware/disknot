"""inventory.py: enumerate block devices via lsblk (JSON, byte sizes),
enriched with nvme-cli detail when available.

lsblk -Jb -o NAME,SIZE,TYPE,KNAME,MODEL,SERIAL,TRAN,MOUNTPOINTS,FSTYPE
is parsed defensively: every field may be null, and mountpoints is a list
that mixes nulls, paths, "[SWAP]", and (on newer util-linux) nested
subvolume lists. JSON tree output already carries "children"; do not ask
for a CHILDREN column (lsblk rejects it and returns no devices).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from .nvme import nvme_list_command, parse_nvme_list_json, result_or_none
from .tools import ToolRunner


@dataclass
class Partition:
    name: str
    size_bytes: int
    mountpoints: list[str] = field(default_factory=list)
    fstype: str | None = None


@dataclass
class DeviceInfo:
    kname: str  # kernel name, e.g. "nvme0n1" (no /dev prefix)
    path: str  # "/dev/nvme0n1"
    type: str  # lsblk TYPE: disk | part | rom | loop | ...
    size_bytes: int
    model: str | None = None
    serial: str | None = None
    transport: str | None = None  # nvme | sata | usb | null
    partitions: list[Partition] = field(default_factory=list)
    whole_disk_mountpoints: list[str] = field(default_factory=list)
    # filled by safety/os detection or nvme enrichment
    os_disk: bool = False
    swap: bool = False
    sanitize_caps: dict | None = None  # from id-ctrl when probed
    rotational: bool = False
    has_reset: bool = False
    ambiguous_scope: bool = False
    mounts_verified: bool = True
    disk_type: str = "ssd"  # nvme_with_reset | nvme_no_reset | ssd | hdd | usb

    @property
    def is_nvme(self) -> bool:
        return self.kname.startswith("nvme")

    @property
    def is_disk(self) -> bool:
        return self.type == "disk"

    @property
    def mounted(self) -> bool:
        return bool(self.mountpoints())

    def mountpoints(self) -> list[str]:
        """Real mount points only: "[SWAP]" is reported via the swap flag.
        Covers a filesystem on the whole disk and mounts on any nested
        child (LUKS, LVM, md)."""
        out = [mp for mp in self.whole_disk_mountpoints if mp != "[SWAP]"]
        for p in self.partitions:
            out.extend(mp for mp in p.mountpoints if mp != "[SWAP]")
        return out

    def compute_disk_type(self) -> str:
        if self.is_nvme:
            return "nvme_with_reset" if self.has_reset else "nvme_no_reset"
        if self.transport == "usb":
            return "usb"
        if self.rotational:
            return "hdd"
        return "ssd"


_LSBLK_ARGS = [
    "lsblk",
    "-Jb",
    "-o",
    "NAME,SIZE,TYPE,KNAME,MODEL,SERIAL,TRAN,ROTA,MOUNTPOINTS,FSTYPE",
]


def _flat_mountpoints(raw: object) -> list[str]:
    """mountpoints entries may be null, a path string, "[SWAP]", or a list
    of paths (btrfs subvolumes on util-linux >= 2.37)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        out = []
        for item in raw:
            out.extend(_flat_mountpoints(item))
        return out
    return []


def _mount_evidence(values: object) -> bool:
    """Null list entries mean unmounted. A missing column proves nothing."""
    if not isinstance(values, list) or not values:
        return False
    for value in values:
        if value is None or value == "[SWAP]":
            continue
        if isinstance(value, list) and _mount_evidence(value):
            continue
        if not isinstance(value, str) or not value.startswith("/"):
            return False
    return True


def _parse_device(node: dict) -> DeviceInfo | None:
    if not isinstance(node, dict):
        return None
    kname = str(node.get("kname") or node.get("name") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", kname) or node.get("type") != "disk":
        return None
    size = node.get("size")
    rota_raw = node.get("rota")
    rotational = bool(rota_raw in (True, 1, "1"))
    dev = DeviceInfo(
        kname=kname,
        path=f"/dev/{kname}",
        type=str(node.get("type")),
        size_bytes=size if type(size) is int and size > 0 else 0,
        model=node.get("model"),
        serial=node.get("serial"),
        transport=node.get("tran"),
        rotational=rotational,
    )
    dev.disk_type = dev.compute_disk_type()

    whole = _flat_mountpoints(node.get("mountpoints"))
    dev.whole_disk_mountpoints = [mp for mp in whole if mp != "[SWAP]"]
    if "[SWAP]" in whole:
        dev.swap = True

    def walk(parent: dict) -> None:
        if not _mount_evidence(parent.get("mountpoints")):
            dev.mounts_verified = False
        children = parent.get("children", [])
        if not isinstance(children, list):
            dev.mounts_verified = False
            return
        for child in children:
            if not isinstance(child, dict):
                dev.mounts_verified = False
                continue
            csize = child.get("size")
            dev.partitions.append(
                Partition(
                    name=str(child.get("name") or ""),
                    size_bytes=csize if type(csize) is int and csize > 0 else 0,
                    mountpoints=_flat_mountpoints(child.get("mountpoints")),
                    fstype=child.get("fstype"),
                )
            )
            if "[SWAP]" in dev.partitions[-1].mountpoints:
                dev.swap = True
            walk(child)

    walk(node)
    return dev


@dataclass
class DeviceScan:
    devices: list[DeviceInfo]
    error: str | None = None


def scan_devices(runner: ToolRunner, *, dev_dir: str = "/dev") -> DeviceScan:
    """Retain probe failures for the drive picker without inventing an empty inventory."""
    result = runner.run(_LSBLK_ARGS, timeout=15)
    if not result.ok:
        return DeviceScan([], result.stderr.strip() or f"lsblk exited {result.rc}")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return DeviceScan([], "lsblk did not return JSON.")
    nodes = data.get("blockdevices") if isinstance(data, dict) else None
    if not isinstance(nodes, list):
        return DeviceScan([], "lsblk JSON had no blockdevices list.")
    devices: list[DeviceInfo] = []
    seen: set[str] = set()
    for node in nodes:
        dev = _parse_device(node)
        if dev is None or dev.kname.startswith(("zram", "ram", "sr")):
            continue
        if dev.kname in seen:
            return DeviceScan([], "Ambiguous drive inventory. Rescan before continuing.")
        seen.add(dev.kname)
        dev.path = f"{dev_dir}/{dev.kname}"
        devices.append(dev)
    # A visible sibling (or duplicate serial under another controller)
    # defeats the assumption that the reviewed path names a unique device.
    for dev in devices:
        prefix = dev.kname.rpartition("n")[0]
        dev.ambiguous_scope = any(
            sibling is not dev
            and (
                (dev.serial and dev.serial == sibling.serial)
                or (dev.is_nvme and sibling.kname.startswith(prefix + "n"))
            )
            for sibling in devices
        )
    return DeviceScan(devices, None if devices else "lsblk reported no whole disks.")


def list_devices(runner: ToolRunner, *, dev_dir: str = "/dev") -> list[DeviceInfo]:
    """Worker callers require a positive match and must refuse an empty scan."""
    return scan_devices(runner, dev_dir=dev_dir).devices


def enrich_with_nvme(devices: list[DeviceInfo], runner: ToolRunner) -> list[DeviceInfo]:
    """Attach model/serial from `nvme list -o json` when nvme-cli is present,
    and probe NVMe controller reset/sanitize capabilities.
    Model strings from nvme-cli are richer than sysfs; lsblk stays the
    source of truth for geometry."""
    raw = result_or_none(runner.run(nvme_list_command(), timeout=15))
    if raw:
        by_path = {d["DevicePath"]: d for d in parse_nvme_list_json(raw) if d.get("DevicePath")}
        for dev in devices:
            entry = by_path.get(dev.path) or by_path.get(f"/dev/{dev.kname}")
            if entry:
                dev.model = dev.model or entry.get("ModelNumber")
                dev.serial = dev.serial or entry.get("SerialNumber")

    for dev in devices:
        if dev.is_nvme:
            id_raw = result_or_none(runner.run(["nvme", "id-ctrl", dev.path], timeout=15))
            if id_raw:
                from .nvme import has_nvme_reset_support, parse_sanicap_from_id_ctrl

                caps = parse_sanicap_from_id_ctrl(id_raw)
                dev.sanitize_caps = {
                    "supported": caps.supported,
                    "block_erase": caps.block_erase,
                    "crypto_erase": caps.crypto_erase,
                    "overwrite": caps.overwrite,
                }
                dev.has_reset = has_nvme_reset_support(id_raw)
        dev.disk_type = dev.compute_disk_type()
    return devices
