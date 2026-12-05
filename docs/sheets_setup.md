# Google Sheets: how a project uses them

Each project has a **tracker** spreadsheet (`Track Summary`, `QA Sign-up`), a **template workbook** (`README` and the project's flag `TEMPLATE`; `init --sheets` creates it in the flags folder), and a Drive **flags folder** in which the controller creates **one flag spreadsheet per track**. The controller writes them through a Google Cloud **service account**. Reviewers sign up in the tracker, and give flags and verdicts in each track's own sheet; a "QA ready" email (Apps Script) tells them when. See plan §3.5 for the layout.

Setting them up for a new project: `getting_started.md`, step 6.

## Accounts
| Identity | Role | In `sheets.editors`? |
|---|---|---|
| Project account (a Google account for the project) | Owns the Cloud project and the service account. Ideally it also owns the spreadsheets and the notification script, so the emails come from it | yes |
| Operator(s) | Editors of the spreadsheets; can edit protected ranges, including `TEMPLATE` | yes |
| Service account (`…@<project>.iam.gserviceaccount.com`) | The controller | added automatically |
| Reviewers | Editors of both spreadsheets; protection limits them to the sign-up cells and the flag rows/verdict cells | **no** |

The owner of a spreadsheet can always edit its protected ranges, as can the editors in `sheets.editors`. An account used to test reviewer access must therefore be neither.

## The project's flag template
`TEMPLATE` in the template workbook holds the flags most tracks of the project are likely to need, such as known RFI in a given SPW. Each track's spreadsheet starts as a copy of it. Ticked rows are applied from each track's first run; unticked rows are suggestions a reviewer can tick.
- **Only the editors (`sheets.editors`) can change it.** Add rows from row 7 down, and tick the ones to apply. Reviewers can open it (it is in the flags folder) but not edit it.
- **Changes apply only to tracks whose sheet is made afterwards.** Existing track sheets keep the rows they were copied with.
- **Don't set a verdict (M1) or a refant list (O1, Q1) in `TEMPLATE`.** They are never copied, and the protection check raises an alarm if they hold anything. `init --sheets` clears them.
- **SPW numbers only mean something within one correlator setup.** A single template suits a project with one setup; templates per setup or per array configuration can be added later.

## What the controller does with the sheets
With `sheets.enabled`, each controller cycle runs the Sheets bridge (`trackmanager/sheets_bridge.py`):
- **Status tab.** The tracker's first tab shows the controller's last heartbeat, session, owner, code revisions, certificate expiry, disk and space use, tracks by stage, and the current alarms. Its check cell turns red with `STALE` when the heartbeat is older than 3 polls; the spreadsheet recalculates every minute, so this needs no script. A tracker built before M7 gets the tab from `init --sheets`.
- **Rows.** Every track has one row in each tracker tab; rows are appended and never moved. Only changed cells are written, as one write per spreadsheet per cycle.
- **Track flag sheets.** When a track is first queued for calibration, the controller creates `<project> flags <track>` in the flags folder: its flag tab (copied from `TEMPLATE`) and the `README`. Reviewers can add rows while it runs. The tracker's "Flags" columns link to it.
  - The copy keeps the template's flag rows. Its verdict, refant, `Added in iter` and `Check` cells always start empty.
  - **Nothing is hidden or deleted.** At DONE (or SKIPPED / NEEDS_MANUAL) the sheet is also saved to `tracks/<EB>/flag_tab.csv`, and the sheet stays in the folder, readable and editable. The controller reads a sheet only while its track is calibrating or in review.
- **A run that no verdict set up uses the sheet's ticked rows.** That means iteration 1, and the run after a `reopen`. Before it is submitted, the ticked rows of the track's sheet and its refant cells are frozen into `iter_<n>/inputs/`. The first submission waits one cycle for the new sheet to be created and read.
  - A ticked row that fails the checks for that track is left out, rather than blocking the run (a project-wide default may not apply to every track). It is explained in the row's `Check` cell and in M2.
  - Rows that were used get `Added in iter` = the iteration that first used them.
- **Sign-ups.** The first time a name appears in `QA Reviewer` the bridge stamps `Signed up (UTC)` in Track Summary. A sign-up without a valid email shows as a "needs you" item.
- **Verdicts (M1).** Read only while the track is `AWAITING_REVIEW`; a verdict set earlier is cleared, with a note in M2.
  - **RESTART** reruns the pipeline with every ticked row, including rows from earlier iterations, plus the refant lists: O1 antennas to avoid, Q1 the only ones to use, in order (Q1 overrides O1; an antenna in both is refused). Every row is checked first; problems go to the row's `Check` cell and M2, and the verdict stays in M1 until the rows are fixed.
  - **COMPLETE** promotes the track.
  - **MANUAL REVIEW** and **HELP REQUESTED** put the track on HOLD for the operator, with no rerun, until a later COMPLETE or RESTART.
  - Once the controller has applied a verdict, M2 says so and M1 is cleared, unless the reviewer has changed it in the meantime.
- **Bridge state** is in `<root>/sheets/` (`bridge.json`, `mirror.json`, `status.json`). `python -m trackmanager.status --root <root>` shows the sheets line, any alarm, and the "needs you" items.
- **Protections** are read back every `sheets.protection_check_cycles` cycles. Any drift raises an alarm but changes nothing.
- **Older track sheets** (made before a spec change to the flag tab's header cells, such as Q1) are upgraded once, a few per cycle: the new label and validation are written and the tab's protection is reset to the spec. Flag rows and reviewer input are kept.
- **If Google is unreachable,** no track state changes. The alarm is raised after 3 failed steps in a row.

## A track completed by mistake: `reopen`
COMPLETE takes effect at once, and the raw data is deleted at DONE. The track's flag sheet stays, editable, so its flags are never lost.
1. Correct the sheet if needed: tick or untick rows, fix the refant cells.
2. As the operator, run:
   ```
   python -m trackmanager.decide --root <run> --eb <EB> --action reopen --notes "why"
   ```
   Then start the controller again if it has exited; a sheets project's controller exits once every track is finished.
3. The track moves to the next iteration:
   - Its promoted splits are renamed to `<science_dir>/<EB>.superseded-<ts>/`, and the approved-QA marker is set aside the same way. Nothing is deleted.
   - It is staged again from its `/arc` input (`DONE → STAGING`), or recalibrated if the raw data was kept (`DONE → CALIBRATING`). A project that downloads from NRAO has to request the data again (`DONE → AWAITING_DATA`; see `docs/ingest.md`).
   - The run uses the sheet's ticked rows: the flags of the last restart plus any edits.
   - The completion record moves into `state/<EB>.json` `reopened` (a list), and the reviewer gets a new "QA ready" email when it is ready.

## Notes
- `init --sheets` is safe to rerun: existing tabs are never rebuilt or cleared. It appends tracker columns added at the end of the spec, and writes flag-template header cells added to the spec; nothing else in an existing tab changes. Until it has run, the controller leaves such a column empty and raises a drift alarm. It sets both spreadsheets to UTC, protects every tab (the service account plus `sheets.editors` as editors) and saves its report in `<root>/reports/sheets-<ts>.json`.
- The service account uses Drive only with the `drive.file` scope: it can create, find and trash the track spreadsheets it makes, and cannot read the folder itself, so `init` checks the folder by creating and trashing a marker.
- The notification script is time-driven (every 10 minutes), because edits made through the API don't fire `onEdit`. Its quota is 100 emails a day for a consumer account and 1,500 for Workspace.
- Reaching the Sheets API from a headless session: `canfar create headless images.canfar.net/skaha/base-notebook:latest --name tm-sheets-probe -- bash <repo>/scripts/probe_sheets.sh <project.yaml>` writes `<root>/probes/sheets-<session>.json`.
- Nothing reviewers type into the sheets is executed. The controller rebuilds every flag command from the raw cells and checks it against the track's metadata (`trackmanager/flagcmds.py`).
- NRAO download links never go into the sheets, which are shared with reviewers. They come in only through the dashboard (plan §3.2).
