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
| Viewers | `dashboard.viewers_group` (e.g. `VVINGS-view`) | read on `state/`, `jobs/`, `controller/`, `tracks/`, `archive/`, `reports/`, `config/`, `events.jsonl`, `status.html`, `project.yaml` and the QA and science folders; **nothing** under `inbox/` (decisions and, from M6, NRAO links) or the secrets folder |

Reviewers in `qa.group` are a third group, with read on the QA pages only (`docs/qa_access.md`).
The viewers group must be a different group, since viewers can read `tracks/`.

### Set it up (the controller's account, once per run root)

1. **Create the viewers group** at CADC Group Management (as in `docs/qa_access.md`, step 1). Add
   yourself as a member and add the viewers. Add the other operators to the project group.
2. **Start a new session.** A session knows only the groups its owner had when it started.
   Check that `getent group VVINGS` and `getent group VVINGS-view` print a line.
3. **Set the groups** in `project.yaml`: `project.group: VVINGS`, `dashboard.viewers_group: VVINGS-view`.
4. **Apply the ACLs:**

   ```bash
   python -m trackmanager.access --project <project.yaml>            # print the plan and any drift
   python -m trackmanager.access --project <project.yaml> --apply    # set it
   ```

   This creates the standard folders, then sets POSIX ACLs (`setfacl`). These are what ARC treats as
   Storage Management's group grants. It also sets default entries, so files the controller
   writes later inherit them.
   - It gives both groups traverse-only access (`--x`) on the folders between the project space
     and the run root.
   - It never follows `raw/` symlinks into the operator's input data (`setfacl -R -P`).
   - Viewers get no default entry on the run root itself. A new top-level folder is therefore
     closed to them until it is added to `trackmanager/access.py`.
5. **Restart the controller** if it was running, so its session sees the groups.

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

| Tab | Shows |
|---|---|
| Header | controller state (running / STALE / exited), its session and account, your account and mode; alarms: stale heartbeat, cert < 48 h, archive sync, Sheets errors and protection drift, ACL drift, orphan sessions, disk gate |
| Overview | worker slots, disk model, archive and Sheets health, cert days left; **Needs you** (decisions, data requests, stale requests, reviewer and operator holds, many iterations, the Sheets bridge's items); counts by target × config × stage |
| Tracks | every track with header filters; for the selected one: iterations (attempts, verdicts, QA links), changes in `manual_flagging.txt` / `refant_ignore.txt` between iterations, events, and **actions** |
| Jobs | every job with filters (EB, kind, status, failure class), failure rate and wall time by array config, and the last 200 kB of any log file of the selected job |
| Inbox | decisions waiting for the controller, and processed ones with their result (`applied` or `ignored: …`) |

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
  session takes ~4–6 min to start.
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
- The stale-request alarm (`AWAITING_DATA` requested > 48 h) is built and tested, but no track
  reaches `requested` until M6.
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
