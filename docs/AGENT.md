# Agent / headless sync

Use the `intervalssync` CLI (headless companion to **Intervals Sync**) to sync
cycling activities to intervals.icu without the GUI. Sources: **iGPSPORT**
(default) or **Bryton Active** (`--source bryton`).
Also uploads planned workouts from intervals.icu to **iGPSPORT** or **Bryton Active**.

## Prerequisites

- [uv](https://docs.astral.sh/uv/) installed

Run these commands from a [fork checkout](../README.md#run-from-source)
using Python 3.13. Use the reviewed Git revision when reproducing a relay
deployment. The Dockerfile records the revision installed in the image.

## Credential setup

Use an owner-only file populated through a private editor. The default CLI
path is `~/.hermes/.env` or `$HERMES_HOME/.env` for a named profile. An explicit
`--env-file` selects another path. Keep values out of shell history and Git.

- iGPSPORT requires `INTERVALSSYNC_IGPSPORT_USER` and `INTERVALSSYNC_IGPSPORT_PASSWORD`.
  For China accounts, use the phone number and set `INTERVALSSYNC_IGPSPORT_REGION=china`.
- Bryton uses `INTERVALSSYNC_BRYTON_EMAIL` and `INTERVALSSYNC_BRYTON_PASSWORD`.
- Both use `INTERVALSSYNC_INTERVALS_API_KEY` from Intervals.icu Settings → Developer.

Verify:

```bash
uv run intervalssync check                   # iGPSPORT keys
uv run intervalssync check --source bryton   # Bryton keys
```

Optional: `--env-file /path/to/.env` on the **intervalssync** command (e.g.
`uv run intervalssync sync-zones --env-file .env`).

Check the source revision and CLI version. Development builds may report a placeholder version.

```bash
git rev-parse HEAD
uv run intervalssync --version
```

## Agent invocation

### Activity sync

```bash
uv run intervalssync sync --json                   # iGPSPORT
uv run intervalssync sync --source bryton --json   # Bryton Active
```

- **Progress** on **stderr**; **result** JSON on **stdout**.
- **Exit code:** `0` success · `1` sync error · `2` missing credentials

Synthetic excerpt of an iGPSPORT result. The activity list and ID map are private. Log aggregate counters only.

```json
{
  "ok": true,
  "source": "igpsport",
  "listed": 5,
  "uploaded": 2,
  "linked": 0,
  "activity_map": {"123": "i456"},
  "skipped": 3,
  "failed": 0,
  "downloaded": 2,
  "activities": [{"ride_id": 123, "title": "Morning ride", "start_time": "2026-06-15 08:00:00"}]
}
```

Bryton success uses `"source": "bryton"` and `activity_id` instead of `ride_id`.

### Workout upload (intervals.icu → iGPSPORT or Bryton)

```bash
uv run intervalssync upload-workouts --json                   # iGPSPORT
uv run intervalssync upload-workouts --source bryton --json   # Bryton Active
```

Requires credentials for the chosen target. Same exit-code rules.

### Zone sync (intervals.icu → iGPSPORT profile)

```bash
uv run intervalssync sync-zones --env-file .env --json
```

- **iGPSPORT-only** (no `--source` flag)
- Reads FTP, LTHR, max HR, power zones, and HR zones from intervals.icu `sport-settings/Ride` (override with `--sport`), plus athlete weight (`icu_weight`) rounded to whole kg
- Writes thresholds/zones via `UpdatePersonalIntervalInfo`, and weight via `User/UpdatePersonalUserInfo` (the endpoint the app profile editor uses)
- Progress on **stderr**; result JSON on **stdout**; same exit codes as other commands

Success example:

```json
{
  "ok": true,
  "source": "igpsport",
  "before": {
    "ftp": 240,
    "lthr": 153,
    "mhr": 193,
    "weight": 79.0,
    "power_zones": "0-132 | 132-180 | …",
    "hr_zones": "0-120 | …"
  },
  "ftp": 242,
  "lthr": 176,
  "mhr": 193,
  "weight": 76.0,
  "power_zones": "0-133 | 133-182 | …",
  "hr_zones": "0-120 | 120-146 | …",
  "after": {
    "ftp": 242,
    "lthr": 176,
    "mhr": 193,
    "weight": 76.0,
    "power_zones": "0-133 | 133-182 | …",
    "hr_zones": "0-120 | 120-146 | …"
  }
}
```

### Verified rider settings (intervals.icu → iGPSPORT)

Use this command when intervals.icu must own the cycling profile values and
iGPSPORT receives the selected values. These examples use the fork checkout.

```bash
# All supported fields, status-only output, no writes
uv run intervalssync sync-rider-settings \
  --env-file .env --sport Ride --dry-run --json

# Selected zone groups; show values only for this explicit dry-run
uv run intervalssync sync-rider-settings \
  --env-file .env --sport Ride \
  --fields hr_zones,power_zones --dry-run --show-values --json

# Apply all supported fields and verify iGPSPORT read-back
uv run intervalssync sync-rider-settings \
  --env-file .env --sport Ride --json
```

Supported fields are `ftp`, `power_zones`, `max_hr`, `lthr`, `hr_zones`,
`resting_hr`, `weight`, `height`, `birth_date`, and `sex`. Omit `--fields`, or
pass a blank value, to select all fields. `power_zones` automatically includes
`ftp`; `hr_zones` automatically includes `lthr` and `max_hr`. Duplicate, empty,
or unknown field names are configuration errors. Only cycling `Ride` is
supported; other sports are intentionally reserved for later generic support.

The strict adapter recognizes a direct five-zone HR scheme, Friel seven-zone HR,
and Coggan seven-zone power. Friel HR maps zones 1–4 directly and combines the
upper zones into iGPSPORT zone 5 in LTHR mode. Coggan power retains seven slots,
uses FTP percentages with half-up rounding, and preserves the destination's
terminal cap. Unknown or malformed schemes fail closed instead of interpolating.

Synthetic conversion example: with Friel HR upper bounds
`[120,145,165,175,185,190,195]` and maximum HR `195`, iGPSPORT receives five
ends `[120,145,165,175,195]`; the three upper Friel bands become one fifth band.
With FTP `250`, Coggan percentages `[55,75,90,105,120,150,999]`, and a fetched
destination cap of `2500`, iGPSPORT receives
`[138,188,225,263,300,375,2500]`. Positive half-watts round upward, the `999`
open marker is never multiplied by FTP, and the existing terminal cap is kept.

Missing Intervals values never clear iGPSPORT fields. Writes are grouped by the
iGPSPORT interval and personal-profile endpoints, with at most one write per
changed group. Each successful write is fetched again and compared exactly; a
2xx response with a mismatch is `verify_failed`. A second unchanged run performs
no write.

Normal JSON is status-only. It contains requested/effective fields, per-field
statuses, recognized zone models, `zone_adapter_version`, and the numeric
`selected`, `updated`, `verified`, `unchanged`, `source_missing`, and `failed`
counters. Source/current/desired values appear only when both `--dry-run` and
`--show-values` are supplied. `--show-values` without `--dry-run` is rejected.

Possible field statuses are `unchanged`, `would_update`, `verified`,
`source_missing`, `invalid`, `write_failed`, and `verify_failed`. Exit code `0`
means no field failed; `1` means an upstream/write/verification failure; `2`
means invalid CLI configuration or credentials.

## Optional flags

| Flag | Purpose |
|------|---------|
| `--source {igpsport,bryton}` | Activity source or workout upload target (default: igpsport) |
| `--env-file PATH` | Override secrets file |
| `--json` | JSON on stdout |
| `--sport TYPE` | intervals.icu sport-settings key (`sync-zones`); exactly `Ride` for `sync-rider-settings` |
| `--fields LIST` | Rider fields for `sync-rider-settings`; omitted/blank means all |
| `--dry-run` | Compute rider changes without POSTing |
| `--show-values` | Include selected values; requires rider `--dry-run` |

`sync` flags: `--max-activities`, `--force-resync`, `--activity-type`, `--download-dir`, `--keep-files`.

## Subcommands

| Command | Description |
|---------|-------------|
| `intervalssync sync` | Download recent rides → upload to intervals.icu |
| `intervalssync upload-workouts` | Planned workouts → iGPSPORT or Bryton (`--source`) |
| `intervalssync sync-zones` | Push thresholds + zones from intervals.icu → iGPSPORT profile |
| `intervalssync sync-rider-settings` | Selective, verified cycling profile sync from intervals.icu → iGPSPORT |
| `intervalssync check` | Validate `.env` keys (no network) |
| `intervalssync authorize-coros` | Verify and save a Training Hub session |
| `intervalssync export-coros-activities` | Check and deliver completed FIT activities to Training Hub |

## CLI config

Non-secret defaults in `intervalssync-cli` `config.json` (`platformdirs`). Secrets never go there.

## What it does

### Activity sync

- **iGPSPORT:** list → FIT URL → download → upload (`igpsport_{ride_id}` external_id).
- **Bryton:** DDP login → activity list → `GET /api/activity?id=…` FIT → upload (`bryton_{id}` external_id).
- Skips already on intervals.icu unless `--force-resync`.
- **Dropbox** is GUI-only (Settings → connect Dropbox, enable upload). iGPSPORT
  uses `ride-0-YYYY-MM-DD-HH-MM-SS.fit` or `igpsport_{id}.fit`; Bryton uses
  `YYMMDDHHMMSS.fit` or `bryton_{id}.fit`.

### Workout upload

The GUI and CLI each persist their own workout records. Both checkpoint accepted iGPSPORT IDs before read-back and save verified fingerprints after reconciliation. Keep the two configuration files separate.

Same as GUI **Upload to iGPSPORT** / **Upload to Bryton** — intervals.icu calendar → custom workouts on the chosen device platform.

For iGPSPORT, the CLI persists a hashed logical identity and normalized export
fingerprint in `workout_records`. A changed Intervals plan updates the same
iGPSPORT workout ID. If that remote workout is manually deleted while its plan
is still inside the configured upload window, the next run recreates the latest
version. Once a plan is outside the window, a missing remote workout is not
recreated and its stale mapping is pruned after a complete remote lookup.

Add `[skip-igp]` to the Intervals event name or description to suppress create,
update, and recreation. The marker also applies with `--force-resync`; removing
it resumes normal sync. `[ignore-igp]` is ordinary text and is not a synonym.

The Intervals event description takes precedence over the nested workout
description and is limited to 500 characters. Step classification follows
explicit warmup, cooldown, rest, recovery, active, and interval metadata. The
sync does not infer warmup or cooldown from position or power.

The iGPSPORT JSON result includes `uploaded`, `updated`, `recreated`, `skipped`,
`conflicted`, `failed`, `description_truncated`, `uploaded_map`, and
`synced_map`. A conflict or incomplete Intervals/iGPSPORT lookup fails closed:
the command preserves mappings and performs no ambiguous write.

### Zone sync

Reads FTP, LTHR, max HR, power/HR zones, and weight from intervals.icu and writes them to the iGPSPORT profile via the CLI. The GUI also exposes profile sync in Settings.

### COROS setup

These commands run in the CLI. Use the relay's initialized SQLite database,
which contains the activity export ledger and backoff table. Choose the account
region (`eu` or `en`) and an owner-only session path. Complete MFA in Training
Hub and enter the token only at the hidden prompt. Set `SESSION`, `DB`, `DAY`
(YYYY-MM-DD) and `ACTIVITY_ID` for the intended account before this preview.

```bash
uv run intervalssync authorize-coros --region eu --session-file "$SESSION"
uv run intervalssync export-coros-activities --env-file .env --db-path "$DB" --session-file "$SESSION" --oldest "$DAY" --newest "$DAY" --activity-id "$ACTIVITY_ID" --dry-run --json
```

The inclusive range spans at most 31 dates. The default limit is one registration.
A specific activity requires limit one. `--try-unverified-sport` requires an
explicit activity ID. A dry run reads the ledger and skips session renewal.
Keep the account binding, pending rotation file and ledger together during recovery.

On non-Windows hosts, remembered sessions support `authorize-coros --refresh-cookies`
and `COROS_AUTO_REFRESH=true`. For password fallback install
`uv sync --extra coros-password` and run with `uv run --extra coros-password`.
Set `COROS_AUTO_REAUTH=true` and point `COROS_LOGIN_SECRET_FILE` at a mode-0600
JSON file with `email` and `password` fields. The default is
`/run/secrets/coros_login`. Password recovery takes precedence over cookies.
The [relay guide](https://github.com/KirillSugonyakin/igpsport-intervals-relay/blob/main/docs/guides/coros.md)
covers the Compose secret and scheduling.

### COROS import recovery

The relay build can recover a missing COROS import job ID on a later
`export-coros-activities` cycle. It verifies the current FIT against the
delivery ledger, then looks for a unique single-file job in the account's
import history using COROS's upload checksum. It checks the destination
activity listing before recording the outcome. A confirmed rejection
reports `coros_import_failed`. Missing or ambiguous job evidence keeps
the activity pending without starting another import.

Within the active export window, a `Ride` with a confirmed COROS rejection
can receive one compatibility registration. The original FIT must match the
rejected upload and still pass recorder provenance checks. The compatibility
file removes FIT developer extensions and must retain identical standard
messages, including sport, timing, laps, and samples. A fresh complete COROS
listing must show no nearby activity before registration. The relay database
stores the original checksum and rejected job alongside the new attempt.
An uncertain registration is reconciled before another write, and a rejected
compatibility file is held for review. The relay database needs the additive
compatibility migration before running this build.
