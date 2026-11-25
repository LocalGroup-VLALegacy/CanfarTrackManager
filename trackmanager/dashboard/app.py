"""The panel dashboard (plan §3.6, M5). Each operator runs it in their own notebook session:

    from trackmanager.dashboard import app
    app.show("/arc/projects/<space>/<run root>")      # last line of a notebook cell

or full page: `python -m trackmanager.dashboard --root <root> --serve` (behind a proxy).

Written for panel >= 1.4 (skaha/base-notebook has 1.4.1, skaha/astroml 1.9.3; both have the
JupyterLab extension). Everything shown comes from dashboard.model; the only writes are
inbox/decisions/ files (inbox.write_decision) and, for the controller's own account, relaunching
the controller with scripts/submit_controller.sh.
"""
from __future__ import annotations

import html
import subprocess
from pathlib import Path

import pandas as pd
import panel as pn

from .. import inbox
from .model import RunView, tail

REPO = Path(__file__).resolve().parents[2]

CONFIRM = {"skip", "needs_manual", "reopen", "pass", "restart"}
TRACK_COLS = ["eb", "stage", "activity", "iteration", "attempt", "hold", "config", "target", "queue_position",
              "blocked_by", "failure_class", "updated", "detail"]
JOB_COLS = ["key", "eb", "kind", "config", "iteration", "attempt", "status", "outcome", "submitted", "ended",
            "wall_h", "peak_rss_gb", "peak_disk_gb", "exit_code", "platform_status", "verdict", "job_id"]
LEVEL_ALERT = {"alarm": "danger", "warn": "warning", "info": "info"}


def frame(rows, cols=None) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if cols:
        for c in cols:
            if c not in df:
                df[c] = None
        df = df[cols]
    return df.astype(object).where(df.notna(), "")


def table(df, **kw):
    opts = dict(disabled=True, show_index=False, pagination="local", page_size=20, sizing_mode="stretch_width",
                header_filters=True)
    opts.update(kw)
    return pn.widgets.Tabulator(df, **opts)


class Dashboard:
    def __init__(self, root, refresh_s: int = 60):
        self.root = Path(root).resolve()
        self.refresh_s = refresh_s
        self.view = RunView(self.root)
        self.written: list[str] = []  # inbox files this dashboard wrote, to show their results

        # header
        self.title = pn.pane.Markdown(sizing_mode="stretch_width")
        self.alarm_box = pn.Column(sizing_mode="stretch_width")
        self.refresh_btn = pn.widgets.Button(name="Refresh", button_type="default", width=90)
        self.refresh_btn.on_click(lambda e: self.refresh())
        self.relaunch_btn = pn.widgets.Button(name="Relaunch controller", button_type="warning", width=180,
                                              visible=False)
        self.relaunch_btn.on_click(self.relaunch)
        self.relaunch_out = pn.pane.Markdown(sizing_mode="stretch_width")

        # overview
        self.overview_md = pn.pane.Markdown(sizing_mode="stretch_width")
        self.counts = table(frame([]), header_filters=False, pagination=None)
        self.needs = table(frame([], ["eb", "stage", "item", "who", "detail"]))

        # tracks
        self.tracks = table(frame([], TRACK_COLS))
        self.eb_select = pn.widgets.Select(name="Track", options=[], width=420)
        self.eb_select.param.watch(lambda e: self.show_track(), "value")
        self.track_md = pn.pane.Markdown(sizing_mode="stretch_width")
        self.track_events = table(frame([], ["ts", "actor", "from", "to", "reason"]), page_size=10)
        self.action = pn.widgets.Select(name="Action", options=[], width=200)
        self.notes = pn.widgets.TextInput(name="Notes", placeholder="why (kept in the event log)", width=420)
        self.flags = pn.widgets.TextAreaInput(name="manual_flagging.txt for the next iteration (restart only)",
                                              height=120, sizing_mode="stretch_width", visible=False)
        self.refant = pn.widgets.TextInput(name="Avoid as refant (restart only, e.g. ea26,ea10)", width=420,
                                           visible=False)
        self.action.param.watch(lambda e: self._restart_inputs(), "value")
        self.submit = pn.widgets.Button(name="Send to controller", button_type="primary", width=180)
        self.submit.on_click(self.send)
        self.confirm = pn.widgets.Button(name="Confirm", button_type="danger", width=120, visible=False)
        self.confirm.on_click(lambda e: self.send(e, confirmed=True))
        self.action_msg = pn.pane.Markdown(sizing_mode="stretch_width")
        self.actions_box = pn.Column(pn.pane.Markdown("#### Act on this track"), pn.Row(self.action, self.notes),
                                     self.refant, self.flags, pn.Row(self.submit, self.confirm), self.action_msg,
                                     sizing_mode="stretch_width")

        # jobs
        self.job_eb = pn.widgets.Select(name="EB", options=[""], width=260)
        self.job_kind = pn.widgets.Select(name="Kind", options=["", "calibrate", "stage", "controller"], width=140)
        self.job_status = pn.widgets.TextInput(name="Status / outcome contains", width=200)
        self.job_class = pn.widgets.Select(name="Failure class", options=["", "failed", "oom", "deadline",
                                                                          "cancelled", "lost"], width=150)
        for w in (self.job_eb, self.job_kind, self.job_status, self.job_class):
            w.param.watch(lambda e: self.show_jobs(), "value")
        self.jobs = table(frame([], JOB_COLS))
        self.stats = table(frame([]), header_filters=False, pagination=None)
        self.log_job = pn.widgets.Select(name="Job", options=[], width=320)
        self.log_file = pn.widgets.Select(name="Log file", options=[], width=260)
        self.log_job.param.watch(lambda e: self._log_files(), "value")
        self.log_file.param.watch(lambda e: self.show_log(), "value")
        self.log_view = pn.pane.HTML(sizing_mode="stretch_width")

        # inbox
        self.pending = table(frame([], ["file", "eb", "action", "by", "ts"]), header_filters=False)
        self.recent = table(frame([], ["file", "eb", "action", "by", "by_owner", "result", "processed"]))

        self.tabs = pn.Tabs(
            ("Overview", pn.Column(self.overview_md, pn.pane.Markdown("### Needs you"), self.needs,
                                   pn.pane.Markdown("### Tracks by target × config × stage"), self.counts,
                                   sizing_mode="stretch_width")),
            ("Tracks", pn.Column(self.tracks, self.eb_select, self.track_md, self.actions_box,
                                 pn.pane.Markdown("#### Events"), self.track_events, sizing_mode="stretch_width")),
            ("Jobs", pn.Column(pn.Row(self.job_eb, self.job_kind, self.job_status, self.job_class), self.jobs,
                               pn.pane.Markdown("#### Calibrate jobs by array config"), self.stats,
                               pn.pane.Markdown("#### Logs"), pn.Row(self.log_job, self.log_file), self.log_view,
                               sizing_mode="stretch_width")),
            ("Inbox", pn.Column(pn.pane.Markdown("#### Waiting for the controller"), self.pending,
                                pn.pane.Markdown("#### Processed (newest first)"), self.recent,
                                sizing_mode="stretch_width")),
            dynamic=False, sizing_mode="stretch_width")
        self.layout = pn.Column(pn.Row(self.title, self.refresh_btn, self.relaunch_btn), self.relaunch_out,
                                self.alarm_box, self.tabs, sizing_mode="stretch_width")
        self.refresh()
        self._periodic = None

    # ---- refresh ---------------------------------------------------------
    def refresh(self):
        v = self.view = RunView(self.root)
        c = v.controller()
        state = ("running" if c["running"] else "STALE" if c["stale"] else "exited" if c["exited"]
                 else "never started")
        mode = "operator" if v.can_write else "read-only (your account cannot write inbox/decisions/)"
        self.title.object = (f"## {self.root.name}\n`{self.root}` · controller **{state}** "
                             f"(session {c['holder']}, account {c['owner'] or '?'}, cycle {c['cycle']}) · "
                             f"you: **{v.user}**, {mode}")
        self.relaunch_btn.visible = c["can_relaunch"] and v.can_write
        self.alarm_box.objects = [pn.pane.Alert(f"**{a['kind']}**: {html.escape(a['message'])}",
                                                alert_type=LEVEL_ALERT[a["level"]], sizing_mode="stretch_width")
                                  for a in v.alarms()]
        if not c["running"] and not c["can_relaunch"] and c["owner"] and c["owner"] != v.user:
            self.alarm_box.objects = self.alarm_box.objects + [pn.pane.Alert(
                f"Only **{c['owner']}** can relaunch this root's controller (its worker sessions are visible "
                "only to that account). Decisions you send are applied when it runs again.", alert_type="secondary")]
        self.overview_md.object = self._overview_text()
        self.needs.value = frame(v.needs_you(), ["eb", "stage", "item", "who", "detail"])
        counts = v.stage_counts()
        self.counts.value = frame(counts["rows"], ["target", "config", *counts["stages"], "total"])
        tracks = v.tracks()
        self.tracks.value = frame(tracks, TRACK_COLS)
        ebs = [t["eb"] for t in tracks]
        keep = self.eb_select.value
        self.eb_select.options = ebs
        self.eb_select.value = keep if keep in ebs else (ebs[0] if ebs else None)
        self.job_eb.options = [""] + ebs
        self.show_track()
        self.show_jobs()
        ib = v.inbox()
        self.pending.value = frame(ib["pending"], ["file", "eb", "action", "by", "ts"])
        self.recent.value = frame(ib["recent"], ["file", "eb", "action", "by", "by_owner", "result", "processed"])
        self.actions_box.visible = v.can_write

    def _overview_text(self):
        v, s = self.view, self.view.summary
        w, d = s.get("workers") or {}, s.get("disk") or {}
        by = w.get("in_use_by_kind") or {}
        lines = [f"Summary written {s.get('ts')}; {len(v.ebs)} tracks."]
        if by:
            lines.append("Worker slots: " + ", ".join(f"{k} {by.get(k, 0)}/{(w.get('limits') or {}).get(k, 0)}" for k in by)
                         + f"; {w.get('queued', 0)} queued, {w.get('held', 0)} held.")
        if d.get("quota_tb") is not None:
            lines.append(f"Disk model: {d['modelled_used_tb']} of {d['quota_tb']} TB reserved, {d['free_tb']} TB free "
                         f"(keeping {d['min_free_tb']} TB).")
        elif d:
            lines.append(f"Disk gate off (no `controller.quota_tb`); the model holds {d.get('modelled_used_tb')} TB.")
        if s.get("archive"):
            a = s["archive"]
            lines.append(f"Archive sync: last ok {a.get('last_ok')}, {a.get('ebs')} EBs.")
        if s.get("sheets") is not None:
            h = (s["sheets"].get("health") or {})
            lines.append(f"Sheets: last ok {h.get('last_ok')}, {s['sheets'].get('flag_sheets', 0)} flag sheets.")
        h = v.cert_hours_left()
        if h is not None:
            lines.append(f"Controller certificate: {h / 24:.1f} days left.")
        if s.get("qa_home_url"):
            lines.append(f"[QA home (all tracks)]({s['qa_home_url']})")
        return "\n\n".join(lines)

    # ---- tracks ----------------------------------------------------------
    def show_track(self):
        eb = self.eb_select.value
        if not eb:
            self.track_md.object, self.action.options = "", []
            return
        d = self.view.track_detail(eb)
        st = d["state"]
        out = [f"### {eb}", f"**{st.get('stage')}**{'/' + st['activity'] if st.get('activity') else ''}, "
                            f"iteration {st.get('iteration', 1)}, attempt {st.get('attempt')}"
               + (f", **on hold** ({st.get('hold_reason') or 'operator'})" if st.get("hold") else "")
               + f"  \n{html.escape(str(st.get('detail') or ''))}"]
        if st.get("blocked_by"):
            out.append(f"Queue position {st.get('queue_position')}, blocked by: {st['blocked_by']}")
        for it in reversed(d["iterations"]):
            n = it["iteration"]
            rv = it["review"] or {}
            head = f"#### Iteration {n}" + (f" · [QA]({it['qa_url']})" if it["qa_url"] else "")
            if rv:
                head += f" · verdict **{rv.get('verdict')}** by {rv.get('by')} ({rv.get('applied')})"
                if rv.get("notes"):
                    head += f": {html.escape(rv['notes'])}"
            out.append(head)
            for a in it["attempts"]:
                run = a["run"] or {}
                out.append(f"- attempt {a['attempt']} `{a['name']}` session {', '.join(a['ids'] or []) or '?'}: "
                           f"{a['outcome'] or a['platform_status'] or 'in progress'}"
                           + (f", exit {run.get('exit_code')}, wall {run.get('wall_s')} s" if run else ""))
            for name, diff in it["diffs"].items():
                out.append(f"Changes in `{name}` since iteration {n - 1}:\n```diff\n{diff}```")
            if n == 1 and it["inputs"]:
                for name, text in it["inputs"].items():
                    out.append(f"`{name}` (iteration 1):\n```\n{text}```")
        self.track_md.object = "\n\n".join(out)
        self.track_events.value = frame(list(reversed(d["events"])), ["ts", "actor", "from", "to", "reason"])
        keep = self.action.value
        self.action.options = d["actions"]
        self.action.value = keep if keep in d["actions"] else (d["actions"][0] if d["actions"] else None)
        self.confirm.visible = False
        self._restart_inputs()

    def _restart_inputs(self):
        restart = self.action.value == "restart"
        self.flags.visible = self.refant.visible = restart
        self.confirm.visible = False

    def send(self, event=None, confirmed=False):
        eb, action = self.eb_select.value, self.action.value
        if not (eb and action):
            return
        if action in CONFIRM and not confirmed:
            self.confirm.visible = True
            self.action_msg.object = f"**{action}** on {eb}: press Confirm to send."
            return
        inputs = None
        if action == "restart":
            inputs = {}
            if self.flags.value.strip():
                inputs["manual_flagging.txt"] = self.flags.value.rstrip("\n") + "\n"
            if self.refant.value.strip():
                inputs["refant_ignore.txt"] = self.refant.value.strip() + "\n"
        try:
            path = inbox.write_decision(self.root, eb, action, notes=self.notes.value, inputs=inputs)
        except (OSError, ValueError) as e:
            self.action_msg.object = f"Not sent: {html.escape(str(e))}"
            return
        self.written.append(path.name)
        self.confirm.visible = False
        self.notes.value = ""
        c = self.view.controller()
        when = "on its next cycle" if c["running"] else \
            f"when the controller runs again (it is not running; {c['owner'] or 'its owner'} can relaunch it)"
        self.action_msg.object = f"Sent `{path.name}`: the controller applies it {when}. See the Inbox tab."
        self.refresh()

    # ---- jobs ------------------------------------------------------------
    def show_jobs(self):
        rows = self.view.jobs(eb=self.job_eb.value or None, kind=self.job_kind.value or None,
                              status=self.job_status.value or None, failure_class=self.job_class.value or None)
        self.jobs.value = frame(rows, JOB_COLS)
        stats = self.view.job_stats()
        self.stats.value = frame(stats, ["config", "jobs", "finished", "failed", "failure_rate", "failure_classes",
                                         "median_wall_h", "max_wall_h"])
        keys = [r["key"] for r in rows]
        keep = self.log_job.value
        self.log_job.options = keys
        self.log_job.value = keep if keep in keys else (keys[0] if keys else None)

    def _log_files(self):
        job = self.view.job_dict().get(self.log_job.value) or {}
        files = self.view.log_files(job)
        self.log_file.options = {f.name: str(f) for f in files}
        pref = next((str(f) for f in files if f.name == "stdout.log"), str(files[0]) if files else None)
        self.log_file.value = pref
        self.show_log()

    def show_log(self):
        p = self.log_file.value
        if not p:
            self.log_view.object = "<i>no log files</i>"
            return
        try:
            text = tail(p)
        except OSError as e:
            text = f"cannot read: {e}"
        self.log_view.object = (f"<pre style='max-height:600px;overflow:auto;font-size:12px;"
                                f"white-space:pre-wrap'>{html.escape(text)}</pre>")

    # ---- controller ------------------------------------------------------
    def relaunch(self, event=None):
        c = RunView(self.root).controller()  # check again: someone may have started it meanwhile
        if not c["can_relaunch"]:
            self.relaunch_out.object = "Not relaunched: the controller is running, or you are not its account."
            self.refresh()
            return
        cmd = ["bash", str(REPO / "scripts" / "submit_controller.sh"), c["config"], str(self.root)]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            out = (p.stdout + p.stderr).strip()
            ok = p.returncode == 0
        except (OSError, subprocess.SubprocessError) as e:
            out, ok = repr(e), False
        self.relaunch_out.object = (f"{'Submitted' if ok else 'Failed'}: `{' '.join(cmd)}`\n```\n{out}\n```\n"
                                    "A headless controller takes ~4–6 min to start.")
        self.refresh()

    # ---- run -------------------------------------------------------------
    def start_refresh(self):
        if self._periodic is None and self.refresh_s:
            self._periodic = pn.state.add_periodic_callback(self.refresh, period=int(self.refresh_s * 1000))
        return self

    def panel(self):
        return self.layout


def show(root, refresh_s: int = 60):
    """The dashboard as a notebook output (the last expression of a cell)."""
    pn.extension("tabulator")
    return Dashboard(root, refresh_s).start_refresh().panel()


def serve(root, port: int = 5006, address: str = "0.0.0.0", refresh_s: int = 60, prefix: str = "", **kw):
    pn.extension("tabulator")
    pn.serve({"dashboard": lambda: Dashboard(root, refresh_s).start_refresh().panel()}, port=port,
             address=address, prefix=prefix, show=False, title=f"trackmanager {Path(root).name}",
             websocket_origin="*", **kw)
