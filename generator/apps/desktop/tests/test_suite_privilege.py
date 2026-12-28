"""Root, the privilege banner's pkexec restart, and the worker command. See docs/tdd-plan.md."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chafftafarian import __version__
from chafftafarian.worker_spawn import (
    new_control_dir,
    probe_argv,
    real_appimage_path,
    relaunch_argv,
    worker_argv,
)

APPIMAGE_NAME = f"disknot-{__version__}-x86_64.AppImage"


def _pkexec() -> str:
    return "/usr/bin/pkexec" if Path("/usr/bin/pkexec").is_file() else "pkexec"


def test_versioned_image_beats_the_fuse_mount(tmp_path):
    image = tmp_path / APPIMAGE_NAME
    image.write_bytes(b"fake")
    mount = f"/tmp/.mount_Disknot/{APPIMAGE_NAME}"
    found = real_appimage_path(
        {"APPIMAGE": mount, "ARGV0": str(image), "OWD": str(tmp_path)},
    )
    assert found == str(image.resolve())
    assert "/.mount_" not in found
    assert found.endswith(APPIMAGE_NAME)


def test_relative_argv0_resolves_from_owd(tmp_path):
    image = tmp_path / APPIMAGE_NAME
    image.write_bytes(b"fake")
    found = real_appimage_path({"ARGV0": APPIMAGE_NAME, "OWD": str(tmp_path)})
    assert found == str(image.resolve())


def test_mount_only_path_is_rejected(tmp_path):
    found = real_appimage_path(
        {"APPIMAGE": f"/tmp/.mount_disknot/{APPIMAGE_NAME}", "OWD": str(tmp_path)},
    )
    assert found is None


def test_missing_image_file_is_rejected(tmp_path):
    missing = tmp_path / APPIMAGE_NAME
    found = real_appimage_path({"APPIMAGE": str(missing), "OWD": str(tmp_path)})
    assert found is None


def test_relaunch_argv_is_pkexec_and_extract_and_run(tmp_path):
    image = tmp_path / APPIMAGE_NAME
    image.write_bytes(b"fake")
    argv = relaunch_argv({"APPIMAGE": str(image), "OWD": str(tmp_path)})
    assert argv[0] == _pkexec()
    assert argv[1:3] == ["/bin/sh", "-c"]
    script = argv[-1]
    assert "APPIMAGE_EXTRACT_AND_RUN=1" in script
    assert APPIMAGE_NAME in script
    assert "/.mount_" not in script
    assert "-m" not in argv
    assert "setsid" in script


def test_relaunch_argv_falls_back_to_the_module(monkeypatch):
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.delenv("ARGV0", raising=False)
    argv = relaunch_argv({})
    assert argv[0] == _pkexec()
    assert "-m" in argv
    assert "chafftafarian" in argv
    assert "APPIMAGE_EXTRACT_AND_RUN=1" not in argv


def test_frozen_binary_outside_the_mount(tmp_path, monkeypatch):
    exe = tmp_path / "disknot"
    exe.write_bytes(b"x")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    argv = relaunch_argv({})
    assert argv == [_pkexec(), str(exe)]


def test_frozen_binary_inside_the_mount_is_not_used(tmp_path, monkeypatch):
    mount = Path("/tmp/.mount_disknot")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(mount / "disknot"))
    argv = relaunch_argv({})
    assert "-m" in argv
    assert "chafftafarian" in argv


def test_worker_argv_is_pkexec(tmp_path, monkeypatch):
    monkeypatch.delenv("APPIMAGE", raising=False)
    argv = worker_argv(tmp_path / "wipe.json")
    assert argv[0] == "pkexec"
    assert "--wipe-worker" in argv
    assert "--config" in argv
    assert "APPIMAGE_EXTRACT_AND_RUN=1" not in argv


def test_worker_argv_sets_extract_and_run_inside_an_appimage(tmp_path, monkeypatch):
    monkeypatch.setenv("APPIMAGE", str(tmp_path / APPIMAGE_NAME))
    argv = worker_argv(tmp_path / "wipe.json")
    assert argv[0] == "pkexec"
    assert "APPIMAGE_EXTRACT_AND_RUN=1" in argv
    assert "--wipe-worker" in argv


def test_relaunch_argv_forwards_display_env(tmp_path):
    image = tmp_path / APPIMAGE_NAME
    image.write_bytes(b"fake")
    argv = relaunch_argv(
        {
            "APPIMAGE": str(image),
            "OWD": str(tmp_path),
            "DISPLAY": ":0",
            "XAUTHORITY": "/home/test/.Xauthority",
            "WAYLAND_DISPLAY": "wayland-0",
        }
    )
    script = argv[-1]
    assert "DISPLAY=:0" in script
    assert "XAUTHORITY=/home/test/.Xauthority" in script
    assert "WAYLAND_DISPLAY=wayland-0" in script


def test_worker_argv_uses_real_appimage_outside_mount(tmp_path, monkeypatch):
    image = tmp_path / APPIMAGE_NAME
    image.write_bytes(b"fake")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/tmp/.mount_Disknot/usr/bin/chafftafarian")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    env = {"APPIMAGE": str(image), "OWD": str(tmp_path)}
    argv = worker_argv(tmp_path / "wipe.json", env=env)
    assert argv[0] == "pkexec"
    assert "APPIMAGE_EXTRACT_AND_RUN=1" in argv
    assert str(image.resolve()) in argv
    assert "/.mount_" not in " ".join(argv)


def test_worker_argv_omits_pkexec_when_already_root(tmp_path, monkeypatch):
    monkeypatch.delenv("APPIMAGE", raising=False)
    monkeypatch.delenv("ARGV0", raising=False)
    monkeypatch.delenv("FLATPAK_ID", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    argv = worker_argv(tmp_path / "wipe.json")
    assert argv[0] != "pkexec"
    assert "--wipe-worker" in argv


def test_worker_and_probe_argv_inside_flatpak(tmp_path, monkeypatch):
    monkeypatch.setattr("chafftafarian.worker_spawn.in_flatpak", lambda env=None: True)
    monkeypatch.setattr(
        "chafftafarian.worker_spawn.flatpak_host_app_path",
        lambda info_path=None: "/var/lib/flatpak/app/com.curbsoftware.Disknot/current/active/files",
    )
    w_argv = worker_argv(tmp_path / "wipe.json", env={"FLATPAK_ID": "com.curbsoftware.Disknot"})
    assert w_argv[:4] == [
        "flatpak-spawn",
        "--host",
        "pkexec",
        "/var/lib/flatpak/app/com.curbsoftware.Disknot/current/active/files/lib/disknot/chafftafarian",
    ]
    assert "--wipe-worker" in w_argv
    p_argv = probe_argv(env={"FLATPAK_ID": "com.curbsoftware.Disknot"})
    assert p_argv == [
        "flatpak-spawn",
        "--host",
        "pkexec",
        "/var/lib/flatpak/app/com.curbsoftware.Disknot/current/active/files/lib/disknot/chafftafarian",
        "--probe-devices",
    ]


def test_new_control_dir_inside_flatpak_uses_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("chafftafarian.worker_spawn.in_flatpak", lambda env=None: True)
    path = new_control_dir(env={"FLATPAK_ID": "com.curbsoftware.Disknot"})
    try:
        expected = tmp_path / ".local" / "state" / "chafftafarian" / "control"
        assert str(path).startswith(str(expected))
        assert (path.stat().st_mode & 0o777) == 0o700
    finally:
        path.rmdir()


def test_subprocess_runner_wraps_host_tools_in_flatpak(monkeypatch):
    import subprocess

    from chafftafarian.wipe.tools import SubprocessToolRunner

    seen = []

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        return FakeProc()

    monkeypatch.setattr("chafftafarian.wipe.tools.in_flatpak", lambda env=None: True)
    monkeypatch.setattr(subprocess, "run", fake_run)
    res = SubprocessToolRunner().run(["lsblk", "-Jb"])
    assert res.ok
    assert seen == [["flatpak-spawn", "--host", "lsblk", "-Jb"]]
    SubprocessToolRunner().run(["echo", "hi"])
    assert seen[-1] == ["echo", "hi"]


def test_control_dir_is_private():
    path = new_control_dir()
    try:
        mode = path.stat().st_mode & 0o777
        assert mode == 0o700
    finally:
        path.rmdir()


def _pyside_unavailable() -> str | None:
    try:
        import PySide6.QtCore  # noqa: F401
    except Exception as exc:
        return f"PySide6 cannot be imported: {exc!r}"
    return None


@pytest.fixture()
def api(tmp_path, monkeypatch):
    reason = _pyside_unavailable()
    if reason:
        pytest.skip(reason)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    from PySide6.QtCore import QCoreApplication

    QCoreApplication.instance() or QCoreApplication([])
    from chafftafarian.api import Api

    return Api()


def test_bootstrap_reports_root(api):
    boot = json.loads(api.getBootstrap())
    assert boot["root"] is (os.geteuid() == 0)
    assert "pkexec" in boot["tools"]
    assert "lsblk" in boot["tools"]


def test_relaunch_when_already_root(api, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    def explode(*args, **kwargs):
        raise AssertionError("already root must not spawn pkexec")

    monkeypatch.setattr("chafftafarian.api.subprocess.Popen", explode)
    out = json.loads(api.relaunchAsRoot())
    assert out == {"ok": True, "error": None, "already_root": True}


def test_relaunch_failure_stays_on_screen(api, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        "chafftafarian.api.relaunch_argv",
        lambda: ["/bin/sh", "-c", "echo polkit dismissed >&2; exit 126"],
    )
    out = json.loads(api.relaunchAsRoot())
    assert out["ok"] is False
    assert "polkit dismissed" in out["error"]


def test_relaunch_empty_pkexec_failure(api, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        "chafftafarian.api.relaunch_argv",
        lambda: ["/bin/sh", "-c", "exit 1"],
    )
    out = json.loads(api.relaunchAsRoot())
    assert out["ok"] is False
    assert out["error"] == "pkexec exited 1 with no message"


def test_relaunch_oserror(api, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    def boom(*args, **kwargs):
        raise OSError("pkexec missing")

    monkeypatch.setattr("chafftafarian.api.subprocess.Popen", boom)
    out = json.loads(api.relaunchAsRoot())
    assert out["ok"] is False
    assert "pkexec missing" in out["error"]


def test_relaunch_success_does_not_require_a_window(api, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("chafftafarian.api.relaunch_argv", lambda: ["/bin/true"])
    monkeypatch.setattr("PySide6.QtCore.QTimer.singleShot", lambda *args, **kwargs: None)
    out = json.loads(api.relaunchAsRoot())
    assert out["ok"] is True
    assert out["error"] is None
    assert "already_root" not in out
