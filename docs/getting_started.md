# Getting started: a new project

From an empty project space to a running controller. Do the steps in order. Steps marked
*(once)* are done once per account and serve every project. How each part behaves once it runs
is described in the topic pages: `sheets_setup.md`, `qa_access.md`, `dashboard.md`, `ingest.md`.

## 1. Space and groups
1. A CANFAR project space, `/arc/projects/<space>`, with a quota large enough for the tracks you
   will run at once (see [Parameters](#parameters)). CANFAR support sets the quota, and the
   controller reads it.
2. CADC groups, created at https://www.cadc-ccda.hia-iha.nrc-cnrc.gc.ca/en/groups/ (**New Group**):

   | Group | Members | Setting |
   |---|---|---|
   | operators, e.g. `<space>` | people who act on tracks | `project.group` |
   | reviewers, e.g. `<space>-QA` | QA reviewers | `qa.group` |
   | viewers, e.g. `<space>-view` (optional) | read-only dashboard | `dashboard.viewers_group` |

   Add yourself as a **member** of each group, not only as administrator.
3. Start a **new** session; a session knows only the groups its owner had when it started. Check
   that `getent group <name>` prints a line for each group.

## 2. `project.yaml`
```bash
mkdir -p /arc/projects/<space>/<name>
cp trackmanager/templates/project.yaml /arc/projects/<space>/<name>/project.yaml
```
Edit the `<placeholders>`:
- `project.name`, `project.root` (the folder above), `project.group`.
- `project.vla_project_codes`: one code is enough to start. Codes added later are picked up on the
  next controller cycle, with no relaunch; tracks are never removed.
- `inputs.source`: `nrao_link` (request at NRAO, paste the emailed link; `ingest.md`) or
  `arc_path` (SDMs already on `/arc` in `inputs.arc_dir`).
- `project.session_prefix` and the root folder name together name every session. Per CADC account,
  two projects' root folder names must differ in their first 10 letters and digits.

Relative paths in the file are taken from `project.root`. Check it with:
```bash
python -m trackmanager.config /arc/projects/<space>/<name>/project.yaml --check
```

## 3. Code and CASA
- `project.code` (CanfarTrackManager) and `pipeline.code` (ReductionPipeline): `repo` is the GitHub
  URL, and `version` is `latest` (the default branch) or a tag, branch or commit. Each version is
  checked out once, read-only, under `project.snapshots_dir`. `latest` is resolved again whenever a
  controller starts (submit, relaunch, handoff); a running worker keeps the code it started with.
  A local directory in `repo` runs that checkout as it is (development only).
- `pipeline.casa_home`: a CASA install with `bin/casa` (CASA 6.6.6-18 + pipeline 2025.1.0.37).
- `pipeline.qa_deps`: QAPlotter for CASA's python. *(once per CASA version)*
  ```bash
  bash qa/install_qadeps.sh <casa_home> <QAPlotter checkout> /arc/projects/<space>/shared/qadeps/<casa version>
  ```

## 4. Pipeline configs
Copy ReductionPipeline's `config_files/` (`master_config.cfg`, `lglbs_calibrators.cfg`,
`lglbs_targets_vsys.cfg`, `lglbs_targets_vrange.cfg`) to `<root>/config/pipeline/`, and add your
targets' systemic velocity and protected velocity ranges (`config_files/README.rst` explains the
format). Set `pipeline.source_configs: config/pipeline`.

## 5. `init`
```bash
python -m trackmanager.init --project <root>/project.yaml
```
It syncs the NRAO archive, runs preflight on every EB, and writes `<root>/reports/init-<ts>.txt`:
EBs by configuration, fields the cfgs don't cover, skip candidates, setups, and a quota estimate.
It exits 1 while any EB fails preflight. Fix the cfgs and rerun until it exits 0.

## 6. Google Sheets
*(once)* **Service account.**
1. At console.cloud.google.com, create a project. Use a consumer account, or a Workspace account
   that allows service-account keys.
2. Enable the **Google Sheets API** and the **Google Drive API**.
3. Create a service account with **no roles**, then **Keys → Add key → JSON**.
4. Copy the key to CANFAR, then delete the downloaded copy:
   ```bash
   chmod 700 /arc/projects/<space>/secrets && chmod 600 /arc/projects/<space>/secrets/<key>.json
   ```
   One service account can serve every project. Track flag sheets created in a *My Drive* folder
   belong to it, so don't delete it while a project's sheets are in use. In a shared drive they
   belong to the drive.

**Per project.**
1. In Google Drive, make a folder (or use an existing one), and in it one **blank** spreadsheet,
   `<project> Tracks`, so that you own it (its "QA ready" script runs as you).
2. Share the folder with the service account's email as **Editor**, with "Notify" unticked. The
   spreadsheet inherits the sharing.
3. In `project.yaml`:
   ```yaml
   sheets:
     enabled: true
     tracker_id: <the Tracks URL between /d/ and /edit>
     flags_folder_id: <the folder URL after /folders/>   # per-track flag sheets and the template workbook go here
     credentials: /arc/projects/<space>/secrets/<key>.json
     editors: [<your Google account>, <other operators>]
   ```
   `sheets.links` (QA guide, row help) can stay placeholders.
4. With no controller running:
   ```bash
   python -m trackmanager.init --project <root>/project.yaml --sheets
   ```
   The first run creates the template workbook, `<project> flag template`, in the folder and prints
   its id: set `sheets.flagbook_id` to it and run the command again. It builds and locks the tabs,
   checks that the folder is writable, and reports any problem. Rerunning is safe.
5. The "QA ready" email: in the Tracks spreadsheet, **Extensions → Apps Script**, paste
   `appsscript/ReviewNotifications.gs`, save, run `installTrigger()` once, and grant the
   permissions.
6. Share the Tracks spreadsheet and the folder with the reviewers as **Editor**. The protections
   limit what they can change.
7. Optional: add the project's common flags to the `TEMPLATE` tab of the template workbook
   (`sheets_setup.md`, "The project's flag template").

Keep the spreadsheet locale English (`en_US` or `en_CA`).

## 7. QA pages for reviewers
Set `qa.products_dir` (e.g. `/arc/projects/<space>/calibrated/products`) and `qa.group`. Then,
in a session started after you joined the group:
```bash
G=<space>-QA; QA=/arc/projects/<space>/calibrated/products
mkdir -p "$QA"
setfacl -m g:$G:--x /arc/projects/<space> /arc/projects/<space>/calibrated   # traverse only
setfacl -m g:$G:rX "$QA" && setfacl -d -m g:$G:rX "$QA"
```
The controller grants the group read on every new QA folder itself.

## 8. Dashboard access
With `project.group` and, optionally, `dashboard.viewers_group` set:
```bash
python -m trackmanager.access --project <root>/project.yaml            # the plan and any drift
python -m trackmanager.access --project <root>/project.yaml --apply
```
Each member runs the dashboard in their own notebook session (`dashboard.md`). To save them a
checkout of this repo, put one shared notebook in the run root, `<root>/Dashboard.ipynb`, with this
cell. It loads CanfarTrackManager from the snapshot the controller runs, so it needs `project.code`
set to a git URL (step 3); the snapshot appears once the controller has started.
```python
import json, sys
from pathlib import Path

ROOT = "/arc/projects/<space>/<name>"                            # project.root
SNAPSHOTS = Path("/arc/projects/<space>/shared/code/CanfarTrackManager")   # <project.snapshots_dir>/CanfarTrackManager

def controller_code():
    """The CanfarTrackManager snapshot the controller runs, else the newest snapshot."""
    try:
        p = Path(json.loads(Path(ROOT, "controller", "heartbeat.json").read_text())["code"]["trackmanager"]["path"])
        if (p / "SNAPSHOT.json").exists():
            return p
    except (OSError, KeyError, ValueError):
        pass
    snaps = sorted(SNAPSHOTS.glob("*/SNAPSHOT.json"), key=lambda f: json.loads(f.read_text())["made"])
    if not snaps:
        raise SystemExit(f"no CanfarTrackManager snapshot in {SNAPSHOTS}")
    return snaps[-1].parent

sys.path.insert(0, str(controller_code()))
from trackmanager.dashboard import app
app.show(ROOT, refresh_s=60)
```
Members open it in their own session, started after they joined the group. Every member shares
the file, so ask them not to save edits or outputs into it.

## 9. Start
1. Set `controller.max_workers: {calibrate: 0, stage: 0}`, then:
   ```bash
   bash scripts/submit_controller.sh <root>/project.yaml
   ```
2. Within a few minutes, the tracker's **Status** tab shows `OK`, and
   `python -m trackmanager.status --root <root>` shows the tracks.
3. Raise `max_workers`. It is re-read every cycle.

**Every day:** the Status tab shows `OK`, and the dashboard's **Needs you** list holds what waits
for a person. STALE means the controller is not running. Relaunch it from the dashboard or with
`submit_controller.sh`.

## Parameters
Resources and capacity in `project.yaml`. Settings marked ↻ are re-read every cycle.

| Setting | What it does |
|---|---|
| `pipeline.resources.default` | cores and RAM (GB) of each calibrate session |
| `pipeline.resources.by_config.<A\|B\|C\|D>` | the same per array configuration; overrides `default` for that configuration |
| `pipeline.walltime_h` | not enforced yet: a calibrate session runs until it ends or reaches CANFAR's 14-day headless limit |
| `pipeline.disk_factor` ↻ | peak disk of a calibrating track, as a multiple of its SDM size; reserved by the disk gate |
| `pipeline.workdir`, `scratch_max_sdm_gib` | where CASA works: `arc` (default), `scratch`, or `auto` (`/scratch` only for SDMs up to that size) |
| `controller.max_workers.calibrate`, `.stage` ↻ | live sessions per stage (`stage` covers downloads and staging); `0` holds the stage |
| `controller.max_sessions` ↻ | cap on live worker sessions across stages |
| `controller.quota_tb` ↻ | `auto`: the space's CephFS quota; a number of TB overrides it; `null` turns the disk gate off |
| `controller.quota_frac` ↻ | share of the quota this project may use (for spaces shared with other projects) |
| `controller.min_free_tb` ↻ | space the disk gate always leaves free |
| `controller.auto_retry` | automatic retries of a failed attempt before the operator decides |
| `retention.keep_calibrator_splits` | `false` (default): only the target splits are kept at DONE |
| `retention.keep_raw_after_done` | `false` (default): the SDM is deleted at DONE |
| `retention.keep_failed_work` | `true` (default): a failed attempt's `work/` stays until the next attempt starts; `false` deletes it at once. CASA logs and the partial weblog are kept in `logs/attempt_<k>/diag/` either way |
| `retention.purge_on_decision` | `true` (default): `skip` and `needs_manual` delete the track's work dirs (raw data stays). `decide --action purge [--raw]` does it on demand |

A track waits in its queue (`blocked_by` in `status`) when a limit or the disk gate stops it.

## Where outputs live
| Path | Holds |
|---|---|
| `<science_dir>/<EB>/` | the target split MSs (`<SDM>.continuum.ms.split`, `<SDM>.speclines.ms.split`) and `provenance.json` |
| `<products_dir>/<EB>/iter_<n>/` | every iteration's calibration products: `unknown.session_1.caltables.tgz`, `<SDM>.ms.flagversions.tgz`, `unknown.auxproducts.tgz`, `weblog.tgz` (and the extracted `weblog/`), the `casa_*` scripts, the QA pages, `provenance.json` |
| `<products_dir>/<EB>/approved.json` | which iteration was approved |
| `<products_dir>/index.html` | QA home: every track, linked to its iterations |
| `<root>/tracks/<EB>/` | the track database: frozen flag inputs, attempt records, logs, review records. Raw data (`raw/`) is deleted at DONE |
| `<root>/state/`, `jobs/`, `events.jsonl` | track states, the job log, every transition |

`science_dir` defaults to `<root>/science` and `products_dir` to `<root>/products`. Set them in
`retention.science_dir` and `qa.products_dir`, e.g. under `/arc/projects/<space>/calibrated/`.
