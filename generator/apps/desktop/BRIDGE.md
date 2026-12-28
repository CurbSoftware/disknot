# BRIDGE.md: the Qt ↔ HTML contract (frozen)

Chafftafarian embeds the frontend in a `QWebEngineView`. Python exposes
exactly one object over a `QWebChannel`: id **`api`**. Every slot takes and
returns **strings** (`QString`); every payload is **JSON** encoded in
UTF-8. Async slots return immediately (JS gets `undefined`); results
stream back as signals.

Do not change payload field names. Additive fields may appear: ignore ones
you do not know.

## Signals (Qt → JS)

### `lineReady(QString channel, QString text)`

| channel      | source                                          |
|--------------|-------------------------------------------------|
| `chaff`      | one engine event as JSON (see below)            |
| `chaff.log`  | sparse human-readable generation lines          |
| `wipe`       | one worker event as JSON (see below)            |
| `wipe.log`   | formatted human wipe lines                      |
| `tail`       | live tail started via `tailStart(path)`         |

### `reportReady(QString channel, QString json)`

| channel          | payload                                             |
|------------------|-----------------------------------------------------|
| `chaff.summary`  | final GenerationResult + `ok`, `cancelled`          |
| `verify`         | verification report (counts, affected, ok)          |
| `cleanup`        | runCleanup result                                   |
| `probe`          | reserved: device/tool probe summary                 |

### `stateChanged(QString json)`

`{"busy": bool, "kind": "chaff"|"wipe"|null, "started": iso|null,
"core_version": str, "tools": {name: path|null}}`: one operation at a
time across the whole app.

## Slots

### `QString getBootstrap()`

```json
{"core": {"version": "0.2.0", "ready": true},
 "tools": {"nvme": "/usr/sbin/nvme", "pkexec": "/usr/bin/pkexec",
           "lsblk": "/usr/bin/lsblk", "findmnt": "/usr/bin/findmnt",
           "smartctl": "/usr/sbin/smartctl", "hdparm": "/usr/sbin/hdparm",
           "wipefs": "/usr/sbin/wipefs", "blockdev": "/usr/sbin/blockdev"},
 "busy": false, "kind": null, "root": false,
 "in_flatpak": false, "privileged_probe": false,
 "app_settings": {"allow_non_nvme": false, "default_target": ""}}
```

`tools` values are `null` when missing. `default_target` is where runs
live (set after the first successful generation).

- `QString probePrivileged()` → `{"ok": bool, "error": str|null}`. Runs the
  headless `--probe-devices` helper via `pkexec` (or `flatpak-spawn --host pkexec`
  inside Flatpak) to populate read-only NVMe/SMART/ATA inspection data without
  running the GUI as root. Live `lsblk` and `findmnt` checks always stay live,
  and the root wipe worker never uses cached probe data.

### Devices

- `QString deviceList()` → `{"devices": [...], "error": null}`. Failed scans return an empty list and a diagnostic. Each device has this shape.

```json
{"kname": "nvme1n1", "path": "/dev/nvme1n1", "type": "disk",
 "transport": "nvme", "size_bytes": 1000204886016,
 "model": "WD_BLACK SN770 1TB", "serial": "…",
 "is_nvme": true, "os_disk": false, "system_verified": true, "ambiguous_scope": false, "mounted": false, "swap": false,
 "mountpoints": [], "partitions": [{"name": "nvme1n1p1",
 "size_bytes": 1, "mountpoints": [], "fstype": "ext4"}],
 "sanitize": {"supported": true, "block_erase": true,
              "crypto_erase": false, "overwrite": false}}
```

`sanitize` is `null` for non-NVMe or a failed probe.

- `QString deviceDetail(pathOrKname)` → one device or `{"error": …}`.
  Same object as a `deviceList` entry, plus:

```json
"last_sanitize": {"state": "success|failed|never|in-progress|unknown",
                  "media_modified": true, "percent": 100.0},
"smart": {"passed": true, "temperature_c": 36, "power_on_hours": 1404,
          "firmware": "731030WD", "percentage_used": 3,
          "available_spare": 100, "media_errors": 0},
"smart_error": null,
"ata": {"frozen": false, "sanitize_block": true, "sanitize_crypto": false,
        "security_erase": true, "security_erase_enhanced": false}
```

`last_sanitize` is `null` when the probe fails or the disk is not NVMe.
`smart` is `null` when the probe fails; `smart_error` is then
`"missing"` | `"permission"` | `"failed"`.
`ata` is `null` on NVMe, or when `hdparm -I` fails. It is probed only on
`deviceDetail` and `wipePlan`, never on `deviceList`.

### Wipe

- `QString wipePlan(config_json)`: config
  `{"device", "verify"?, "quick"?, "unmount"?, "plan"?, "sanitize_action"?}`
  → plan.

  `plan` is `"paranoid"` | `"standard"` | `"quick"`. When omitted, `quick`
  (bool) selects quick vs paranoid, matching older callers.
  `sanitize_action` is `"block-erase"` (default), `"crypto-erase"`,
  `"overwrite"`, `"sata-block-erase"`, `"sata-crypto"`, or
  `"sata-secure-erase"`. NVMe uses the first three (SANACT 2 / 4 / 3).
  The legacy `sata-*` actions are retained for compatibility. Firmware execution and device-based synthetic file actions are blocked. The non-NVMe preference cannot bypass those restrictions.

```json
{"device": "/dev/nvme1n1", "model": "…", "serial": "…", "size_bytes": …,
 "passes": [{"n": 1, "kind": "sanitize|zeros|ones|verify",
             "detail": "…", "est_s": 5001|null,
             "action": "block-erase"}],
 "sanitize_supported": true, "blockers": ["…"], "notes": ["…"],
 "confirmation": {"word": "DESTROY", "device": "/dev/nvme1n1"}}
```

`blockers` is empty when the plan may proceed.

The current desktop calls `pipelinePresets` with the preset and ordered device list. It then calls `pipelinePlan` with the complete per-drive targets and the explicit unmount choice. Both return global blockers and an ordered `targets` array. Any error, missing target, per-drive blocker or unsupported step disables confirmation.

`wipeStart` checks the confirmation word, ordered `confirm_devices` and the reviewed path, serial, model and size for every target. Legacy callers must return the same identity fields and `confirm_device`. An acknowledgement only indicates acceptance. The operation stays busy through the final `wipe.summary` message.

`wipeAbort` acknowledges a cancellation request. Controller operations can continue independently. The worker keeps watching and skips later steps. A timeout or unreadable status leaves the hardware outcome unconfirmed.

Worker events on the `wipe` channel (one JSON per line):

```json
{"event": "hello", "pid": 1234, "device": "…", "uid": 0}
{"event": "log"|"warning"|"error", "text": "…"}
{"event": "pass_start", "passno": 2, "kind": "zeros", "detail": "…"}
{"event": "pass_progress", "passno": 2, "bytes_done": …, "bytes_total": …, "percent": 41.2}
{"event": "sanitize_progress", "passno": 1, "percent": 63.0, "sstat": 2, "state": "in-progress"}
{"event": "verify_progress", "passno": 7, "checked": 12, "of": 67}
{"event": "done", "ok": true, "cancelled": false, "passes_total": 6,
 "passes_done": [1,2,3,4,5,6], "verify_ok": true, "verify_mismatches": [],
 "warnings": [], "errors": [], "duration_s": 4188.2}
```

(The field is `passno`, not `pass`: it must survive Python keyword rules.)

### Chaff

- `QString chaffPreflight(config_json)` tests writability by creating a tiny
  temporary file exclusively and removing it. Only call it after the user
  chooses Preflight. The result includes `ok`, `target_path`, `free_bytes`,
  `requested_bytes`, `projected_remaining_bytes` (above the reserve),
  `estimated_file_count`, `formats` and `warnings`. Refusals return
  `{"ok": false, "error": "…"}`. Generate requires the same settings and
  a fresh successful preview for each attempt. The bridge retains the
  directory identity and reviewed payload size. It consumes them on the
  first start attempt. The worker may reduce a dynamic size to respect
  available space. A larger available size cannot increase the payload.
- `QString chaffStart(config_json)` → ack; events stream on `chaff`
  (engine events, each carrying `"event": "ProgressUpdated"` etc. plus the
  dataclass fields); human lines on `chaff.log`; final `chaff.summary`
  carrying the `GenerationResult` fields plus `ok`/`cancelled`.
- `chaffCancel/chaffPause/chaffResume()` → `{"ok": bool, "error": …}`.

An exact-size example follows SPEC 1.2. For `percent_free`, replace `amount` with `"percent": "1"`. Omit both fields for `fill_until_reserve`.

```json
{"target": {"path": "/srv/chaff", "mode": "exact",
            "amount": "16 MiB", "reserve": "2 GB"},
 "profile": "realistic-desktop", "seed": 0,
 "directory_layout": "realistic", "completion": "keep",
 "file_types": {"txt": true}}
```

### Runs

- `QString runsList(path="")` → array of
  `{root, run_id, created_at, app_version, has_manifest, file_count,
  bytes_written, status}` (empty list when no default target is set).
- `QString runInspect(path)` → manifest summary + five largest files, or
  `{"error": …}` for run dirs without a manifest.
- `QString verifyStart(path, mode="full|sample|metadata")` → ack; one
  `verify` report: counts by verdict, `affected` (first 50 non-INTACT),
  `files_checked/total`, bytes, `ok`, `cancelled`.
- `QString runCleanup(path, action="delete|trash")` → `{"ok", "warnings"}`
  or a refusal error (the vendored safety checklist applies).

### Settings

- `QString settingsGet()` →
  `{"specs": {"device": [FieldSpec…]}, "values": {"device": {name: value}}}`
  where FieldSpec is `{name, default, kind, choices, help, label, group}`.
- `QString settingsSave(values_json)` → `{"ok": bool, "errors": [...]}`.

### Logs / OS

- `QString logsList()` → wipe archives then chaff journals:
  `{engine, name, path, size_bytes, mtime}`.
- `QString logRead(path, tail_bytes="65536")` → `{path, text}` or
  `{path, text: "", error: "not found"}`.
- `void tailStart(path)` / `void tailStop()`: lines arrive on `tail`.
- `QString pickDirectory(current)` → chosen path or "".
- `void openPath(path)` / `void revealFile(path)`.
- `void viewReady(view)`: the screenshot harness waits on this.
