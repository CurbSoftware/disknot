"""Unit tests for the standalone wipe/secure_wipe.sh script helpers."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
SCRIPT = REPO / "wipe/secure_wipe.sh"


def _make_exec(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o700)


def _env_with_bin(bin_dir: Path, **extra: str) -> dict[str, str]:
    return {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "LC_ALL": "C",
        **extra,
    }


def test_secure_wipe_script_syntax() -> None:
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("sequence", "expected_rc", "needle"),
    [
        (
            [
                "Sanitize Progress (SPROG) : 32768\nSanitize Status (SSTAT) : 0x2\n",
                "Sanitize Progress (SPROG) : 65535\nSanitize Status (SSTAT) : 0x101\n",
            ],
            0,
            "Sanitize completed! (sstat=0x101)",
        ),
        (
            ["Sanitize Progress (SPROG) : 65535\nSanitize Status (SSTAT) : 0x104\n"],
            0,
            "Sanitize completed! (sstat=0x104)",
        ),
        (
            ["Sanitize Progress (SPROG) : 12000\nSanitize Status (SSTAT) : 0x3\n"],
            1,
            "Sanitize failed (sstat=0x3)!",
        ),
        (
            ["unexpected output without status fields\n"],
            1,
            "Could not parse SSTAT",
        ),
    ],
)
def test_monitor_sanitize_states(
    tmp_path: Path, sequence: list[str], expected_rc: int, needle: str
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "count"
    counter.write_text("0", encoding="utf-8")
    for idx, text in enumerate(sequence):
        (tmp_path / f"log_{idx}.txt").write_text(text, encoding="utf-8")

    _make_exec(bin_dir / "sleep", "exit 0")
    _make_exec(
        bin_dir / "nvme",
        f"""
if [[ "$1" != "sanitize-log" ]]; then
  echo "unexpected nvme subcommand: $*" >&2
  exit 2
fi
idx=$(cat "{counter}")
next=$(( idx + 1 ))
printf '%s' "$next" > "{counter}"
cat "{tmp_path}/log_${{idx}}.txt"
""",
    )

    result = subprocess.run(
        ["bash", "-c", 'source "$1" && monitor_sanitize /dev/nvme99n1', "_", str(SCRIPT)],
        env=_env_with_bin(bin_dir),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == expected_rc, result.stdout + result.stderr
    assert needle in (result.stdout + result.stderr)


@pytest.mark.parametrize(
    ("size", "label"),
    [
        (2 * 1024 * 1024 + 8192, "sector-aligned"),
        (2 * 1024 * 1024 + 13, "unaligned-tail"),
    ],
)
def test_write_pattern_exact_ones_and_zeros(tmp_path: Path, size: int, label: str) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Report 4096-byte logical sectors so O_DIRECT works reliably on regular ext4 files.
    _make_exec(
        bin_dir / "blockdev",
        f"""
if [[ "$1" == "--getss" ]]; then
  echo 4096
  exit 0
fi
if [[ "$1" == "--getsize64" ]]; then
  echo {size}
  exit 0
fi
exit 2
""",
    )

    target = tmp_path / f"{label}.img"
    target.write_bytes(b"\xa5" * size)

    for pattern, expected_byte in (("ones", b"\xff"), ("zeros", b"\x00")):
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1" && write_pattern "$2" "$3" "$4"',
                "_",
                str(SCRIPT),
                str(target),
                pattern,
                str(size),
            ],
            env=_env_with_bin(bin_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{label}/{pattern}: {result.stdout}{result.stderr}"
        data = target.read_bytes()
        assert len(data) == size
        assert data == expected_byte * size
