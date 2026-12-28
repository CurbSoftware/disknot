"""probe.py: headless, Qt-free read-only hardware probe run as root via pkexec.

Collects per-device NVMe identify/sanitize-log, SMART, and ATA identify tool
results as JSON on stdout so an unprivileged GUI (AppImage or Flatpak) can
display accurate capabilities without running the GUI itself as root.
The wipe worker never trusts or reads this output; it always probes live.
"""

from __future__ import annotations

import json
import os

from .ata import identify_command
from .inventory import scan_devices
from .nvme import id_ctrl_command, sanitize_log_command
from .tools import SubprocessToolRunner, ToolResult, ToolRunner


def _pack(result: ToolResult) -> dict[str, object]:
    return {"rc": result.rc, "stdout": result.stdout, "stderr": result.stderr}


def probe_devices(runner: ToolRunner) -> dict[str, object]:
    """Run read-only probes for every whole disk returned by lsblk."""
    scan = scan_devices(runner)
    if scan.error:
        return {"ok": False, "error": scan.error, "devices": {}}

    devices: dict[str, dict[str, object]] = {}
    for dev in scan.devices:
        entry: dict[str, object] = {
            "serial": dev.serial,
            "size_bytes": dev.size_bytes,
            "id_ctrl": None,
            "sanitize_log": None,
            "smartctl": _pack(
                runner.run(["smartctl", "-j", "-H", "-A", "-i", dev.path], timeout=20)
            ),
            "hdparm": None,
        }
        if dev.is_nvme:
            entry["id_ctrl"] = _pack(runner.run(id_ctrl_command(dev.path), timeout=15))
            entry["sanitize_log"] = _pack(runner.run(sanitize_log_command(dev.path), timeout=15))
        else:
            entry["hdparm"] = _pack(runner.run(identify_command(dev.path), timeout=15))
        devices[dev.path] = entry
    return {"ok": True, "error": None, "devices": devices}


def main() -> int:
    if os.getuid() != 0:
        print(json.dumps({"ok": False, "error": "not running as root"}))
        return 1
    payload = probe_devices(SubprocessToolRunner())
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload.get("ok") else 1
