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
import re
import subprocess
from pathlib import Path

import pandas as pd
import panel as pn
import param

try:
    from panel.custom import JSComponent
except ImportError:          # older panel: fall back to a kernel-side timer
    JSComponent = None

from .. import inbox, links
from . import help as H
from .model import RunView, tail

REPO = Path(__file__).resolve().parents[2]

CONFIRM = {"skip", "needs_manual", "purge", "reopen", "pass", "restart"}
TRACK_COLS = ["eb", "stage", "activity", "progress", "iteration", "attempt", "hold", "config", "target", "queue_position",
              "blocked_by", "failure_class", "updated", "detail"]
JOB_COLS = ["key", "eb", "kind", "config", "iteration", "attempt", "status", "outcome", "submitted", "ended",
            "wall_h", "peak_rss_gb", "peak_disk_gb", "exit_code", "platform_status", "verdict", "job_id"]
STAT_COLS = ["config", "jobs", "finished", "failed", "failure_rate", "failure_classes", "median_wall_h", "max_wall_h"]
PENDING_COLS = ["file", "eb", "action", "by", "ts"]
RECENT_COLS = ["file", "eb", "action", "by", "by_owner", "result", "processed"]
LEVEL_ALERT = {"alarm": "danger", "warn": "warning", "info": "info"}


def frame(rows, cols=None) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if cols:
        for c in cols:
            if c not in df:
                df[c] = None
        df = df[cols]
    return df.astype(object).where(df.notna(), "")


if JSComponent is not None:
    class Ticker(JSComponent):
        """A timer in the browser: `ticks` goes up every `period_s` seconds and reaches Python the way
        a click does, so the dashboard refreshes with no timer in the kernel. (In a notebook,
        pn.state.add_periodic_callback runs as a task outside the page's document, and while it runs
        every 60 s the page's buttons and menus stop reaching Python.)"""
        period_s = param.Number(default=60, bounds=(1, None))
        ticks = param.Integer(default=0)
        _esm = """
        export function render({ model }) {
          const id = setInterval(() => { model.ticks = model.ticks + 1 }, model.period_s * 1000)
          model.on('remove', () => clearInterval(id))
          return document.createElement('span')
        }
        """


def make(cls, **kw):
    """cls(**kw) without the options this panel version lacks (e.g. `description`, `header_tooltips`
    on older releases), so the dashboard still builds there, only with fewer tooltips."""
    return cls(**{k: v for k, v in kw.items() if k in cls.param})


def tip(text: str, redrawn: bool = False):
    """A (?) that shows `text` on hover. Pass `redrawn` for anything created after the page has loaded:
    TooltipIcon puts a DOM element in a synced property when it is drawn, which then fails to serialize
    ("HTMLDivElement is not serializable") and stops every later click from reaching Python."""
    if hasattr(pn.widgets, "TooltipIcon") and not redrawn:
        return pn.widgets.TooltipIcon(value=text, align="center", margin=(0, 4))
    return pn.pane.HTML(f"<span title='{html.escape(text, quote=True)}' style='cursor:help'>(?)</span>",
                        align="center")


def heading(text: str, key: str, level: int = 4):
    return pn.Row(pn.pane.Markdown(f"{'#' * level} {text}", margin=(0, 0, 0, 10)), tip(H.PARTS[key]),
                  sizing_mode="stretch_width")


def table(df, **kw):
    opts = dict(disabled=True, show_index=False, pagination="local", page_size=20, sizing_mode="stretch_width",
                header_filters=True, header_tooltips=H.column_tooltips(df.columns))
    opts.update(kw)
    return make(pn.widgets.Tabulator, value=df, **opts)


class Dashboard:
    def __init__(self, root, refresh_s: int = 60, session_lister=None):
        self.root = Path(root).resolve()
        self.refresh_s = refresh_s
        self.session_lister = session_lister  # None: the canfar client (RunView.submitted_controllers)
        self.view = RunView(self.root)
        self.written: list[str] = []  # inbox files this dashboard wrote, to show their results
        P = H.PARTS

        # header
        self.title = pn.pane.Markdown(sizing_mode="stretch_width")
        self.alarm_box = pn.Column(sizing_mode="stretch_width")
        self.refresh_btn = make(pn.widgets.Button, name="Refresh", button_type="default", width=90,
                                description=P["refresh"])
        self.refresh_btn.on_click(lambda e: self.refresh())
        self.relaunch_btn = make(pn.widgets.Button, name="Relaunch controller", button_type="warning", width=180,
                                 visible=False, description=P["relaunch"])
        self.relaunch_btn.on_click(self.relaunch)
        self.relaunch_tip = tip(P["relaunch"])
        self.relaunch_out = pn.pane.Markdown(sizing_mode="stretch_width")

        # overview
        self.overview_md = pn.pane.Markdown(sizing_mode="stretch_width")
        self.counts = table(frame([], ["target", "config", "total"]), header_filters=False, pagination=None)
        self.needs = table(frame([], ["eb", "stage", "item", "who", "detail"]))

        # tracks
        self.tracks = table(frame([], TRACK_COLS))
        self.tracks.on_click(lambda e: self._pick(self.tracks, e, "eb", self.eb_select))
        self.eb_select = make(pn.widgets.Select, name="Track (or click a row above)", options=[], width=420,
                              description=P["track_select"])
        self.eb_select.param.watch(lambda e: self.show_track(), "value")
        self.track_md = pn.pane.Markdown(sizing_mode="stretch_width")
        self.track_events = table(frame([], ["ts", "actor", "from", "to", "reason"]), page_size=10)
        self.action = make(pn.widgets.Select, name="Action", options=[], width=200, description=P["action_select"])
        self.action_help = pn.pane.Markdown(sizing_mode="stretch_width")
        self.notes = make(pn.widgets.TextInput, name="Notes", placeholder="why (kept in the event log)", width=420,
                          description=P["notes"])
        self.flags = make(pn.widgets.TextAreaInput, name="manual_flagging.txt for the next iteration (restart only)",
                          height=120, sizing_mode="stretch_width", visible=False, description=P["flags"])
        self.refant = make(pn.widgets.TextInput, name="Avoid as refant (restart only, e.g. ea26,ea10)", width=420,
                           visible=False, description=P["refant"])
        self.refant_keep = make(pn.widgets.TextInput, name="Keep as refant (restart only, e.g. ea07,ea05)",
                                width=420, visible=False, description=P["refant_keep"])
        self.action.param.watch(lambda e: self._restart_inputs(), "value")
        self.submit = make(pn.widgets.Button, name="Send to controller", button_type="primary", width=180,
                           description=P["send"])
        self.submit.on_click(self.send)
        self.confirm = make(pn.widgets.Button, name="Confirm", button_type="danger", width=120, visible=False,
                            description=P["confirm"])
        self.confirm.on_click(lambda e: self.send(e, confirmed=True))
        self.action_msg = pn.pane.Markdown(sizing_mode="stretch_width")
        # M6: the download link from NRAO's email (hidden as typed; never shown again)
        self.link = make(pn.widgets.PasswordInput, name="NRAO download link", width=520,
                         placeholder="https://… from NRAO's email", description=P["link"])
        self.send_link_btn = make(pn.widgets.Button, name="Send link", button_type="primary", width=120,
                                  description=P["send_link"])
        self.send_link_btn.on_click(self.send_link)
        self.link_msg = pn.pane.Markdown(sizing_mode="stretch_width")
        # the same, from the Overview: no track chosen; every EB in the link that waits for data starts
        self.ov_link = make(pn.widgets.PasswordInput, name="NRAO download link", width=520,
                            placeholder="https://… from NRAO's email", description=P["link_any"])
        self.ov_send_link_btn = make(pn.widgets.Button, name="Send link", button_type="primary", width=120,
                                     description=P["send_link"])
        self.ov_send_link_btn.on_click(lambda e: self.send_link(e, eb=None))
        self.ov_link_msg = pn.pane.Markdown(sizing_mode="stretch_width")
        self.ov_link_box = pn.Column(heading("Paste a download link", "link_any", 3),
                                     pn.Row(self.ov_link, self.ov_send_link_btn, tip(P["send_link"])),
                                     self.ov_link_msg, visible=False, sizing_mode="stretch_width")
        self.link_box = pn.Column(heading("Download link", "link"),
                                  pn.Row(self.link, self.send_link_btn, tip(P["send_link"])), self.link_msg,
                                  visible=False, sizing_mode="stretch_width")
        self.actions_box = pn.Column(heading("Act on this track", "actions"), pn.Row(self.action, self.notes),
                                     self.action_help, pn.Row(self.refant, self.refant_keep), self.flags,
                                     pn.Row(self.submit, tip(P["send"]), self.confirm), self.action_msg,
                                     self.link_box, sizing_mode="stretch_width")

        # jobs
        jf = P["job_filters"]
        self.job_kind = make(pn.widgets.Select, name="Kind", options=["", "calibrate", "stage", "controller"],
                             width=140, description=jf)
        self.job_status = make(pn.widgets.TextInput, name="Status / outcome contains", width=200, description=jf)
        self.job_class = make(pn.widgets.Select, name="Failure class",
                              options=["", "failed", "oom", "deadline", "cancelled", "lost"], width=150, description=jf)
        for w in (self.job_kind, self.job_status, self.job_class):
            w.param.watch(lambda e: self.show_jobs(), "value")
        self.jobs = table(frame([], JOB_COLS))
        self.jobs.on_click(lambda e: self._pick(self.jobs, e, "key", self.log_job))
        self.stats = table(frame([], STAT_COLS), header_filters=False, pagination=None)
        self.log_job = make(pn.widgets.Select, name="Job (or click a row above)", options=[], width=320,
                            description=P["logs"])
        self.log_file = make(pn.widgets.Select, name="Log file", options=[], width=260, description=P["logs"])
        self.log_job.param.watch(lambda e: self._log_files(), "value")
        self.log_file.param.watch(lambda e: self.show_log(), "value")
        self.log_view = pn.pane.HTML(sizing_mode="stretch_width")

        # inbox
        self.pending = table(frame([], PENDING_COLS), header_filters=False)
        self.recent = table(frame([], RECENT_COLS))

        self.tabs = pn.Tabs(
            ("Overview", pn.Column(heading("Project", "overview"), self.overview_md,
                                   heading("Needs you", "needs_you", 3), self.needs, self.ov_link_box,
                                   heading("Tracks by target × config × stage", "counts", 3), self.counts,
                                   sizing_mode="stretch_width")),
            ("Tracks", pn.Column(heading("All tracks", "tracks"), self.tracks,
                                 pn.Row(self.eb_select, tip(P["track_detail"])), self.track_md, self.actions_box,
                                 heading("Events", "events"), self.track_events, sizing_mode="stretch_width")),
            ("Jobs", pn.Column(heading("All jobs", "jobs"),
                               pn.Row(self.job_kind, self.job_status, self.job_class, tip(jf)), self.jobs,
                               heading("Calibrate jobs by array config", "stats"), self.stats,
                               heading("Logs", "logs"), pn.Row(self.log_job, self.log_file), self.log_view,
                               sizing_mode="stretch_width")),
            ("Inbox", pn.Column(heading("Waiting for the controller", "pending"), self.pending,
                                heading("Processed (newest first)", "recent"), self.recent,
                                sizing_mode="stretch_width")),
            ("Help", pn.Column(pn.pane.Markdown("## Using this dashboard\n\nHover over a **(?)** or a column header "
                                                "for help in place. Everything is also below, and in "
                                                "`docs/dashboard.md`.\n\n" + H.reference()),
                               sizing_mode="stretch_width")),
            dynamic=False, sizing_mode="stretch_width")
        self.layout = pn.Column(pn.Row(self.title, tip(P["header"]), self.refresh_btn, self.relaunch_btn,
                                       self.relaunch_tip),
                                self.relaunch_out,
                                pn.Row(pn.pane.Markdown("**Alarms**", margin=(0, 0, 0, 10)), tip(P["alarms"])),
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
        can_relaunch = c["can_relaunch"] and v.can_write
        submitted = v.submitted_controllers(self.session_lister) if can_relaunch else []
        self.relaunch_btn.visible = self.relaunch_tip.visible = can_relaunch and not submitted
        self.alarm_box.objects = [pn.Row(pn.pane.Alert(f"**{a['kind']}**: {html.escape(a['message'])}",
                                                       alert_type=LEVEL_ALERT[a["level"]], sizing_mode="stretch_width"),
                                         tip(H.ALARMS.get(a["kind"], H.PARTS["alarms"]), redrawn=True),
                                         sizing_mode="stretch_width")
                                  for a in v.alarms()] or [pn.pane.Markdown("No alarms.", margin=(0, 0, 0, 10))]
        if not c["running"] and not c["can_relaunch"] and c["owner"] and c["owner"] != v.user:
            self.alarm_box.objects = self.alarm_box.objects + [pn.pane.Alert(
                f"Only **{c['owner']}** can relaunch this root's controller (its worker sessions are visible "
                "only to that account). Decisions you send are applied when it runs again.", alert_type="secondary")]
        if submitted:
            self.alarm_box.objects = self.alarm_box.objects + [pn.pane.Alert(
                "A controller for this run is already submitted: " + ", ".join(
                    f"**{s['id']}** ({s['status']})" for s in submitted) + ". It takes the lease when it "
                "starts (a headless session can wait in the queue for a while); no relaunch is offered meanwhile.",
                alert_type="secondary")]
        elif submitted is None:
            self.alarm_box.objects = self.alarm_box.objects + [pn.pane.Alert(
                "Could not list your sessions, so a controller that is submitted but not yet started would not "
                "show here: check `canfar ps` before relaunching.", alert_type="secondary")]
        self.overview_md.object = self._overview_text()
        self.needs.value = frame(v.needs_you(), ["eb", "stage", "item", "who", "detail"])
        self.ov_link_box.visible = v.can_write and bool(v.link_wanted())
        counts = v.stage_counts()
        self.counts.value = frame(counts["rows"], ["target", "config", *counts["stages"], "total"])
        if "header_tooltips" in self.counts.param:
            self.counts.header_tooltips = {**H.column_tooltips(["target", "config", "total"]),
                                           **{st: f"Tracks in stage {st}." for st in counts["stages"]}}
        tracks = v.tracks()
        self.tracks.value = frame(tracks, TRACK_COLS)
        ebs = [t["eb"] for t in tracks]
        keep = self.eb_select.value
        self.eb_select.options = ebs
        self.eb_select.value = keep if keep in ebs else (ebs[0] if ebs else None)
        self.show_track()
        self.show_jobs()
        ib = v.inbox()
        self.pending.value = frame(ib["pending"], PENDING_COLS)
        self.recent.value = frame(ib["recent"], RECENT_COLS)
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
        if d.get("space"):
            lines.append(f"Space {d['space']}: {d['space_used_tb']} of {d['space_quota_tb']} TB used "
                         f"({d['space_used_frac']:.0%}); this project {d['project_used_tb']} TB, outside it {d['outside_used_tb']} TB.")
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
        if st.get("stage") == "AWAITING_DATA":
            arc = st.get("archive_url") or (d["archive"] or {}).get("archive_url")
            req = (f"requested {st['requested_at']} by {st.get('requested_by', '?')}"
                   if st.get("request_state") == "requested" else "not requested yet")
            out.append(f"Data: {req}" + (f" · [archive page]({arc})" if arc else "")
                       + f" · estimated {st.get('est_size_gb') or (d['archive'] or {}).get('est_size_gb') or '?'} GB")
        if d.get("link"):
            ln = d["link"]
            out.append(f"Download link from {ln.get('by')} at {ln.get('at')} ({ln.get('host')} #{ln.get('sha12')})")
        if d.get("download"):
            out.append(f"**{d['download']['text']}**" + (f" (as of {d['download']['ts']})" if d["download"].get("ts") else ""))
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
        self.link_box.visible = bool(d.get("link_ok")) and self.view.can_write
        self._restart_inputs()

    def send_link(self, event=None, eb="track"):
        """Read what the pasted link holds, then write it for the controller. eb="track": the Tracks
        tab's box, for the selected track; None: the Overview's box, for whatever the link holds."""
        field, msg = (self.link, self.link_msg) if eb == "track" else (self.ov_link, self.ov_link_msg)
        if eb == "track":
            eb = self.eb_select.value
        url = (field.value or "").strip()
        field.value = ""
        if not url or (field is self.link and not eb):
            msg.object = "Paste the link from NRAO's email first."
            return
        why = links.check_url(url, self.view.link_hosts)
        if why:
            msg.object = f"Not sent: not a usable download link: {html.escape(why)}"   # names no part of the link
            return
        pv = self.view.link_preview(url)
        rows = pv["rows"]
        if pv["error"] and pv["refused"]:
            msg.object = (f"Not sent: NRAO refused the link ({html.escape(pv['error'])}): it has expired or is "
                          "wrong. Request the data again and paste the new link.")
            return
        if not pv["error"]:
            if not rows:
                msg.object = "Not sent: the link holds no SDM (no folder with ASDM.xml)."
                return
            if eb and eb not in {r["eb"] for r in rows}:
                msg.object = (f"Not sent: this link holds {', '.join(r['sdm'] for r in rows)}, not `{eb}`. "
                              "Paste it in the Overview tab, or check the email.")
                return
            if not any(r["starts"] for r in rows):
                msg.object = ("Not sent: no EB in this link is waiting for data: "
                              + "; ".join(f"`{r['sdm']}` ({r['stage'] or 'not a track here'})" for r in rows))
                return
        try:
            path = links.write_link(self.root, eb, url, hosts=self.view.link_hosts)
        except (OSError, ValueError) as e:
            msg.object = f"Not sent: {html.escape(str(e))}"
            return
        self.written.append(path.name)
        c = self.view.controller()
        when = "on its next cycle" if c["running"] else "when the controller runs again"
        if pv["error"]:
            msg.object = (f"Sent `{path.name}`. The link could not be read from here ({html.escape(pv['error'])}); "
                          f"the controller reads it {when} and starts every EB in it that waits for data.")
        else:
            lines = [f"- `{r['sdm']}`: " + ("**starts**" if r["starts"] else f"not used ({r['stage'] or 'not a track here'})")
                     for r in rows]
            msg.object = (f"Sent `{path.name}`. This link holds {len(rows)} EB(s)"
                          + (" (checked against its SHA1SUMS after download)" if pv.get("sums") else "")
                          + f"; the controller starts the downloads {when}:\n\n" + "\n".join(lines))
        self.refresh()

    def _restart_inputs(self):
        a = self.action.value
        self.action_help.object = f"**{a}**: {H.ACTIONS.get(a, '')}" if a else ""
        restart = a == "restart"
        self.flags.visible = self.refant.visible = self.refant_keep.visible = restart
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
            for w, name in ((self.refant, "refant_ignore.txt"), (self.refant_keep, "refant_keep.txt")):
                v = re.sub(r"\s+", "", w.value)
                if v and not re.fullmatch(r"ea\d\d(,ea\d\d)*", v):
                    self.action_msg.object = f"Not sent: {name} must look like ea07 or ea07,ea05 (got {html.escape(v)!r})"
                    return
                if v:
                    inputs[name] = v + "\n"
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
        rows = self.view.jobs(kind=self.job_kind.value or None,
                              status=self.job_status.value or None, failure_class=self.job_class.value or None)
        self.jobs.value = frame(rows, JOB_COLS)
        stats = self.view.job_stats()
        self.stats.value = frame(stats, STAT_COLS)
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

    @staticmethod
    def _pick(tab, event, col, select):
        """A click on a table row selects that row's track or job in `select`."""
        try:
            value = tab.value.iloc[event.row][col]
        except (IndexError, KeyError, TypeError):
            return
        if value in select.options or (isinstance(select.options, dict) and value in select.options.values()):
            select.value = value

    # ---- controller ------------------------------------------------------
    def relaunch(self, event=None):
        c = RunView(self.root).controller()  # check again: someone may have started it meanwhile
        if not c["can_relaunch"]:
            self.relaunch_out.object = "Not relaunched: the controller is running, or you are not its account."
            self.refresh()
            return
        submitted = RunView(self.root).submitted_controllers(self.session_lister)
        if submitted:
            self.relaunch_out.object = ("Not relaunched: a controller for this run is already submitted ("
                                        + ", ".join(f"{s['id']} {s['status']}" for s in submitted) + ").")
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
        """Refresh every refresh_s seconds, driven from the browser (Ticker) where panel has it."""
        if self._periodic is None and self.refresh_s:
            if JSComponent is not None:
                self._periodic = Ticker(period_s=self.refresh_s, width=0, height=0, margin=0)
                self._periodic.param.watch(lambda e: self.refresh(), "ticks")
                self.layout.append(self._periodic)
            else:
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
