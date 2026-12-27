"""The device layer and wipe pipeline, tested without touching a single
real device: lsblk/nvme/findmnt outputs are scripted into FakeToolRunner,
and the "device" the PatternWriter hits is a temp file.

CI MUST NEVER run these against real hardware: they are constructed so it
cannot (dev_dir points into tmp_path)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chafftafarian.wipe import ata, inventory, nvme, plan, protocol, safety, smart, writer
from chafftafarian.wipe.orchestrator import WipeConfig, WipeOrchestrator
from chafftafarian.wipe.tools import FakeToolRunner

# -- nvme.py parsers ----------------------------------------------------------


class TestNvmeParsers:
    def test_sanitize_log_modern_lowercase(self):
        log = nvme.parse_sanitize_log("sprog : 12345\nsstat : 0x3")
        assert log.sprog == 12345
        assert log.sstat == 3
        assert log.state == "in-progress"
        assert not log.done
        assert 18.8 < log.percent < 18.9

    def test_sanitize_log_verbose_style(self):
        # the shape the NVM Express docs and older nvme-cli print
        log = nvme.parse_sanitize_log(
            "Sanitize Progress (SPROG)\t:\t65535\nSanitize Status (SSTAT)\t:\t0x101"
        )
        assert log.sprog == 65535
        assert log.sstat == 0x101
        assert log.state == "success"
        assert log.media_modified
        assert log.done

    def test_sanitize_states(self):
        for sstat, state in (
            (0x0, "never"),
            (0x1, "success"),
            (0x2, "failed"),
            (0x3, "in-progress"),
            (0x101, "success"),
        ):
            assert nvme.SanitizeLog(0, sstat).state == state

    def test_sanicap_bits(self):
        caps = nvme.parse_sanicap(0b001)
        assert caps.block_erase and not caps.crypto_erase and caps.supported
        caps = nvme.parse_sanicap(0b011)
        assert caps.block_erase and caps.crypto_erase
        assert nvme.parse_sanicap(0).supported is False

    def test_sanicap_from_id_ctrl(self):
        text = "vid : 0x144d\nsanicap : 3\nnn : 1\n"
        caps = nvme.parse_sanicap_from_id_ctrl(text)
        assert caps.block_erase and caps.crypto_erase
        # verbose hex form
        caps = nvme.parse_sanicap_from_id_ctrl("Sanitize Capabilities (SANCAP) : 0x1")
        assert caps.block_erase and not caps.crypto_erase
        # absent field -> nothing supported
        assert nvme.parse_sanicap_from_id_ctrl("vid : 1\n").supported is False

    def test_command_builders(self):
        assert nvme.sanitize_command("/dev/nvme1n1", "block-erase") == [
            "nvme",
            "sanitize",
            "/dev/nvme1n1",
            "--sanact=2",
        ]
        assert nvme.sanitize_command("/dev/nvme1n1", "abort") == [
            "nvme",
            "sanitize",
            "/dev/nvme1n1",
            "--sanact=0",
        ]
        assert nvme.sanitize_command("/dev/nvme1n1", "crypto-erase") == [
            "nvme",
            "sanitize",
            "/dev/nvme1n1",
            "--sanact=4",
        ]
        assert nvme.sanitize_command("/dev/nvme1n1", "overwrite") == [
            "nvme",
            "sanitize",
            "/dev/nvme1n1",
            "--sanact=3",
        ]
        assert nvme.sanact_for("crypto-erase") == 4
        with pytest.raises(ValueError):
            nvme.sanitize_command("/dev/x", "nope")

    def test_nvme_list_json(self):
        parsed = nvme.parse_nvme_list_json(
            '{"Devices":[{"DevicePath":"/dev/nvme0n1","ModelNumber":"X"}]}'
        )
        assert parsed[0]["DevicePath"] == "/dev/nvme0n1"
        assert nvme.parse_nvme_list_json("not json") == []
        assert nvme.parse_nvme_list_json('{"Devices": null}') == []


# -- smart.py ------------------------------------------------------------------


NVME_SMART_JSON = """
{
  "smart_status": {"passed": true},
  "temperature": {"current": 36},
  "power_on_time": {"hours": 1404},
  "firmware_version": "731030WD",
  "nvme_smart_health_information_log": {
    "available_spare": 100,
    "percentage_used": 3,
    "media_errors": 0,
    "temperature": 36
  }
}
"""

ATA_SMART_JSON = """
{
  "smart_status": {"passed": false},
  "temperature": {"current": 41},
  "power_on_time": {"hours": 22010},
  "firmware_version": "CC43"
}
"""


class TestSmart:
    def test_parse_nvme_json(self):
        snap = smart.parse_smartctl_json(NVME_SMART_JSON)
        assert snap is not None
        assert snap.passed is True
        assert snap.temperature_c == 36
        assert snap.power_on_hours == 1404
        assert snap.percentage_used == 3
        assert snap.available_spare == 100
        assert snap.media_errors == 0
        assert snap.firmware == "731030WD"

    def test_parse_ata_json(self):
        snap = smart.parse_smartctl_json(ATA_SMART_JSON)
        assert snap is not None
        assert snap.passed is False
        assert snap.temperature_c == 41
        assert snap.percentage_used is None

    def test_bad_json_is_none(self):
        assert smart.parse_smartctl_json("not json") is None
        assert smart.parse_smartctl_json("{}") is None
        assert smart.parse_smartctl_json("[]") is None

    def test_probe_missing_tool(self):
        runner = FakeToolRunner(FakeToolRunner.err("smartctl: command not found", rc=127))
        snap, err = smart.probe_smart(runner, "/dev/nvme1n1")
        assert snap is None and err == "missing"

    def test_probe_permission(self):
        runner = FakeToolRunner(FakeToolRunner.err("Permission denied", rc=2))
        snap, err = smart.probe_smart(runner, "/dev/sda")
        assert snap is None and err == "permission"

    def test_probe_ok(self):
        runner = FakeToolRunner(FakeToolRunner.ok(NVME_SMART_JSON))
        snap, err = smart.probe_smart(runner, "/dev/nvme1n1")
        assert err is None and snap["passed"] is True and snap["percentage_used"] == 3


# -- inventory -----------------------------------------------------------------


def lsblk_result(devices: list[dict]) -> str:
    return json.dumps({"blockdevices": devices})


def nvme_disk(kname="nvme1n1", size=1000204886016, children=None, model="WD SN770", tran="nvme"):
    return {
        "name": kname,
        "kname": kname,
        "type": "disk",
        "size": size,
        "model": model,
        "serial": "SER1",
        "tran": tran,
        "mountpoints": [None],
        "children": children if children is not None else [],
    }


class TestInventory:
    def test_parses_nvme_disk_with_partitions(self):
        dev_node = nvme_disk(
            children=[
                {
                    "name": "nvme1n1p1",
                    "kname": "nvme1n1p1",
                    "type": "part",
                    "size": 999,
                    "mountpoints": ["/mnt/scratch"],
                    "fstype": "ext4",
                    "children": [],
                },
                {
                    "name": "nvme1n1p2",
                    "kname": "nvme1n1p2",
                    "type": "part",
                    "size": 1,
                    "mountpoints": [None],
                    "fstype": None,
                    "children": [],
                },
            ]
        )
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([dev_node])))
        devices = inventory.list_devices(runner)
        assert len(devices) == 1
        dev = devices[0]
        assert dev.kname == "nvme1n1" and dev.path == "/dev/nvme1n1"
        assert dev.is_nvme and dev.is_disk
        assert dev.mounted and dev.mountpoints() == ["/mnt/scratch"]
        assert len(dev.partitions) == 2

    def test_excludes_zram_rom_and_parts(self):
        nodes = [
            nvme_disk(),
            {
                "name": "zram0",
                "kname": "zram0",
                "type": "disk",
                "size": 7,
                "model": None,
                "serial": None,
                "tran": None,
                "mountpoints": ["[SWAP]"],
                "children": [],
            },
            {
                "name": "sr0",
                "kname": "sr0",
                "type": "rom",
                "size": 1,
                "model": None,
                "serial": None,
                "tran": "sata",
                "mountpoints": [None],
                "children": [],
            },
        ]
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result(nodes)))
        devices = inventory.list_devices(runner)
        assert [d.kname for d in devices] == ["nvme1n1"]

    def test_swap_detection_and_nested_mountpoints(self):
        # btrfs subvolumes arrive as nested lists on util-linux >= 2.37
        dev_node = nvme_disk(
            children=[
                {
                    "name": "sda1",
                    "kname": "sda1",
                    "type": "part",
                    "size": 5,
                    "mountpoints": [["/mnt/a", "/mnt/a/sub"]],
                    "fstype": "btrfs",
                    "children": [],
                },
                {
                    "name": "sda2",
                    "kname": "sda2",
                    "type": "part",
                    "size": 5,
                    "mountpoints": ["[SWAP]"],
                    "fstype": "swap",
                    "children": [],
                },
            ],
            kname="sda",
            tran="sata",
        )
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([dev_node])))
        dev = inventory.list_devices(runner)[0]
        assert dev.swap
        assert dev.mountpoints() == ["/mnt/a", "/mnt/a/sub"]

    def test_lsblk_failure_yields_empty(self):
        runner = FakeToolRunner(FakeToolRunner.err("lsblk: boom"))
        assert inventory.list_devices(runner) == []

    def test_lsblk_args_do_not_request_children_column(self):
        node = nvme_disk(
            children=[
                {
                    "name": "nvme1n1p1",
                    "kname": "nvme1n1p1",
                    "type": "part",
                    "size": 10,
                    "mountpoints": [None],
                    "fstype": "ext4",
                    "children": [],
                }
            ]
        )
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([node])))
        devices = inventory.list_devices(runner)
        assert "CHILDREN" not in " ".join(inventory._LSBLK_ARGS)
        assert runner.calls[0] == inventory._LSBLK_ARGS
        assert len(devices[0].partitions) == 1

    def test_lsblk_accepts_the_column_list(self):
        if not shutil.which("lsblk"):
            pytest.skip("lsblk not installed")
        result = subprocess.run(
            inventory._LSBLK_ARGS, capture_output=True, text=True, timeout=15
        )
        assert result.returncode == 0, result.stderr

    def test_nested_mounts_count_as_mounted(self):
        # LUKS: disk -> crypt -> mounted filesystem, two levels down
        node = nvme_disk(
            children=[
                {
                    "name": "nvme1n1p1",
                    "kname": "nvme1n1p1",
                    "type": "part",
                    "size": 10,
                    "mountpoints": [None],
                    "fstype": "crypto_LUKS",
                    "children": [
                        {
                            "name": "crypt",
                            "kname": "dm-0",
                            "type": "crypt",
                            "size": 9,
                            "mountpoints": ["/mnt/secret"],
                            "fstype": "ext4",
                            "children": [],
                        }
                    ],
                }
            ]
        )
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([node])))
        dev = inventory.list_devices(runner)[0]
        assert dev.mounted
        assert dev.mountpoints() == ["/mnt/secret"]
        assert len(dev.partitions) == 2

    def test_whole_disk_mount_is_detected(self):
        node = nvme_disk(children=[])
        node["mountpoints"] = ["/mnt/usb"]
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([node])))
        dev = inventory.list_devices(runner)[0]
        assert dev.mounted and dev.mountpoints() == ["/mnt/usb"]

    def test_swap_partition_is_swap_not_mounted(self):
        node = nvme_disk(
            children=[
                {
                    "name": "nvme1n1p1",
                    "kname": "nvme1n1p1",
                    "type": "part",
                    "size": 10,
                    "mountpoints": ["[SWAP]"],
                    "fstype": "swap",
                    "children": [],
                }
            ]
        )
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result([node])))
        dev = inventory.list_devices(runner)[0]
        assert dev.swap and not dev.mounted

    def test_enrich_with_nvme(self):
        runner = FakeToolRunner(
            FakeToolRunner.ok(lsblk_result([nvme_disk(model=None)])),
            FakeToolRunner.ok(
                '{"Devices":[{"DevicePath":"/dev/nvme1n1",'
                '"ModelNumber":"WD_BLACK SN770",'
                '"SerialNumber":"WD-123"}]}'
            ),
        )
        devices = inventory.enrich_with_nvme(inventory.list_devices(runner), runner)
        assert devices[0].model == "WD_BLACK SN770"

    def test_rotational_and_disk_type(self):
        nodes = [
            {
                "name": "sda",
                "kname": "sda",
                "type": "disk",
                "size": 1000000,
                "model": "HDD",
                "serial": "S1",
                "tran": "sata",
                "rota": 1,
                "mountpoints": [None],
                "children": [],
            },
            {
                "name": "sdb",
                "kname": "sdb",
                "type": "disk",
                "size": 500000,
                "model": "SSD",
                "serial": "S2",
                "tran": "sata",
                "rota": 0,
                "mountpoints": [None],
                "children": [],
            },
            {
                "name": "sdc",
                "kname": "sdc",
                "type": "disk",
                "size": 32000,
                "model": "USB Drive",
                "serial": "S3",
                "tran": "usb",
                "rota": 0,
                "mountpoints": [None],
                "children": [],
            },
        ]
        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result(nodes)))
        devices = inventory.list_devices(runner)
        assert len(devices) == 3
        assert devices[0].rotational is True
        assert devices[0].disk_type == "hdd"
        assert devices[1].rotational is False
        assert devices[1].disk_type == "ssd"
        assert devices[2].disk_type == "usb"

    def test_enrich_with_nvme_reset_capabilities(self):
        nodes = [
            nvme_disk(kname="nvme0n1"),
            nvme_disk(kname="nvme1n1"),
        ]

        def respond(argv):
            if argv[0] == "nvme" and argv[1] == "list":
                return FakeToolRunner.ok('{"Devices": []}')
            if argv[0] == "nvme" and argv[1] == "id-ctrl":
                dev = argv[2]
                if "nvme0n1" in dev:
                    return FakeToolRunner.ok("vid : 0x144d\nsanicap : 3\nfna : 0\n")
                return FakeToolRunner.ok("vid : 0x8086\nsanicap : 0\nfna : 0\n")
            return FakeToolRunner.ok("")

        class NvmeRunner(FakeToolRunner):
            def run(self, argv, timeout=None):
                return respond(argv)

        runner = FakeToolRunner(FakeToolRunner.ok(lsblk_result(nodes)))
        devices = inventory.list_devices(runner)
        enriched = inventory.enrich_with_nvme(devices, NvmeRunner())
        assert enriched[0].kname == "nvme0n1"
        assert enriched[0].has_reset is True
        assert enriched[0].disk_type == "nvme_with_reset"
        assert enriched[1].kname == "nvme1n1"
        assert enriched[1].has_reset is False
        assert enriched[1].disk_type == "nvme_no_reset"


# -- safety ----------------------------------------------------------------------


def os_runner(root_source="/dev/nvme0n1p2"):
    """findmnt answers for the critical mounts; swap is read from the real
    /proc/swaps (asserted by membership, never equality)."""

    def respond(argv):
        if argv[0] == "findmnt":
            return FakeToolRunner.ok(
                f"{root_source}\n" if argv[-1] in safety._CRITICAL_MOUNTS else ""
            )
        return FakeToolRunner.ok("")

    return FakeToolRunner(respond)


def make_dev(**kwargs):
    base = dict(
        kname="nvme1n1",
        path="/dev/nvme1n1",
        type="disk",
        size_bytes=1000204886016,
        model="X",
        serial="S",
        transport="nvme",
    )
    base.update(kwargs)
    return inventory.DeviceInfo(**base)


class TestSafety:
    def test_parent_disk(self):
        assert safety.parent_disk_of("/dev/nvme0n1p12") == "nvme0n1"
        assert safety.parent_disk_of("/dev/nvme0n1") == "nvme0n1"
        assert safety.parent_disk_of("/dev/sda3") == "sda"
        assert safety.parent_disk_of("/dev/vdb") == "vdb"

    def test_os_disk_knames_from_findmnt(self):
        assert "nvme0n1" in safety.os_disk_knames(os_runner())

    def test_os_disk_resolves_luks_source(self):
        def respond(argv):
            if argv[0] == "findmnt":
                return FakeToolRunner.ok(
                    "/dev/mapper/cryptroot\n"
                    if argv[-1] in safety._CRITICAL_MOUNTS
                    else ""
                )
            if argv[0] == "lsblk":
                return FakeToolRunner.ok("cryptroot crypt\nnvme0n1p3 part\nnvme0n1 disk\n")
            return FakeToolRunner.ok("")

        class Responder(FakeToolRunner):
            def run(self, argv, timeout=None):
                self.calls.append(list(argv))
                return respond(argv)

        runner = Responder()
        assert "nvme0n1" in safety.os_disk_knames(runner)
        dev = make_dev(kname="nvme0n1", path="/dev/nvme0n1")
        verdict = safety.check_device(dev, runner)
        assert any("operating system" in b for b in verdict.hard_blockers)

    def test_os_disk_strips_btrfs_subvol_suffix(self):
        def respond(argv):
            if argv[0] == "findmnt":
                return FakeToolRunner.ok(
                    "/dev/nvme0n1p2[/@]\n" if argv[-1] == "/" else ""
                )
            if argv[0] == "lsblk":
                if argv[-1] == "/dev/nvme0n1p2":
                    return FakeToolRunner.ok("nvme0n1p2 part\nnvme0n1 disk\n")
                return FakeToolRunner.ok("")
            return FakeToolRunner.ok("")

        class Responder(FakeToolRunner):
            def run(self, argv, timeout=None):
                self.calls.append(list(argv))
                return respond(argv)

        assert "nvme0n1" in safety.os_disk_knames(Responder())

    def test_os_disk_is_a_hard_block(self):
        dev = make_dev(kname="nvme0n1", path="/dev/nvme0n1")
        verdict = safety.check_device(dev, os_runner())
        assert not verdict.ok
        assert any("operating system" in b for b in verdict.hard_blockers)

    def test_clean_disk_passes(self):
        verdict = safety.check_device(make_dev(), os_runner())
        assert verdict.ok, verdict

    def test_mounted_is_soft_unless_unmount_planned(self):
        dev = make_dev(partitions=[inventory.Partition("nvme1n1p1", 1, ["/mnt/x"])])
        verdict = safety.check_device(dev, os_runner())
        assert not verdict.ok and verdict.soft_blockers and not verdict.hard_blockers
        verdict = safety.check_device(dev, os_runner(), unmount_planned=True)
        assert verdict.ok

    def test_swap_is_hard(self):
        dev = make_dev(swap=True)
        verdict = safety.check_device(dev, os_runner())
        assert any("swap" in b for b in verdict.hard_blockers)

    def test_non_nvme_gated(self):
        dev = make_dev(kname="sdb", path="/dev/sdb", transport="usb", partitions=[])
        verdict = safety.check_device(dev, os_runner())
        assert any("not an NVMe" in b for b in verdict.soft_blockers)
        assert safety.check_device(dev, os_runner(), allow_non_nvme=True).ok

    def test_recheck_makes_mounted_hard(self):
        dev = make_dev(partitions=[inventory.Partition("p1", 1, ["/mnt/x"])])
        verdict = safety.recheck_before_pass(dev, os_runner(), False)
        assert any("appeared mid-wipe" in b for b in verdict.hard_blockers)


# -- plan ---------------------------------------------------------------------------


class TestPlan:
    def caps(self, raw=0b011):
        return nvme.parse_sanicap(raw)

    def test_paranoid_six_with_sanitize(self):
        dev = make_dev()
        p = plan.build_plan(dev, self.caps())
        assert [x.kind for x in p.passes] == [
            "sanitize",
            "zeros",
            "ones",
            "zeros",
            "sanitize",
            "zeros",
        ]
        assert p.passes[1].est_s == 5001  # 1 TB / 200 MB/s

    def test_no_sanitize_drops_brackets_with_notes(self):
        p = plan.build_plan(make_dev(), self.caps(0))
        assert [x.kind for x in p.passes] == ["zeros", "ones", "zeros", "zeros"]
        assert len([n for n in p.notes if "skipped" in n]) == 2

    def test_quick_and_verify(self):
        p = plan.build_plan(make_dev(), self.caps(), quick=True, verify=True)
        assert [x.kind for x in p.passes] == ["sanitize", "zeros", "verify"]
        p = plan.build_plan(make_dev(), self.caps(), verify=True)
        assert p.passes[-1].kind == "verify"

    def test_standard_three(self):
        p = plan.build_plan(make_dev(), self.caps(), plan="standard")
        assert [x.kind for x in p.passes] == ["sanitize", "zeros", "ones"]
        assert p.passes[0].action == "block-erase"

    def test_plan_name_wins_over_quick_flag(self):
        p = plan.build_plan(make_dev(), self.caps(), plan="standard", quick=True)
        assert [x.kind for x in p.passes] == ["sanitize", "zeros", "ones"]

    def test_crypto_action_when_supported(self):
        p = plan.build_plan(
            make_dev(), self.caps(0b010), plan="quick", sanitize_action="crypto-erase"
        )
        assert p.passes[0].kind == "sanitize"
        assert p.passes[0].action == "crypto-erase"
        assert "crypto erase" in p.passes[0].detail

    def test_crypto_falls_back_to_block_erase(self):
        p = plan.build_plan(
            make_dev(), self.caps(0b001), plan="quick", sanitize_action="crypto-erase"
        )
        assert p.passes[0].action == "block-erase"
        assert any("does not support crypto erase" in n for n in p.notes)

    def test_block_falls_back_to_crypto(self):
        p = plan.build_plan(make_dev(), self.caps(0b010), plan="quick")
        assert p.passes[0].action == "crypto-erase"
        assert any("does not support block erase" in n for n in p.notes)

    def test_overwrite_action_when_supported(self):
        p = plan.build_plan(make_dev(), self.caps(0b100), plan="quick", sanitize_action="overwrite")
        assert p.passes[0].action == "overwrite"
        assert "overwrite" in p.passes[0].detail

    def test_in_progress_note(self):
        p = plan.build_plan(
            make_dev(), self.caps(), plan="quick", last_sanitize_state="in-progress"
        )
        assert any("already in progress" in n for n in p.notes)

    def test_sata_block_erase_when_unfrozen(self):
        dev = make_dev(kname="sdb", path="/dev/sdb", transport="sata")
        caps = ata.AtaCaps(sanitize_block=True, sanitize_crypto=True)
        p = plan.build_plan(dev, self.caps(0), plan="quick", ata=caps)
        assert p.passes[0].kind == "sanitize"
        assert p.passes[0].action == "sata-block-erase"

    def test_sata_frozen_skips_firmware(self):
        dev = make_dev(kname="sdb", path="/dev/sdb", transport="sata")
        caps = ata.AtaCaps(frozen=True, sanitize_block=True)
        p = plan.build_plan(
            dev, self.caps(0), plan="quick", ata=caps, sanitize_action="sata-block-erase"
        )
        assert "sanitize" not in [x.kind for x in p.passes]
        assert any("frozen" in n for n in p.notes)

    def test_sata_secure_erase_opt_in(self):
        dev = make_dev(kname="sdb", path="/dev/sdb", transport="sata")
        caps = ata.AtaCaps(security_erase=True, security_erase_enhanced=True)
        p = plan.build_plan(
            dev, self.caps(0), plan="quick", ata=caps, sanitize_action="sata-secure-erase"
        )
        assert p.passes[0].action == "sata-secure-erase"
        auto = plan.build_plan(dev, self.caps(0), plan="quick", ata=caps)
        assert "sata-secure-erase" not in [x.action for x in auto.passes]


class TestPipelinePlan:
    def test_tools_catalog_and_presets(self):
        assert len(plan.AVAILABLE_TOOLS) >= 9
        tool_ids = [t["id"] for t in plan.AVAILABLE_TOOLS]
        assert "shred" in tool_ids
        assert "nvme_reset" in tool_ids
        assert "ata_erase" in tool_ids
        assert "zeros" in tool_ids
        assert "ones" in tool_ids
        assert "overwrite_x" in tool_ids
        assert "chaff_create" in tool_ids
        assert "chaff_delete" in tool_ids
        assert "verify" in tool_ids
        assert "laptop_sale" in plan.PRESETS

    def test_wipe_partitions_in_tools_catalog(self):
        tool_ids = [t["id"] for t in plan.AVAILABLE_TOOLS]
        assert "wipe_partitions" in tool_ids

    def test_validate_wipe_partitions_clean(self):
        dev = make_dev(partitions=[inventory.Partition("p1", 1, [])])
        step = plan.validate_custom_step({"kind": "wipe_partitions"}, dev)
        assert step.supported and step.detail

    def test_validate_wipe_partitions_refuses_mounted(self):
        dev = make_dev(partitions=[inventory.Partition("p1", 1, ["/mnt/x"])])
        step = plan.validate_custom_step({"kind": "wipe_partitions"}, dev)
        assert not step.supported
        assert "mounted" in (step.unsupported_reason or "").lower()

    def test_validate_wipe_partitions_refuses_swap(self):
        step = plan.validate_custom_step({"kind": "wipe_partitions"}, make_dev(swap=True))
        assert not step.supported
        assert "swap" in (step.unsupported_reason or "").lower()

    def test_laptop_sale_preset_nvme_with_reset(self):
        dev = inventory.DeviceInfo(
            kname="nvme0n1",
            path="/dev/nvme0n1",
            type="disk",
            size_bytes=1000204886016,
            model="Samsung 990",
            serial="S1",
            transport="nvme",
            rotational=False,
            has_reset=True,
            disk_type="nvme_with_reset",
        )
        caps = nvme.parse_sanicap(0b001)
        target = plan.build_pipeline_for_device(dev, preset="laptop_sale", caps=caps)
        kinds = [s.kind for s in target.steps]
        assert kinds == [
            "shred",
            "nvme_reset",
            "zeros",
            "chaff_create",
            "chaff_delete",
            "zeros",
            "verify",
        ]
        assert target.steps[1].action == "block-erase"

    def test_laptop_sale_preset_nvme_no_reset(self):
        dev = inventory.DeviceInfo(
            kname="nvme1n1",
            path="/dev/nvme1n1",
            type="disk",
            size_bytes=1000204886016,
            model="Intel 660p",
            serial="S2",
            transport="nvme",
            rotational=False,
            has_reset=False,
            disk_type="nvme_no_reset",
        )
        target = plan.build_pipeline_for_device(dev, preset="laptop_sale", caps=nvme.SanitizeCaps())
        kinds = [s.kind for s in target.steps]
        assert kinds == [
            "shred",
            "ones",
            "zeros",
            "chaff_create",
            "chaff_delete",
            "zeros",
            "verify",
        ]
        assert any("NVMe Reset not supported" in n for n in target.notes)

    def test_laptop_sale_preset_hdd(self):
        dev = inventory.DeviceInfo(
            kname="sdb",
            path="/dev/sdb",
            type="disk",
            size_bytes=2000398934016,
            model="Seagate BarraCuda",
            serial="S3",
            transport="sata",
            rotational=True,
            has_reset=False,
            disk_type="hdd",
        )
        target = plan.build_pipeline_for_device(dev, preset="laptop_sale")
        kinds = [s.kind for s in target.steps]
        assert kinds == [
            "shred",
            "overwrite_x",
            "zeros",
            "chaff_create",
            "chaff_delete",
            "zeros",
            "verify",
        ]
        assert target.steps[1].options.get("passes") == 3

    def test_laptop_sale_preset_ssd(self):
        dev = inventory.DeviceInfo(
            kname="sdc",
            path="/dev/sdc",
            type="disk",
            size_bytes=500107862016,
            model="Crucial MX500",
            serial="S4",
            transport="sata",
            rotational=False,
            has_reset=False,
            disk_type="ssd",
        )
        ata_caps = ata.AtaCaps(sanitize_block=True)
        target = plan.build_pipeline_for_device(dev, preset="laptop_sale", ata=ata_caps)
        kinds = [s.kind for s in target.steps]
        assert kinds == [
            "shred",
            "ata_erase",
            "zeros",
            "chaff_create",
            "chaff_delete",
            "zeros",
            "verify",
        ]
        assert target.steps[1].action == "sata-block-erase"

    def test_validate_custom_step_unsupported_detection(self):
        dev_hdd = inventory.DeviceInfo(
            kname="sdb",
            path="/dev/sdb",
            type="disk",
            size_bytes=100000,
            model="HDD",
            serial="S",
            transport="sata",
            rotational=True,
            has_reset=False,
            disk_type="hdd",
        )
        s = plan.validate_custom_step({"kind": "nvme_reset"}, dev_hdd)
        assert not s.supported
        assert "non-NVMe" in s.unsupported_reason

        dev_nvme = inventory.DeviceInfo(
            kname="nvme1n1",
            path="/dev/nvme1n1",
            type="disk",
            size_bytes=100000,
            model="NVMe",
            serial="S",
            transport="nvme",
            rotational=False,
            has_reset=False,
            disk_type="nvme_no_reset",
        )
        s2 = plan.validate_custom_step({"kind": "nvme_reset"}, dev_nvme, caps=nvme.SanitizeCaps())
        assert not s2.supported
        assert "sanicap=0" in s2.unsupported_reason


# -- writer ---------------------------------------------------------------------------


class TestWriter:
    def test_write_and_verify_zeros(self, tmp_path):
        target = tmp_path / "disk"
        target.write_bytes(b"\xde\xad" * (writer.BLOCK_SIZE // 2))
        total = writer.BLOCK_SIZE * 3 + 12345
        stats = writer.write_pattern(str(target), "zeros", total_bytes=total)
        assert stats.bytes_written == total
        assert target.stat().st_size == total
        ok, mismatches = writer.verify_pattern(str(target), "zeros", total_bytes=total)
        assert ok, mismatches

    def test_verify_catches_leftover_pattern(self, tmp_path):
        target = tmp_path / "disk"
        target.write_bytes(b"x" * 16)
        total = writer.BLOCK_SIZE * 2
        writer.write_pattern(str(target), "zeros", total_bytes=total)
        # plant 0xFF in the FIRST block, which every sample checks
        with open(target, "r+b") as fh:
            fh.seek(512)
            fh.write(b"\xff" * 16)
        ok, mismatches = writer.verify_pattern(str(target), "zeros", total_bytes=total)
        assert not ok
        assert mismatches and mismatches[0]["expected"] == "zeros"

    def test_cancel_mid_write(self, tmp_path):
        target = tmp_path / "disk"
        target.write_bytes(b"x" * 16)
        with pytest.raises(writer.WipeCancelled):
            writer.write_pattern(
                str(target), "ones", total_bytes=writer.BLOCK_SIZE * 4, should_cancel=lambda: True
            )

    def test_direct_or_fallback_both_write(self, tmp_path):
        # tmpfs refuses O_DIRECT: exercises the EINVAL fallback path
        target = tmp_path / "disk"
        target.write_bytes(b"x" * 16)
        writer.write_pattern(str(target), "ones", total_bytes=writer.BLOCK_SIZE * 2)
        data = target.read_bytes()
        assert data.count(b"\xff") == len(data)

    def test_write_and_verify_random_shred(self, tmp_path):
        target = tmp_path / "disk"
        target.write_bytes(b"\x00" * (writer.BLOCK_SIZE * 2))
        total = writer.BLOCK_SIZE * 2
        stats = writer.write_pattern(str(target), "random", total_bytes=total)
        assert stats.bytes_written == total
        data = target.read_bytes()
        assert data != b"\x00" * total
        assert data != b"\xff" * total
        ok, mismatches = writer.verify_pattern(str(target), "random", total_bytes=total)
        assert ok, mismatches


# -- orchestrator: fake end-to-end wipe on a temp file ---------------------------------


class FakeSanitizeRunner(FakeToolRunner):
    """lsblk shows our file-backed "disk"; findmnt says nothing critical;
    id-ctrl reports sanicap=1; sanitize-log walks to completion."""

    def __init__(self, disk_path: Path, size: int, sanicap: int = 1):
        super().__init__()
        self.disk_path = disk_path
        self.sanitize_sprog = 0
        self.sanitize_started = False
        self.preexisting_in_progress = False
        kname = disk_path.name
        self.lsblk = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": kname,
                        "kname": kname,
                        "type": "disk",
                        "size": size,
                        "model": "Fake",
                        "serial": "F1",
                        "tran": "nvme",
                        "mountpoints": [None],
                        "children": [],
                    }
                ]
            }
        )

    def run(self, argv, timeout=None):
        self.calls.append(list(argv))
        prog = argv[0]
        if prog == "lsblk":
            return FakeToolRunner.ok(self.lsblk)
        if prog == "findmnt":
            return FakeToolRunner.ok("")
        if prog == "nvme" and argv[1] == "id-ctrl":
            return FakeToolRunner.ok("sanicap : 1\n")
        if prog == "nvme" and argv[1] == "sanitize" and "--sanact=0" in argv:
            self.preexisting_in_progress = False
            self.sanitize_started = False
            self.sanitize_sprog = 0
            return FakeToolRunner.ok("aborted")
        if (
            prog == "nvme"
            and argv[1] == "sanitize"
            and ("--sanact=2" in argv or "--sanact=3" in argv or "--sanact=4" in argv)
        ):
            self.sanitize_started = True
            self.sanitize_sprog = 1
            return FakeToolRunner.ok("sanitized")
        if prog == "nvme" and argv[1] == "sanitize-log":
            if not self.sanitize_started:
                if self.preexisting_in_progress:
                    return FakeToolRunner.ok("sprog : 1000\nsstat : 0x3\n")
                return FakeToolRunner.ok("sprog : 0\nsstat : 0x0\n")
            done = min(65535, self.sanitize_sprog)
            self.sanitize_sprog = min(65535, self.sanitize_sprog + 40000)
            return FakeToolRunner.ok(
                f"sprog : {done}\nsstat : 0x3\n"
                if done < 65535
                else "sprog : 65535\nsstat : 0x101\n"
            )
        return FakeToolRunner.ok("")


class TestOrchestrator:
    def config(self, tmp_path, passes, **kw):
        device = tmp_path / "fakedisk"
        device.write_bytes(b"\xaa" * (writer.BLOCK_SIZE * 2 + 5000))
        control = tmp_path / "control"
        control.mkdir(exist_ok=True)
        cfg = WipeConfig(
            device=str(device),
            passes=passes,
            confirmation_word="DESTROY",
            confirmation_device=str(device),
            control_dir=str(control),
            size_bytes=writer.BLOCK_SIZE * 2 + 5000,
            dev_dir=str(tmp_path),
            # the fake "disk" is a temp file, not an /dev/nvme* node: the
            # non-NVMe waiver is part of the fixture, not the behavior
            allow_non_nvme=True,
            **kw,
        )
        return cfg, device, control

    def events(self):
        out = []

        def emit(event, **fields):
            out.append({"event": event, **fields})

        return out, emit

    def test_end_to_end_wipe_with_verify(self, tmp_path):
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "zeros"}, {"kind": "ones"}, {"kind": "zeros"}, {"kind": "verify"}]
        )
        events, emit = self.events()
        runner = FakeSanitizeRunner(device, cfg.size_bytes)
        summary = WipeOrchestrator(cfg, runner, emit).run()
        assert summary.ok, summary.errors
        assert summary.passes_done == [1, 2, 3, 4]
        assert summary.verify_ok is True
        assert device.read_bytes().count(0) == cfg.size_bytes  # ends zeroed
        kinds = [e["event"] for e in events]
        assert kinds[0] == "pass_start" and "pass_progress" in kinds
        assert "verify_progress" in kinds

    def test_dry_run_writes_nothing(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "zeros"}], dry_run=True)
        before = device.read_bytes()
        summary = WipeOrchestrator(
            cfg, FakeSanitizeRunner(device, cfg.size_bytes), lambda *a, **k: None
        ).run()
        assert summary.ok and device.read_bytes() == before

    def test_confirmation_mismatch_refuses(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "zeros"}])
        cfg.confirmation_device = "/dev/someone-else"
        summary = WipeOrchestrator(cfg, FakeSanitizeRunner(device, 1), lambda *a, **k: None).run()
        assert not summary.ok and "confirmation" in summary.errors[0]

    def test_cancel_mid_write(self, tmp_path):
        cfg, device, control = self.config(tmp_path, [{"kind": "zeros"}])
        (control / "cancel").write_text("stop")
        summary = WipeOrchestrator(
            cfg, FakeSanitizeRunner(device, cfg.size_bytes), lambda *a, **k: None
        ).run()
        assert summary.cancelled and not summary.ok

    def test_cancel_mid_sanitize_aborts(self, tmp_path):
        cfg, device, control = self.config(tmp_path, [{"kind": "sanitize"}])
        _events, emit = self.events()
        runner = FakeSanitizeRunner(device, 1)
        # cancel as soon as the sanitize starts
        real_run = runner.run

        def run_cancel(argv, timeout=None):
            result = real_run(argv, timeout)
            if argv[:2] == ["nvme", "sanitize"]:
                (control / "cancel").write_text("stop")
            return result

        runner.run = run_cancel
        summary = WipeOrchestrator(cfg, runner, emit).run()
        assert summary.cancelled
        aborts = [c for c in runner.calls if c[:2] == ["nvme", "sanitize"] and "--sanact=0" in c]
        assert aborts, "expected a sanact=0 abort"

    def test_crypto_erase_issues_sanact_4(self, tmp_path):
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "sanitize", "action": "crypto-erase"}]
        )
        _events, emit = self.events()
        runner = FakeSanitizeRunner(device, 1)
        summary = WipeOrchestrator(cfg, runner, emit).run()
        assert summary.ok, summary.errors
        starts = [c for c in runner.calls if c[:2] == ["nvme", "sanitize"] and "--sanact=4" in c]
        assert starts, runner.calls

    def test_overwrite_issues_sanact_3(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "sanitize", "action": "overwrite"}])
        runner = FakeSanitizeRunner(device, 1)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert summary.ok, summary.errors
        starts = [c for c in runner.calls if c[:2] == ["nvme", "sanitize"] and "--sanact=3" in c]
        assert starts, runner.calls

    def test_in_progress_abort_then_start(self, tmp_path):
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "sanitize", "action": "block-erase"}]
        )
        events, emit = self.events()
        runner = FakeSanitizeRunner(device, 1)
        runner.preexisting_in_progress = True
        summary = WipeOrchestrator(cfg, runner, emit).run()
        assert summary.ok, summary.errors
        aborts = [c for c in runner.calls if c[:2] == ["nvme", "sanitize"] and "--sanact=0" in c]
        starts = [c for c in runner.calls if c[:2] == ["nvme", "sanitize"] and "--sanact=2" in c]
        assert aborts and starts
        texts = [e.get("text", "") for e in events if e.get("event") == "log"]
        assert any("already in progress" in t for t in texts)

    def test_sanitize_failure_raises(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "sanitize"}])
        runner = FakeSanitizeRunner(device, 1)

        def run_fail(argv, timeout=None):
            if argv[1:2] == ["sanitize-log"]:
                runner.calls.append(list(argv))
                return FakeToolRunner.ok("sprog : 65535\nsstat : 0x102\n")
            return FakeSanitizeRunner.run(runner, argv, timeout)

        runner.run = run_fail
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert not summary.ok and "unsuccessfully" in summary.errors[0]

    def test_wipe_partitions_runs_wipefs_then_rereadpt(self, tmp_path):
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "wipe_partitions"}, {"kind": "zeros"}]
        )
        runner = FakeSanitizeRunner(device, cfg.size_bytes)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert summary.ok, summary.errors
        wipe = ["wipefs", "-a", str(device)]
        reread = ["blockdev", "--rereadpt", str(device)]
        assert wipe in runner.calls and reread in runner.calls
        assert runner.calls.index(wipe) < runner.calls.index(reread)
        assert summary.passes_done == [1, 2]

    def test_wipe_partitions_refuses_mounted(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "wipe_partitions"}])
        runner = FakeSanitizeRunner(device, cfg.size_bytes)
        data = json.loads(runner.lsblk)
        data["blockdevices"][0]["children"] = [
            {
                "name": "fakediskp1",
                "kname": "fakediskp1",
                "type": "part",
                "size": cfg.size_bytes,
                "mountpoints": ["/mnt/x"],
                "fstype": "ext4",
                "children": [],
            }
        ]
        runner.lsblk = json.dumps(data)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert not summary.ok
        assert any("mount" in e.lower() for e in summary.errors)
        assert not [c for c in runner.calls if c[:2] == ["wipefs", "-a"]]

    def test_wipe_partitions_warns_when_rereadpt_fails(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "wipe_partitions"}])
        runner = FakeSanitizeRunner(device, cfg.size_bytes)
        real_run = runner.run

        def run(argv, timeout=None):
            if argv[:2] == ["blockdev", "--rereadpt"]:
                runner.calls.append(list(argv))
                return FakeToolRunner.err("busy")
            return real_run(argv, timeout)

        runner.run = run
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert summary.ok, summary.errors
        assert any("rereadpt" in w for w in summary.warnings)

    def test_wipe_partitions_fails_when_wipefs_fails(self, tmp_path):
        cfg, device, _control = self.config(tmp_path, [{"kind": "wipe_partitions"}])
        runner = FakeSanitizeRunner(device, cfg.size_bytes)
        real_run = runner.run

        def run(argv, timeout=None):
            if argv[:2] == ["wipefs", "-a"]:
                runner.calls.append(list(argv))
                return FakeToolRunner.err("permission denied")
            return real_run(argv, timeout)

        runner.run = run
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert not summary.ok
        assert any("wipefs" in e for e in summary.errors)


# -- ata.py / hdparm --------------------------------------------------------------


HDPARM_IDENTIFY = """
/dev/sdb:

ATA device, with non-removable media
	Model Number:       Samsung SSD 860 EVO 500GB
Security:
		supported
	not	enabled
	not	locked
	not	frozen
		supported: enhanced erase
Sanitize Device:
	Supported
	BLOCK_ERASE_SUPPORTED
	CRYPTO_SCRAMBLE_SUPPORTED
"""

HDPARM_IDENTIFY_FROZEN = """
Security:
		supported
		frozen
Sanitize Device:
	BLOCK_ERASE_SUPPORTED
"""


class TestAtaParsers:
    def test_identify_unfrozen(self):
        caps = ata.parse_hdparm_identify(HDPARM_IDENTIFY)
        assert not caps.frozen
        assert caps.sanitize_block and caps.sanitize_crypto
        assert caps.security_erase and caps.security_erase_enhanced

    def test_identify_frozen(self):
        caps = ata.parse_hdparm_identify(HDPARM_IDENTIFY_FROZEN)
        assert caps.frozen
        assert caps.sanitize_block
        assert not caps.security_erase_enhanced

    def test_not_supported_lines(self):
        text = "\tnot\tBLOCK_ERASE_EXT command\n\tnot\tCRYPTO_SCRAMBLE_EXT command\n"
        caps = ata.parse_hdparm_identify(text)
        assert not caps.sanitize_block and not caps.sanitize_crypto

    def test_sanitize_status_tokens(self):
        assert ata.parse_sanitize_status("SD2: in progress").state == "in-progress"
        assert ata.parse_sanitize_status("SD0: success").state == "success"
        assert ata.parse_sanitize_status("SD1: failed").state == "failed"
        assert ata.parse_sanitize_status("Sanitize not supported").state == "unsupported"

    def test_command_builders(self):
        assert ata.sanitize_block_erase_command("/dev/sdb")[2] == "--sanitize-block-erase"
        erase = ata.security_erase_command("/dev/sdb", enhanced=True)
        assert "--security-erase-enhanced" in erase
        assert "p" in erase


class FakeAtaRunner(FakeToolRunner):
    def __init__(
        self, disk_path: Path, size: int, *, frozen: bool = False, identify: str | None = None
    ):
        super().__init__()
        self.disk_path = disk_path
        self.status_n = 0
        self.frozen = frozen
        self.identify = identify or (HDPARM_IDENTIFY_FROZEN if frozen else HDPARM_IDENTIFY)
        kname = disk_path.name
        self.lsblk = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": kname,
                        "kname": kname,
                        "type": "disk",
                        "size": size,
                        "model": "FakeSATA",
                        "serial": "S1",
                        "tran": "sata",
                        "mountpoints": [None],
                        "children": [],
                    }
                ]
            }
        )

    def run(self, argv, timeout=None):
        self.calls.append(list(argv))
        prog = argv[0]
        if prog == "lsblk":
            return FakeToolRunner.ok(self.lsblk)
        if prog == "findmnt":
            return FakeToolRunner.ok("")
        if prog == "hdparm" and "-I" in argv:
            return FakeToolRunner.ok(self.identify)
        if prog == "hdparm" and "--sanitize-block-erase" in argv:
            self.status_n = 1
            return FakeToolRunner.ok("sanitize started")
        if prog == "hdparm" and "--sanitize-crypto-scramble" in argv:
            self.status_n = 1
            return FakeToolRunner.ok("sanitize started")
        if prog == "hdparm" and "--sanitize-status" in argv:
            self.status_n += 1
            if self.status_n < 3:
                return FakeToolRunner.ok("SD2: sanitize operation currently in progress")
            return FakeToolRunner.ok("SD0: sanitize operation completed successfully")
        if prog == "hdparm" and "--security-set-pass" in argv:
            return FakeToolRunner.ok("password set")
        if prog == "hdparm" and ("--security-erase" in argv or "--security-erase-enhanced" in argv):
            return FakeToolRunner.ok("erased")
        if prog == "hdparm" and "--security-disable" in argv:
            return FakeToolRunner.ok("disabled")
        return FakeToolRunner.ok("")


class TestAtaOrchestrator:
    def config(self, tmp_path, passes, **kw):
        device = tmp_path / "fakedisk"
        device.write_bytes(b"\xaa" * (writer.BLOCK_SIZE * 2 + 5000))
        control = tmp_path / "control"
        control.mkdir(exist_ok=True)
        cfg = WipeConfig(
            device=str(device),
            passes=passes,
            confirmation_word="DESTROY",
            confirmation_device=str(device),
            control_dir=str(control),
            size_bytes=writer.BLOCK_SIZE * 2 + 5000,
            dev_dir=str(tmp_path),
            allow_non_nvme=True,
            **kw,
        )
        return cfg, device, control

    def test_sata_block_erase_issues_hdparm(self, tmp_path, monkeypatch):
        import chafftafarian.wipe.orchestrator as orch

        monkeypatch.setattr(orch, "SANITIZE_POLL_S", 0)
        monkeypatch.setattr(orch.time, "sleep", lambda *a, **k: None)
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "sanitize", "action": "sata-block-erase"}]
        )
        runner = FakeAtaRunner(device, cfg.size_bytes)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert summary.ok, summary.errors
        starts = [c for c in runner.calls if "--sanitize-block-erase" in c]
        assert starts, runner.calls

    def test_sata_frozen_refuses_firmware(self, tmp_path, monkeypatch):
        import chafftafarian.wipe.orchestrator as orch

        monkeypatch.setattr(orch, "SANITIZE_POLL_S", 0)
        monkeypatch.setattr(orch.time, "sleep", lambda *a, **k: None)
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "sanitize", "action": "sata-block-erase"}]
        )
        runner = FakeAtaRunner(device, 1, frozen=True)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert not summary.ok
        assert any("frozen" in e for e in summary.errors)

    def test_security_erase_set_pass_then_erase(self, tmp_path, monkeypatch):
        import chafftafarian.wipe.orchestrator as orch

        monkeypatch.setattr(orch, "SANITIZE_POLL_S", 0)
        monkeypatch.setattr(orch.time, "sleep", lambda *a, **k: None)
        cfg, device, _control = self.config(
            tmp_path, [{"kind": "sanitize", "action": "sata-secure-erase"}]
        )
        runner = FakeAtaRunner(device, 1)
        summary = WipeOrchestrator(cfg, runner, lambda *a, **k: None).run()
        assert summary.ok, summary.errors
        assert any("--security-set-pass" in c for c in runner.calls)
        assert any("--security-erase-enhanced" in c for c in runner.calls)
        assert any("--security-disable" in c for c in runner.calls)


class TestMultiTargetOrchestrator:
    def test_multi_target_pipeline_execution(self, tmp_path):
        dev1 = tmp_path / "dev1"
        dev2 = tmp_path / "dev2"
        dev1.write_bytes(b"\xaa" * (writer.BLOCK_SIZE * 2))
        dev2.write_bytes(b"\xbb" * (writer.BLOCK_SIZE * 2))
        control = tmp_path / "control"
        control.mkdir()

        targets = [
            {
                "device": str(dev1),
                "model": "Dev1",
                "size_bytes": dev1.stat().st_size,
                "disk_type": "ssd",
                "steps": [
                    {"n": 1, "kind": "zeros", "detail": "zero dev1"},
                ],
            },
            {
                "device": str(dev2),
                "model": "Dev2",
                "size_bytes": dev2.stat().st_size,
                "disk_type": "hdd",
                "steps": [
                    {"n": 1, "kind": "ones", "detail": "one dev2"},
                ],
            },
        ]
        cfg = WipeConfig(
            targets=targets,
            confirmation_word="DESTROY",
            confirmation_devices=[str(dev1), str(dev2)],
            control_dir=control,
            dev_dir=str(tmp_path),
            allow_non_nvme=True,
        )

        class MultiRunner(FakeToolRunner):
            def run(self, argv, timeout=None):
                if argv[0] == "lsblk":
                    return FakeToolRunner.ok(
                        json.dumps(
                            {
                                "blockdevices": [
                                    {
                                        "name": dev1.name,
                                        "kname": dev1.name,
                                        "type": "disk",
                                        "size": dev1.stat().st_size,
                                        "model": "D1",
                                        "serial": "1",
                                        "tran": "sata",
                                        "mountpoints": [None],
                                        "children": [],
                                    },
                                    {
                                        "name": dev2.name,
                                        "kname": dev2.name,
                                        "type": "disk",
                                        "size": dev2.stat().st_size,
                                        "model": "D2",
                                        "serial": "2",
                                        "tran": "sata",
                                        "mountpoints": [None],
                                        "children": [],
                                    },
                                ]
                            }
                        )
                    )
                if argv[0] == "findmnt":
                    return FakeToolRunner.ok("")
                return FakeToolRunner.ok("")

        events = []

        def emit(event, **fields):
            events.append({"event": event, **fields})

        orch = WipeOrchestrator(cfg, MultiRunner(), emit)
        summary = orch.run()

        assert summary.ok, summary.errors
        assert summary.passes_total == 2
        assert summary.passes_done == [1, 2]

        event_names = [e["event"] for e in events]
        assert "target_start" in event_names
        assert "target_done" in event_names
        assert event_names.count("target_start") == 2
        assert event_names.count("target_done") == 2

        assert dev1.read_bytes() == b"\x00" * len(dev1.read_bytes())
        assert dev2.read_bytes() == b"\xff" * len(dev2.read_bytes())


# -- protocol / worker config ---------------------------------------------------------


class TestProtocol:
    def test_read_events_skips_torn_lines(self):
        lines = ['{"event": "hello"}', "garbage{", '{"event": "done"}', ""]
        events = list(protocol.read_events(iter(lines)))
        assert [e["event"] for e in events] == ["hello", "done"]

    def test_required_keys(self):
        assert set(protocol.config_required_keys()) >= {
            "device",
            "passes",
            "confirmation_word",
            "confirmation_device",
            "control_dir",
        }

    def test_worker_rejects_bad_config(self, tmp_path, capsys):
        from chafftafarian.wipe import worker

        bad = tmp_path / "bad.json"
        bad.write_text('{"device": "/dev/nvme0n1"}')  # missing keys
        rc = worker.main(bad)
        assert rc == 2
        assert "missing keys" in capsys.readouterr().err

    def test_worker_refuses_non_root(self, tmp_path, monkeypatch):
        import io

        from chafftafarian.wipe import worker

        cfg = tmp_path / "wipe.json"
        cfg.write_text(
            json.dumps(
                {
                    "device": "/dev/nvme1n1",
                    "passes": [{"kind": "zeros"}],
                    "confirmation_word": "DESTROY",
                    "confirmation_device": "/dev/nvme1n1",
                    "control_dir": str(tmp_path),
                    "dry_run": True,
                }
            )
        )
        captured = io.StringIO()
        monkeypatch.setattr(sys, "stdout", captured)
        if worker.os.getuid() == 0:
            pytest.skip("running as root; non-root refusal untestable")
        rc = worker.main(cfg)
        assert rc == 1
        out = captured.getvalue()
        assert '"event": "error"' in out and "not running as root" in out
        assert out.strip().endswith('{"event": "done", "ok": false, "cancelled": false}')


def test_worker_module_dispatch(tmp_path):
    """`python -m chafftafarian --wipe-worker` reaches the worker without
    importing Qt (the headless-root requirement)."""
    import subprocess

    cfg = tmp_path / "wipe.json"
    cfg.write_text(
        json.dumps(
            {
                "device": "/dev/nvme1n1",
                "passes": [{"kind": "zeros"}],
                "confirmation_word": "DESTROY",
                "confirmation_device": "/dev/nvme1n1",
                "control_dir": str(tmp_path),
                "dry_run": True,
            }
        )
    )
    proc = subprocess.run(
        [sys.executable, "-m", "chafftafarian", "--wipe-worker", "--config", str(cfg)],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
        timeout=60,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if proc.returncode == 0:  # ran as root (CI must not)
        assert lines[0].startswith('{"event": "hello"')
    else:
        assert any('"event": "error"' in ln for ln in lines)
