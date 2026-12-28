"""Read NVMe identify and status records conservatively.

libnvme types.h defines NVME_CTRL_SANICAP_CES, BES, OWS and nvme_sanitize_sstat.
Status, never progress alone, determines completion. The CLI reserves action zero.
"""

from __future__ import annotations

import re

from .tools import ToolResult

_SANITIZE_ACTIONS = {
    "block-erase": 2,
    "overwrite": 3,
    "crypto-erase": 4,
}

NVME_ACTIONS = ("block-erase", "crypto-erase", "overwrite")


def sanact_for(action: str) -> int:
    """SANACT integer for a named action. Raises ValueError if unknown."""
    try:
        return _SANITIZE_ACTIONS[action]
    except KeyError:
        raise ValueError(f"unknown sanitize action {action!r}") from None


def sanitize_command(device: str, action: str, *, no_dealloc: bool = False) -> list[str]:
    """Only reviewed, non-reserved actions have an encoding."""
    sanact = sanact_for(action)
    argv = ["nvme", "sanitize", device, f"--sanact={sanact}"]
    if no_dealloc:
        argv.append("--no-dealloc")
    return argv


def sanitize_log_command(device: str) -> list[str]:
    return ["nvme", "sanitize-log", device]


def id_ctrl_command(device: str) -> list[str]:
    return ["nvme", "id-ctrl", device]


def nvme_list_command() -> list[str]:
    return ["nvme", "list", "--output-format=json"]


# -- sanicap -------------------------------------------------------------------


class SanitizeCaps:
    __slots__ = ("block_erase", "crypto_erase", "overwrite")

    def __init__(self, raw: int = 0):
        self.block_erase = bool(raw & 0b010)
        self.crypto_erase = bool(raw & 0b001)
        self.overwrite = bool(raw & 0b100)

    @property
    def supported(self) -> bool:
        return self.block_erase or self.crypto_erase or self.overwrite

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"SanitizeCaps(block_erase={self.block_erase}, "
            f"crypto_erase={self.crypto_erase}, overwrite={self.overwrite})"
        )


def parse_sanicap(value: int) -> SanitizeCaps:
    return SanitizeCaps(value & 0b111)


# nvme-cli prints the field in several shapes across versions:
#   "sanicap : 3"                     (modern, key : value)
#   "Sanitize Capabilities (SANCAP) : 0x3"   (verbose -H style)
_SANICAP_RE = re.compile(
    r"^\s*(?:sanicap|sanitize capabilities(?:\s*\(sancap\))?)\s*:\s*"
    r"(?:(\d+)|0x([0-9a-fA-F]+))\s*$",
    re.IGNORECASE,
)
_FNA_RE = re.compile(
    r"^\s*(?:fna|format nvm attributes(?:\s*\(fna\))?)\s*:\s*"
    r"(?:(\d+)|0x([0-9a-fA-F]+))\s*$",
    re.IGNORECASE,
)


def parse_sanicap_from_id_ctrl(text: str) -> SanitizeCaps:
    """Extract sanicap from `nvme id-ctrl` text output. Missing field
    means no sanitize support reported."""
    for line in text.splitlines():
        m = _SANICAP_RE.match(line)
        if m:
            raw = int(m.group(1) or m.group(2), 16 if m.group(2) else 10)
            return parse_sanicap(raw)
    return SanitizeCaps(0)


def parse_fna_from_id_ctrl(text: str) -> int:
    """Extract format nvm attributes (fna) bitfield from `nvme id-ctrl`."""
    for line in text.splitlines():
        m = _FNA_RE.match(line)
        if m:
            return int(m.group(1) or m.group(2), 16 if m.group(2) else 10)
    return 0


def has_nvme_reset_support(id_ctrl_text: str) -> bool:
    """Format support is not evidence of Sanitize support."""
    return parse_sanicap_from_id_ctrl(id_ctrl_text).supported


def single_namespace(id_ctrl_text: str) -> bool:
    """Refuse missing, repeated, shared, virtual or multi-namespace evidence."""
    fields = {}
    for line in id_ctrl_text.splitlines():
        name, sep, raw = line.partition(":")
        name = name.strip().lower()
        if name not in ("nn", "cmic"):
            continue
        if not sep or name in fields:
            return False
        try:
            fields[name] = int(raw.strip(), 0)
        except ValueError:
            return False
    return fields == {"nn": 1, "cmic": 0}


# -- sanitize status log ---------------------------------------------------------


class SanitizeLog:
    __slots__ = ("sprog", "sstat")

    def __init__(self, sprog: int, sstat: int):
        self.sprog = sprog
        self.sstat = sstat

    @property
    def percent(self) -> float:
        return 100.0 if self.state == "success" else min(self.sprog * 100.0 / 65536, 99.9)

    @property
    def state(self) -> str:
        """One of: never / success / failed / in-progress."""
        return {
            0b000: "never",
            0b001: "success",
            0b010: "in-progress",
            0b011: "failed",
            0b100: "success",
        }.get(self.sstat & 0b111, "unknown")

    @property
    def media_modified(self) -> bool:
        return bool(self.sstat & 0x100)  # bit 8: global data erasure

    @property
    def done(self) -> bool:
        return self.state in ("success", "failed")

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"SanitizeLog(sprog={self.sprog}, sstat=0x{self.sstat:x}, state={self.state})"


# key shapes across nvme-cli versions:
#   "sprog : 12345"   "SSTAT : 0x101"
#   "Sanitize Progress (SPROG) : 65535"   "Sanitize Status (SSTAT) : 0x101"
_SPROG_RE = re.compile(
    r"^\s*(?:sprog|sanitize progress(?:\s*\(sprog\))?)\s*:\s*(\d+)\s*$",
    re.IGNORECASE,
)
_SSTAT_RE = re.compile(
    r"^\s*(?:sstat|sanitize status(?:\s*\(sstat\))?)\s*:\s*(?:0x)?([0-9a-fA-F]+)\s*$",
    re.IGNORECASE,
)


def parse_sanitize_log(text: str) -> SanitizeLog:
    sprog = sstat = None
    for line in text.splitlines():
        m = _SPROG_RE.match(line)
        if m:
            if sprog is not None or len(m.group(1)) > 5:
                return SanitizeLog(0, 7)
            sprog = int(m.group(1))
            continue
        m = _SSTAT_RE.match(line)
        if m:
            if sstat is not None or len(m.group(1)) > 4:
                return SanitizeLog(0, 7)
            sstat = int(m.group(1), 16)
    if sstat is None or sprog is None or sprog > 65535:
        return SanitizeLog(0, 7)  # reserved state maps to unknown, never "never sanitized"
    return SanitizeLog(sprog=sprog, sstat=sstat)


def parse_nvme_list_json(text: str) -> list[dict]:
    """Parse `nvme list -o json`: {"Devices":[{"DevicePath":..., "ModelNumber":
    ..., ...}]}. Returns [] for anything unparsable: enumeration must never
    raise."""
    import json

    try:
        data = json.loads(text)
    except ValueError:
        return []
    devices = data.get("Devices") if isinstance(data, dict) else None
    if not isinstance(devices, list):
        return []
    return [d for d in devices if isinstance(d, dict)]


def result_or_none(result: ToolResult) -> str | None:
    """stdout when the command succeeded, else None."""
    return result.stdout if result.ok else None
