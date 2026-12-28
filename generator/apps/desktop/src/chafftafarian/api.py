"""api.py: the QWebChannel bridge object.

Exactly one ``Api(QObject)`` is registered as "api" on the channel. Slots are
QString in / QString out, payloads JSON: the frozen contract is BRIDGE.md.
Slots run on the GUI thread; worker threads only ever emit signals.

Chafftafarian has no external engine process to drive: the vendored chaff
core runs in-process on a QThread (chaff_adapter), and device operations run
in a root worker spawned via pkexec (worker_spawn). This file is the single
surface both of those talk to.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QWidget

from chaff_generator.cleanup.manager import CleanupManager
from chaff_generator.core.engine import GenerationReview
from chaff_generator.core.errors import ChaffError
from chaff_generator.core.models import CompletionAction, GenerationConfig, dict_to_config
from chaff_generator.manifest.reader import discover_runs, read_manifest
from chaff_generator.manifest.verifier import (
    VerificationMode,
    verify_run,
)

from . import __version__, config
from .chaff_adapter import ChaffWorker, preflight_sync
from .tail import FileTail
from .wipe import inventory, safety
from .wipe import plan as wipe_plan_mod
from .wipe.ata import probe_ata
from .wipe.nvme import parse_sanitize_log, result_or_none
from .wipe.smart import probe_smart
from .wipe.tools import SubprocessToolRunner, ToolResult, ToolRunner, in_flatpak
from .worker_spawn import WipeWorkerProc, probe_argv, relaunch_argv

# The screenshot-harness views; the frontend routes #/<view> to these.
VIEWS = ("drives", "sanitize", "chaff", "runs", "settings", "dispatch")

# External tools the app shells out to (directly or via the root worker).
TOOLS = ("nvme", "pkexec", "lsblk", "findmnt", "smartctl", "hdparm", "wipefs", "blockdev")


def _dumps(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


class _ProbedRunner:
    """Fallback wrapper for read-only GUI inspection after privileged probe.

    lsblk and findmnt always run live. Cached root probe entries are used only
    when the unprivileged live call is refused with permission denied AND the
    live device path, serial, and byte size still match the probed snapshot.
    The root wipe worker never uses this wrapper.
    """

    def __init__(
        self,
        base: ToolRunner,
        probe_data: dict[str, dict] | None,
        live_identities: dict[str, tuple[str | None, int]] | None = None,
    ) -> None:
        self._base = base
        self._probe = probe_data or {}
        self._live = live_identities or {}

    def _lookup_key(self, argv: list[str]) -> tuple[str, str] | None:
        if len(argv) >= 3 and argv[:2] == ["nvme", "id-ctrl"]:
            return argv[2], "id_ctrl"
        if len(argv) >= 3 and argv[:2] == ["nvme", "sanitize-log"]:
            return argv[2], "sanitize_log"
        if len(argv) >= 2 and argv[0] == "smartctl":
            return argv[-1], "smartctl"
        if len(argv) >= 3 and argv[:2] == ["hdparm", "-I"]:
            return argv[2], "hdparm"
        return None

    def run(self, argv: list[str], timeout: float | None = None) -> ToolResult:
        result = self._base.run(argv, timeout=timeout)
        if result.ok or not self._probe:
            return result
        blob = f"{result.stderr}\n{result.stdout}".lower()
        if "permission denied" not in blob:
            return result
        match = self._lookup_key(argv)
        if match is None:
            return result
        path, field = match
        entry = self._probe.get(path)
        live_id = self._live.get(path)
        if not isinstance(entry, dict) or live_id is None:
            return result
        if (entry.get("serial"), entry.get("size_bytes")) != live_id:
            return result
        packed = entry.get(field)
        if not isinstance(packed, dict):
            return result
        return ToolResult(
            rc=int(packed.get("rc", 1)),
            stdout=str(packed.get("stdout", "")),
            stderr=str(packed.get("stderr", "")),
        )


class Api(QObject):
    # Qt -> JS
    lineReady = Signal(str, str)
    reportReady = Signal(str, str)
    stateChanged = Signal(str)
    # internal: the screenshot harness waits on this
    viewRendered = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._app_settings: dict = config.load_app_settings()
        self._chaff_thread: QThread | None = None
        self._chaff_worker: ChaffWorker | None = None
        self._chaff_preview: tuple[GenerationConfig, GenerationReview] | None = None
        self._verify_busy = False
        self._wipe_proc: WipeWorkerProc | None = None
        self._runner = SubprocessToolRunner()
        self._privileged_probe: dict[str, dict] | None = None
        self._tail: FileTail | None = None
        self._wipe_log: Path | None = None
        self._wipe_result: dict | None = None

    # ---------------------------------------------------------- util / core

    def _guard(
        self,
        fn: Callable[..., Any],
        *args: object,
        fallback: str = '{"ok": false, "error": "internal error"}',
    ) -> Any:
        """Never let a slot raise into JS; log to stderr instead."""
        try:
            return fn(*args)
        except Exception:
            traceback.print_exc()
            return fallback

    def _reload_settings(self) -> None:
        self._app_settings = config.load_app_settings()

    def _tools(self) -> dict[str, str | None]:
        if in_flatpak():
            found: dict[str, str | None] = {name: None for name in TOOLS}
            script = "; ".join(
                f'printf "%s=%s\\n" {name} "$(command -v {name} 2>/dev/null || true)"'
                for name in TOOLS
            )
            res = self._runner.run(["flatpak-spawn", "--host", "sh", "-c", script], timeout=10)
            if res.ok:
                for line in res.stdout.splitlines():
                    name, sep, path = line.partition("=")
                    if sep and name in found and path.strip():
                        found[name] = path.strip()
            return found
        return {name: shutil.which(name) for name in TOOLS}

    def _read_runner(
        self, devices: list[inventory.DeviceInfo] | None = None
    ) -> ToolRunner:
        if not self._privileged_probe:
            return self._runner
        live = (
            {d.path: (d.serial, d.size_bytes) for d in devices}
            if devices is not None
            else {d.path: (d.serial, d.size_bytes) for d in inventory.list_devices(self._runner)}
        )
        return _ProbedRunner(self._runner, self._privileged_probe, live)

    # -- busy state: one operation at a time, chaff or wipe ------------------

    def _chaff_busy(self) -> bool:
        return self._chaff_thread is not None and self._chaff_thread.isRunning()

    def _wipe_busy(self) -> bool:
        # A stopped subprocess may still have pending events on the Qt queue.
        return self._wipe_proc is not None

    def _busy(self) -> bool:
        return self._chaff_busy() or self._wipe_busy()

    def _kind(self) -> str | None:
        if self._chaff_busy():
            return "chaff"
        if self._wipe_busy():
            return "wipe"
        return None

    def _state(self) -> dict:
        return {
            "busy": self._busy(),
            "kind": self._kind(),
            "started": None,
            "core_version": __version__,
            "tools": self._tools(),
        }

    def _emit_state(self) -> None:
        self.stateChanged.emit(_dumps(self._state()))

    def shutdown(self) -> None:
        """Cancel background work on app exit, with a grace period."""
        if self._tail is not None:
            self._tail.stop()
        thread = self._chaff_thread
        if self._chaff_busy() and self._chaff_worker is not None and thread is not None:
            self._chaff_worker.cancel()
            thread.quit()
            thread.wait(5000)
        if self._wipe_proc is not None:
            self._wipe_proc.shutdown()

    # ================================================================ slots

    @Slot(result=str)
    def getBootstrap(self) -> str:
        return self._guard(self._bootstrap)

    def _bootstrap(self) -> str:
        out = {
            "core": {"version": __version__, "ready": True},
            "tools": self._tools(),
            "busy": self._busy(),
            "kind": self._kind(),
            "root": os.geteuid() == 0,
            "in_flatpak": in_flatpak(),
            "privileged_probe": bool(self._privileged_probe),
            "app_settings": {
                "allow_non_nvme": bool(self._app_settings.get("allow_non_nvme", False)),
                "default_target": self._app_settings.get("default_target", ""),
            },
        }
        return _dumps(out)

    # ------------------------------------------------------------- chaff

    @Slot(str, result=str)
    def chaffPreflight(self, config_json: str) -> str:
        return self._guard(self._chaff_preflight, config_json)

    def _chaff_preflight(self, config_json: str) -> str:
        self._chaff_preview = None
        if self._busy():
            return _dumps({"ok": False, "error": "busy"})
        try:
            cfg = dict_to_config(json.loads(config_json or "{}"))
            directory = GenerationReview.identify(cfg.target.path)
            summary = preflight_sync(cfg)
            if not summary.requested_bytes or summary.requested_bytes < 0:
                raise ChaffError("No payload fits above the reserve.")
            review = GenerationReview(directory, summary.requested_bytes)
            review.check_directory(cfg.target.path)
            self._chaff_preview = cfg, review
        except ChaffError as exc:
            return _dumps({"ok": False, "error": str(exc)})
        from dataclasses import asdict

        return _dumps({"ok": True, **asdict(summary)})

    @Slot(str, result=str)
    def chaffStart(self, config_json: str) -> str:
        return self._guard(self._chaff_start, config_json)

    def _chaff_start(self, config_json: str) -> str:
        preview, self._chaff_preview = self._chaff_preview, None
        if self._busy():
            return _dumps({"ok": False, "error": "busy"})
        try:
            cfg = dict_to_config(json.loads(config_json or "{}"))
        except ChaffError as exc:
            return _dumps({"ok": False, "error": f"invalid config: {exc}"})

        if preview is None or cfg != preview[0]:
            return _dumps(
                {"ok": False, "error": "Run Preflight for these settings before starting."}
            )
        review = preview[1]
        try:
            review.check_directory(cfg.target.path)
        except ChaffError as exc:
            return _dumps({"ok": False, "error": str(exc)})

        self._chaff_thread = QThread(self)
        self._chaff_worker = ChaffWorker(cfg, review=review)
        self._chaff_worker.moveToThread(self._chaff_thread)
        self._chaff_thread.started.connect(self._chaff_worker.run)
        self._chaff_worker.chaff_event.connect(lambda text: self.lineReady.emit("chaff", text))
        self._chaff_worker.log_line.connect(lambda text: self.lineReady.emit("chaff.log", text))
        self._chaff_worker.failed.connect(self._chaff_failed)
        self._chaff_worker.finished_run.connect(self._chaff_finished)

        # remember where runs live so the RUNS view finds them
        if str(cfg.target.path) != self._app_settings.get("default_target"):
            self._app_settings["default_target"] = str(cfg.target.path)
            config.save_app_settings(self._app_settings)

        self._chaff_thread.start()
        self._emit_state()
        return _dumps({"ok": True, "error": None})

    def _chaff_failed(self, message: str) -> None:
        self._teardown_chaff_thread()
        self.lineReady.emit("chaff.log", f"generation failed: {message}")
        self.reportReady.emit(
            "chaff.summary",
            _dumps({"ok": False, "cancelled": False, "status": "failed", "error": message}),
        )
        self._emit_state()

    def _chaff_finished(self, result_json: str) -> None:
        self._teardown_chaff_thread()
        data = json.loads(result_json)
        data["ok"] = data.get("status") == "completed"
        data["cancelled"] = data.get("status") == "cancelled"
        self.reportReady.emit("chaff.summary", _dumps(data))
        self._emit_state()

    def _teardown_chaff_thread(self) -> None:
        thread, self._chaff_thread = self._chaff_thread, None
        self._chaff_worker = None
        if thread is not None:
            thread.quit()
            thread.wait(5000)

    @Slot(result=str)
    def chaffCancel(self) -> str:
        return self._guard(self._chaff_control, "cancel")

    @Slot(result=str)
    def chaffPause(self) -> str:
        return self._guard(self._chaff_control, "pause")

    @Slot(result=str)
    def chaffResume(self) -> str:
        return self._guard(self._chaff_control, "resume")

    def _chaff_control(self, action: str) -> str:
        if not self._chaff_busy() or self._chaff_worker is None:
            return _dumps({"ok": False, "error": "not running"})
        getattr(self._chaff_worker, action)()
        self.lineReady.emit("chaff.log", f"[CTRL] {action} requested")
        return _dumps({"ok": True, "error": None})

    # ------------------------------------------------------------- devices

    def _device_list(self, scan: inventory.DeviceScan | None = None) -> list[dict]:
        """Inventory + safety marks + sanitize caps, as the DRIVES view
        renders them. Never raises: a failed probe degrades to unknown."""
        scan = scan or inventory.scan_devices(self._runner)
        if scan.error:
            return []
        reader = self._read_runner(scan.devices)
        devices = inventory.enrich_with_nvme(scan.devices, reader)
        try:
            os_knames, system_verified = safety.system_disks(self._runner)
        except Exception:
            os_knames, system_verified = set(), False
        out = []
        for dev in devices:
            caps = None
            if dev.is_nvme and dev.sanitize_caps is not None:
                caps = dict(dev.sanitize_caps)
            has_reset = dev.has_reset or bool(caps and caps.get("supported"))
            disk_type = dev.disk_type
            if dev.is_nvme:
                disk_type = "nvme_with_reset" if has_reset else "nvme_no_reset"
            out.append(
                {
                    "kname": dev.kname,
                    "path": dev.path,
                    "type": dev.type,
                    "transport": dev.transport,
                    "size_bytes": dev.size_bytes,
                    "model": dev.model,
                    "serial": dev.serial,
                    "is_nvme": dev.is_nvme,
                    "rotational": dev.rotational,
                    "has_reset": has_reset,
                    "disk_type": disk_type,
                    "os_disk": dev.kname in os_knames
                    or bool(set(dev.mountpoints()).intersection(safety._CRITICAL_MOUNTS)),
                    "system_verified": system_verified,
                    "ambiguous_scope": dev.ambiguous_scope,
                    "mounts_verified": dev.mounts_verified,
                    "mounted": dev.mounted,
                    "swap": dev.swap,
                    "mountpoints": dev.mountpoints(),
                    "whole_disk_mountpoints": dev.whole_disk_mountpoints,
                    "partitions": [
                        {
                            "name": p.name,
                            "size_bytes": p.size_bytes,
                            "mountpoints": p.mountpoints,
                            "fstype": p.fstype,
                        }
                        for p in dev.partitions
                    ],
                    "sanitize": caps,
                }
            )
        return out

    @Slot(result=str)
    def deviceList(self) -> str:
        return self._guard(
            self._device_list_json, fallback=_dumps({"devices": [], "error": "Disk scan failed."})
        )

    def _device_list_json(self) -> str:
        scan = inventory.scan_devices(self._runner)
        return _dumps({"devices": self._device_list(scan), "error": scan.error})

    @Slot(result=str)
    def relaunchAsRoot(self) -> str:
        return self._guard(self._relaunch_as_root)

    def _relaunch_as_root(self) -> str:
        """Keep this window up until polkit finishes, then hand off.

        Quitting while pkexec is still starting unmounts the AppImage and
        the password dialog never appears. A failure stays on screen.
        """
        if self._busy():
            return _dumps({"ok": False, "error": "Wait for the current operation to finish."})
        if os.geteuid() == 0:
            return _dumps({"ok": True, "error": None, "already_root": True})
        try:
            proc = subprocess.Popen(
                relaunch_argv(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            return _dumps({"ok": False, "error": str(exc)})

        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        while proc.poll() is None:
            if app is not None:
                app.processEvents()
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
        stderr = (proc.stderr.read() if proc.stderr is not None else "") or ""
        stdout = (proc.stdout.read() if proc.stdout is not None else "") or ""
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()
            if not detail:
                detail = f"pkexec exited {proc.returncode} with no message"
            return _dumps({"ok": False, "error": detail})
        if app is not None:
            QTimer.singleShot(400, app.quit)
        return _dumps({"ok": True, "error": None})

    @Slot(result=str)
    def probePrivileged(self) -> str:
        return self._guard(self._probe_privileged)

    def _probe_privileged(self) -> str:
        """Run the read-only headless probe via pkexec and store snapshots."""
        if self._busy():
            return _dumps({"ok": False, "error": "Wait for the current operation to finish."})
        try:
            proc = subprocess.Popen(
                probe_argv(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            self._privileged_probe = None
            return _dumps({"ok": False, "error": str(exc)})

        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        while proc.poll() is None:
            if app is not None:
                app.processEvents()
            try:
                proc.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                continue
        stdout = (proc.stdout.read() if proc.stdout is not None else "") or ""
        stderr = (proc.stderr.read() if proc.stderr is not None else "") or ""
        if proc.returncode != 0:
            self._privileged_probe = None
            detail = (stderr or stdout).strip() or (
                f"pkexec exited {proc.returncode} with no message"
            )
            return _dumps({"ok": False, "error": detail})
        try:
            payload = json.loads(stdout)
        except ValueError:
            self._privileged_probe = None
            return _dumps({"ok": False, "error": "Privileged probe did not return valid JSON."})
        devices = payload.get("devices") if isinstance(payload, dict) else None
        if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(
            devices, dict
        ):
            self._privileged_probe = None
            err = payload.get("error") if isinstance(payload, dict) else None
            return _dumps({"ok": False, "error": str(err or "Privileged probe failed.")})
        self._privileged_probe = devices
        return _dumps({"ok": True, "error": None})

    @Slot(str, result=str)
    def deviceDetail(self, path: str) -> str:
        return self._guard(self._device_detail, path)

    def _device_detail(self, path: str) -> str:
        for dev in self._device_list():
            if dev["path"] == path or dev["kname"] == path.removeprefix("/dev/"):
                return _dumps(self._enrich_detail(dev))
        return _dumps({"error": f"no device {path}"})

    def _enrich_detail(self, dev: dict) -> dict:
        """Additive inspect fields. Failures are nulls, not exceptions."""
        reader = self._read_runner()
        last = None
        if dev.get("is_nvme"):
            raw = result_or_none(reader.run(["nvme", "sanitize-log", dev["path"]], timeout=15))
            if raw:
                entry = parse_sanitize_log(raw)
                last = {
                    "state": entry.state,
                    "media_modified": entry.media_modified,
                    "percent": round(entry.percent, 1),
                }
        smart, smart_error = probe_smart(reader, dev["path"])
        dev["last_sanitize"] = last
        dev["smart"] = smart
        dev["smart_error"] = smart_error
        dev["ata"] = None
        if not dev.get("is_nvme"):
            ata = probe_ata(reader, dev["path"])
            dev["ata"] = ata.as_dict() if ata is not None else None
        return dev

    # ---------------------------------------------------------------- wipe

    @Slot(str, result=str)
    def wipePlan(self, config_json: str) -> str:
        return self._guard(self._wipe_plan, config_json)

    def _wipe_plan(self, config_json: str) -> str:
        cfg = json.loads(config_json or "{}")
        devices = self._device_list()
        dev = next((d for d in devices if d["path"] == cfg.get("device")), None)
        if dev is None:
            return _dumps({"error": f"no device {cfg.get('device')}"})

        caps = dev["sanitize"] or {
            "supported": False,
            "block_erase": False,
            "crypto_erase": False,
            "overwrite": False,
        }
        from .wipe.ata import AtaCaps, probe_ata
        from .wipe.inventory import DeviceInfo, Partition
        from .wipe.nvme import parse_sanicap

        info = DeviceInfo(
            kname=dev["kname"],
            ambiguous_scope=dev.get("ambiguous_scope", False),
            mounts_verified=dev.get("mounts_verified", False),
            path=dev["path"],
            type=dev["type"],
            size_bytes=dev["size_bytes"],
            model=dev["model"],
            serial=dev["serial"],
            transport=dev["transport"],
            partitions=[
                Partition(p["name"], p["size_bytes"], p["mountpoints"])
                for p in dev.get("partitions", [])
            ],
            swap=dev["swap"],
            whole_disk_mountpoints=dev.get("whole_disk_mountpoints") or [],
        )
        parsed_caps = parse_sanicap(
            (caps["crypto_erase"] << 0) | (caps["block_erase"] << 1) | (caps["overwrite"] << 2)
        )
        reader = self._read_runner()
        last_state = None
        if info.is_nvme:
            raw = result_or_none(reader.run(["nvme", "sanitize-log", info.path], timeout=15))
            if raw:
                last_state = parse_sanitize_log(raw).state
        ata_caps = None
        if not info.is_nvme:
            ata_caps = probe_ata(reader, info.path) or AtaCaps()
        built = wipe_plan_mod.build_plan(
            info,
            parsed_caps,
            verify=bool(cfg.get("verify")),
            quick=bool(cfg.get("quick")),
            plan=cfg.get("plan"),
            sanitize_action=cfg.get("sanitize_action"),
            ata=ata_caps,
            last_sanitize_state=last_state,
        )

        verdict = safety.check_device(
            info,
            reader,
            allow_non_nvme=bool(self._app_settings.get("allow_non_nvme")),
            unmount_planned=cfg.get("unmount") is True,
        )
        out = built.as_dict()
        out["blockers"] = list(
            dict.fromkeys(built.blockers + verdict.hard_blockers + verdict.soft_blockers)
        )
        out["confirmation"] = {"word": "DESTROY", "device": dev["path"]}
        return _dumps(out)

    @Slot(result=str)
    def toolsCatalog(self) -> str:
        return _dumps(
            {
                "tools": wipe_plan_mod.AVAILABLE_TOOLS,
                "presets": list(wipe_plan_mod.PRESETS),
            }
        )

    @Slot(str, str, result=str)
    def pipelinePresets(self, preset: str, device_paths_json: str) -> str:
        return self._guard(self._pipeline_presets, preset, device_paths_json)

    def _pipeline_presets(self, preset: str, device_paths_json: str) -> str:
        from .wipe.ata import probe_ata
        from .wipe.inventory import DeviceInfo
        from .wipe.nvme import parse_sanicap

        paths = json.loads(device_paths_json or "[]")
        if preset not in wipe_plan_mod.PRESETS:
            return _dumps({"error": "Unknown preset."})
        if not isinstance(paths, list) or not paths or len(paths) != len(set(paths)):
            return _dumps({"error": "Select each drive exactly once."})
        devices = self._device_list()
        targets = []
        global_blockers = []
        for path in paths:
            dev_dict = next((d for d in devices if d["path"] == path), None)
            if not dev_dict:
                return _dumps({"error": f"Device {path} is no longer available. Rescan."})
            caps = dev_dict["sanitize"] or {
                "supported": False,
                "block_erase": False,
                "crypto_erase": False,
                "overwrite": False,
            }
            info = DeviceInfo(
                kname=dev_dict["kname"],
                ambiguous_scope=dev_dict.get("ambiguous_scope", False),
                mounts_verified=dev_dict.get("mounts_verified", False),
                path=dev_dict["path"],
                type=dev_dict["type"],
                size_bytes=dev_dict["size_bytes"],
                model=dev_dict["model"],
                serial=dev_dict["serial"],
                transport=dev_dict["transport"],
                rotational=dev_dict.get("rotational", False),
                has_reset=dev_dict.get("has_reset", False),
                disk_type=dev_dict.get("disk_type", "ssd"),
                partitions=[
                    inventory.Partition(p["name"], p["size_bytes"], p["mountpoints"])
                    for p in dev_dict.get("partitions", [])
                ],
                swap=dev_dict["swap"],
                whole_disk_mountpoints=dev_dict.get("whole_disk_mountpoints") or [],
            )
            parsed_caps = parse_sanicap(
                (caps["crypto_erase"] << 0) | (caps["block_erase"] << 1) | (caps["overwrite"] << 2)
            )
            reader = self._read_runner()
            ata_caps = None
            if not info.is_nvme:
                ata_caps = probe_ata(reader, info.path)
            pipeline = wipe_plan_mod.build_pipeline_for_device(
                info,
                preset=preset,
                caps=parsed_caps,
                ata=ata_caps,
            )
            verdict = safety.check_device(
                info,
                reader,
                allow_non_nvme=bool(self._app_settings.get("allow_non_nvme")),
                unmount_planned=False,
            )
            pipeline.blockers.extend(verdict.hard_blockers + verdict.soft_blockers)
            global_blockers.extend(pipeline.blockers)
            targets.append(pipeline.as_dict())

        return _dumps(
            {
                "preset": preset,
                "targets": targets,
                "blockers": global_blockers,
                "confirmation": {"word": "DESTROY", "devices": [t["device"] for t in targets]},
            }
        )

    @Slot(str, result=str)
    def pipelinePlan(self, config_json: str) -> str:
        return self._guard(self._pipeline_plan, config_json)

    def _pipeline_plan(self, config_json: str) -> str:
        from .wipe.ata import probe_ata
        from .wipe.inventory import DeviceInfo
        from .wipe.nvme import parse_sanicap

        cfg = json.loads(config_json or "{}")
        targets_in = cfg.get("targets") or []
        if not isinstance(targets_in, list) or not targets_in:
            return _dumps({"error": "No target drives selected."})
        paths = [item.get("device") for item in targets_in]
        if len(set(paths)) != len(paths):
            return _dumps({"error": "Duplicate target drive. Rescan before continuing."})
        devices = self._device_list()
        targets_out = []
        global_blockers = []
        unmount_planned = cfg.get("unmount") is True

        for t_in in targets_in:
            path = t_in.get("device", "")
            dev_dict = next((d for d in devices if d["path"] == path), None)
            if not dev_dict:
                return _dumps({"error": f"device {path} not found"})
            caps = dev_dict["sanitize"] or {
                "supported": False,
                "block_erase": False,
                "crypto_erase": False,
                "overwrite": False,
            }
            info = DeviceInfo(
                kname=dev_dict["kname"],
                ambiguous_scope=dev_dict.get("ambiguous_scope", False),
                mounts_verified=dev_dict.get("mounts_verified", False),
                path=dev_dict["path"],
                type=dev_dict["type"],
                size_bytes=dev_dict["size_bytes"],
                model=dev_dict["model"],
                serial=dev_dict["serial"],
                transport=dev_dict["transport"],
                rotational=dev_dict.get("rotational", False),
                has_reset=dev_dict.get("has_reset", False),
                disk_type=dev_dict.get("disk_type", "ssd"),
                partitions=[
                    inventory.Partition(p["name"], p["size_bytes"], p["mountpoints"])
                    for p in dev_dict.get("partitions", [])
                ],
                swap=dev_dict["swap"],
                whole_disk_mountpoints=dev_dict.get("whole_disk_mountpoints") or [],
            )
            parsed_caps = parse_sanicap(
                (caps["crypto_erase"] << 0) | (caps["block_erase"] << 1) | (caps["overwrite"] << 2)
            )
            reader = self._read_runner()
            ata_caps = None
            if not info.is_nvme:
                ata_caps = probe_ata(reader, info.path)

            raw_steps = t_in.get("steps") or []
            steps = [
                wipe_plan_mod.validate_custom_step(s, info, parsed_caps, ata_caps)
                for s in raw_steps
            ]

            verdict = safety.check_device(
                info,
                reader,
                allow_non_nvme=bool(self._app_settings.get("allow_non_nvme")),
                unmount_planned=unmount_planned,
            )
            t_blockers = verdict.hard_blockers + verdict.soft_blockers
            for s in steps:
                if not s.supported and s.unsupported_reason:
                    t_blockers.append(f"Step {s.n} ({s.kind}) unsupported: {s.unsupported_reason}")
            if not wipe_plan_mod.verified_sequence([step.kind for step in steps]):
                t_blockers.append(wipe_plan_mod.READBACK_HOLD)
            if not steps:
                t_blockers.append(f"{path}: no steps configured.")
            if not safety.matches_identity(info, t_in):
                t_blockers.append(f"{path}: drive identity or capacity changed. Rescan.")
            global_blockers.extend(t_blockers)

            target_pipeline = wipe_plan_mod.TargetPipeline(
                device=info.path,
                model=info.model,
                serial=info.serial,
                size_bytes=info.size_bytes,
                disk_type=info.disk_type,
                steps=steps,
                blockers=t_blockers,
                notes=list(t_in.get("notes") or []),
            )
            targets_out.append(target_pipeline.as_dict())

        return _dumps(
            {
                "preset": cfg.get("preset", "custom"),
                "targets": targets_out,
                "blockers": global_blockers,
                "confirmation": {"word": "DESTROY", "devices": [t["device"] for t in targets_out]},
            }
        )

    @Slot(str, result=str)
    def wipeStart(self, config_json: str) -> str:
        return self._guard(self._wipe_start, config_json)

    def _wipe_start(self, config_json: str) -> str:
        if self._busy():
            return _dumps({"ok": False, "error": "busy"})
        cfg = json.loads(config_json or "{}")

        if any(type(cfg.get(key, False)) is not bool for key in ("unmount", "dry_run")):
            return _dumps({"ok": False, "error": "Invalid plan options."})
        # Multi-target pipeline execution
        if "targets" in cfg:
            plan = json.loads(self._pipeline_plan(json.dumps(cfg)))
            if plan.get("error"):
                return _dumps({"ok": False, "error": plan["error"]})
            if plan.get("blockers"):
                return _dumps({"ok": False, "error": "; ".join(plan["blockers"])})
            target_devs = [t["device"] for t in plan.get("targets", [])]
            conf_word = cfg.get("confirm_word")
            conf_devs = cfg.get("confirm_devices") or (
                [cfg.get("confirm_device")] if cfg.get("confirm_device") else []
            )
            if conf_word != "DESTROY" or conf_devs != target_devs:
                return _dumps({"ok": False, "error": "confirmation mismatch"})

            worker_cfg = {
                "targets": plan.get("targets", []),
                "confirmation_word": conf_word,
                "confirmation_devices": target_devs,
                "allow_non_nvme": bool(self._app_settings.get("allow_non_nvme")),
                "unmount_planned": cfg.get("unmount") is True,
                "dry_run": bool(cfg.get("dry_run")),
            }
            return self._start_reviewed_worker(worker_cfg, ",".join(target_devs))

        # Legacy single device execution
        plan = json.loads(self._wipe_plan(json.dumps(cfg)))
        if plan.get("error"):
            return _dumps({"ok": False, "error": plan["error"]})
        if plan.get("blockers"):
            return _dumps({"ok": False, "error": "; ".join(plan["blockers"])})
        if cfg.get("confirm_word") != "DESTROY" or cfg.get("confirm_device") != cfg.get("device"):
            return _dumps({"ok": False, "error": "confirmation mismatch"})

        if any(cfg.get(key) != plan.get(key) for key in ("size_bytes", "model", "serial")):
            return _dumps({"ok": False, "error": "Drive identity changed. Review a fresh plan."})
        worker_cfg = {
            "device": cfg.get("device"),
            "model": plan.get("model"),
            "serial": plan.get("serial"),
            "passes": plan.get("passes", []),
            "confirmation_word": cfg.get("confirm_word"),
            "confirmation_device": cfg.get("confirm_device"),
            "allow_non_nvme": bool(self._app_settings.get("allow_non_nvme")),
            "unmount_planned": cfg.get("unmount") is True,
            "verify": bool(cfg.get("verify")),
            "quick": bool(cfg.get("quick")),
            "size_bytes": plan.get("size_bytes"),
            "dry_run": bool(cfg.get("dry_run")),
        }
        return self._start_reviewed_worker(worker_cfg, cfg.get("device") or "unknown")

    def _start_reviewed_worker(self, worker_cfg: dict, devices: str) -> str:
        if self._busy():
            return _dumps({"ok": False, "error": "busy"})
        self._open_wipe_log(devices)
        proc = WipeWorkerProc(worker_cfg, self)
        self._wipe_proc = proc
        try:
            proc.workerEvent.connect(self._on_wipe_event)
            proc.finished.connect(self._on_wipe_finished)
            proc.start()
        except Exception:
            if proc.is_busy():
                self._emit_state()
                self.lineReady.emit(
                    "wipe.log", "[ERROR] Monitoring failed. Hardware may still be active."
                )
            else:
                self._wipe_proc = None
                proc.discard_config()
                proc.deleteLater()
            raise
        self._emit_state()
        return _dumps({"ok": True, "error": None})

    def _open_wipe_log(self, device: str) -> None:
        """The GUI keeps the durable copy of the worker's stream: the root
        worker's stdout is a pipe, and Dispatch needs files on disk."""
        base = Path.home() / ".local" / "state" / "chafftafarian"
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = device.replace("/", "_").strip("_") or "device"
        self._wipe_result = None
        self._wipe_log = base / f"wipe-{stamp}-{safe}.log"
        self._wipe_log.write_text(f"# wipe log {datetime.now(UTC).isoformat()} device={device}\n")

    @Slot(str)
    def _on_wipe_event(self, event_json: str) -> None:
        if self.sender() is not None and self.sender() is not self._wipe_proc:
            return
        self.lineReady.emit("wipe", event_json)
        try:
            ev = json.loads(event_json)
        except ValueError:
            return
        kind = ev.get("event")
        human = None
        if kind == "log":
            human = str(ev.get("text", ""))
        elif kind == "warning":
            human = f"[WARN] {ev.get('text', '')}"
        elif kind == "error":
            human = f"[ERROR] {ev.get('text', '')}"
        elif kind == "target_start":
            human = f"TARGET {ev.get('target_index')}/{ev.get('targets_total')}: {ev.get('device')}"
        elif kind == "target_done":
            human = f"TARGET {ev.get('target_index')} COMPLETED: {ev.get('device')}"
        elif kind == "pass_start":
            human = f"PASS {ev.get('passno')}: {ev.get('detail', '')}"
        elif kind == "sanitize_progress":
            human = f"sanitize {ev.get('percent', 0):.0f}% ({ev.get('state', '')})"
        elif kind == "pass_progress":
            human = f"pass {ev.get('passno')} {ev.get('percent', 0):.1f}%"
        elif kind == "hello":
            human = f"worker pid {ev.get('pid')} uid {ev.get('uid')}"
        elif kind == "done":
            self._wipe_result = ev
            human = (
                f"done ok={ev.get('ok')} cancelled={ev.get('cancelled')} "
                f"passes {len(ev.get('passes_done') or [])}/"
                f"{ev.get('passes_total')}"
            )
        if human is not None:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.lineReady.emit("wipe.log", human)
            if self._wipe_log is not None:
                try:
                    with self._wipe_log.open("a", encoding="utf-8") as fh:
                        fh.write(f"[{stamp}] {human}\n")
                except OSError:
                    pass  # the live stream matters more than the archive

    @Slot(int)
    def _on_wipe_finished(self, rc: int) -> None:
        proc = self._wipe_proc
        if self.sender() is not None and self.sender() is not proc:
            return
        if proc is not None:
            try:
                proc.workerEvent.disconnect(self._on_wipe_event)
                proc.finished.disconnect(self._on_wipe_finished)
            except Exception:
                pass
        self.lineReady.emit("wipe.log", f"[DONE] worker exited {rc}")
        # A clean cancellation also exits normally. A missing terminal
        # record, worker error or failed verification must never show success.
        record = self._wipe_result or {}
        self._wipe_result = None
        cancelled = record.get("cancelled") is True
        total = record.get("passes_total")
        completed = record.get("passes_done")
        ok = (
            rc == 0
            and record.get("ok") is True
            and not cancelled
            and not record.get("errors")
            and record.get("verify_ok") is not False
            and type(total) is int
            and total > 0
            and isinstance(completed, list)
            and len(completed) == total
            and all(type(n) is int and n == i for i, n in enumerate(completed, start=1))
        )
        report = {**record, "ok": ok, "cancelled": cancelled, "exit_code": rc}
        if not record:
            report["errors"] = ["No completion record received. Check the worker log."]
        # Keep the operation owned through the final summary. A slot receiving
        # that signal could synchronously try to start another operation.
        self.reportReady.emit("wipe.summary", _dumps(report))
        self._wipe_proc = None
        if proc is not None:
            proc.deleteLater()
        self._emit_state()

    @Slot(result=str)
    def wipeAbort(self) -> str:
        return self._guard(self._wipe_abort)

    def _wipe_abort(self) -> str:
        if self._wipe_proc is None or not self._wipe_proc.is_busy():
            return _dumps({"ok": False, "error": "not running"})
        if not self._wipe_proc.request_cancel():
            return _dumps({"ok": False, "error": "cancel already sent"})
        self.lineReady.emit("wipe.log", "[CTRL] cancel requested: stopping at the next checkpoint")
        return _dumps({"ok": True, "error": None})

    # ------------------------------------------------ runs / verify / cleanup

    def _runs_root(self) -> Path | None:
        target = self._app_settings.get("default_target")
        return Path(target).expanduser() if target else None

    @Slot(str, result=str)
    def runsList(self, path: str = "") -> str:
        return self._guard(self._runs_list, path, fallback="[]")

    def _runs_list(self, path: str) -> str:
        root = Path(path).expanduser() if path else self._runs_root()
        if root is None or not root.is_dir():
            return "[]"
        return _dumps(
            [
                {
                    "root": str(r.root),
                    "run_id": r.run_id,
                    "created_at": r.created_at,
                    "app_version": r.app_version,
                    "has_manifest": r.has_manifest,
                    "file_count": r.file_count,
                    "bytes_written": r.bytes_written,
                    "status": r.status,
                }
                for r in discover_runs(root)
            ]
        )

    @Slot(str, result=str)
    def runInspect(self, path: str) -> str:
        return self._guard(self._run_inspect, path)

    def _run_inspect(self, path: str) -> str:
        root = Path(path).expanduser()
        manifest_path = root / ".chaff-manifest.json"
        info: dict = {"root": str(root)}
        if manifest_path.is_file():
            try:
                m = read_manifest(manifest_path)
                info.update(
                    {
                        "run_id": m.run_id,
                        "created_at": m.created_at,
                        "status": m.status,
                        "bytes_written": m.bytes_written,
                        "profile": m.profile,
                        "seed": m.seed,
                        "file_count": len(m.files),
                        "largest": [
                            {
                                "path": f.relative_path,
                                "size_bytes": f.size,
                            }
                            for f in sorted(m.files, key=lambda f: f.size, reverse=True)[:5]
                        ],
                    }
                )
            except Exception as exc:
                info["error"] = f"manifest unreadable: {exc}"
        else:
            info["error"] = "no manifest (cancelled or pre-manifest run)"
        return _dumps(info)

    @Slot(str, str, result=str)
    def verifyStart(self, path: str, mode: str = "full") -> str:
        return self._guard(self._verify_start, path, mode)

    def _verify_start(self, path: str, mode: str) -> str:
        if self._verify_busy:
            return _dumps({"ok": False, "error": "busy"})
        try:
            vmode = VerificationMode(mode)
        except ValueError:
            return _dumps({"ok": False, "error": f"unknown mode {mode!r}"})
        self._verify_busy = True
        threading.Thread(
            target=self._verify_worker,
            args=(Path(path).expanduser(), vmode),
            daemon=True,
            name="verify",
        ).start()
        return _dumps({"ok": True, "error": None})

    def _verify_worker(self, run_root: Path, mode: VerificationMode) -> None:
        try:
            report = verify_run(run_root, mode)
            data = report.to_dict()
            # the per-file results can be enormous; the bridge carries the
            # affected files and the counts, not every INTACT row
            data["affected"] = [r.to_dict() for r in report.affected[:50]]
            del data["results"]
            data["ok"] = report.ok
        except Exception as exc:
            traceback.print_exc()
            data = {"run_root": str(run_root), "ok": False, "error": str(exc)}
        finally:
            self._verify_busy = False
        self.reportReady.emit("verify", _dumps(data))

    @Slot(str, str, result=str)
    def runCleanup(self, path: str, action: str) -> str:
        return self._guard(self._run_cleanup, path, action)

    def _run_cleanup(self, path: str, action: str) -> str:
        try:
            mode = CompletionAction(action)
        except ValueError:
            return _dumps({"ok": False, "error": f"unknown action {action!r}"})
        if mode is CompletionAction.KEEP:
            return _dumps({"ok": False, "error": "nothing to do for 'keep'"})
        result = CleanupManager().clean(Path(path).expanduser(), mode)
        return _dumps(
            {
                "ok": True,
                "run_root": str(result.run_root),
                "trashed": result.trashed,
                "warnings": list(result.warnings),
            }
        )

    # ------------------------------------------------------------- settings

    @Slot(result=str)
    def settingsGet(self) -> str:
        return self._guard(self._settings_get)

    def _settings_get(self) -> str:
        def spec_json(specs: dict) -> list[dict]:
            return [
                {
                    "name": s.name,
                    "default": s.default,
                    "kind": s.kind,
                    "choices": list(s.choices),
                    "help": s.help,
                    "label": s.label,
                    "group": s.group,
                }
                for s in specs.values()
            ]

        values = {}
        for s in config.DEVICE_SPECS.values():
            raw = self._app_settings.get(s.name, s.default if s.kind != "bool" else False)
            values[s.name] = ("true" if raw else "false") if s.kind == "bool" else str(raw)
        return _dumps(
            {
                "specs": {"device": spec_json(config.DEVICE_SPECS)},
                "values": {"device": values},
            }
        )

    @Slot(str, result=str)
    def settingsSave(self, values_json: str) -> str:
        return self._guard(self._settings_save, values_json)

    def _settings_save(self, values_json: str) -> str:
        values = json.loads(values_json) if values_json and values_json.strip() else {}
        if not isinstance(values, dict):
            raise ValueError("values_json must be {device: {...}}")
        errors: list[str] = []
        incoming = values.get("device") or {}
        for name, spec in config.DEVICE_SPECS.items():
            if name not in incoming:
                continue
            raw = str(incoming[name]).strip().lower()
            if spec.kind == "bool":
                if raw not in ("true", "false"):
                    errors.append(f"{name} must be true or false")
                    continue
                self._app_settings[name] = raw == "true"
            else:
                self._app_settings[name] = str(incoming[name])
        if not errors:
            config.save_app_settings(self._app_settings)
        return _dumps({"ok": not errors, "errors": errors})

    # ------------------------------------------------------------------ logs

    @Slot(result=str)
    def logsList(self) -> str:
        return self._guard(self._logs_list, fallback="[]")

    def _logs_list(self) -> str:
        out = []

        def _iso(ts: float) -> str:
            return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")

        base = Path.home() / ".local" / "state" / "chafftafarian"
        if base.is_dir():
            for p in sorted(base.glob("wipe-*.log"), reverse=True):
                try:
                    st = p.stat()
                    out.append(
                        {
                            "engine": "wipe",
                            "name": p.name,
                            "path": str(p),
                            "size_bytes": st.st_size,
                            "mtime": _iso(st.st_mtime),
                        }
                    )
                except OSError:
                    continue
        root = self._runs_root()
        if root is not None and root.is_dir():
            for run in discover_runs(root):
                journal = run.root / ".chaff-journal.jsonl"
                if journal.is_file():
                    try:
                        st = journal.stat()
                        out.append(
                            {
                                "engine": "chaff",
                                "name": f"{run.run_id} journal",
                                "path": str(journal),
                                "size_bytes": st.st_size,
                                "mtime": _iso(st.st_mtime),
                            }
                        )
                    except OSError:
                        continue
        return _dumps(out)

    @Slot(str, str, result=str)
    def logRead(self, path: str, tail_bytes: str = "65536") -> str:
        return self._guard(
            self._log_read,
            path,
            tail_bytes,
            fallback='{"path": "", "text": "", "error": "internal error"}',
        )

    def _log_read(self, path: str, tail_bytes: str) -> str:
        p = Path(path)
        try:
            n = max(0, int((tail_bytes or "65536").strip()))
        except ValueError:
            n = 65536
        try:
            with p.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - n))
                return _dumps({"path": str(p), "text": fh.read().decode("utf-8", errors="replace")})
        except FileNotFoundError:
            return _dumps({"path": path, "text": "", "error": "not found"})
        except OSError as exc:
            return _dumps({"path": path, "text": "", "error": str(exc)})

    @Slot(str)
    def tailStart(self, path: str) -> None:
        self._guard(self._tail_start, path)

    def _tail_start(self, path: str) -> None:
        old, self._tail = self._tail, None
        if old is not None:
            old.stop()  # daemon thread exits within one poll interval
        t = FileTail()

        def on_line(line: str) -> None:
            self.lineReady.emit("tail", line)

        try:
            t.start(path, on_line)
            self._tail = t
        except RuntimeError:
            t.stop()

    @Slot()
    def tailStop(self) -> None:
        self._guard(self._tail_stop)

    def _tail_stop(self) -> None:
        t, self._tail = self._tail, None
        if t is not None:
            t.stop()

    # ------------------------------------------------------------------ os

    @Slot(str, result=str)
    def pickDirectory(self, current: str) -> str:
        try:
            start = current or self._app_settings.get("default_target") or str(Path.home())
            parent = p if isinstance(p := self.parent(), QWidget) else None
            return QFileDialog.getExistingDirectory(parent, "Choose directory", start) or ""
        except Exception:
            traceback.print_exc()
            return ""

    @Slot(str)
    def openPath(self, path: str) -> None:
        self._guard(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).expanduser())))
        )

    @Slot(str)
    def revealFile(self, path: str) -> None:
        def _reveal() -> None:
            d = Path(path).expanduser().parent
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

        self._guard(_reveal)

    @Slot(str)
    def viewReady(self, view: str) -> None:
        self.viewRendered.emit(view)
