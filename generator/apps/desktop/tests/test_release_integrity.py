"""Run the real release entry point with only synthetic files and local CLI doubles."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
VERSION = "0.2.1"
TAG = f"v{VERSION}"
IMAGE = f"disknot-{VERSION}-x86_64.AppImage"
FLATPAK = f"disknot-{VERSION}-x86_64.flatpak"
WIPE = "secure_wipe.sh"
PUBLISHED = Path("projects/published/disknot")
FILES = {IMAGE: b"new image", FLATPAK: b"new flatpak", WIPE: b"new script"}


def release() -> dict:
    return {
        "tag_name": TAG,
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": name,
                "state": "uploaded",
                "size": len(body),
                "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
            }
            for name, body in FILES.items()
        ],
    }


def executable(path: Path, code: str) -> None:
    path.write_text(f"#!{sys.executable}\n" + code)
    path.chmod(0o700)


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "synthetic project"
    for directory in ("bin", "scripts", "wipe", "generator/apps/desktop", "generator/packaging"):
        (root / directory).mkdir(parents=True)
    # Copy only the release entry point. Never resolve a real home, CLI or packaging tool.
    for script in (REPO / "scripts").glob("publish.*"):
        shutil.copy(script, root / "scripts")
    for tool in ("bash", "dirname", "mkdir", "cp", "find", "rm", "chmod", "mktemp", "cat", "grep"):
        (root / "bin" / tool).symlink_to(Path("/usr/bin") / tool)
    (root / "bin/python3").symlink_to(sys.executable)
    executable(root / "bin/uv", "pass")
    executable(
        root / "generator/package.sh",
        f"""import os, sys
from pathlib import Path
mode = os.environ['BUILD']
dest = Path(os.environ.get('DISKNOT_OUTPUT_DIR', 'packaging')) / '{IMAGE}'
if mode == 'link':
    dest.symlink_to(Path('packaging/{IMAGE}').resolve())
elif mode != 'absent':
    dest.write_bytes(b'' if mode == 'empty' else {FILES[IMAGE]!r})
    dest.chmod(0o755)
sys.exit(17 if mode == 'failed' else 0)
""",
    )
    executable(
        root / "generator/package-flatpak.sh",
        f"""import os, sys
from pathlib import Path
mode = os.environ.get('FLATPAK_BUILD', 'success')
dest = Path(os.environ.get('DISKNOT_OUTPUT_DIR', 'packaging')) / '{FLATPAK}'
if mode != 'absent':
    dest.write_bytes(b'' if mode == 'empty' else {FILES[FLATPAK]!r})
    dest.chmod(0o644)
sys.exit(19 if mode == 'failed' else 0)
""",
    )
    executable(
        root / "bin/gh",
        f"""import json, sys
from pathlib import Path
cmd = sys.argv[1:]
with open("calls", "a") as log:
    print(json.dumps(cmd), file=log)
if cmd[0] == 'api':
    endpoint = cmd[1]
    assert endpoint.startswith('repos/CurbSoftware/disknot/releases?')
    path = Path('after' if Path('created').exists() else 'before')
    if endpoint.endswith("&page=2"):
        path = Path("page2")
    if not path.exists():
        sys.exit(1)
    print(path.read_text())
elif cmd[:3] == ['release', 'create', '{TAG}']:
    if Path('fail-create').exists():
        sys.exit(1)
    Path('created').touch()
    if Path('mutate').exists():
        Path(cmd[3]).write_bytes(b"changed after submission")
else:
    sys.exit(2)
""",
    )
    (root / "generator/apps/desktop/pyproject.toml").write_text(
        f'[project]\nversion = "{VERSION}"\n'
    )
    (root / "generator/packaging" / IMAGE).write_bytes(b"prior build")
    (root / "wipe" / WIPE).write_bytes(FILES[WIPE])
    published = root / PUBLISHED
    published.mkdir(parents=True)
    for name in (*FILES, "notes.txt"):
        (published / name).write_bytes(b"prior " + name.encode())
    (root / "before").write_text(json.dumps([release()]))
    return root


def run(
    project: Path, *, build: str = "success", ok: bool = False, image: bytes = FILES[IMAGE]
) -> list[list[str]]:
    result = subprocess.run(
        ["bash", "scripts/publish.sh"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=20,
        env={"PATH": str(project / "bin"), "HOME": str(project), "BUILD": build},
    )
    assert (result.returncode == 0) == ok, result.stderr
    assert (project / "generator/packaging" / IMAGE).read_bytes() == b"prior build"
    for name in (*FILES, "notes.txt"):
        dest = project / PUBLISHED / name
        assert dest.read_bytes() == (
            (image if name == IMAGE else FILES[name])
            if ok and name in FILES
            else b"prior " + name.encode()
        )
        if ok and name in (IMAGE, WIPE):
            assert os.access(dest, os.X_OK)
    log = project / "calls"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize("build", ["failed", "empty", "absent", "link"])
def test_failed_or_missing_build_stops_before_release(project, build):
    assert run(project, build=build) == []


@pytest.mark.parametrize("reply", [None, "", "{", "null", "{}", "[{}]"])
def test_lookup_failure_cannot_become_release_creation(project, reply):
    before = project / "before"
    if reply is None:
        before.unlink()
    else:
        before.write_text(reply)
    assert [call[0] for call in run(project)] == ["api"]


@pytest.mark.parametrize(
    "problem",
    [
        "different image",
        "different script",
        "absent digest",
        "malformed digest",
        "wrong size",
        "noninteger size",
        "duplicate asset only",
        "prerelease",
        "missing",
        "unexpected",
        "duplicate",
        "incomplete",
        "duplicate tag",
        "draft",
    ],
)
def test_existing_ambiguous_release_is_held(project, problem):
    record = release()
    assets = record["assets"]
    match problem:
        case "different image" | "different script":
            assets[int(problem == "different script")]["digest"] = "sha256:" + "0" * 64
        case "absent digest":
            del assets[0]["digest"]
        case "malformed digest":
            assets[0]["digest"] = "sha256:unknown"
        case "wrong size":
            assets[1]["size"] += 1
        case "noninteger size":
            assets[0]["size"] = float(assets[0]["size"])
        case "duplicate asset only":
            assets[0] = assets[1]
        case "prerelease":
            record["prerelease"] = True
        case "missing":
            assets.pop()
        case "unexpected":
            assets.append({**assets[0], "name": "chafftafarian-x86_64.AppImage"})
        case "duplicate":
            assets.append(assets[1])
        case "incomplete":
            assets[0]["state"] = "starter"
        case "draft":
            record["draft"] = True
    records = [record] * (2 if problem == "duplicate tag" else 1)
    (project / "before").write_text(json.dumps(records))
    assert [call[0] for call in run(project)] == ["api"]


def test_conflicting_digests_in_same_json_record_are_held(project):
    before = project / "before"
    before.write_text(before.read_text().replace('"digest":', '"digest": null, "digest":'))
    assert [call[0] for call in run(project)] == ["api"]


@pytest.mark.parametrize("readable", [True, False])
def test_complete_listing_required_before_creating_a_tag(project, readable):
    older = [{"tag_name": f"v1.0.{i}"} for i in range(100)]
    (project / "before").write_text(json.dumps(older))
    if readable:
        (project / "page2").write_text(json.dumps([release()]))
    calls = run(project, ok=readable)
    assert [call[0] for call in calls] == ["api", "api"]
    assert calls[1][1].endswith("&page=2")


@pytest.mark.parametrize("problem", ["mutate", "fail-create"])
def test_failed_creation_or_changed_staging_preserves_local_files(project, problem):
    (project / "before").write_text("[]")
    (project / "after").write_text(json.dumps([release()]))
    (project / problem).touch()
    calls = run(project)
    assert [call[0] for call in calls[:2]] == ["api", "release"]


def test_matching_release_only_refreshes_verified_files(project):
    assert [call[0] for call in run(project, ok=True)] == ["api"]


@pytest.mark.parametrize("confirmed", [False, True])
def test_new_release_requires_verified_receipt(project, confirmed):
    (project / "before").write_text("[]")
    (project / "after").write_text(json.dumps([release()] if confirmed else []))
    calls = run(project, ok=confirmed)
    assert [call[0] for call in calls] == ["api", "release", "api"]
    assert calls[1][1:3] == ["create", TAG]
    assert [Path(name).name for name in calls[1][3:6]] == list(FILES)


def test_failed_second_replace_restores_previous_files(project, monkeypatch):
    module = runpy.run_path(str(REPO / "scripts/publish.py"))
    dest = project / PUBLISHED
    stage = project / "staging"
    stage.mkdir()
    for name, content in FILES.items():
        (stage / name).write_bytes(content)
    original = Path.replace

    def replace(self, target):
        if self == stage / WIPE:
            raise OSError("simulated second replacement failed")
        return original(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="second replacement"):
        module["install"]([stage / name for name in FILES], dest)
    assert {f.name: f.read_bytes() for f in dest.iterdir()} == {
        name: b"prior " + name.encode() for name in (*FILES, "notes.txt")
    }


@pytest.mark.parametrize(
    "mode", ["offline", "no-image", "ambiguous", "failed-smoke", "ok", "fallback", "release"]
)
def test_packaging_only_keeps_a_fresh_smoked_image(project, mode):
    # Exercise the whole shell script with inert launchers and no real tool downloads.
    desktop = project / "generator/apps/desktop"
    pkg = project / "generator/packaging"
    shutil.copy(REPO / "generator/packaging/appimage.sh", pkg)
    (pkg / "cache").mkdir()
    (desktop / "frontend/assets").mkdir(parents=True)
    (desktop / "frontend/assets/icon.svg").touch()
    (pkg / "icon-512.png").write_bytes(b"icon")
    (pkg / "unrelated-x86_64.AppImage").write_bytes(b"keep")
    (desktop / "src/chaff_generator").mkdir(parents=True)
    (desktop / ".venv/bin").mkdir(parents=True)
    for tool in ("python", "pyinstaller"):
        executable(desktop / ".venv/bin" / tool, "pass")
    dist = desktop / "dist/chafftafarian"
    ui = dist / "share/chafftafarian/frontend"
    ui.mkdir(parents=True)
    (ui / "index.html").touch()
    (dist / "QtWebEngineProcess").touch()
    executable(dist / "chafftafarian", "pass")
    for tool in ("sed", "head", "du", "cut", "env", "mv", "stat", "basename"):
        (project / "bin" / tool).symlink_to(Path("/usr/bin") / tool)
    executable(project / "bin/curl", "raise SystemExit(1)")
    executable(
        project / "stub-image",
        """import os, sys
from pathlib import Path
if os.environ.get("MODE") == "failed-smoke":
    sys.exit(42)
if "--out" in sys.argv:
    (Path(sys.argv[-1]) / "drives.png").write_bytes(b"fixture")
""",
    )
    if mode != "offline":
        executable(
            pkg / "cache/linuxdeploy-x86_64.AppImage",
            """import os, shutil
from pathlib import Path
mode = os.environ.get("MODE")
source = Path.home() / "stub-image"
if mode not in ("no-image", "fallback"):
    shutil.copy(source, os.environ["LDAI_OUTPUT"])
if mode in ("ambiguous", "fallback"):
    shutil.copy(source, "Disknot-x86_64.AppImage")
""",
        )
    if mode == "release":
        shutil.copy(REPO / "generator/package.sh", project / "generator")
        record = release()
        body = (project / "stub-image").read_bytes()
        record["assets"][0].update(
            size=len(body), digest="sha256:" + hashlib.sha256(body).hexdigest()
        )
        (project / "before").write_text(json.dumps([record]))
        assert [call[0] for call in run(project, ok=True, image=body)] == ["api"]
        return
    result = subprocess.run(
        ["bash", "appimage.sh"],
        cwd=pkg,
        capture_output=True,
        text=True,
        timeout=20,
        env={"PATH": str(project / "bin"), "HOME": str(project), "MODE": mode},
    )
    success = mode in ("ok", "fallback")
    assert (result.returncode == 0) == success, result.stderr
    if not success:
        assert {
            "offline": "No AppImage was produced",
            "no-image": "did not produce an executable AppImage",
            "ambiguous": "two different image names",
            "failed-smoke": "AppImage selftest failed",
        }[mode] in result.stderr, result.stderr
    assert (pkg / IMAGE).read_bytes() == (
        (project / "stub-image").read_bytes() if success else b"prior build"
    )
    assert (pkg / "unrelated-x86_64.AppImage").read_bytes() == b"keep"
    assert not list(pkg.glob(".disknot-build-*"))
