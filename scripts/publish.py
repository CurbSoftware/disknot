"""Verify Disknot's two release files before replacing the local publication copies."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = "CurbSoftware/disknot"
DEST = Path.home() / "projects/published/disknot"


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("conflicting release metadata")
    return record


def find_release(tag: str) -> dict | None:
    """A failed lookup or incomplete page must never imply that a tag is available."""
    page = 1
    match = None
    seen = set()
    while True:
        endpoint = f"repos/{REPO}/releases?per_page=100&page={page}"
        records = json.loads(
            subprocess.check_output(["gh", "api", endpoint]), object_pairs_hook=unique_fields
        )
        if not isinstance(records, list) or len(records) > 100:
            raise ValueError("invalid release list")
        for record in records:
            name = record.get("tag_name") if isinstance(record, dict) else None
            if not isinstance(name, str) or not name or name != name.strip() or name in seen:
                raise ValueError("missing or duplicate release tag")
            seen.add(name)
            if name == tag:
                match = record
        if len(records) < 100:
            return match
        page += 1


def fingerprints(files: list[Path]) -> dict[str, tuple[int, str]]:
    result = {}
    for file in files:
        if file.is_symlink() or not file.is_file() or not file.stat().st_size:
            raise ValueError(f"missing, empty or linked artifact {file.name}")
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result[file.name] = file.stat().st_size, "sha256:" + digest
    return result


def verify(release: dict | None, expected: dict[str, tuple[int, str]]) -> None:
    if (
        release is None
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise ValueError("release is missing, a draft or a prerelease")
    assets = release.get("assets")
    if not isinstance(assets, list) or len(assets) != len(expected):
        raise ValueError("unexpected set of release assets")
    remaining = expected.copy()
    for asset in assets:
        name = asset.get("name") if isinstance(asset, dict) else None
        if not isinstance(name, str) or name not in remaining:
            raise ValueError("missing, unexpected or duplicate asset name")
        size, digest = remaining.pop(name)
        if (
            asset.get("state") != "uploaded"
            or type(asset.get("size")) is not int
            or asset["size"] != size
            or asset.get("digest") != digest
        ):
            raise ValueError(f"unverified release bytes for {name}. Review the release version.")


def install(files: list[Path], dest: Path) -> None:
    """Back up both managed files before replacing either. Leave unrelated files alone."""
    dest.mkdir(exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix=".previous-", dir=dest))
    changed = []
    try:
        for file in files:
            target = dest / file.name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise ValueError(f"unexpected destination for {target.name}")
            if target.exists():
                os.link(target, backup / file.name)
        for file in files:
            target = dest / file.name
            file.replace(target)
            changed.append(target)
    except BaseException:
        for target in reversed(changed):
            saved = backup / target.name
            if saved.exists():
                saved.replace(target)
            else:
                target.unlink()
        shutil.rmtree(backup)
        raise
    shutil.rmtree(backup)


def main() -> None:
    project = Path("generator/apps/desktop/pyproject.toml")
    version = tomllib.loads(project.read_text())["project"]["version"]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("invalid desktop app version")
    tag = f"v{version}"
    if DEST.is_symlink() or (DEST.exists() and not DEST.is_dir()):
        raise ValueError(f"unexpected publication folder {DEST}")
    DEST.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".disknot-", dir=DEST.parent) as folder:
        stage = Path(folder)
        image = stage / f"disknot-{version}-x86_64.AppImage"
        flatpak = stage / f"disknot-{version}-x86_64.flatpak"
        wipe = stage / "secure_wipe.sh"
        build_env = {**os.environ, "DISKNOT_OUTPUT_DIR": folder}
        subprocess.run(
            ["./package.sh"],
            cwd="generator",
            env=build_env,
            check=True,
        )
        subprocess.run(
            ["./package-flatpak.sh"],
            cwd="generator",
            env={**build_env, "DISKNOT_REUSE_DIST": "1"},
            check=True,
        )
        shutil.copyfile(Path("wipe") / wipe.name, wipe, follow_symlinks=False)
        files = [image, flatpak, wipe]
        expected = fingerprints(files)
        image.chmod(0o755)
        flatpak.chmod(0o644)
        wipe.chmod(0o755)

        release = find_release(tag)
        if release is None:
            # Never overwrite, upload to, or remove files from an existing release.
            notes = (
                f"Disknot {version}. The AppImage and Flatpak bundle are the desktop app. "
                "secure_wipe.sh is the standalone NVMe wipe script."
            )
            subprocess.run(
                [
                    "gh",
                    "release",
                    "create",
                    tag,
                    *files,
                    "--repo",
                    REPO,
                    "--target",
                    "main",
                    "--title",
                    tag,
                    "--notes",
                    notes,
                ],
                check=True,
            )
            release = find_release(tag)
        verify(release, expected)
        if fingerprints(files) != expected:
            raise ValueError("staged files changed during release verification")
        install(files, DEST)
        print(f"Verified {tag} and updated {DEST}")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Disknot release held. {exc}")
