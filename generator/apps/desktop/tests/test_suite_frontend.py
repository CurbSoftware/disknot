"""Headless UI for drives, chaff cards, sanitize, and the privilege banner.

Node hosts the page. Pytest owns the assertions. No second test framework,
no display, no pkexec. See docs/tdd-plan.md.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parent / "frontend_harness.mjs"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

NVME = {
    "kname": "nvme1n1",
    "path": "/dev/nvme1n1",
    "model": "WD SN770",
    "transport": "nvme",
    "size_bytes": 1000204886016,
    "serial": "SER1",
    "is_nvme": True,
    "os_disk": False,
    "swap": False,
    "mounted": False,
    "partitions": [{"name": "nvme1n1p1", "fstype": "ext4", "mountpoints": [], "size_bytes": 10}],
    "sanitize": {
        "supported": True,
        "block_erase": True,
        "crypto_erase": True,
        "overwrite": False,
    },
}

OS_DISK = {
    **NVME,
    "kname": "nvme0n1",
    "path": "/dev/nvme0n1",
    "model": "OS Drive",
    "os_disk": True,
    "mounted": True,
    "serial": "OS",
}


def pipeline_fixture(**overrides):
    target = {
        "device": NVME["path"],
        "model": NVME["model"],
        "serial": NVME["serial"],
        "disk_type": "nvme_with_reset",
        "size_bytes": NVME["size_bytes"],
        "steps": [
            {
                "n": 1,
                "kind": "nvme_reset",
                "detail": "block erase",
                "est_s": None,
                "action": "block-erase",
                "supported": True,
            },
            {
                "n": 2,
                "kind": "zeros",
                "detail": "overwrite with zeros",
                "est_s": 60,
                "supported": True,
            },
        ],
        "blockers": [],
        **overrides,
    }
    plan = {"targets": [target], "blockers": []}
    return {
        "deviceList": {"devices": [NVME], "error": None},
        "state": {"pendingDevices": [NVME["path"]], "pendingDriveIdentities": [NVME]},
        "pipelinePresets": plan,
        "pipelinePlan": plan,
    }


DETAIL = {
    **NVME,
    "last_sanitize": {"state": "success", "media_modified": True, "percent": 100},
    "smart": {"passed": True, "temperature_c": 36, "firmware": "731030WD"},
    "smart_error": None,
}


def ui(scenario: str, fixture: dict | None = None) -> dict:
    env = os.environ.copy()
    env["DISKNOT_UI_SCENARIO"] = scenario
    env["DISKNOT_UI_FIXTURE"] = json.dumps(fixture or {})
    proc = subprocess.run(
        [NODE, str(HARNESS)],
        cwd=HARNESS.parent,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_copy_strings():
    got = ui("copy")
    assert "Attached disks" in got["drivesLede"]
    assert "does not wipe a disk" in got["chaffLede"]
    assert "destroys a whole disk" in got["sanitizeLede"]
    assert got["driveIs"].startswith("This drive is /dev/nvme1n1")
    assert "1.0 TiB" in got["driveIs"]
    assert "running OS" in got["roleOs"]
    assert "active swap" in got["roleSwap"]
    assert "mounted" in got["roleMounted"]
    assert "not the OS disk" in got["roleFree"]
    assert "block erase" in got["sanitize"]
    assert "could not be probed" in got["sanitizeBlind"]
    assert "not NVMe" in got["notNvme"]
    assert got["modes"]["exact"].startswith("This mode writes")
    assert "Job" not in got["modes"]["exact"]
    assert "reproducible" in got["seed"]["headline"]
    assert "free space that must remain" in got["reserve"]["headline"]
    assert got["disclaimer"]["headline"] == "Chaff is not sanitization"
    assert "six passes" in got["plans"]["paranoid"]
    assert "DESTROY" in got["arm"]
    assert "/dev/nvme1n1" in got["arm"]
    assert "left zeroed" in got["afterZero"]
    assert "problems" in got["afterFail"]
    assert "mounted at /mnt/data" in got["partitionMounted"]
    assert "not mounted" in got["partitionIdle"]
    for key in ("realistic-desktop", "office-workstation", "storage-test"):
        assert key in got["profiles"]
    assert set(got["layouts"]) == {"realistic", "simple", "flat"}
    assert set(got["completions"]) == {"keep", "delete", "trash"}


def test_drives_render_disks():
    got = ui("drives", {"deviceList": {"devices": [NVME], "error": None}})
    assert "WD SN770" in got["list"]
    assert "/dev/nvme1n1" in got["list"]
    assert "UNMOUNTED" in got["list"]
    assert "1 DISK" in got["chip"]
    assert got["refreshDisabled"] == "false"
    assert "deviceList" in got["calls"]


def test_drives_os_disk_has_no_sanitize_button():
    got = ui("drives", {"deviceList": {"devices": [OS_DISK, NVME], "error": None}})
    assert "OS DISK" in got["list"]
    assert "2 DISKS" in got["chip"]
    assert got["list"].count("Sanitize this drive") == 1
    assert "MOUNTED" in got["list"]


def test_drives_lsblk_error():
    got = ui(
        "drives",
        {"deviceList": {"devices": [], "error": "lsblk: permission denied"}},
    )
    assert "Could not list disks" in got["list"]
    assert "lsblk: permission denied" in got["list"]
    assert "NO DISKS SEEN" in got["chip"]


def test_drives_empty_scan():
    got = ui("drives", {"deviceList": {"devices": [], "error": None}})
    assert "Could not list disks" in got["list"]
    assert "Disk scan returned nothing." in got["list"]


def test_drives_missing_tools_chip():
    got = ui(
        "drives",
        {
            "deviceList": {"devices": [NVME], "error": None},
            "state": {"toolsMissing": ["pkexec", "nvme"]},
        },
    )
    assert "TOOLS MISSING" in got["chip"]
    assert "PKEXEC" in got["chip"]
    assert "NVME" in got["chip"]


def test_drives_inspect():
    got = ui(
        "drives-inspect",
        {
            "deviceList": {"devices": [NVME], "error": None},
            "deviceDetail": DETAIL,
        },
    )
    assert "SMART PASSED" in got["inspect"]
    assert "LAST: SUCCESS" in got["inspect"]
    assert "731030WD" in got["inspect"]
    assert "deviceDetail" in got["calls"]


def test_chaff_cards_job_preflight_ground_rules():
    got = ui("chaff")
    assert "Job" in got["form"]
    assert "WHAT TO GENERATE AND WHERE" in got["form"]
    assert "Preflight" in got["form"]
    assert "small test file" in got["form"]
    assert "16 MiB" in got["form"]
    assert 'for="ch-amount"' in got["form"]
    assert "NOT RUN YET" in got["preflight"]
    assert "Changes require a new check" in got["preflight"]
    assert "Ground rules" in got["edu"]
    assert "Use a seed for reproducible test data" in got["edu"]
    assert "Zero is a fixed seed" in got["form"] and "Zero is a fixed seed" in got["edu"]
    assert "random" not in got["form"].lower()
    assert "This reserve is free space that must remain" in got["edu"]
    assert "Chaff is not sanitization" in got["edu"]
    assert "chaffStart" not in got["calls"]


def test_chaff_preflight_refused():
    got = ui(
        "chaff-preflight",
        {"chaffPreflight": {"ok": False, "error": "Permission denied writing to /mnt/ro"}},
    )
    assert "REFUSED" in got["preflight"]
    assert "Permission denied writing to /mnt/ro" in got["preflight"]
    assert "chaffPreflight" in got["calls"]


def test_chaff_preflight_clear():
    got = ui(
        "chaff-preflight",
        {
            "chaffPreflight": {
                "ok": True,
                "target_path": "/srv/chaff",
                "requested_bytes": 1048576,
                "free_bytes": 99999999999,
                "reserve_bytes": 2000000000,
                "estimated_file_count": 12,
                "formats": ["txt", "pdf"],
                "projected_remaining_bytes": 80000000000,
                "warnings": [],
            }
        },
    )
    assert "WHAT THE ENGINE SEES" in got["preflight"]
    assert "CLEAR" in got["preflight"]
    assert "/srv/chaff" in got["preflight"]
    assert "txt" in got["preflight"]


def test_chaff_preflight_notes():
    got = ui(
        "chaff-preflight",
        {
            "chaffPreflight": {
                "ok": True,
                "target_path": "/srv/chaff",
                "requested_bytes": 1048576,
                "free_bytes": 99999999999,
                "reserve_bytes": 2000000000,
                "estimated_file_count": 3,
                "formats": ["txt"],
                "warnings": ["low space"],
            }
        },
    )
    assert "NOTES" in got["preflight"]
    assert "low space" in got["preflight"]


def test_chaff_amount_mode_switches():
    got = ui("chaff-mode")
    assert "Percent of free" in got["form"]
    assert "percent free" in got["form"]


def test_chaff_start_without_target_does_not_probe_the_working_directory():
    got = ui("chaff-start")
    assert "NOT RUN YET" in got["preflight"]
    assert "chaffStart" not in got["calls"]
    assert "chaffPreflight" not in got["calls"]


def test_chaff_edits_picker_mode_and_autofill_invalidate_approval():
    got = ui("chaff-flow-edits")
    assert got["initialChecks"] == 0 and got["initialDisabled"]
    assert got["blocked"] == [True] * 12
    assert got["percent"] == "1" and got["picked"] == "/picked"
    assert not got["starts"]


def test_chaff_concurrent_checks_keep_latest_only_and_refusal_consumes_approval():
    got = ui("chaff-flow-pending")
    assert got["checking"] and got["ready"] and got["blocked"]
    assert len(got["checks"]) == 2
    assert "/latest" in got["preview"] and "/fixture" not in got["preview"]
    assert "&lt;span class=" not in got["preview"]
    assert got["starts"] == [got["checks"][1]]
    assert "synthetic refusal" in got["refusal"]


def test_chaff_refuses_missing_wrong_or_failed_preflight_results():
    got = ui("chaff-flow-refusals")
    assert all("REFUSED" in card for card in got["reasons"])
    assert "offline" in got["reasons"][0]
    assert "permission denied" in got["reasons"][2]
    assert not got["starts"]


def test_chaff_prevents_overlapping_starts_and_preserves_failure_before_reply():
    got = ui("chaff-flow-start")
    assert got["locked"] and got["disabled"] and got["retry"]
    assert len(got["checks"]) == 1 and got["checks"] == got["starts"]
    assert got["meta"] == "FAILED" and got["controls"] == ""


def test_chaff_late_preflight_cannot_update_a_remounted_view():
    got = ui("chaff-flow-navigation")
    assert got["clear"] and got["disabled"] and not got["starts"]


def test_chaff_return_during_start_keeps_lock_and_recovers_from_refusal():
    got = ui("chaff-flow-return")
    assert got["locked"] and got["blocked"] and got["retry"]
    assert "busy" in got["refusal"]
    assert len(got["checks"]) == 1 and got["checks"] == got["starts"]


def test_chaff_fixed_zero_is_preserved_and_unsupported_seeds_stay_blocked():
    got = ui("chaff-flow-seed")
    assert got["refusals"] == [True] * 4
    assert len(got["checks"]) == 1 and got["checks"] == got["starts"]
    assert got["starts"][0]["seed"] == 0


def test_chaff_other_job_requires_a_fresh_check():
    got = ui("chaff-flow-busy")
    assert got["disabled"] and not got["starts"]


def test_privilege_banner_when_not_root():
    got = ui(
        "privilege",
        {"getBootstrap": _bootstrap(root=False)},
    )
    assert got["bannerHidden"] is False
    assert "Restart with privileges" in got["banner"]
    assert "Disk listing still runs" in got["banner"]
    assert "Wipe and sanitize need root" in got["banner"]


def test_privilege_banner_hidden_when_root():
    got = ui("privilege", {"getBootstrap": _bootstrap(root=True)})
    assert got["bannerHidden"] is True
    assert got["banner"] == ""


def test_privilege_pkexec_failure_stays_visible():
    got = ui(
        "privilege-click",
        {
            "getBootstrap": _bootstrap(root=False),
            "relaunchAsRoot": {"ok": False, "error": "polkit dismissed"},
        },
    )
    assert got["bannerHidden"] is False
    assert "polkit dismissed" in got["err"]
    assert got["restartDisabled"] is None
    assert "relaunchAsRoot" in got["calls"]


def test_sanitize_plan_card():
    got = ui("sanitize", pipeline_fixture())
    assert "Select drives" in got["form"]
    assert "paranoid_6pass" in got["form"]
    assert "block erase" in got["plan"]
    assert "overwrite with zeros" in got["plan"]
    assert "Serial SER1" in got["safety"]
    assert "REVIEW REQUIRED" in got["safety"]
    assert "DESTROY" in got["safety"]
    assert got["confirmDisabled"] is True
    assert "pipelinePresets" in got["calls"]
    assert "pipelinePlan" in got["calls"]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"blockers": ["mounted: /mnt/data: unmount first"]}, "/mnt/data"),
        ({"serial": "OTHER"}, "Drive identity changed"),
        ({"steps": []}, "Every drive needs a reviewed step"),
        ({"steps": [{"n": 1, "kind": "zeros", "supported": False}]}, "Unsupported step"),
    ],
)
def test_sanitize_target_blocked(overrides, reason):
    got = ui("sanitize", pipeline_fixture(**overrides))
    assert "BLOCKED" in got["safety"]
    assert reason in got["safety"]
    assert "DESTROY" not in got["safety"]
    assert got["confirmDisabled"] is None


def test_sanitize_rejects_ambiguous_or_unselected_drives():
    fixture = pipeline_fixture()
    fixture["state"] = {}
    got = ui("sanitize", fixture)
    assert "Select a drive to review" in got["safety"]
    assert "pipelinePresets" not in got["calls"]
    fixture["deviceList"]["devices"].append(NVME)
    assert "Ambiguous drive list" in ui("sanitize", fixture)["root"]


def test_sanitize_rescans_after_navigation():
    fixture = pipeline_fixture()
    fixture["deviceList"]["devices"] = [{**NVME, "serial": "DIFFERENT"}]
    got = ui("sanitize", fixture)
    assert "Drive selection changed" in got["safety"]
    assert "pipelinePresets" not in got["calls"]


def test_sanitize_review_error():
    fixture = pipeline_fixture()
    fixture["pipelinePlan"] = {"error": "could not check the OS disk"}
    got = ui("sanitize", fixture)
    assert "could not check the OS disk" in got["safety"]
    assert got["confirmDisabled"] is None


def test_sanitize_lsblk_error():
    got = ui(
        "sanitize",
        {"deviceList": {"devices": [], "error": "lsblk: permission denied"}},
    )
    assert "Could not list disks" in got["root"]
    assert "lsblk: permission denied" in got["root"]
    assert "pipelinePresets" not in got["calls"]


@pytest.mark.parametrize("input_word", ["", "destroy", "DESTROY "])
def test_sanitize_cannot_start_unconfirmed_or_relaunch_gui_as_root(input_word):
    got = ui("sanitize-start", {**pipeline_fixture(), "input": input_word})
    assert got["confirmDisabled"] is True
    assert "wipeStart" not in got["calls"]
    assert "relaunchAsRoot" not in got["calls"]


def test_sanitize_worker_refusal_disarms_plan():
    got = ui("sanitize-start", {**pipeline_fixture(), "input": "DESTROY"})
    assert got["calls"].count("wipeStart") == 1
    assert "relaunchAsRoot" not in got["calls"]
    assert "confirmation mismatch" in got["safety"]
    assert "DESTROY" not in got["safety"]


def _bootstrap(root: bool) -> dict:
    return {
        "core": {"ready": True, "version": "0.1.0"},
        "tools": {"lsblk": "/usr/bin/lsblk", "pkexec": "/usr/bin/pkexec"},
        "busy": False,
        "kind": None,
        "root": root,
        "app_settings": {},
    }
