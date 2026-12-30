"""The published AppImage name is disknot-<version>-x86_64.AppImage. See docs/tdd-plan.md."""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chafftafarian import __version__

GENERATOR = Path(__file__).resolve().parents[3]


def _version_from_pyproject() -> str:
    text = (GENERATOR / "apps/desktop/pyproject.toml").read_text()
    match = re.search(r'^version = "([^"]+)"', text, re.M)
    assert match
    return match.group(1)


def test_version_matches_pyproject_and_package():
    version = _version_from_pyproject()
    assert version == "0.2.1"
    assert __version__ == version
    assert f"disknot-{__version__}-x86_64.AppImage" == f"disknot-{version}-x86_64.AppImage"


def test_appimage_script_uses_the_versioned_name():
    text = (GENERATOR / "packaging/appimage.sh").read_text()
    assert 'APPIMAGE_FILE="disknot-${APP_VERSION}-x86_64.AppImage"' in text
    assert "LDAI_OUTPUT" in text
    assert "Disknot-x86_64.AppImage" in text


def test_package_script_points_at_the_versioned_name():
    text = (GENERATOR / "package.sh").read_text()
    assert "disknot-<version>-x86_64.AppImage" in text
    assert "appimage.sh" in text


def test_release_workflow_globs_the_versioned_name():
    text = (GENERATOR / ".github/workflows/release.yml").read_text()
    ci = (GENERATOR / ".github/workflows/ci.yml").read_text()
    assert "packaging/disknot-*-x86_64.AppImage" in text
    assert "packaging/disknot-*-x86_64.AppImage" in ci


def test_unversioned_name_is_not_what_packaging_writes():
    text = (GENERATOR / "packaging/appimage.sh").read_text()
    assert 'APPIMAGE_FILE="disknot-x86_64.AppImage"' not in text
    assert 'APPIMAGE_FILE="chafftafarian-x86_64.AppImage"' not in text
