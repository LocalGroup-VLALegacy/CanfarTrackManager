"""status.html: a read-only dashboard page the controller writes into the run root each cycle
(stdlib only). Served by the ARC files service, so a member of the viewers group can read it in a
browser with no session (access.py gives that group read on it). Operators act from the panel app
or `python -m trackmanager.decide`.
"""
from __future__ import annotations

import html
import os
from pathlib import Path

from ..store import iso
from . import help as H
from .model import RunView

CSS = """body{font-family:system-ui,-apple-system,Segoe UI,sans-serif;margin:16px;color:#1d1d1f;background:#fff}
h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:20px 0 6px}p.meta{color:#555;margin:0 0 12px}
table{border-collapse:collapse;width:100%;font-size:13px;margin-bottom:8px}
th,td{border-bottom:1px solid #ddd;padding:4px 6px;text-align:left;vertical-align:top}th{background:#f4f4f6}
.alarm{background:#fde8e8;border-left:4px solid #c0392b}.warn{background:#fff6e0;border-left:4px solid #d68910}
.info{background:#eaf2fb;border-left:4px solid #2e86c1}div.al{padding:6px 10px;margin:4px 0;font-size:14px}
.wrap{overflow-x:auto}code{font-size:12px}
@media (prefers-color-scheme: dark){body{background:#1b1b1d;color:#e6e6e6}th{background:#2a2a2e}
th,td{border-color:#3a3a3e}.alarm{background:#4a1f1f}.warn{background:#4a3a14}.info{background:#1d3347}p.meta{color:#aaa}
a{color:#7fb3ff}}"""


def _table(rows, cols, links=()):
    if not rows:
        return "<p><i>none</i></p>"
    head = "".join(f"<th title='{html.escape(H.COLUMNS.get(c, ''), quote=True)}'>{html.escape(c)}</th>" for c in cols)
    body = []
    for r in rows:
        cells = []
        for c in cols:
            v = r.get(c)
            v = "" if v is None else str(v)
            if c in links and v.startswith("https://"):
                cells.append(f"<td><a href='{html.escape(v, quote=True)}'>open</a></td>")
            else:
                cells.append(f"<td>{html.escape(v)}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return f"<div class='wrap'><table><tr>{head}</tr>{''.join(body)}</table></div>"


def render(view: RunView) -> str:
    c = view.controller()
    state = "running" if c["running"] else "STALE (no heartbeat)" if c["stale"] else "exited" if c["exited"] \
        else "never started"
    alarms = "".join(f"<div class='al {a['level']}' title='{html.escape(H.ALARMS.get(a['kind'], ''), quote=True)}'>"
                     f"<b>{html.escape(a['kind'])}</b>: {html.escape(a['message'])}</div>"
                     for a in view.alarms()) or "<p>No alarms.</p>"
    counts = view.stage_counts()
    tracks = [{**t, "qa": view.qa_url(t["eb"], t.get("iteration") or 1) if t.get("qa_url") else None,
               "hold": "yes" if t.get("hold") else ""} for t in view.tracks()]
    events = list(reversed(view.events()[-40:]))
    s = view.summary
    qa = f" · <a href='{html.escape(s['qa_home_url'], quote=True)}'>QA home</a>" if s.get("qa_home_url") else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(view.r.path.name)} status</title>
<style>{CSS}</style></head><body>
<h1>{html.escape(view.r.path.name)}: track status</h1>
<p class="meta">Written {iso()} by the controller (summary {html.escape(str(s.get('ts')))}); controller <b>{state}</b>,
account {html.escape(str(c['owner'] or '?'))}, cycle {c['cycle']}. This page is rewritten each cycle while the controller runs:
if its time is old, the controller is down.{qa}</p>
<p class="meta">Hover over a column header for what it means; the full reference is in docs/dashboard.md.</p>
<h2>Alarms</h2>{alarms}
<h2>Needs a person</h2>{_table(view.needs_you(), ["eb", "stage", "item", "who", "detail"])}
<h2>Tracks by target × config × stage</h2>{_table(counts["rows"], ["target", "config", *counts["stages"], "total"])}
<h2>Tracks</h2>{_table(tracks, ["eb", "stage", "activity", "progress", "iteration", "attempt", "hold", "config", "target",
                                 "queue_position", "blocked_by", "updated", "qa", "detail"], links=("qa",))}
<h2>Calibrate jobs by array config</h2>{_table(view.job_stats(), ["config", "jobs", "finished", "failed", "failure_rate",
                                                                  "failure_classes", "median_wall_h", "max_wall_h"])}
<h2>Recent jobs</h2>{_table(view.jobs()[:50], ["key", "kind", "status", "outcome", "submitted", "ended", "wall_h",
                                                "peak_rss_gb", "exit_code", "platform_status", "verdict"])}
<h2>Recent events</h2>{_table(events, ["ts", "actor", "eb", "from", "to", "reason"])}
</body></html>
"""


def write(root, path=None, review_cfg=None) -> Path:
    view = RunView(root, review_cfg=review_cfg)
    path = Path(path or view.r.path / "status.html")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(render(view))
    os.replace(tmp, path)
    return path
