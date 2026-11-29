"""What the dashboard shows, from a run root's files (plan §3.6). Stdlib only.

    view = RunView(root)            # one snapshot; build a new one to refresh
    view.alarms(), view.needs_you(), view.stage_counts(), view.tracks(), view.track_detail(eb),
    view.jobs(), view.job_stats(), view.log_files(eb, ...), tail(path), view.inbox()

Everything is read from files the controller writes (state/, jobs/, controller/, events.jsonl,
tracks/, inbox/), so it works for any account that can read them, without the controller's
session or certificate.
"""
from __future__ import annotations

import datetime as dt
import difflib
import getpass
import os
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from .. import links, nrao_bundle
from .. import states as S
from ..store import Root, age_s, parse_iso, read_json, read_jsonl

CERT_ALARM_H = 48
SPACE_ALARM_FRAC = 0.9  # alarm when the space's real usage reaches this share of its quota
DEFAULT_POLL_S = 300
STALE_REQUEST_H = 48
TAIL_BYTES = 200_000
INPUT_FILES = S.INPUT_FILES


def current_user() -> str:
    return os.environ.get("skaha_username") or getpass.getuser()


def canfar_headless_sessions() -> list[dict]:
    """The current account's headless sessions (canfar client; imported only when used)."""
    from canfar.sessions import Session
    return Session().fetch(kind="headless")


def parse_cert_date(text: str | None) -> dt.datetime | None:
    """openssl's `notAfter`, e.g. 'Dec  1 14:50:50 2026 GMT'."""
    if not text:
        return None
    try:
        return dt.datetime.strptime(" ".join(text.split()), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def tail(path, max_bytes: int = TAIL_BYTES) -> str:
    """The last max_bytes of a (possibly huge) log file, decoded leniently."""
    path = Path(path)
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        data = f.read()
    text = data.decode("utf-8", errors="replace")
    if size > max_bytes:
        text = f"[... {size - max_bytes:,} bytes not shown ...]\n" + text.split("\n", 1)[-1]
    return text


def flag_diff(old: str | None, new: str | None, name: str, n_old: int, n_new: int) -> str:
    return "".join(difflib.unified_diff((old or "").splitlines(keepends=True), (new or "").splitlines(keepends=True),
                                        fromfile=f"iter_{n_old}/{name}", tofile=f"iter_{n_new}/{name}"))


class RunView:
    """One snapshot of a run root. `now` is for tests."""

    def __init__(self, root, now: dt.datetime | None = None, review_cfg: dict | None = None):
        self.r = root if isinstance(root, Root) else Root(Path(root))
        self.now = now
        self.heartbeat = read_json(self.r.heartbeat, {}) or {}
        self.lease = read_json(self.r.lease, {}) or {}
        self.summary = read_json(self.r.summary, {}) or {}
        self.ebs: dict = self.summary.get("ebs") or {}
        self._jobs = None
        self._events = None
        self.review_cfg = {"escalate_after_iterations": 6, **(review_cfg or {})}

    # ---- helpers ---------------------------------------------------------
    def age(self, stamp) -> float | None:
        if self.now is None:
            return age_s(stamp)
        return None if not stamp else (self.now - parse_iso(stamp)).total_seconds()

    @property
    def stale_request_h(self) -> float:
        """dashboard.stale_request_h, as the controller last wrote it into summary.json."""
        return float(self.summary.get("stale_request_h") or STALE_REQUEST_H)

    @property
    def poll_s(self) -> float:
        return float(self.heartbeat.get("poll_s") or DEFAULT_POLL_S)

    @property
    def sheets_on(self) -> bool:
        """The Sheets bridge runs (its status is in the summary): verdicts then come from the flag sheets."""
        return self.summary.get("sheets") is not None

    @property
    def user(self) -> str:
        return current_user()

    @property
    def can_write(self) -> bool:
        """Whether this account may act: inbox/decisions/ (or the root, before it exists) is writable."""
        d = self.r.inbox
        while not d.exists() and d != self.r.path.parent:
            d = d.parent
        return os.access(d, os.W_OK | os.X_OK)

    def events(self) -> list[dict]:
        if self._events is None:
            self._events = read_jsonl(self.r.events)
        return self._events

    def job_dict(self) -> dict:
        if self._jobs is None:
            self._jobs = read_json(self.r.jobs_summary, {}) or {}
        return self._jobs

    # ---- controller and alarms -------------------------------------------
    def controller(self) -> dict:
        """Is a controller running, and who may relaunch it (only the account it runs as:
        another account's controller would not see this one's worker sessions)."""
        hb_age = self.age(self.heartbeat.get("ts"))
        stale = hb_age is None or hb_age > 3 * self.poll_s
        released = bool(self.lease.get("released"))
        owner = self.lease.get("owner") or self.heartbeat.get("owner")
        running = bool(self.heartbeat) and not stale and not released
        return {"running": running, "never_ran": not self.heartbeat, "stale": bool(self.heartbeat) and stale and not released,
                "exited": released and not self.lease.get("handoff_to"), "heartbeat_age_s": hb_age,
                "holder": self.lease.get("holder") or self.heartbeat.get("holder"), "owner": owner,
                "config": self.lease.get("config") or self.heartbeat.get("config"),
                "cycle": self.heartbeat.get("cycle"), "host": self.heartbeat.get("host"),
                "released_at": self.lease.get("released_at"),
                "can_relaunch": (not running) and bool(owner) and owner == self.user
                                and bool(self.lease.get("config") or self.heartbeat.get("config"))}

    def controller_session_name(self, name: str) -> bool:
        """Whether a session name is one of this root's controllers: `tm-ctrl-<run>` from
        scripts/submit_controller.sh (manual and dashboard relaunches), or `<prefix><tag>-ctrl-<n>`
        from a handoff (Controller.maybe_handoff)."""
        base = re.sub(r"[^a-z0-9]", "", self.r.path.name.lower())
        tag = base[:10] or "run"
        return name == f"tm-ctrl-{base[:12]}" or bool(re.fullmatch(rf".*{re.escape(tag)}-ctrl-\d+", name or ""))

    def submitted_controllers(self, lister=None) -> list[dict] | None:
        """This root's controller sessions that are Pending or Running under the current account,
        other than a lease holder whose heartbeat is stale (a dead or hung one, which a relaunch may
        take over). A submitted controller is invisible in the run root until it starts and takes the
        lease, so this is the check against launching a second one. `lister` returns the account's
        headless sessions (default: the canfar client); None when they cannot be listed."""
        try:
            sessions = (lister or canfar_headless_sessions)() or []
        except Exception:  # no canfar client, no certificate, or the platform is down
            return None
        c = self.controller()
        dead = c["holder"] if not c["running"] else None
        return [{"id": s.get("id"), "status": s.get("status"), "name": s.get("name")} for s in sessions
                if s.get("status") in ("Pending", "Running") and self.controller_session_name(s.get("name"))
                and s.get("id") != dead]

    def cert_hours_left(self) -> float | None:
        end = parse_cert_date(self.heartbeat.get("cert_not_after"))
        if end is None:
            return None
        now = self.now or dt.datetime.now(dt.timezone.utc)
        return (end - now).total_seconds() / 3600

    def alarms(self) -> list[dict]:
        """[{level: alarm|warn|info, kind, message}], most serious first."""
        out = []
        c = self.controller()
        pending = self.inbox()["pending"]
        if c["never_ran"]:
            out.append({"level": "warn", "kind": "controller", "message": "no controller has run in this root yet"})
        elif c["stale"]:
            out.append({"level": "alarm", "kind": "heartbeat",
                        "message": f"controller heartbeat is {c['heartbeat_age_s'] / 60:.0f} min old (> 3 polls of "
                                   f"{self.poll_s:.0f} s) and the lease was not released: the controller died or hangs"})
        elif c["exited"]:
            msg = f"controller exited normally at {c['released_at']}"
            if pending:
                msg += f"; {len(pending)} inbox decision(s) wait until it is relaunched by {c['owner'] or 'its owner'}"
            out.append({"level": "warn" if pending else "info", "kind": "controller", "message": msg})
        h = self.cert_hours_left()
        if c["running"] and h is not None and h < CERT_ALARM_H:
            out.append({"level": "alarm", "kind": "cert",
                        "message": f"controller certificate expires in {h:.0f} h ({self.heartbeat.get('cert_not_after')})"})
        elif c["running"] and self.heartbeat.get("cert_error"):
            out.append({"level": "warn", "kind": "cert", "message": f"certificate unreadable: {self.heartbeat['cert_error']}"})
        arc = self.summary.get("archive") or {}
        arc_alarm = arc.get("alarm") or self.heartbeat.get("archive_alarm")
        if arc_alarm:
            out.append({"level": "alarm", "kind": "archive",
                        "message": f"NRAO TAP sync failed {arc_alarm.get('consecutive_failures')} times in a row "
                                   f"(last ok {arc_alarm.get('last_ok')}): {arc_alarm.get('error')}"})
        sh = self.summary.get("sheets") or {}
        if sh.get("alarm") or self.heartbeat.get("sheets_alarm"):
            out.append({"level": "alarm", "kind": "sheets", "message": f"Sheets: {sh.get('alarm') or self.heartbeat['sheets_alarm']}"})
        for d in sh.get("drift") or []:
            out.append({"level": "alarm", "kind": "protection", "message": f"sheet protection drift: {d}"})
        acc = self.summary.get("access") or {}
        for d in acc.get("drift") or []:
            out.append({"level": "warn", "kind": "access", "message": f"ACL drift: {d}"})
        w = self.summary.get("workers") or {}
        if w.get("orphans"):
            out.append({"level": "warn", "kind": "workers",
                        "message": f"orphan worker sessions take slots: {', '.join(w['orphans'])}"})
        stale = [i for i in self.needs_you() if i["item"] == "stale_request"]
        if stale:
            out.append({"level": "warn", "kind": "stale_request",
                        "message": f"{len(stale)} data request(s) older than {self.stale_request_h:g} h with no link: "
                                   + ", ".join(i["eb"] for i in stale[:3]) + (" …" if len(stale) > 3 else "")})
        dk = self.summary.get("disk") or {}
        if (dk.get("space_used_frac") or 0) >= SPACE_ALARM_FRAC:
            out.append({"level": "alarm", "kind": "space",
                        "message": f"project space {dk.get('space')} is {dk['space_used_frac']:.0%} full "
                                   f"({dk.get('space_used_tb')} of {dk.get('space_quota_tb')} TB); writes fail at 100%"})
        disk_blocked = [eb for eb, st in self.ebs.items() if str(st.get("blocked_by") or "").startswith("disk")]
        if disk_blocked:
            out.append({"level": "warn", "kind": "disk",
                        "message": f"{len(disk_blocked)} track(s) wait on the disk gate: "
                                   f"{self.ebs[disk_blocked[0]]['blocked_by']}"})
        if c["running"] and self.summary.get("ts") and (self.age(self.summary["ts"]) or 0) > 3 * self.poll_s:
            out.append({"level": "warn", "kind": "summary", "message": f"state/summary.json is older than 3 polls ({self.summary['ts']})"})
        rank = {"alarm": 0, "warn": 1, "info": 2}
        return sorted(out, key=lambda a: rank[a["level"]])

    # ---- what needs a person ---------------------------------------------
    def needs_you(self) -> list[dict]:
        """[{eb, item, detail, stage, who}] from the tracks' stages plus the Sheets bridge's items."""
        items = []
        for eb, st in sorted(self.ebs.items()):
            stage = st.get("stage")
            if stage == S.AWAITING_DECISION:
                reason = st.get("reason")
                if reason == "failed":
                    detail = f"{st.get('failed_from') or '?'} failed ({st.get('failure_class') or 'unknown'}): {st.get('detail')}"
                else:
                    detail = st.get("detail") or ""
                items.append({"eb": eb, "item": reason or "decision", "detail": detail, "who": "operator"})
            elif stage == S.AWAITING_DATA:
                req = st.get("request_state")
                if req == "requested":
                    a = self.age(st.get("requested_at"))
                    if a is not None and a > self.stale_request_h * 3600:
                        items.append({"eb": eb, "item": "stale_request", "who": "operator",
                                      "detail": f"requested {a / 3600:.0f} h ago and no link yet" if a >= 3600
                                      else f"requested {a / 60:.0f} min ago and no link yet"})
                else:
                    items.append({"eb": eb, "item": "request_data", "who": "operator",
                                  "detail": f"request the SDM from the NRAO archive: {st.get('archive_url') or '(no archive URL)'}"})
            elif stage == S.NEEDS_MANUAL:
                items.append({"eb": eb, "item": "needs_manual", "who": "operator", "detail": st.get("detail") or ""})
            if st.get("hold") and st.get("hold_reason") in ("manual_review", "help_requested"):
                items.append({"eb": eb, "item": "reviewer_hold", "who": "operator",
                              "detail": f"reviewer asked for {st['hold_reason'].replace('_', ' ')}"})
            elif st.get("hold") and stage not in S.TERMINAL:
                items.append({"eb": eb, "item": "on_hold", "who": "operator", "detail": "operator hold: no new submissions"})
            n_esc = self.review_cfg.get("escalate_after_iterations")
            if n_esc and (st.get("iteration") or 1) > n_esc and stage not in S.TERMINAL:
                items.append({"eb": eb, "item": "many_iterations", "who": "operator",
                              "detail": f"iteration {st.get('iteration')} (> {n_esc})"})
        seen = {(i["eb"], i["item"]) for i in items}
        for i in (self.summary.get("sheets") or {}).get("needs_you") or []:
            if (i.get("eb"), i.get("item")) not in seen:
                items.append({**i, "who": "reviewer" if i.get("item") in ("signup_without_email",
                                                                         "flag_rows_have_problems") else "operator"})
                seen.add((i.get("eb"), i.get("item")))
        for i in items:
            i["stage"] = (self.ebs.get(i["eb"]) or {}).get("stage")
        return items

    # ---- tracks ----------------------------------------------------------
    def download(self, eb: str, st: dict) -> dict | None:
        """A running download's progress (fetch_worker's progress.json): {bytes, est_bytes, ts, text}."""
        if st.get("stage") != S.STAGING or st.get("activity") != S.RUNNING or not st.get("link"):
            return None
        p = read_json(self.r.stage_logs(eb, st.get("stage_attempt") or 1) / "progress.json") or {}
        if not p:
            return {"text": "downloading (starting)"}
        got, est = (p.get("bytes") or 0) / 1e9, (p.get("est_bytes") or 0) / 1e9
        text = f"downloading {got:.1f} / {est:.1f} GB ({100 * got / est:.0f}%)" if est else f"downloading {got:.1f} GB"
        return {**p, "text": text}

    @property
    def link_hosts(self) -> list[str]:
        return list(self.summary.get("link_hosts") or links.DEFAULT_HOSTS)

    def link_wanted(self) -> list[str]:
        """The tracks a pasted link would start now (links.accepts)."""
        out = []
        for eb, row in self.ebs.items():
            if row.get("stage") in (S.AWAITING_DATA, S.AWAITING_DECISION):
                if links.accepts(read_json(self.r.state(eb), {}) or None):
                    out.append(eb)
        return sorted(out)

    def link_preview(self, url: str, timeout: float = 20) -> dict:
        """What a pasted link holds and which tracks it would start, read from NRAO before sending:
        {"rows": [{sdm, eb, stage, starts}], "error": None} or {"rows": [], "error": why,
        "refused": bool}. Never contains the link."""
        try:
            c = nrao_bundle.contents(url, timeout=timeout)
        except nrao_bundle.LinkError as e:
            return {"rows": [], "error": str(e), "refused": e.refused}
        states = [read_json(self.r.state(eb), {}) or None for eb in self.ebs]
        return {"rows": links.plan(states, c["sdms"]), "error": None, "refused": False, "sums": c["sums"]}

    def tracks(self) -> list[dict]:
        rows = []
        for eb, st in sorted(self.ebs.items(), key=lambda kv: ((kv[1].get("queue_position") or 1e9), kv[0])):
            full = read_json(self.r.state(eb), {}) or {} if st.get("stage") == S.STAGING else {}
            dl = self.download(eb, {**full, **st}) if full else None
            rows.append({"eb": eb, **st, "progress": dl["text"] if dl else None,
                         "actions": S.actions_for({"eb": eb, **st}, verdicts=not self.sheets_on)})
        return rows

    def stage_counts(self) -> dict:
        """{"stages": [...], "rows": [{"target", "config", <stage>: n, "total"}], "totals": {stage: n}}"""
        cnt = defaultdict(Counter)
        for st in self.ebs.values():
            cnt[(st.get("target") or "?", st.get("config") or "?")][st.get("stage")] += 1
        present = {s for c in cnt.values() for s in c}
        stages = [s for s in S.STAGES if s in present] + sorted(present - set(S.STAGES))
        rows = [{"target": t, "config": c, **{s: n.get(s, 0) for s in stages}, "total": sum(n.values())}
                for (t, c), n in sorted(cnt.items())]
        return {"stages": stages, "rows": rows, "totals": dict(Counter(st.get("stage") for st in self.ebs.values()))}

    def qa_url(self, eb: str, n: int) -> str | None:
        home = self.summary.get("qa_home_url")
        if not home or not home.endswith("index.html"):
            return None
        return f"{home[:-len('index.html')]}{eb}/iter_{n}/index.html"

    def track_detail(self, eb: str) -> dict:
        st = read_json(self.r.state(eb), {}) or {}
        n_max = st.get("iteration") or 1
        iters, prev_inputs = [], {}
        for n in range(1, n_max + 1):
            d = self.r.iter_dir(eb, n)
            inputs = {name: (self.r.inputs(eb, n) / name).read_text()
                      for name in INPUT_FILES if (self.r.inputs(eb, n) / name).is_file()}
            diffs = {name: flag_diff(prev_inputs.get(name), inputs.get(name), name, n - 1, n)
                     for name in INPUT_FILES if n > 1 and prev_inputs.get(name) != inputs.get(name)}
            attempts = []
            for p in sorted(d.glob("attempt_*.json"), key=lambda p: int(p.stem.split("_")[1])) if d.exists() else []:
                a = read_json(p, {}) or {}
                k = int(p.stem.split("_")[1])
                attempts.append({"attempt": k, "name": a.get("name"), "ids": a.get("ids"),
                                 "outcome": a.get("outcome"), "platform_status": a.get("platform_status"),
                                 "requested_at": a.get("requested_at"),
                                 "run": read_json(self.r.logs(eb, n, k) / "run.json"),
                                 "logs": str(self.r.logs(eb, n, k))})
            iters.append({"iteration": n, "exists": d.exists(), "attempts": attempts,
                          "result": read_json(self.r.result(eb, n)), "review": read_json(self.r.review(eb, n)),
                          "inputs": inputs, "diffs": diffs,
                          "qa_url": self.qa_url(eb, n) if (read_json(self.r.result(eb, n)) or {}).get("ok") else None})
            prev_inputs = inputs
        return {"eb": eb, "state": st, "iterations": iters,
                "staging": [read_json(p) for p in sorted(self.r.stage_dir(eb).glob("attempt_*.json"))]
                if self.r.stage_dir(eb).exists() else [],
                "manifest": read_json(self.r.manifest(eb)),
                "archive": read_json(self.r.archive_json(eb)),
                "events": [e for e in self.events() if e.get("eb") == eb],
                "download": self.download(eb, st), "link": st.get("link"), "link_ok": links.accepts(st),
                "actions": S.actions_for(st, verdicts=not self.sheets_on) if st else []}

    # ---- jobs ------------------------------------------------------------
    def jobs(self, eb=None, kind=None, status=None, failure_class=None) -> list[dict]:
        rows = []
        for key, j in self.job_dict().items():
            if eb and j.get("eb") != eb:
                continue
            if kind and j.get("kind", "calibrate") != kind:
                continue
            if status and status not in str(j.get("status")) and status not in str(j.get("outcome")):
                continue
            if failure_class and j.get("failure_class") != failure_class:
                continue
            rows.append({"key": key, "config": (self.ebs.get(j.get("eb")) or {}).get("config"), **j})
        return sorted(rows, key=lambda j: j.get("submitted") or "", reverse=True)

    def job_stats(self) -> list[dict]:
        """Per array config: calibrate jobs, how many failed (and how), median and max wall time."""
        by = defaultdict(list)
        for j in self.jobs(kind="calibrate"):
            by[j.get("config") or "?"].append(j)
        out = []
        for cfg, js in sorted(by.items()):
            done = [j for j in js if j.get("outcome")]
            failed = [j for j in done if j["outcome"] != "verified"]
            walls = [float(j["wall_h"]) for j in done if j.get("wall_h") is not None]
            out.append({"config": cfg, "jobs": len(js), "finished": len(done), "failed": len(failed),
                        "failure_rate": round(len(failed) / len(done), 2) if done else None,
                        "failure_classes": dict(Counter(j["outcome"] for j in failed)),
                        "median_wall_h": round(statistics.median(walls), 2) if walls else None,
                        "max_wall_h": max(walls) if walls else None})
        return out

    def log_files(self, job: dict) -> list[Path]:
        """Files in a job's log folder (inside this root only)."""
        d = Path(job.get("log_dir") or "")
        try:
            d.resolve().relative_to(self.r.path.resolve())
        except ValueError:
            return []
        return sorted(p for p in d.iterdir() if p.is_file()) if d.is_dir() else []

    # ---- inbox -----------------------------------------------------------
    def inbox(self, recent: int = 30) -> dict:
        pending = [{"file": p.name, **(read_json(p, {}) or {})} for p in sorted(self.r.inbox.glob("*.json"))] \
            if self.r.inbox.exists() else []
        done = sorted(self.r.inbox_archive.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:recent] \
            if self.r.inbox_archive.exists() else []
        return {"pending": pending, "recent": [{"file": p.name, **(read_json(p, {}) or {})} for p in done]}

    def decision_result(self, filename: str) -> str | None:
        """'applied' / 'ignored: …' once the controller has processed an inbox file, else None."""
        d = read_json(self.r.inbox_archive / filename)
        return d.get("result") if d else None
