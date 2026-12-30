# Disknot

Chaff generation, NVMe tools, and drive sanitization in one desktop app.

Disknot fills wiped or fresh storage with realistic synthetic files
(documents, mail, spreadsheets, payload blobs) that are deterministic,
verifiable, and confined to their own run directories. It also
sanitizes NVMe drives properly: the controller Sanitize command bracketing overwrite
passes, with per-pass progress, cancellation that works, and sampled
verification.

The lineage is the point: wipe the drive, then fill it with chaff.

## Install

Download either the AppImage (`disknot-<version>-x86_64.AppImage`) or the
Flatpak bundle (`disknot-<version>-x86_64.flatpak`) from Releases. Linux only.

- **AppImage:** `chmod +x disknot-<version>-x86_64.AppImage && ./disknot-<version>-x86_64.AppImage`
- **Flatpak:** `flatpak install --user disknot-<version>-x86_64.flatpak && flatpak run com.curbsoftware.Disknot`

Device operations need root; the app asks through pkexec (a system
password dialog) at the moment an operation starts; the GUI itself never
runs as root. Requirements: `nvme-cli` for NVMe probing and sanitize,
`smartctl` (smartmontools) for the Inspect panel, `hdparm` for SATA/USB
firmware erase when non-NVMe devices are enabled
(`sudo apt install nvme-cli smartmontools hdparm` or the equivalent).

## The six exits

| Exit | View | What it does |
|---|---|---|
| 01 | DRIVES | the drive bay: identity sentences, partitions, OS-disk flags, Inspect (last sanitize + SMART) |
| 02 | SANITIZE | plan (paranoid / standard / quick) → typed DESTROY + device name → per-pass wipe |
| 03 | CHAFF | configure a run, preflight it, generate, watch it fill |
| 04 | RUNS | every run on record: inspect, verify (full/sampled), cleanup |
| 05 | SETTINGS | the few persisted knobs (including the non-NVMe device gate) |
| 06 | DISPATCH | log archives and live tails |

Keyboard: `1`–`6` jump exits, `Esc` backs out of dialogs.

## Safety model (the short version)

- The disk your OS runs on is never wipeable. No override exists.
- Active swap is never wipeable.
- Mounted drives are refused until unmounted, whether by you or explicitly by
  the worker (logged, and re-checked before every pass).
- Non-NVMe devices are off by default (a settings switch exists for SATA,
  USB, and loop-device testing). Firmware erase on those disks uses
  hdparm; frozen drives skip firmware erase and still run overwrite
  passes.
- Arming a wipe requires typing DESTROY **and** the device's kernel name.
- The root worker re-validates everything itself; it never trusts the GUI.
- Chaff never touches devices and never needs privileges. Filling free
  space is not sanitization and the app says so.

## Develop

```bash
cd apps/desktop
uv sync --extra dev
uv run python -m chafftafarian                  # the app
uv run python -m chafftafarian --screenshot all --out ../../screenshots
uv run pytest                                   # vendored + app tests
python -m http.server -d frontend 8765          # browser mode, then ?mock=1
uv run chaff generate --target /tmp/x --size 1MiB   # vendored CLI
```

## Packaging and releases

From this directory, `./package.sh` builds the AppImage in a new temporary
directory. It replaces the previous output only after all smoke checks pass.
An unavailable builder or a failed check stops the build.

The workflow examples under `generator/.github/workflows/` are nested below
the repository root. They do not run on pushes or tags in this repository.
Treat `scripts/publish.sh` at the repository root as a live release operation.
It can create a new GitHub release. For an existing release it requires all three
expected assets and matching sizes and SHA-256 digests. A difference puts the
release on hold. Check the version and the original build before proceeding.
The script refreshes the three local files under `~/projects/published/disknot/`
only after the release matches. For offline tests, use
`apps/desktop/tests/test_release_integrity.py` with pytest.

Documentation: docs/SPEC.md (behavior spec, decode tables, safety model),
PLAN.md (phases and the human-only real-device checklist),
apps/desktop/BRIDGE.md (the Qt ↔ HTML bridge contract), VENDORED.md
(provenance of the chaff core and the Control Room patterns).

## License

MIT. The chaff core is vendored from the Chafftafarian-Chaff-Generator
repository (MIT, CurbSoftware Inc); GUI architecture and packaging are
adapted from video-hls Control Room (MIT).
