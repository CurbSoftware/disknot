"""worker_spawn.py: launch the root wipe worker through pkexec, and read
its JSONL event stream.

Why `pkexec env ...`: pkexec scrubs the environment, so anything the child
needs rides argv or an explicit `env` invocation. In an AppImage the
runtime FUSE-mounts as the invoking user: a root re-exec fails before
AppRun ever runs: so the frozen form sets APPIMAGE_EXTRACT_AND_RUN=1,
which makes the runtime extract to a temp dir instead of mounting. The
extract costs seconds; a wipe costs hours.

Cancellation is a control file, not a signal: the GUI (unprivileged) cannot
signal a root process, but both sides can see a file in a directory the
GUI created with 0700.
"""

from __future__ import annotations

import configparser
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from .wipe.protocol import read_events
from .wipe.tools import in_flatpak

_DISPLAY_ENV_KEYS = (
    "DISPLAY",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "QT_QPA_PLATFORM",
    "XDG_CURRENT_DESKTOP",
    "DBUS_SESSION_BUS_ADDRESS",
)


def flatpak_host_app_path(info_path: Path = Path("/.flatpak-info")) -> str | None:
    """Return the host filesystem path of this Flatpak's /app tree."""
    if not info_path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(info_path, encoding="utf-8")
    except (configparser.Error, OSError):
        return None
    value = parser.get("Instance", "app-path", fallback="").strip()
    return value or None


def _display_env_pairs(env: Mapping[str, str]) -> list[str]:
    return [f"{key}={env[key]}" for key in _DISPLAY_ENV_KEYS if env.get(key)]


def _outside_mount(path: Path) -> bool:
    text = str(path)
    return "/.mount_" not in text and not text.startswith("/tmp/.mount")


def real_appimage_path(
    env: Mapping[str, str] | None = None, argv0: str | None = None
) -> str | None:
    """The AppImage file on a normal filesystem, not the FUSE mount."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    candidates: list[str] = []
    for key in ("APPIMAGE", "ARGV0"):
        value = env_map.get(key)
        if value:
            candidates.append(value)
    if argv0:
        candidates.append(argv0)
    owd = env_map.get("OWD") or env_map.get("PWD") or os.getcwd()
    for raw in candidates:
        if not raw or raw.startswith("-"):
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = Path(owd) / path
        try:
            path = path.resolve()
        except OSError:
            continue
        if not _outside_mount(path) or not path.is_file():
            continue
        return str(path)
    return None


def relaunch_argv(env: Mapping[str, str] | None = None, argv0: str | None = None) -> list[str]:
    """pkexec command that prompts, then starts this app as root.

    The elevated AppImage is started from the real file and detached, so
    it keeps running after this process exits. A path inside /tmp/.mount_*
    is never used.
    """
    env_map: Mapping[str, str] = os.environ if env is None else env
    display_pairs = _display_env_pairs(env_map)
    pkexec = "/usr/bin/pkexec" if Path("/usr/bin/pkexec").is_file() else "pkexec"
    target = real_appimage_path(env_map, argv0)
    if target:
        quoted = shlex.quote(target)
        env_args = " ".join(
            ["APPIMAGE_EXTRACT_AND_RUN=1", *(shlex.quote(pair) for pair in display_pairs)]
        )
        script = "\n".join(
            [
                "set -eu",
                "log=$(mktemp /tmp/disknot-root.XXXXXX.log)",
                f"/usr/bin/env {env_args} setsid {quoted} "
                '</dev/null >"$log" 2>&1 &',
                "pid=$!",
                "sleep 2",
                'if kill -0 "$pid" 2>/dev/null; then',
                "  exit 0",
                "fi",
                'echo "elevated Disknot exited before the window opened" >&2',
                'cat "$log" >&2 || true',
                "exit 1",
            ]
        )
        return [pkexec, "/bin/sh", "-c", script]
    exe = sys.executable
    frozen = bool(getattr(sys, "frozen", False))
    if frozen and _outside_mount(Path(exe)):
        if display_pairs:
            return [pkexec, "/usr/bin/env", *display_pairs, exe]
        return [pkexec, exe]
    src = Path(__file__).resolve().parents[1]
    return [
        pkexec,
        "/usr/bin/env",
        *display_pairs,
        f"PYTHONPATH={src}",
        exe,
        "-m",
        "chafftafarian",
    ]


def relaunch_as_root() -> tuple[bool, str]:
    """Block until polkit finishes. Do not treat a still-open dialog as success."""
    if os.geteuid() == 0:
        return True, ""
    argv = relaunch_argv()
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return False, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if not detail:
            detail = f"pkexec exited {proc.returncode} with no message"
        return False, detail
    return True, ""


def _elevated_self_argv(
    extra_args: list[str], env: Mapping[str, str] | None = None
) -> list[str]:
    """Build a root command invoking this app's headless entry point."""
    env_map: Mapping[str, str] = os.environ if env is None else env
    if in_flatpak(env_map):
        host_app = flatpak_host_app_path()
        host_exe = f"{host_app}/lib/disknot/chafftafarian" if host_app else sys.executable
        return ["flatpak-spawn", "--host", "pkexec", host_exe, *extra_args]

    already_root = env is None and os.geteuid() == 0
    prefix: list[str] = [] if already_root else ["pkexec", "env"]
    real_image = real_appimage_path(env_map)
    if real_image:
        if prefix:
            prefix.append("APPIMAGE_EXTRACT_AND_RUN=1")
            return [*prefix, real_image, *extra_args]
        return ["env", "APPIMAGE_EXTRACT_AND_RUN=1", real_image, *extra_args]

    if env_map.get("APPIMAGE") and prefix:
        prefix.append("APPIMAGE_EXTRACT_AND_RUN=1")

    exe = sys.executable
    frozen = bool(getattr(sys, "frozen", False))
    if frozen and _outside_mount(Path(exe)):
        return [*prefix, exe, *extra_args]
    src = Path(__file__).resolve().parents[1]
    if frozen and not prefix:
        return [exe, *extra_args]
    if prefix:
        return [*prefix, f"PYTHONPATH={src}", exe, "-m", "chafftafarian", *extra_args]
    return [exe, "-m", "chafftafarian", *extra_args]


def worker_argv(config_path: Path, env: Mapping[str, str] | None = None) -> list[str]:
    """The command line that re-executes this app as the root wipe worker."""
    return _elevated_self_argv(["--wipe-worker", "--config", str(config_path)], env=env)


def probe_argv(env: Mapping[str, str] | None = None) -> list[str]:
    """The command line that re-executes this app for read-only root probing."""
    return _elevated_self_argv(["--probe-devices"], env=env)


def new_control_dir(env: Mapping[str, str] | None = None) -> Path:
    """0700 dir the GUI owns; the worker watches <dir>/cancel, the config
    lives at <dir>/wipe.json. Inside Flatpak, place it under ~/.local/state so
    the host root worker and the sandbox see the same path."""
    if in_flatpak(env):
        parent = Path.home() / ".local" / "state" / "chafftafarian" / "control"
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        d = Path(tempfile.mkdtemp(prefix="chafftafarian-wipe-", dir=parent))
    else:
        d = Path(tempfile.mkdtemp(prefix="chafftafarian-wipe-"))
    os.chmod(d, 0o700)
    return d


class WipeWorkerProc(QObject):
    """One worker at a time. Mirrors the single-flight discipline of the
    chaff adapter: the bridge exposes one `busy`."""

    # NOT `event`: that name collides with QObject.event()
    workerEvent = Signal(str)  # one JSON event per line
    finished = Signal(int)  # worker exit code

    def __init__(self, config: dict, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.control_dir = new_control_dir()
        self.config = {**config, "control_dir": str(self.control_dir)}
        config_path = self.control_dir / "wipe.json"
        with config_path.open("x", encoding="utf-8") as handle:
            json.dump(self.config, handle)
        self._proc: subprocess.Popen | None = None
        self._cancel_sent = False

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        config_path = self.control_dir / "wipe.json"
        self._proc = subprocess.Popen(
            worker_argv(config_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,  # worker tracebacks ride the stream
            text=True,
            cwd="/",
        )
        threading.Thread(target=self._read, daemon=True, name="wipe-worker-reader").start()

    @property
    def cancel_sent(self) -> bool:
        return self._cancel_sent

    def request_cancel(self) -> bool:
        """Touch the cancel file. Returns False when there is nothing to
        cancel or a cancel was already sent."""
        if self._proc is None or self._proc.poll() is not None or self._cancel_sent:
            return False
        (self.control_dir / "cancel").write_text("cancel")
        self._cancel_sent = True
        return True

    def is_busy(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def shutdown(self) -> None:
        """App-exit path: request cancel and give the worker a grace period."""
        proc = self._proc
        if proc is not None and proc.poll() is None:
            self.request_cancel()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # A controller can continue after the host exits. Do not kill
                # its monitor or claim cancellation when no terminal record exists.
                print("Worker still running. Hardware status is unconfirmed.", file=sys.stderr)

    # -- reader ----------------------------------------------------------------

    def _read(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for event in read_events(proc.stdout):
            self.workerEvent.emit(json.dumps(event, default=str))
        rc = proc.wait()
        self.finished.emit(rc)
        self.discard_config()

    def discard_config(self) -> None:
        """Remove private transport files only after exit or a failed start."""
        if self.is_busy():
            return
        try:
            (self.control_dir / "wipe.json").unlink(missing_ok=True)
            (self.control_dir / "cancel").unlink(missing_ok=True)
            self.control_dir.rmdir()
        except OSError:
            pass  # leftover temp dir is harmless
