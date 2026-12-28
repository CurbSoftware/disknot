"""orchestrator.py: sequence the wipe passes, safely.

Runs inside the root worker (and, with a FakeToolRunner and a temp-file
"device", in tests). Re-runs the safety gate before every pass, monitors
sanitize via sanitize-log only (other admin commands fail while a sanitize
is in flight), checks the control-dir cancel file between write blocks and
poll ticks. A cancellation request blocks later steps while monitoring
the controller. The host cannot cancel an NVMe sanitize.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from .inventory import DeviceInfo, list_devices
from .nvme import (
    NVME_ACTIONS,
    SanitizeCaps,
    parse_sanicap_from_id_ctrl,
    parse_sanitize_log,
    result_or_none,
    sanact_for,
    sanitize_command,
    sanitize_log_command,
)
from .plan import ATA_HOLD, AVAILABLE_TOOLS, HELD_STEPS, READBACK_HOLD, Pass, verified_sequence
from .safety import check_device, matches_identity, recheck_before_pass
from .tools import ToolRunner
from .writer import WipeCancelled, verify_pattern, write_pattern

SANITIZE_POLL_S = 5.0
SANITIZE_TIMEOUT_S = 24 * 3600.0  # big drives legitimately take hours


@dataclass
class WipeConfig:
    device: str = ""  # "/dev/nvme1n1"
    passes: list[dict] = field(default_factory=list)  # [{kind: sanitize|zeros|ones|verify, ...}]
    targets: list[dict] = field(default_factory=list)  # [{"device": ..., "steps": [...]}]
    confirmation_word: str = ""
    confirmation_device: str = ""
    confirmation_devices: list[str] = field(default_factory=list)
    control_dir: str = ""  # 0700 dir the GUI owns; <dir>/cancel
    allow_non_nvme: bool = False
    unmount_planned: bool = False
    verify: bool = False
    quick: bool = False
    size_bytes: int | None = None
    model: str | None = None
    serial: str | None = None
    dry_run: bool = False
    dev_dir: str = "/dev"  # tests point this at a temp dir so the
    # "device" is a plain file

    @classmethod
    def from_dict(cls, data: dict) -> WipeConfig:
        # The device directory is injectable only by in-process fixtures.
        if data.get("dev_dir", "/dev") != "/dev":
            raise ValueError("Unexpected device directory")
        for field_name in ("allow_non_nvme", "unmount_planned", "dry_run"):
            if type(data.get(field_name, False)) is not bool:
                raise ValueError("Invalid worker option")
        for field_name in ("targets", "passes"):
            rows = data.get(field_name, [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("Invalid target or step")
        return cls(
            device=str(data.get("device") or ""),
            model=data.get("model"),
            serial=data.get("serial"),
            passes=[dict(p) for p in (data.get("passes") or []) if isinstance(p, dict)],
            targets=[dict(t) for t in (data.get("targets") or []) if isinstance(t, dict)],
            confirmation_word=str(data.get("confirmation_word") or ""),
            confirmation_device=str(data.get("confirmation_device") or ""),
            confirmation_devices=[str(d) for d in (data.get("confirmation_devices") or []) if d],
            control_dir=str(data.get("control_dir") or ""),
            allow_non_nvme=bool(data.get("allow_non_nvme", False)),
            unmount_planned=bool(data.get("unmount_planned", False)),
            verify=bool(data.get("verify", False)),
            quick=bool(data.get("quick", False)),
            size_bytes=(
                int(data["size_bytes"]) if isinstance(data.get("size_bytes"), int) else None
            ),
            dry_run=bool(data.get("dry_run", False)),
        )


@dataclass
class WipeSummary:
    ok: bool
    cancelled: bool = False
    device: str = ""
    targets_done: list[str] = field(default_factory=list)
    passes_total: int = 0
    passes_done: list[int] = field(default_factory=list)
    verify_ok: bool | None = None
    verify_mismatches: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration_s: float = 0.0


class WipeOrchestrator:
    def __init__(self, config: WipeConfig, runner: ToolRunner, emit: Callable[..., None]) -> None:
        """`emit(event, **fields)` is protocol.emit_event in the worker and
        a plain callable in tests."""
        self.cfg = config
        self.runner = runner
        self.emit = emit

    # -- control file ---------------------------------------------------------

    def _cancel_requested(self) -> bool:
        return bool(self.cfg.control_dir) and (Path(self.cfg.control_dir) / "cancel").exists()

    # -- device resolution (never trust the GUI's word) ------------------------

    def _resolve_device(self, dev_path: str | None = None) -> tuple[DeviceInfo | None, str | None]:
        target = dev_path or self.cfg.device
        devices = list_devices(self.runner, dev_dir=self.cfg.dev_dir)
        for dev in devices:
            if dev.path == target or f"/dev/{dev.kname}" == target:
                return dev, None
        return None, f"device {target} not found among {len(devices)} disks"

    def _caps(self, dev: DeviceInfo) -> SanitizeCaps:
        raw = result_or_none(self.runner.run(["nvme", "id-ctrl", dev.path], timeout=30))
        return parse_sanicap_from_id_ctrl(raw or "")

    def _checked_device(self, path: str, expected: dict) -> DeviceInfo:
        fresh, error = self._resolve_device(path)
        if fresh is None:
            raise RuntimeError(error or f"device {path} vanished mid-wipe")
        if not matches_identity(fresh, expected):
            raise RuntimeError(f"device identity or capacity changed: {path}")
        gate = recheck_before_pass(fresh, self.runner, self.cfg.allow_non_nvme)
        if not gate.ok:
            raise RuntimeError(f"safety re-check failed on {path}: {'; '.join(gate.hard_blockers)}")
        return fresh

    # -- sanitize ----------------------------------------------------------------

    def _sanitize(self, dev: DeviceInfo, pass_: Pass) -> None:
        action = pass_.action or "block-erase"
        if not dev.is_nvme or action not in NVME_ACTIONS:
            raise RuntimeError("Unverified NVMe device or action. Review the plan again.")
        caps = self._caps(dev)
        if not getattr(caps, action.replace("-", "_"), False):
            raise RuntimeError("The reviewed hardware capability is unavailable.")
        self._require_idle_controller(dev)
        if self._cancel_requested():
            raise WipeCancelled("cancelled before hardware operation")
        start = self.runner.run(sanitize_command(dev.path, action), timeout=60)
        if not start.ok:
            raise RuntimeError(f"sanitize failed to start: {start.stderr.strip() or start.rc}")
        sanact = sanact_for(action)
        self.emit("log", text=f"sanitize started (sanact={sanact} {action})")
        time.sleep(2.0)
        deadline = time.monotonic() + SANITIZE_TIMEOUT_S
        stop_requested = False
        while time.monotonic() < deadline:
            if self._cancel_requested() and not stop_requested:
                stop_requested = True
                self.emit(
                    "warning",
                    text="The controller continues independently. No later steps will run.",
                )
            log = self.runner.run(sanitize_log_command(dev.path), timeout=30)
            entry = parse_sanitize_log(log.stdout if log.ok else "")
            if entry.state not in ("success", "failed", "in-progress"):
                raise RuntimeError("Controller state unknown. Hardware may still be running.")
            if entry.state == "success":
                # The same path may now describe a different drive. Never emit
                # a successful terminal sample until its identity is verified.
                self._checked_device(
                    dev.path,
                    {
                        "device": dev.path,
                        "serial": dev.serial,
                        "model": dev.model,
                        "size_bytes": dev.size_bytes,
                    },
                )
            self.emit(
                "sanitize_progress",
                passno=pass_.n,
                percent=round(entry.percent, 2),
                sstat=entry.sstat,
                state=entry.state,
            )
            if entry.done:
                if entry.state != "success":
                    raise RuntimeError(
                        f"sanitize completed unsuccessfully (sstat=0x{entry.sstat:x})"
                    )
                if stop_requested or self._cancel_requested():
                    raise WipeCancelled(
                        "The controller finished. Cancellation stopped all remaining steps."
                    )
                self.emit("log", text="controller reports sanitize completed")
                return
            time.sleep(SANITIZE_POLL_S)
        raise RuntimeError("Controller status timed out. Hardware may still be running.")

    def _require_idle_controller(self, dev: DeviceInfo) -> None:
        status = self.runner.run(sanitize_log_command(dev.path), timeout=30)
        state = parse_sanitize_log(status.stdout if status.ok else "").state
        if state not in ("success", "never"):
            raise RuntimeError(f"Controller is not confirmed idle ({state}). No action sent.")

    def _emit_pass_progress(self, done: int, total: int, *, passno: int) -> None:
        self.emit(
            "pass_progress",
            passno=passno,
            bytes_done=done,
            bytes_total=total,
            percent=round(done * 100.0 / total, 2),
        )

    def _emit_verify_progress(self, done: int, total: int, *, passno: int) -> None:
        self.emit("verify_progress", passno=passno, checked=done, of=total)

    # -- run ------------------------------------------------------------------------

    def run(self) -> WipeSummary:
        started = time.monotonic()
        targets = self.cfg.targets
        if not targets and self.cfg.device:
            targets = [
                {
                    "device": self.cfg.device,
                    "steps": self.cfg.passes,
                    "model": self.cfg.model,
                    "serial": self.cfg.serial,
                    "size_bytes": self.cfg.size_bytes,
                }
            ]

        if not isinstance(targets, list) or any(not isinstance(t, dict) for t in targets):
            return WipeSummary(ok=False, device="", passes_total=0, errors=["invalid targets"])
        total_steps = sum(
            len(steps)
            for t in targets
            if isinstance((steps := t.get("steps", t.get("passes"))), list)
        )
        primary_dev = targets[0].get("device", self.cfg.device) if targets else self.cfg.device
        summary = WipeSummary(ok=False, device=primary_dev, passes_total=total_steps)

        if not targets:
            summary.errors.append("no target devices configured")
            return summary

        # Check confirmation word
        if self.cfg.confirmation_word != "DESTROY":
            summary.errors.append("confirmation mismatch: refusing")
            return summary

        # Never drop a missing target or silently treat duplicates as a set.
        target_devs = [t.get("device") for t in targets]
        confirmed = self.cfg.confirmation_devices or [self.cfg.confirmation_device]
        if (
            not all(isinstance(path, str) and path for path in target_devs)
            or len(set(target_devs)) != len(target_devs)
            or confirmed != target_devs
        ):
            summary.errors.append("confirmation mismatch: refusing")
            return summary

        known = {tool["id"] for tool in AVAILABLE_TOOLS} | {"sanitize"}
        for target in targets:
            steps = target.get("steps", target.get("passes"))
            if not isinstance(steps, list) or not steps or target.get("blockers"):
                summary.errors.append("empty or blocked plan: refusing")
                return summary
            if any(
                not isinstance(step, dict)
                or not isinstance(step.get("kind"), str)
                or step["kind"] not in known
                or step["kind"] in HELD_STEPS
                or step.get("supported", True) is not True
                for step in steps
            ):
                summary.errors.append("unknown or unsupported step: refusing")
                return summary

            if not verified_sequence([step["kind"] for step in steps]):
                summary.errors.append(READBACK_HOLD)
                return summary

        # Validate each target device before any action
        resolved_targets: list[tuple[dict, DeviceInfo]] = []
        for target_cfg in targets:
            dev_path = target_cfg.get("device", "")
            dev, err = self._resolve_device(dev_path)
            if dev is None:
                summary.errors.append(err or f"device resolution failed for {dev_path}")
                return summary
            # Real workers require the exact reviewed hardware snapshot.
            # In-process file fixtures may omit identity, but never override
            # a supplied capacity or serial.
            if (
                (self.cfg.dev_dir == "/dev" and not matches_identity(dev, target_cfg))
                or target_cfg.get("size_bytes") not in (None, dev.size_bytes)
                or target_cfg.get("serial") not in (None, dev.serial)
            ):
                summary.errors.append(f"device identity or capacity changed: {dev_path}")
                return summary
            verdict = check_device(
                dev,
                self.runner,
                allow_non_nvme=self.cfg.allow_non_nvme,
                unmount_planned=self.cfg.unmount_planned,
            )
            if not verdict.ok:
                summary.errors.extend(verdict.hard_blockers + verdict.soft_blockers)
                return summary
            for step in target_cfg.get("steps", target_cfg.get("passes", [])):
                kind, action = step["kind"], step.get("action")
                if kind == "nvme_reset" or (kind == "sanitize" and dev.is_nvme):
                    if not dev.is_nvme or (action is not None and action not in NVME_ACTIONS):
                        summary.errors.append("device and reviewed method do not match")
                        return summary
                    caps = self._caps(dev)
                    if not getattr(caps, (action or "block-erase").replace("-", "_"), False):
                        summary.errors.append("The reviewed hardware capability is unavailable.")
                        return summary
                elif kind in ("ata_erase", "sanitize"):
                    summary.errors.append(ATA_HOLD)
                    return summary
            resolved_targets.append((target_cfg, dev))

        if self.cfg.dry_run:
            summary.ok = True
            summary.warnings.append("dry run: no passes executed")
            summary.duration_s = time.monotonic() - started
            return summary

        is_multi_target = bool(self.cfg.targets)
        global_pass_counter = 0
        try:
            for t_idx, (target_cfg, initial_dev) in enumerate(resolved_targets):
                if self._cancel_requested():
                    raise WipeCancelled("cancelled between targets")

                dev_path = initial_dev.path
                if is_multi_target:
                    self.emit(
                        "target_start",
                        target_index=t_idx + 1,
                        targets_total=len(resolved_targets),
                        device=dev_path,
                    )

                expected = {
                    "device": initial_dev.path,
                    "serial": initial_dev.serial,
                    "model": initial_dev.model,
                    "size_bytes": initial_dev.size_bytes,
                }
                if self.cfg.unmount_planned and initial_dev.mounted:
                    # A previous target may have taken hours. A reused device
                    # path or mountpoint must not authorize a different disk.
                    mounts = sorted(set(initial_dev.mountpoints()), key=len, reverse=True)
                    for mp in mounts:
                        current, err = self._resolve_device(dev_path)
                        if current is None or not matches_identity(current, expected):
                            raise RuntimeError(err or "drive changed before unmount")
                        verdict = check_device(
                            current,
                            self.runner,
                            allow_non_nvme=self.cfg.allow_non_nvme,
                            unmount_planned=True,
                        )
                        if not verdict.ok or mp not in current.mountpoints():
                            raise RuntimeError("mounts changed before unmount. Rescan.")
                        if self._cancel_requested():
                            raise WipeCancelled("cancelled before unmount")
                        result = self.runner.run(["umount", mp], timeout=30)
                        if not result.ok:
                            raise RuntimeError(f"unmount failed: {mp}")
                        self.emit("log", text=f"umount {mp}: ok")

                target_size = initial_dev.size_bytes
                if not target_size:
                    raise RuntimeError(f"device {dev_path} reports zero size")

                steps_raw = target_cfg.get("steps") or target_cfg.get("passes") or []
                passes = [
                    Pass(
                        n=global_pass_counter + i + 1,
                        kind=p["kind"],
                        detail=p.get("detail", ""),
                        est_s=None,
                        action=p.get("action"),
                    )
                    for i, p in enumerate(steps_raw)
                ]

                for index, pass_ in enumerate(passes):
                    global_pass_counter += 1
                    if self._cancel_requested():
                        raise WipeCancelled("cancelled between passes")

                    # Check again before every open, including repeated subpasses
                    # and any retry after a refused direct I/O open.
                    checked = partial(self._checked_device, dev_path, expected)
                    fresh_dev = checked()
                    pass_fields = {
                        "passno": global_pass_counter,
                        "kind": pass_.kind,
                        "detail": pass_.detail,
                    }
                    if is_multi_target:
                        pass_fields["device"] = dev_path
                    self.emit("pass_start", **pass_fields)

                    if pass_.kind in ("nvme_reset", "sanitize"):
                        self._sanitize(fresh_dev, pass_)
                    elif pass_.kind == "shred":
                        stats = write_pattern(
                            fresh_dev.path,
                            "random",
                            total_bytes=target_size,
                            before_open=checked,
                            on_progress=partial(
                                self._emit_pass_progress, passno=global_pass_counter
                            ),
                            should_cancel=self._cancel_requested,
                        )
                        if stats.enospc_at_end or stats.bytes_written != target_size:
                            raise RuntimeError(f"incomplete write on {dev_path}")
                        self.emit(
                            "log",
                            text=(
                                f"pass {pass_.n} (shred) done on {dev_path}: "
                                f"{stats.bytes_written} bytes, direct={stats.used_direct}"
                            ),
                        )
                    elif pass_.kind in ("zeros", "ones"):
                        stats = write_pattern(
                            fresh_dev.path,
                            pass_.kind,
                            total_bytes=target_size,
                            before_open=checked,
                            on_progress=partial(
                                self._emit_pass_progress, passno=global_pass_counter
                            ),
                            should_cancel=self._cancel_requested,
                        )
                        if stats.enospc_at_end or stats.bytes_written != target_size:
                            raise RuntimeError(f"incomplete write on {dev_path}")
                        self.emit(
                            "log",
                            text=(
                                f"pass {pass_.n} ({pass_.kind}) done on {dev_path}: "
                                f"{stats.bytes_written} bytes, direct={stats.used_direct}"
                            ),
                        )
                    elif pass_.kind == "overwrite_x":
                        p_count = 3
                        patterns = ["random", "ones", "zeros"]
                        for p_idx in range(p_count):
                            if self._cancel_requested():
                                raise WipeCancelled("cancelled during overwrite_x")
                            pat = patterns[p_idx % len(patterns)]
                            self.emit(
                                "log",
                                text=f"overwrite pass {p_idx + 1}/{p_count} ({pat}) on {dev_path}",
                            )
                            write_pattern(
                                fresh_dev.path,
                                pat,
                                total_bytes=target_size,
                                before_open=checked,
                                on_progress=partial(
                                    self._emit_pass_progress, passno=global_pass_counter
                                ),
                                should_cancel=self._cancel_requested,
                            )
                    elif pass_.kind == "wipe_partitions":
                        if fresh_dev.mounted:
                            raise RuntimeError(
                                f"{dev_path} is mounted; refusing to delete partitions"
                            )
                        if fresh_dev.swap:
                            raise RuntimeError(
                                f"{dev_path} has active swap; refusing to delete partitions"
                            )
                        if self._cancel_requested():
                            raise WipeCancelled("cancelled before partition wipe")
                        self.emit("log", text=f"erasing partition table on {dev_path} (wipefs -a)")
                        wiped = self.runner.run(["wipefs", "-a", fresh_dev.path], timeout=60)
                        if not wiped.ok:
                            raise RuntimeError(
                                f"wipefs failed on {dev_path}: {wiped.stderr.strip() or wiped.rc}"
                            )
                        checked()
                        reread = self.runner.run(
                            ["blockdev", "--rereadpt", fresh_dev.path], timeout=30
                        )
                        if not reread.ok:
                            detail = reread.stderr.strip() or str(reread.rc)
                            summary.warnings.append(
                                f"blockdev --rereadpt failed on {dev_path}: {detail}"
                            )
                            self.emit(
                                "warning",
                                text=f"blockdev --rereadpt failed on {dev_path}: {detail}",
                            )
                            raise RuntimeError("The partition table update could not be verified.")
                        self.emit("log", text=f"partition table re-read on {dev_path}")
                    elif pass_.kind == "verify":
                        ok, mismatches = verify_pattern(
                            fresh_dev.path,
                            passes[index - 1].kind,
                            total_bytes=target_size,
                            should_cancel=self._cancel_requested,
                            on_progress=partial(
                                self._emit_verify_progress, passno=global_pass_counter
                            ),
                        )
                        summary.verify_ok = ok if summary.verify_ok is not False else False
                        summary.verify_mismatches.extend(mismatches[:64])
                        if not ok:
                            raise RuntimeError(
                                f"verification failed on {dev_path} ({len(mismatches)} blocks)"
                            )
                        res_label = "sample matched"
                        self.emit(
                            "log",
                            text=(
                                f"verification on {dev_path}: "
                                f"{res_label} ({len(mismatches)} blocks)"
                            ),
                        )
                    else:
                        raise RuntimeError(f"unknown pass kind {pass_.kind!r}")
                    summary.passes_done.append(global_pass_counter)

                summary.targets_done.append(dev_path)
                if is_multi_target:
                    self.emit("target_done", target_index=t_idx + 1, device=dev_path)

        except WipeCancelled as exc:
            summary.cancelled = True
            summary.warnings.append(str(exc))
        except Exception as exc:
            summary.errors.append(str(exc))

        summary.ok = (
            not summary.errors
            and not summary.cancelled
            and len(summary.passes_done) == total_steps
            and summary.verify_ok is not False
        )
        summary.duration_s = time.monotonic() - started
        return summary
