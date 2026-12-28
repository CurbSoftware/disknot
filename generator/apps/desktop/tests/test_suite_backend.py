"""Api slots for drives, wipe plans, and start refusals. See docs/tdd-plan.md.

The runner is fake. These tests never open a block device and never call pkexec.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from suite_fakes import disk_node, part_node, scripted_runner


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


def test_device_list_returns_disks(api):
    api._runner = scripted_runner([disk_node(), disk_node("sda", tran="sata", model="Samsung")])
    out = json.loads(api.deviceList())
    assert out["error"] is None
    by_name = {dev["kname"]: dev for dev in out["devices"]}
    assert by_name["nvme1n1"]["path"] == "/dev/nvme1n1"
    assert by_name["nvme1n1"]["is_nvme"] is True
    assert by_name["nvme1n1"]["sanitize"]["block_erase"] is True
    assert by_name["nvme1n1"]["sanitize"]["crypto_erase"] is True
    assert by_name["sda"]["is_nvme"] is False
    assert by_name["sda"]["sanitize"] is None
    assert by_name["nvme1n1"]["os_disk"] is False


def test_device_list_surfaces_lsblk_errors(api):
    api._runner = scripted_runner(lsblk_rc=1, lsblk_stderr="lsblk: permission denied")
    out = json.loads(api.deviceList())
    assert out["devices"] == []
    assert "permission denied" in out["error"]


def test_device_list_surfaces_bad_json(api):
    api._runner = scripted_runner(lsblk_stdout="this is not json")
    out = json.loads(api.deviceList())
    assert out["devices"] == []
    assert out["error"] == "lsblk did not return JSON."


def test_device_list_when_lsblk_exits_quietly(api):
    api._runner = scripted_runner(lsblk_rc=2, lsblk_stderr="")
    out = json.loads(api.deviceList())
    assert out["devices"] == []
    assert out["error"] == "lsblk exited 2"


def test_device_list_when_lsblk_reports_no_disks(api):
    api._runner = scripted_runner([])
    out = json.loads(api.deviceList())
    assert out["devices"] == []
    assert out["error"] == "lsblk reported no whole disks."


def test_device_detail_missing(api):
    api._runner = scripted_runner([disk_node()])
    out = json.loads(api.deviceDetail("/dev/sdz"))
    assert "no device" in out["error"]


def test_device_detail_includes_sanitize_log(api):
    api._runner = scripted_runner([disk_node()])
    out = json.loads(api.deviceDetail("/dev/nvme1n1"))
    assert out["kname"] == "nvme1n1"
    assert out["last_sanitize"]["state"] == "success"
    assert out["last_sanitize"]["media_modified"] is True


def test_wipe_plan_for_a_listed_disk(api):
    api._runner = scripted_runner([disk_node(size=2_000_000_000)])
    out = json.loads(api.wipePlan(json.dumps({"device": "/dev/nvme1n1", "plan": "quick"})))
    assert "error" not in out
    assert [item["kind"] for item in out["passes"]] == ["sanitize", "zeros"]
    assert out["confirmation"] == {"word": "DESTROY", "device": "/dev/nvme1n1"}
    assert out["blockers"] == []


def test_wipe_plan_unknown_device(api):
    api._runner = scripted_runner([disk_node()])
    out = json.loads(api.wipePlan(json.dumps({"device": "/dev/sdz"})))
    assert out["error"] == "no device /dev/sdz"


def test_wipe_plan_lists_mount_blockers(api):
    node = disk_node(children=[part_node("nvme1n1p1", mountpoints=["/mnt/data"])])
    api._runner = scripted_runner([node])
    out = json.loads(
        api.wipePlan(json.dumps({"device": "/dev/nvme1n1", "plan": "standard", "unmount": False}))
    )
    assert any("mounted" in item for item in out["blockers"])
    assert [item["kind"] for item in out["passes"]] == ["sanitize", "zeros", "ones"]


def test_wipe_start_refuses_confirmation_mismatch(api):
    api._runner = scripted_runner([disk_node()])
    out = json.loads(
        api.wipeStart(
            json.dumps(
                {
                    "device": "/dev/nvme1n1",
                    "plan": "quick",
                    "confirm_word": "nope",
                    "confirm_device": "/dev/nvme1n1",
                }
            )
        )
    )
    assert out["ok"] is False
    assert "confirmation" in out["error"]
    assert api._wipe_proc is None


def test_wipe_start_refuses_blockers_without_spawning(api):
    node = disk_node(children=[part_node("nvme1n1p1", mountpoints=["/mnt/data"])])
    api._runner = scripted_runner([node])
    out = json.loads(
        api.wipeStart(
            json.dumps(
                {
                    "device": "/dev/nvme1n1",
                    "plan": "quick",
                    "confirm_word": "DESTROY",
                    "confirm_device": "/dev/nvme1n1",
                }
            )
        )
    )
    assert out["ok"] is False
    assert "mounted" in out["error"]
    assert api._wipe_proc is None


def test_wipe_start_unknown_device(api):
    api._runner = scripted_runner([disk_node()])
    out = json.loads(api.wipeStart(json.dumps({"device": "/dev/sdz", "confirm_word": "DESTROY"})))
    assert out["ok"] is False
    assert "no device" in out["error"]
    assert api._wipe_proc is None


def _reviewed_target(api, *steps):
    api._runner = scripted_runner([disk_node()])
    plan = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    target = plan["targets"][0]
    if steps:
        target["steps"] = list(steps)
    return target


def test_missing_target_never_produces_a_partial_preset(api):
    api._runner = scripted_runner([disk_node()])
    plan = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1", "/dev/nope"]'))
    assert "error" in plan and not plan.get("targets")


@pytest.mark.parametrize("step", [{}, {"kind": "unknown"}, {"kind": "ata_erase"}])
def test_custom_step_refusal_propagates_to_confirmation(api, step):
    target = _reviewed_target(api, step)
    result = json.loads(api.pipelinePlan(json.dumps({"targets": [target]})))
    assert result["blockers"]
    assert not result["targets"][0]["steps"][0]["supported"]


def test_missing_steps_and_duplicate_devices_are_blocked(api):
    target = _reviewed_target(api)
    target["steps"] = []
    assert json.loads(api.pipelinePlan(json.dumps({"targets": [target]})))["blockers"]
    assert "error" in json.loads(api.pipelinePlan(json.dumps({"targets": [target, target]})))


@pytest.mark.parametrize("field", ["model", "serial", "size_bytes"])
def test_replaced_drive_refused_before_starting_worker(api, field, monkeypatch):
    def refuse_start(*args, **kwargs):
        pytest.fail("the worker must never be created")

    monkeypatch.setattr("chafftafarian.api.WipeWorkerProc", refuse_start)
    target = _reviewed_target(api, {"kind": "zeros"})
    target[field] = 101 if field == "size_bytes" else "old"
    cfg = {"targets": [target], "confirm_word": "DESTROY", "confirm_devices": [target["device"]]}
    result = json.loads(api.wipeStart(json.dumps(cfg)))
    assert not result["ok"] and "identity" in result["error"]


@pytest.mark.parametrize(
    ("record", "rc", "success", "cancelled"),
    [
        (None, 0, False, False),
        ({"ok": False, "cancelled": True}, 0, False, True),
        ({"ok": True, "passes_done": [1], "passes_total": 2}, 0, False, False),
        ({"ok": True, "passes_done": [1], "passes_total": 1}, 1, False, False),
        ({"ok": True, "passes_done": [1], "passes_total": 1}, 0, True, False),
        ({"ok": True, "verify_ok": False, "passes_done": [1], "passes_total": 1}, 0, False, False),
    ],
)
def test_terminal_record_required_for_completion(api, record, rc, success, cancelled):
    events = []
    api.reportReady.connect(lambda channel, raw: events.append((channel, json.loads(raw))))
    if record is not None:
        api._on_wipe_event(json.dumps({"event": "done", **record}))
    api._on_wipe_finished(rc)
    assert events[-1][0] == "wipe.summary"
    assert events[-1][1]["ok"] is success
    assert events[-1][1]["cancelled"] is cancelled
    api._on_wipe_finished(0)
    assert events[-1][1]["ok"] is False


@pytest.mark.parametrize(
    ("field", "action"), [("1", "crypto-erase"), ("2", "block-erase"), ("4", "overwrite")]
)
def test_controller_bits_survive_every_review(api, field, action):
    api._runner = scripted_runner([disk_node()], id_ctrl=f"sanicap : {field}\nnn : 1\ncmic : 0\n")
    legacy = json.loads(api.wipePlan('{"device":"/dev/nvme1n1","plan":"quick"}'))
    preset = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    reviewed = json.loads(api.pipelinePlan(json.dumps(preset)))
    assert legacy["passes"][0]["action"] == action
    for plan in (preset, reviewed):
        assert not plan["blockers"]
        assert plan["targets"][0]["steps"][0]["action"] == action


@pytest.mark.parametrize(
    "scope", ["", "nn : 2\ncmic : 0", "nn : 1\ncmic : 1", "nn : 1\nnn : 1\ncmic : 0"]
)
def test_ambiguous_namespace_scope_blocks_approval(api, scope):
    api._runner = scripted_runner([disk_node()], id_ctrl=f"sanicap : 7\n{scope}")
    preset = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert any("namespace" in message for message in preset["blockers"])
    assert json.loads(api.pipelinePlan(json.dumps(preset)))["blockers"]


def test_visible_siblings_block_approval_even_if_identify_claims_one_namespace(api):
    api._runner = scripted_runner([disk_node(), disk_node("nvme1n2")])
    preset = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert any("scope" in message.lower() for message in preset["blockers"])


@pytest.mark.parametrize(
    "status", ["", "sprog : 65535", "sprog : 10\nsstat : 2", "sprog : 3\nsstat : 7"]
)
def test_unknown_or_running_controller_prevents_any_step(api, status):
    api._runner = scripted_runner([disk_node()], sanitize_log=status)
    preset = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert preset["blockers"]
    assert json.loads(api.pipelinePlan(json.dumps(preset)))["blockers"]


def test_subprocess_exit_does_not_free_slot_before_queued_summary(api, monkeypatch):
    from PySide6.QtCore import QObject, Signal

    class Delayed(QObject):
        workerEvent = Signal(str)
        finished = Signal(int)

        def __init__(self, config, parent):
            super().__init__(parent)

        def start(self):
            pass

        def is_busy(self):
            return False  # exited, signals are still queued

    monkeypatch.setattr("chafftafarian.api.WipeWorkerProc", Delayed)
    monkeypatch.setattr(api, "_open_wipe_log", lambda path: None)
    summaries = []
    api.reportReady.connect(lambda channel, raw: summaries.append((api._busy(), json.loads(raw))))
    api._start_reviewed_worker({}, "fixture")
    first = api._wipe_proc
    assert api._busy() and json.loads(api.wipeStart("{}"))["error"] == "busy"
    first.workerEvent.emit('{"event":"done","ok":false,"cancelled":true}')
    first.finished.emit(0)
    assert summaries[0][0] and summaries[0][1]["cancelled"]
    assert not api._busy()
    api._start_reviewed_worker({}, "fixture")
    second = api._wipe_proc
    # Simulate an event queued before disconnect, delivered after the next start.
    first.workerEvent.connect(api._on_wipe_event)
    first.finished.connect(api._on_wipe_finished)
    first.workerEvent.emit('{"event":"done","ok":true}')
    first.finished.emit(0)
    assert api._wipe_proc is second and api._wipe_result is None
    assert len(summaries) == 1
    second.finished.emit(1)
    assert len(summaries) == 2 and not summaries[-1][1]["ok"]


def test_failed_start_releases_slot_and_transport_files(api, monkeypatch, tmp_path):
    from chafftafarian.worker_spawn import WipeWorkerProc

    monkeypatch.setattr("chafftafarian.worker_spawn.new_control_dir", lambda: tmp_path)
    monkeypatch.setattr(api, "_open_wipe_log", lambda path: None)

    def refuse(proc):
        raise OSError("fixture launch failure")

    monkeypatch.setattr(WipeWorkerProc, "start", refuse)
    with pytest.raises(OSError, match="fixture launch failure"):
        api._start_reviewed_worker({}, "fixture")
    assert api._wipe_proc is None and not (tmp_path / "wipe.json").exists()


def test_shutdown_timeout_neither_terminates_nor_claims_hardware_cancel(
    api, monkeypatch, tmp_path, capsys
):
    import subprocess

    from chafftafarian.worker_spawn import WipeWorkerProc

    class Monitoring:
        def poll(self):
            return None

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("fixture", timeout)

        def terminate(self):
            pytest.fail("A monitoring timeout must not terminate the worker.")

    monkeypatch.setattr("chafftafarian.worker_spawn.new_control_dir", lambda: tmp_path)
    proc = WipeWorkerProc({}, api)
    proc._proc = Monitoring()
    proc.shutdown()
    assert proc.cancel_sent and proc.is_busy()
    assert "unconfirmed" in capsys.readouterr().err


@pytest.mark.parametrize("nested", [False, True])
def test_missing_mount_evidence_keeps_display_but_blocks_approval(api, nested):
    node = disk_node()
    if nested:
        node["children"] = [{"name": "nvme1n1p1", "mountpoints": [123]}]
    else:
        del node["mountpoints"]
    api._runner = scripted_runner([node])
    displayed = json.loads(api.deviceList())["devices"]
    assert len(displayed) == 1 and not displayed[0]["mounts_verified"]
    plan = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert any("Mount information" in reason for reason in plan["blockers"])


@pytest.mark.parametrize("kind", ["chaff_create", "chaff_delete", "ata_erase"])
def test_held_methods_never_reach_an_armed_plan(api, kind):
    reviewed = _reviewed_target(api, {"kind": kind})
    proposal = json.loads(api.pipelinePlan(json.dumps({"targets": [reviewed]})))
    assert proposal["blockers"] and not proposal["targets"][0]["steps"][0]["supported"]
    preset = json.loads(api.pipelinePresets("laptop_sale", '["/dev/nvme1n1"]'))
    assert preset["blockers"] and preset["targets"][0]["blockers"]


def test_quick_controller_result_does_not_claim_pattern_verification(api):
    reviewed = _reviewed_target(api)
    assert [s["kind"] for s in reviewed["steps"]] == ["nvme_reset"]
    reviewed["steps"].append({"kind": "verify"})
    proposal = json.loads(api.pipelinePlan(json.dumps({"targets": [reviewed]})))
    assert any("sampled check" in b for b in proposal["blockers"])


@pytest.mark.parametrize("legacy", [True, False])
def test_private_control_directory_round_trip(api, legacy, monkeypatch, tmp_path):
    from chafftafarian.wipe.orchestrator import WipeConfig, WipeOrchestrator
    from chafftafarian.wipe.worker import load_config
    from chafftafarian.worker_spawn import WipeWorkerProc

    class FakeProcess:
        def poll(self):
            return None

    monkeypatch.setattr("chafftafarian.worker_spawn.new_control_dir", lambda: tmp_path)
    payload = {"control_dir": "/ignored", "confirmation_word": ""}
    if legacy:
        payload.update({"device": "fixture", "passes": [], "confirmation_device": ""})
    else:
        payload.update({"targets": []})
    proc = WipeWorkerProc(payload, api)
    config = WipeConfig.from_dict(load_config(tmp_path / "wipe.json"))
    assert config.control_dir == str(tmp_path)
    proc._proc = FakeProcess()
    monitor = WipeOrchestrator(config, scripted_runner([]), lambda *a, **kw: None)
    assert not monitor._cancel_requested()
    assert proc.request_cancel() and monitor._cancel_requested()


def test_probe_devices_refuses_non_root(monkeypatch, capsys):
    from chafftafarian.wipe import probe

    monkeypatch.setattr("chafftafarian.wipe.probe.os.getuid", lambda: 1000)
    assert probe.main() == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "root" in out["error"]


def test_probe_devices_and_api_fallback_for_read_only_view(api, monkeypatch):
    from chafftafarian.wipe import probe
    from chafftafarian.wipe.tools import ToolResult
    from suite_fakes import ScriptedRunner

    # Root probe captures real NVMe caps + SMART.
    root_runner = scripted_runner(
        [disk_node(size=2_000_000_000)],
        id_ctrl="sanicap : 0x60000002\nnn : 1\ncmic : 0\n",
        sanitize_log="sprog : 65535\nsstat : 0x1\n",
    )
    snap = probe.probe_devices(root_runner)
    assert snap["ok"] is True
    assert snap["devices"]["/dev/nvme1n1"]["serial"] == "SER1"
    assert snap["devices"]["/dev/nvme1n1"]["id_ctrl"]["rc"] == 0

    # Unprivileged runner sees lsblk/findmnt but gets Permission denied from nvme.
    def unpriv_respond(argv):
        if argv[0] == "lsblk" and "-s" in argv:
            return ToolResult(0, "sdz disk", "")
        if argv[0] == "lsblk":
            return ToolResult(0, json.dumps({"blockdevices": [disk_node(size=2_000_000_000)]}), "")
        if argv[0] == "findmnt":
            return ToolResult(0, "/dev/sdz1" if argv[-1] == "/" else "", "")
        if argv[0] == "nvme" and "id-ctrl" in argv:
            return ToolResult(1, "", "/dev/nvme1n1: Permission denied")
        if argv[0] == "nvme" and "sanitize-log" in argv:
            return ToolResult(1, "", "/dev/nvme1n1: Permission denied")
        if argv[0] == "nvme":
            return ToolResult(0, '{"Devices":[]}', "")
        return ToolResult(0, "", "")

    api._runner = ScriptedRunner(unpriv_respond)
    # Without probe: clear permission-denied blocker.
    before = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert any("Root privileges are required" in b for b in before["blockers"])

    # With matching probe: full NVMe block_erase capability surfaces.
    api._privileged_probe = snap["devices"]
    listed = json.loads(api.deviceList())
    caps = listed["devices"][0]["sanitize"]
    assert caps["block_erase"] is True and caps["crypto_erase"] is False
    after = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert after["blockers"] == []

    # If the live serial changes, cached probe is ignored.
    def swapped_respond(argv):
        if argv[0] == "lsblk" and "-s" not in argv:
            node = disk_node(size=2_000_000_000)
            node["serial"] = "DIFFERENT"
            return ToolResult(0, json.dumps({"blockdevices": [node]}), "")
        return unpriv_respond(argv)

    api._runner = ScriptedRunner(swapped_respond)
    swapped = json.loads(api.pipelinePresets("quick_wipe", '["/dev/nvme1n1"]'))
    assert any("Root privileges are required" in b for b in swapped["blockers"])


def test_api_probe_privileged_stores_result(api, monkeypatch):
    import io

    class FakeProc:
        def __init__(self, payload: str, rc: int = 0, stderr: str = ""):
            self.stdout = io.StringIO(payload)
            self.stderr = io.StringIO(stderr)
            self.returncode = rc

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("chafftafarian.api.probe_argv", lambda: ["/bin/true"])
    monkeypatch.setattr(
        "chafftafarian.api.subprocess.Popen",
        lambda *a, **kw: FakeProc(json.dumps({"ok": True, "devices": {"/dev/nvme1n1": {}}})),
    )
    out = json.loads(api.probePrivileged())
    assert out == {"ok": True, "error": None}
    assert api._privileged_probe == {"/dev/nvme1n1": {}}

    monkeypatch.setattr(
        "chafftafarian.api.subprocess.Popen",
        lambda *a, **kw: FakeProc("", rc=126, stderr="polkit dismissed"),
    )
    failed = json.loads(api.probePrivileged())
    assert failed["ok"] is False and "polkit dismissed" in failed["error"]
    assert api._privileged_probe is None
