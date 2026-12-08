# The operator dashboard (M5)

The dashboard shows one run root (a project's track database). It covers:
- controller health and certificate expiry;
- the tracks that need a person;
- stage counts by target, array config and stage;
- each track's iterations, with flag-file diffs and QA links;
- every job, with a log viewer.

Operators can also send actions to the controller. It reads only files under the run root, so
anyone whose account can read them can use it. Nobody needs the controller's session or
certificate.

There are two ways in:

| | Who | Needs | Can act |
|---|---|---|---|
| **Panel app** (`notebooks/Dashboard.ipynb`) | operators and viewers, each in **their own** notebook session | read access to the run root | operators only: whoever can write `inbox/decisions/` |
| **`status.html`** | anyone with read access | a browser logged in at canfar.net (no session) | no |

CANFAR has no documented way to open another user's session, so the app is never shared.
Each person runs their own copy. Files on `/arc` can be shared through CADC groups, and that
is what gives other members access.

## Access: two CADC groups

| Group | Setting | Gets |
|---|---|---|
| Operators | `project.group` (e.g. `VVINGS`) | read on the whole run root; write on `inbox/decisions/` (dashboard actions); write elsewhere too, so a second operator can run the controller if the owner hands over (see below) |
| Viewers | `dashboard.viewers_group` (e.g. `VVINGS-view`) | read on `state/`, `jobs/`, `controller/`, `tracks/`, `archive/`, `reports/`, `config/`, `events.jsonl`, `status.html`, `project.yaml` and the QA and science folders; **nothing** under `inbox/` (decisions and NRAO links) or the secrets folder |

Reviewers in `qa.group` are a third group, with read on the QA pages only (`docs/qa_access.md`).

QA links (the `qa` column, the track detail, the flag sheets) open through CANFAR's files service,
which needs you logged in at https://www.canfar.net in the same browser. Without that login the page
answers `PermissionDenied: vos://cadc.nrc.ca~arc/projects/<space>`, even for the space's owner. Log
in and reload.
The viewers group must be a different group, since viewers can read `tracks/`.

### What `access.py` sets

Setting it up: `getting_started.md`, step 8. `python -m trackmanager.access --project <project.yaml> --apply`
creates the standard folders and sets POSIX ACLs (`setfacl`), which ARC treats as Storage
Management's group grants, with default entries so files the controller writes later inherit them.
- Both groups get traverse-only access (`--x`) on the folders between the project space and the
  run root.
- It never follows `raw/` symlinks into the operator's input data (`setfacl -R -P`).
- Viewers get no default entry on the run root itself, so a new top-level folder is closed to them
  until it is added to `trackmanager/access.py`.
- Restart the controller after a group change, so its session sees the groups.

The controller never changes ACLs. At start, and every 12 cycles, it compares them with the
plan. Any drift is reported in `state/summary.json` (`access`), as an event, and as a dashboard
alarm. `init` prints the same check. Rerun `access --apply` to fix drift.

### Who did what

Decisions are files in `inbox/decisions/`. When another account writes one, the controller
records that **file's owner** as the actor (`by_owner` in `inbox/archive/`, and in the event).
It does not use the name the file claims for itself. Decisions written by the controller's own
account keep their `by`; these come from the Sheets bridge (the reviewer's name) and from the
owner's CLI.

## Run the panel app

Open `notebooks/Dashboard.ipynb` in any notebook session and set `REPO` and `ROOT`. You need a
checkout of this repo that you can read; a copy in your home folder is fine. The images it
works in:
- `skaha/astroml` (panel 1.9.3);
- `skaha/base-notebook` (panel 1.4.1).

Both have panel and its JupyterLab extension (checked 2026-11-25), so nothing has to be
installed. Then run:

```python
from trackmanager.dashboard import app
app.show("/arc/projects/<space>/<run root>", refresh_s=60)
```

It refreshes every minute. The **Refresh** button refreshes at once.

**Help inside the dashboard.** Hover over a **(?)** icon, an input, or a table's column header for an explanation in place. The **Help** tab holds the full reference, the same text as the reference at the end of this page. Both come from `trackmanager/dashboard/help.py`, and `tests/test_dashboard_help.py` keeps them in sync.

| Tab | Shows |
|---|---|
| Header | controller state (running / STALE / exited), its session and account, your account and mode; alarms: stale heartbeat, cert < 48 h, archive sync, Sheets errors and protection drift, ACL drift, orphan sessions, disk gate, project space ≥ 90% full |
| Overview | worker slots, disk model, archive and Sheets health, cert days left; **Needs you** (decisions, data requests, stale requests, reviewer and operator holds, many iterations, the Sheets bridge's items); counts by target × config × stage |
| Tracks | every track with header filters (type part of an EB name under `eb`); click a row to select it; for the selected one: iterations (attempts, verdicts, QA links), changes in `manual_flagging.txt`, `refant_ignore.txt` and `refant_keep.txt` between iterations, events, and **actions** |
| Jobs | every job, filtered by kind, status and failure class, or by typing under any column header (e.g. a track under `eb`); failure rate and wall time by array config; click a job row for the last 200 kB of any of its log files |
| Inbox | decisions waiting for the controller, and processed ones with their result (`applied` or `ignored: …`) |
| Help | the reference below |

**Actions.** The list holds exactly what the controller will apply to that track now
(`states.actions_for`, kept equal to the inbox's own checks by `tests/test_actions.py`):
- `retry`, `recheck`, `include`, `skip`, `needs_manual` at `AWAITING_DECISION`;
- `skip` at `AWAITING_DATA`;
- `reopen` at `DONE`;
- `hold` / `release` on any track that is not terminal;
- the reviewer verdicts, only when the Sheets bridge is off (otherwise verdicts come from the flag sheets).

`skip`, `needs_manual`, `reopen`, `pass` and `restart` need a second press (**Confirm**).
`hold` stops new submissions for the track; it does not stop a running session.

**Read-only mode.** The action panel is hidden when your account cannot write
`inbox/decisions/`. The header says so.

**Relaunching the controller.** A run root's controller always runs under one account. That
account's `canfar` client lists only its own sessions, so a controller under another account
would treat live workers as lost and submit them again.
- When the controller has exited, the account it ran as sees **Relaunch controller**. This runs
  `scripts/submit_controller.sh` with the `project.yaml` the controller last used. A headless
  session takes ~4–6 min to start, and can wait much longer in the queue when the platform is busy.
- A controller that is submitted but not started yet leaves no trace in the run root. So before it
  offers the button, the dashboard lists your sessions (`canfar ps`). While a controller for this
  run (`tm-ctrl-<run>`, or a handoff successor `…-ctrl-<n>`) is Pending or Running, it shows that
  session instead of the button. If the list can't be read, the button stays, with a note to check
  `canfar ps` first.
- After you delete a controller (`canfar delete`), the dashboard shows it as running until its
  heartbeat is 3 polls old, and only then offers **Relaunch**. A controller started by hand with
  `submit_controller.sh` before then finds the lease still held, refuses to start, and ends as
  Failed. The lease is what keeps two controllers off one run.
- Everyone else sees who can relaunch it. Their decisions wait in the inbox and are applied when
  the controller runs again.
- The controller refuses to start under a different account than the previous one. A real
  handover passes `--new-owner`, which is allowed only while no track has a live attempt.

A full-page app is also possible: `python -m trackmanager.dashboard --root <root> --serve
--port 5006`. It needs a proxy to reach it from a browser:
- the Jupyter server proxy in `skaha/base-notebook` (`…/proxy/5006/dashboard`, unverified);
- or a contributed session (port 5000, unverified).

## status.html

The controller rewrites `<root>/status.html` every cycle. It holds the alarms, the needs-you
list, the counts, every track (with a link to its latest QA), job stats, the last 50 jobs and the
last 40 events. Viewers open it through the ARC files service:

    https://ws-uv.canfar.net/arc/files/projects/<space>/<path to root>/status.html

(`state/summary.json` has it as `status_url`). The page states when it was written. If that time
is old, the controller is down. `python -m trackmanager.dashboard --root <root> --html out.html`
writes one by hand.

## Not yet

- Per-SPW flag-fraction trends need the calibrate worker to record flag percentages from weblog
  stage 3. They are not shown.
- The second-account checks below.

## Check it with other accounts (needs one CADC account in each group)

After `access --apply`, each account starts a **new** session:
1. **Operator** (in `project.group`, not the owner):
   - the app opens in operator mode;
   - a `hold` sent from it is applied, and the event names that account;
   - `ls <root>/../secrets` (or the configured secrets folder) is refused.
2. **Viewer** (in `dashboard.viewers_group` only):
   - the app opens read-only and `status.html` opens in a browser;
   - `touch <root>/inbox/decisions/x` and `ls <root>/inbox` are refused.
3. **Neither:** `ls <root>` is refused, and the `status.html` URL returns 403.

These checks also settle `docs/qa_access.md`'s second-account checks. They show whether ARC
honours a `setfacl` **write** grant; so far only read grants are verified.

## Reference: every part of the dashboard

<!-- help:start (generated by python -m trackmanager.dashboard.help --write-docs) -->

### Header and alarms

- **Header**: Which run root this is, whether its controller is running (its session, the CADC account it runs as, its cycle), and who you are. 'operator' means your account can send actions; 'read-only' means it cannot write inbox/decisions/.
- **Refresh**: Read the run root's files again now. The dashboard also refreshes by itself every minute (refresh_s). Nothing is sent to the controller.
- **Relaunch**: Start the controller again as a headless session (scripts/submit_controller.sh with the project.yaml it last used). Shown only when no controller is running and you are the account it runs as: another account's controller could not see this one's worker sessions and would submit them again. Also hidden while a controller for this run is submitted but not yet started (Pending in canfar ps). A headless session takes about 4-6 minutes to start, longer when the platform is busy.
- **Alarms**: Problems found in the run root's files, most serious first. Red: act now (a dead controller, an expiring certificate, failing archive or Sheets steps, sheet protections removed). Yellow: worth a look. Blue: information.

### Overview

- **Overview**: The controller's view of the project: worker slots in use and queued tracks, the disk model, archive and Sheets health, how long the controller's certificate lasts, and the QA home page.
- **Needs you**: Every track waiting for a person, with what is needed. 'who' says whether an operator or a reviewer has to act. Act on a track from the Tracks tab (or in its flag sheet, for reviewers).
- **Link any**: Paste a download link from NRAO's email without choosing a track: the link is read, and every EB in it that is waiting for data (AWAITING_DATA, or a failed download) starts downloading. Shown while any track waits for data. The link is kept secret as for a track's link.
- **Counts**: How many tracks are in each stage, per target and array configuration. '?' means the target or configuration is not known yet (e.g. before preflight).

### Tracks

- **Tracks**: Every track, in queue order. Click a column header to sort; type in the box under a header to filter (e.g. part of an EB name under 'eb'). Click a row, or pick it in 'Track' below, to see its history and act on it.
- **Track select**: The track shown below: its iterations, attempts, verdicts, QA links, flag changes and events.
- **Track detail**: The selected track: stage and detail; per iteration, each attempt's session and outcome, the review verdict, a link to that iteration's QA pages, and what changed in the flags (manual_flagging.txt) and refant lists (refant_ignore.txt, refant_keep.txt) since the previous iteration. QA links open only while you are logged in at canfar.net in the same browser (else PermissionDenied).
- **Events**: Every change of stage and every action on this track, newest first, with who or what made it (the controller session, an operator account, or a reviewer from the flag sheet).
- **Actions**: Send a decision about this track to the controller. The list holds only what the controller will apply in the track's current state. The decision is written to inbox/decisions/ and applied on the controller's next cycle; see the Inbox tab for the result. Hidden for read-only accounts.
- **Action select**: What to do with this track. The text under the box explains the selected action.
- **Notes**: Why you are doing this. Kept with the decision and shown in the track's events.
- **Flags**: Restart only: the manual flag commands for the next iteration, one per line, in the pipeline's manual_flagging.txt format. Leave empty to rerun without manual flags.
- **Refant**: Restart only: antennas the pipeline must not choose as reference antenna, comma separated (ea26,ea10).
- **Refant keep**: Restart only: the only antennas the pipeline may use as reference antenna, in order of preference (ea07,ea05). Overrides the avoid list; an antenna in both is refused.
- **Send**: Write the decision to inbox/decisions/. Actions that are hard to undo (skip, needs_manual, purge, reopen, pass, restart) ask for a second press on Confirm.
- **Confirm**: Send the decision you selected. Press only if the track and action above are right.
- **Link**: Shown while the track waits for data, or after its download failed (an expired link): paste the download link from NRAO's email. One NRAO request can cover several EBs, and its link then holds all of them: every EB in the link that is waiting for data starts, not only this one (the link must hold this EB). It is hidden as you type and kept only where the controller's account can read it (secrets/links/); the dashboard, logs and status page show only its host and a short hash. The controller starts (or resumes) the downloads on its next cycle.
- **Send link**: Read what the link holds (its SHA1SUMS or folder listings at NRAO), say which EBs it starts, and write it to inbox/links/ for the controller (https, an NRAO host). Not sent when it holds no EB waiting for data, or the server refuses it (expired). Each EB downloads only its own SDM, checked against the link's SHA1SUMS. A failed download with a new link is retried; files already downloaded are kept and not fetched again.

### Jobs

- **Jobs**: Every session the controller submitted (calibrate and staging workers, and controllers), newest first. Type under a column header to filter (e.g. part of an EB name under 'eb'); click a row to show that job's logs below.
- **Job filters**: Narrow the jobs table by kind of job, by status or outcome text (e.g. failed, verified, oom), or by failure class. To find a track's jobs, type under the table's 'eb' header.
- **Stats**: Calibrate jobs per array configuration: how many ran, how many failed and why, and the median and longest wall time. Use it to size by_config resources and walltime.
- **Logs**: Click a job in the table above (or pick it here). The log files that job's session left in the run root (stdout, CASA logs, run.json, the platform's events). Only the last 200 kB of a file is shown.

### Inbox

- **Pending**: Decisions written to inbox/decisions/ that the controller has not applied yet. They wait here while the controller is down and are applied when it runs again.
- **Recent**: Decisions the controller has processed, newest first: 'applied', or 'ignored: <why>' (e.g. the track had moved on). 'by_owner' is the account that wrote the file.

### Alarms

- `stale_request`: Data requests with no download link after dashboard.stale_request_h (default 48 h). The tracks are in Needs you.
- `heartbeat`: The controller's heartbeat is older than 3 polls and it did not release the lease: it died or hangs. Its account can relaunch it (the new one takes over the stale lease).
- `controller`: No controller is running. Blue if it finished normally; yellow when decisions are waiting for it in the inbox.
- `cert`: The controller's CADC proxy certificate expires within 48 h. Each session it creates renews it; if this persists, the account owner runs `canfar login`, then relaunches.
- `archive`: The NRAO archive (TAP) sync failed 3 times in a row. New EBs are not discovered meanwhile.
- `sheets`: The Sheets bridge failed 3 times in a row (API errors, a missing sheet). Sheets are not updated and verdicts are not read until it recovers.
- `protection`: A protected range in the tracker or a flag sheet was removed or changed (reviewers may now edit cells they should not). Rerun init --sheets to repair.
- `access`: The run root's ACLs differ from the plan in trackmanager/access.py (who may read or act). Fix with python -m trackmanager.access --project <yaml> --apply.
- `workers`: Worker sessions with this project's name prefix that the database does not expect. They hold worker slots until they end.
- `disk`: Tracks wait because the disk model says they would not fit in the quota (controller.quota_tb, auto = the space's CephFS quota, times quota_frac).
- `space`: The project space's real usage (CephFS ceph.dir.rbytes) has reached 90% of its quota. Writes fail at 100%: free space, or ask CANFAR support for more.
- `summary`: state/summary.json was not rewritten for 3 polls although the controller's heartbeat is fresh.

### Needs-you items

- `failed`: A run failed and auto-retry is used up. Look at the job's logs, then retry, skip or needs_manual.
- `preflight_failed`: A field matches neither the target nor the calibrator cfgs. Fix the cfgs, then recheck.
- `skip_candidate`: Preflight flagged the EB as short, tiny or calibrators-only. include to calibrate it, or skip.
- `request_data`: Request the SDM from the NRAO archive (the archive page is in the detail), then send requested. When NRAO's email arrives, paste its download link (Overview, or the track's Download link); every EB in the link starts downloading by itself.
- `stale_request`: Data was requested longer ago than dashboard.stale_request_h (default 48 h) and no link has arrived. Check the email from NRAO, or request again and send requested again.
- `needs_manual`: An operator marked it as needing work outside the workflow; the controller no longer acts on it.
- `reviewer_hold`: The reviewer chose MANUAL REVIEW or HELP REQUESTED; the track waits for an operator. A later COMPLETE or RESTART in the flag sheet (or release here) clears it.
- `on_hold`: An operator put the track on hold; release it to let the controller submit it.
- `many_iterations`: More iterations than review.escalate_after_iterations: worth an operator's look.
- `signup_without_email`: A reviewer signed up without a valid email, so no 'QA ready' email can be sent.
- `ready_without_reviewer`: The track is ready for review and nobody has signed up.
- `stale_review`: The review has been waiting longer than review.stale_after_h.
- `flag_rows_have_problems`: Some ticked flag rows failed the checks; see the Check column of the flag sheet.
- `flag_sheet_missing`: The track's flag sheet cannot be read.

### Actions

- `retry`: Run the failed step again (a failed run is queued as a new attempt; a failed publish or promotion is repeated). Use after fixing the cause.
- `recheck`: Run preflight again after fixing the pipeline cfgs.
- `include`: Calibrate a skip candidate anyway (short, tiny or calibrators-only EB).
- `requested`: Record that you requested this track's SDM at NRAO. Starts the stale-request clock; send it again after a re-request (e.g. an expired link) to restart the clock. No stage change.
- `skip`: Stop working on this track for good (stage SKIPPED). Deletes its work dirs; raw data, products and logs stay. Asks for confirmation.
- `needs_manual`: Hand the track over to work outside the workflow (stage NEEDS_MANUAL); the controller stops acting on it. Deletes its work dirs (copy the failed MS first if you need it); raw data, products and logs stay. Asks for confirmation.
- `purge`: Delete a failed or abandoned track's work dirs now (the failed MS and caltables); CASA logs and the partial weblog stay in logs/attempt_<k>/diag/. To delete the raw data too: python -m trackmanager.decide --action purge --raw. Asks for confirmation.
- `hold`: Stop the controller from submitting new sessions for this track (a running session is not stopped).
- `release`: Lift a hold (operator or reviewer hold).
- `reopen`: Run a finished (DONE) track again as the next iteration: its promoted splits are renamed aside, the raw data is staged again, and the run uses the track's current flags. Asks for confirmation.
- `pass`: Review verdict COMPLETE: promote this iteration's splits and finish the track (only offered when the Sheets bridge is off). Asks for confirmation.
- `restart`: Review verdict RESTART: run the next iteration with the flags and refant list given below (only offered when the Sheets bridge is off). Asks for confirmation.
- `manual_review`: Review verdict MANUAL REVIEW: hold the track for an operator, no rerun.
- `help_requested`: Review verdict HELP REQUESTED: hold the track for an operator, no rerun.

### Table columns

- `eb`: The track (execution block): its SDM name, or a short test name.
- `stage`: Where the track is: DISCOVERED, AWAITING_DATA, STAGING, CALIBRATING, AWAITING_REVIEW, PROMOTING, DONE, AWAITING_DECISION (an operator must decide), NEEDS_MANUAL or SKIPPED.
- `progress`: A running download: GB on disk so far against the archive's estimate (updated about once a minute by the download session).
- `activity`: Progress inside a working stage: queued (waiting for a worker slot or a gate), running (a session is working), publishing (QA pages being made readable).
- `iteration`: Calibration iteration: 1 for the first run, +1 for every RESTART or reopen.
- `attempt`: Attempt within the iteration: +1 for each automatic or operator retry of a failed run.
- `hold`: On hold: the controller submits no new session for it. Set by an operator (hold) or by a reviewer's MANUAL REVIEW or HELP REQUESTED.
- `config`: VLA array configuration (A, B, C, D); selects the worker's cores and memory.
- `target`: Science target(s) found in the track by preflight.
- `queue_position`: Place in the queue among tracks waiting for a worker.
- `blocked_by`: Why a queued track has not started: the worker limit (max_workers), the disk gate, or a hold.
- `failure_class`: How the last failed run ended: failed (error exit), oom (out of memory), deadline, cancelled, lost (the session vanished and left no result), or rejected (CANFAR refused to create the session; the detail gives the HTTP status and message).
- `updated`: When the controller last changed this track (UTC).
- `detail`: The controller's latest note on the track.
- `qa`: Link to the latest iteration's QA pages. Log in at canfar.net in the same browser first: without it the page answers PermissionDenied.
- `who`: Who has to act: an operator (dashboard) or a reviewer (flag sheet).
- `item`: What is needed (see 'Needs you' items in the reference).
- `total`: All tracks in this row.
- `key`: The job: <track>#i<iteration>a<attempt> for a calibrate run, <track>#stage-a<attempt> for staging, or the session id for a controller.
- `kind`: calibrate (CASA pipeline + QA), stage (unpack and check the raw data) or controller.
- `status`: The job's last known status: submitted, Pending, Running, verified (outputs checked), failed_verification; for controllers Running, released, handed_off, lease_lost or lost.
- `outcome`: verified, or the failure class of a failed job.
- `submitted`: When the session was requested (UTC).
- `ended`: When the job finished (UTC).
- `wall_h`: Wall time in hours.
- `peak_rss_gb`: Peak memory the job's processes used (GB).
- `peak_disk_gb`: Peak size of the job's work folder (GB).
- `exit_code`: The worker's exit code (from run.json); empty if the session was killed before writing it.
- `platform_status`: What CANFAR reported for the session (Completed, Failed, ...), or missing once the platform has forgotten it (about an hour after it ends).
- `verdict`: The review verdict on this job's output (pass, restart, manual_review, help_requested).
- `job_id`: The CANFAR session id.
- `jobs`: Calibrate jobs for this configuration.
- `finished`: Jobs that ended (verified or failed).
- `failed`: Jobs that failed.
- `failure_rate`: failed / finished.
- `failure_classes`: How the failed jobs failed.
- `median_wall_h`: Median wall time of finished jobs (hours).
- `max_wall_h`: Longest wall time (hours).
- `file`: The decision file in inbox/decisions/ (or inbox/archive/ once processed).
- `action`: The decision sent.
- `by`: Who sent it: the operator account, or the reviewer named in the flag sheet.
- `by_owner`: The account that wrote the file (the actor when another operator sent it).
- `result`: applied, or ignored with the reason.
- `processed`: When the controller processed it (UTC).
- `ts`: When it happened (UTC).
- `actor`: The controller session, operator account or reviewer that made the change.
- `from`: Stage before.
- `to`: Stage after.
- `reason`: Why it changed.

<!-- help:end -->
