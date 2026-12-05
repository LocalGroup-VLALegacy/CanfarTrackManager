"""M5: the dashboard's data model (trackmanager/dashboard/model.py) on hand-built run roots."""
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import inbox  # noqa: E402
from trackmanager.dashboard import model  # noqa: E402
from trackmanager.dashboard.model import RunView  # noqa: E402
from trackmanager.store import Root, append_jsonl, iso, write_json  # noqa: E402

NOW = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc)


def ago(**kw):
    return iso(NOW - dt.timedelta(**kw))


def make_root(tmp_path, ebs=None, hb_age_s=30, released=False, cert="Dec  1 14:50:50 2026 GMT", owner="alice",
              sheets=None, **summary):
    r = Root(tmp_path / "run")
    write_json(r.heartbeat, {"holder": "s1", "ts": ago(seconds=hb_age_s), "cycle": 3, "owner": owner, "poll_s": 60,
                             "config": "/x/project.yaml", "cert_not_after": cert})
    write_json(r.lease, {"holder": "s1", "owner": owner, "config": "/x/project.yaml", "released": released,
                         "released_at": ago(seconds=hb_age_s) if released else None, "handoff_to": None})
    write_json(r.summary, {"ts": ago(seconds=hb_age_s), "ebs": ebs or {},
                           "qa_home_url": "https://ws-uv.canfar.net/arc/files/projects/P/products/index.html",
                           **({"sheets": sheets} if sheets is not None else {}), **summary})
    return r


def kinds(view):
    return {a["kind"]: a["level"] for a in view.alarms()}


def test_healthy_controller_has_no_alarms(tmp_path):
    v = RunView(make_root(tmp_path), now=NOW)
    assert v.controller()["running"] and kinds(v) == {}


def test_stale_heartbeat_alarm(tmp_path):
    v = RunView(make_root(tmp_path, hb_age_s=200), now=NOW)  # > 3 polls of 60 s, lease not released
    assert v.controller()["stale"] and kinds(v)["heartbeat"] == "alarm"


def test_cert_alarm_under_48_h(tmp_path):
    v = RunView(make_root(tmp_path, cert="Nov 27 00:00:00 2026 GMT"), now=NOW)
    assert v.cert_hours_left() == pytest.approx(36)
    assert kinds(v)["cert"] == "alarm"
    assert "cert" not in kinds(RunView(make_root(tmp_path, cert="Dec  9 00:00:00 2026 GMT"), now=NOW))


def test_parse_cert_date():
    assert model.parse_cert_date("Dec  1 14:50:50 2026 GMT") == dt.datetime(2026, 12, 1, 14, 50, 50, tzinfo=dt.timezone.utc)
    assert model.parse_cert_date("garbage") is None and model.parse_cert_date(None) is None


def test_exited_controller_with_pending_decisions(tmp_path, monkeypatch):
    r = make_root(tmp_path, hb_age_s=4000, released=True)
    v = RunView(r, now=NOW)
    assert v.controller()["exited"] and kinds(v)["controller"] == "info"
    inbox.write_decision(r, "eb1", "hold")
    v = RunView(r, now=NOW)
    assert kinds(v)["controller"] == "warn" and "relaunched by alice" in v.alarms()[0]["message"]
    monkeypatch.setenv("skaha_username", "alice")
    assert RunView(r, now=NOW).controller()["can_relaunch"]
    monkeypatch.setenv("skaha_username", "bob")  # only the controller's own account may relaunch it
    assert not RunView(r, now=NOW).controller()["can_relaunch"]


def test_running_controller_cannot_be_relaunched(tmp_path, monkeypatch):
    monkeypatch.setenv("skaha_username", "alice")
    assert not RunView(make_root(tmp_path), now=NOW).controller()["can_relaunch"]


def test_other_alarms(tmp_path):
    ebs = {"q": {"stage": "CALIBRATING", "activity": "queued", "blocked_by": "disk: needs 0.12 TB, 0.03 TB free"}}
    v = RunView(make_root(tmp_path, ebs=ebs, sheets={"alarm": "429 x3", "drift": ["Track Summary unprotected"]},
                          archive={"alarm": {"consecutive_failures": 3, "last_ok": "t", "error": "timeout"}},
                          workers={"orphans": ["abc"]}, access={"drift": ["inbox/decisions: no g:VVINGS"]}), now=NOW)
    k = kinds(v)
    assert k == {"sheets": "alarm", "protection": "alarm", "archive": "alarm", "workers": "warn", "disk": "warn",
                 "access": "warn"}
    assert [a["level"] for a in v.alarms()][:3] == ["alarm"] * 3  # most serious first


EBS = {
    "fail": {"stage": "AWAITING_DECISION", "reason": "failed", "failed_from": "CALIBRATING", "failure_class": "oom",
             "detail": "killed", "config": "A", "target": "M31"},
    "skipc": {"stage": "AWAITING_DECISION", "reason": "skip_candidate", "detail": "19 min", "config": "D", "target": "M31"},
    "req": {"stage": "AWAITING_DATA", "request_state": "needs_request", "archive_url": "https://data.nrao.edu/x",
            "config": "A", "target": "M33"},
    "stale": {"stage": "AWAITING_DATA", "request_state": "requested", "requested_at": ago(hours=50), "config": "A"},
    "fresh": {"stage": "AWAITING_DATA", "request_state": "requested", "requested_at": ago(hours=5), "config": "A"},
    "held": {"stage": "AWAITING_REVIEW", "hold": True, "hold_reason": "help_requested", "iteration": 2, "config": "B"},
    "opHold": {"stage": "CALIBRATING", "activity": "queued", "hold": True, "config": "B"},
    "many": {"stage": "AWAITING_REVIEW", "iteration": 7, "config": "C"},
    "nm": {"stage": "NEEDS_MANUAL", "detail": "too big"},
    "done": {"stage": "DONE", "config": "A", "target": "M31"},
}


def test_needs_you_without_sheets(tmp_path):
    v = RunView(make_root(tmp_path, ebs=EBS), now=NOW)
    got = {(i["eb"], i["item"]) for i in v.needs_you()}
    assert got == {("fail", "failed"), ("skipc", "skip_candidate"), ("req", "request_data"),
                   ("stale", "stale_request"), ("held", "reviewer_hold"), ("opHold", "on_hold"),
                   ("many", "many_iterations"), ("nm", "needs_manual")}
    fail = next(i for i in v.needs_you() if i["eb"] == "fail")
    assert "oom" in fail["detail"] and fail["stage"] == "AWAITING_DECISION"


def test_needs_you_merges_sheets_items_without_duplicates(tmp_path):
    sheets = {"needs_you": [{"eb": "held", "item": "reviewer_hold", "detail": "from bridge"},
                            {"eb": "many", "item": "signup_without_email", "detail": "x signed up"}]}
    items = RunView(make_root(tmp_path, ebs=EBS, sheets=sheets), now=NOW).needs_you()
    assert sum(1 for i in items if (i["eb"], i["item"]) == ("held", "reviewer_hold")) == 1
    assert next(i for i in items if i["item"] == "signup_without_email")["who"] == "reviewer"


def test_stage_counts_by_target_and_config(tmp_path):
    c = RunView(make_root(tmp_path, ebs=EBS), now=NOW).stage_counts()
    m31a = next(r for r in c["rows"] if (r["target"], r["config"]) == ("M31", "A"))
    assert m31a["AWAITING_DECISION"] == 1 and m31a["DONE"] == 1 and m31a["total"] == 2
    assert c["stages"][0] == "AWAITING_DATA" and c["totals"]["AWAITING_DATA"] == 3


def test_tracks_offer_actions_and_hide_verdicts_with_sheets(tmp_path):
    rows = {t["eb"]: t for t in RunView(make_root(tmp_path, ebs=EBS), now=NOW).tracks()}
    assert "pass" in rows["many"]["actions"] and "retry" in rows["fail"]["actions"]
    rows = {t["eb"]: t for t in RunView(make_root(tmp_path, ebs=EBS, sheets={}), now=NOW).tracks()}
    assert "pass" not in rows["many"]["actions"]  # verdicts come from the flag sheet


def test_track_detail_with_flag_diff_and_qa_links(tmp_path):
    r = make_root(tmp_path)
    write_json(r.state("x"), {"eb": "x", "stage": "AWAITING_REVIEW", "iteration": 2, "attempt": 1})
    for n, flags in ((1, "# head\nmode='manual' spw='2'\n"), (2, "# head\nmode='manual' spw='2'\nmode='manual' antenna='ea10'\n")):
        r.inputs("x", n).mkdir(parents=True)
        (r.inputs("x", n) / "manual_flagging.txt").write_text(flags)
        write_json(r.attempt("x", n, 1), {"name": f"x-i{n}-a1", "outcome": "verified"})
        write_json(r.result("x", n), {"ok": True})
    (r.inputs("x", 2) / "refant_ignore.txt").write_text("ea26\n")
    (r.inputs("x", 2) / "refant_keep.txt").write_text("ea07\n")
    write_json(r.review("x", 1), {"verdict": "restart", "by": "rev"})
    append_jsonl(r.events, {"ts": "t", "eb": "x", "from": "A", "to": "B", "reason": "r"})
    append_jsonl(r.events, {"ts": "t", "eb": "y", "from": "A", "to": "B", "reason": "r"})
    d = RunView(r, now=NOW).track_detail("x")
    i1, i2 = d["iterations"]
    assert i1["diffs"] == {} and i1["review"]["verdict"] == "restart"
    assert "+mode='manual' antenna='ea10'" in i2["diffs"]["manual_flagging.txt"]
    assert "+ea26" in i2["diffs"]["refant_ignore.txt"] and "+ea07" in i2["diffs"]["refant_keep.txt"]
    assert i2["qa_url"] == "https://ws-uv.canfar.net/arc/files/projects/P/products/x/iter_2/index.html"
    assert len(d["events"]) == 1 and "pass" in d["actions"]


def test_jobs_filters_stats_and_logs(tmp_path):
    r = make_root(tmp_path, ebs={"a": {"stage": "DONE", "config": "A"}, "b": {"stage": "DONE", "config": "B"}})
    logs = r.logs("a", 1, 1)
    logs.mkdir(parents=True)
    (logs / "stdout.log").write_text("x" * 1000 + "\nlast line\n")
    write_json(r.jobs_summary, {
        "a#i1a1": {"eb": "a", "kind": "calibrate", "outcome": "oom", "failure_class": "oom", "wall_h": 2.0,
                   "submitted": "1", "log_dir": str(logs)},
        "a#i1a2": {"eb": "a", "kind": "calibrate", "outcome": "verified", "wall_h": 4.0, "submitted": "2"},
        "b#i1a1": {"eb": "b", "kind": "calibrate", "outcome": "verified", "wall_h": 6.0, "submitted": "3"},
        "b#stage-a1": {"eb": "b", "kind": "stage", "outcome": "verified", "submitted": "4"},
        "ctl": {"eb": "-", "kind": "controller", "log_dir": "/etc", "submitted": "5"}})
    v = RunView(r, now=NOW)
    assert [j["key"] for j in v.jobs(eb="a")] == ["a#i1a2", "a#i1a1"]
    assert [j["key"] for j in v.jobs(failure_class="oom")] == ["a#i1a1"]
    assert [j["key"] for j in v.jobs(kind="stage")] == ["b#stage-a1"]
    stats = {s["config"]: s for s in v.job_stats()}
    assert stats["A"]["failure_rate"] == 0.5 and stats["A"]["failure_classes"] == {"oom": 1}
    assert stats["A"]["median_wall_h"] == 3.0 and stats["B"]["failed"] == 0
    job = v.jobs(failure_class="oom")[0]
    files = v.log_files(job)
    assert [f.name for f in files] == ["stdout.log"]
    assert v.log_files(v.jobs(kind="controller")[0]) == []  # outside the root: not listed
    t = model.tail(files[0], max_bytes=20)
    assert t.startswith("[... ") and t.endswith("last line\n")


def test_inbox_pending_and_results(tmp_path):
    r = make_root(tmp_path)
    p = inbox.write_decision(r, "eb1", "hold")
    v = RunView(r, now=NOW)
    assert [i["file"] for i in v.inbox()["pending"]] == [p.name] and v.decision_result(p.name) is None
    write_json(r.inbox_archive / p.name, {"eb": "eb1", "action": "hold", "result": "applied"})
    p.unlink()
    v = RunView(r, now=NOW)
    assert v.inbox()["pending"] == [] and v.decision_result(p.name) == "applied"
    assert v.can_write


def test_controller_session_names(tmp_path):
    v = RunView(make_root(tmp_path), now=NOW)  # root folder "run"
    assert v.controller_session_name("tm-ctrl-run")          # submit_controller.sh / dashboard relaunch
    assert v.controller_session_name("tm-run-ctrl-12")       # a handoff successor
    assert not v.controller_session_name("tm-run-cal-abc")   # a worker
    assert not v.controller_session_name("tm-ctrl-other")


def test_submitted_controllers(tmp_path):
    r = make_root(tmp_path, hb_age_s=4000, released=True)  # exited controller, lease holder s1
    v = RunView(r, now=NOW)
    sessions = [{"id": "p1", "name": "tm-ctrl-run", "status": "Pending"},
                {"id": "h1", "name": "tm-run-ctrl-7", "status": "Running"},
                {"id": "s1", "name": "tm-ctrl-run", "status": "Running"},    # the dead lease holder, still listed
                {"id": "f1", "name": "tm-ctrl-run", "status": "Failed"},
                {"id": "w1", "name": "tm-run-cal-x", "status": "Running"}]
    assert [s["id"] for s in v.submitted_controllers(lambda: sessions)] == ["p1", "h1"]
    assert v.submitted_controllers(lambda: []) == []

    def down():
        raise RuntimeError("platform down")
    assert v.submitted_controllers(down) is None


def test_stale_request_alarm_and_threshold(tmp_path):
    """M6: a request with no link after dashboard.stale_request_h is an alarm too (Phase 4 acceptance)."""
    v = RunView(make_root(tmp_path, ebs=EBS), now=NOW)
    stale = [a for a in v.alarms() if a["kind"] == "stale_request"]
    assert len(stale) == 1 and stale[0]["level"] == "warn" and "stale" in stale[0]["message"]
    v = RunView(make_root(tmp_path / "low", ebs=EBS, stale_request_h=1), now=NOW)  # the controller writes it
    assert {i["eb"] for i in v.needs_you() if i["item"] == "stale_request"} == {"stale", "fresh"}
    assert "2 data request(s) older than 1 h" in [a for a in v.alarms() if a["kind"] == "stale_request"][0]["message"]
