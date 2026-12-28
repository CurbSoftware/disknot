"""Compatibility layer for suspended device-based synthetic file actions.

Do not operate on a guessed temporary path. A future implementation needs
verified mount ownership and run-scoped cleanup. Directory-based generation
uses the separate chaff adapter and remains available.
"""

from __future__ import annotations

from collections.abc import Callable

from .plan import DEVICE_CHAFF_HOLD
from .tools import ToolRunner


def create_chaff_on_device(
    dev_path: str,
    runner: ToolRunner,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    temp_mount_base: str = "/tmp/disknot-chaff",
) -> tuple[bool, str]:
    return False, DEVICE_CHAFF_HOLD


def delete_chaff_on_device(
    dev_path: str,
    runner: ToolRunner,
    *,
    temp_mount_base: str = "/tmp/disknot-chaff",
) -> tuple[bool, str]:
    return False, DEVICE_CHAFF_HOLD
