"""M5: the controller records the CADC account it runs as, and a run root's controller cannot be
started under another account while workers may be live (fetch() lists only the caller's own
sessions, so another account's workers would look lost and be resubmitted)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import config as projconfig  # noqa: E402
from trackmanager.controller import Controller  # noqa: E402
from trackmanager.store import read_json, read_jsonl, write_json  # noqa: E402

from helpers import make_project  # noqa: E402


def ctl(tmp_path, owner, new_owner=False, me="sess1-local1"):
    path, root = make_project(tmp_path, [])
    root.mkdir(exist_ok=True)
    return Controller(projconfig.load(path, check_paths=False), root, backend=None, me=me,
                      config_path=path, owner=owner, new_owner=new_owner)


def test_lease_and_heartbeat_record_owner_and_config(tmp_path):
    c = ctl(tmp_path, "alice")
    c.acquire_lease()
    lease = read_json(c.r.lease)
    assert lease["owner"] == "alice" and lease["config"].endswith("project.yaml")
    c.check_lease_and_beat()
    hb = read_json(c.r.heartbeat)
    assert hb["owner"] == "alice" and hb["poll_s"] == 1 and hb["config"] == lease["config"]


def test_other_account_is_refused(tmp_path):
    c = ctl(tmp_path, "bob")
    write_json(c.r.lease, {"holder": "old", "owner": "alice", "released": True, "heartbeat": "2026-01-01T00:00:00Z"})
    with pytest.raises(SystemExit, match="runs as 'alice'"):
        c.acquire_lease()


def test_new_owner_refused_while_a_track_runs(tmp_path):
    c = ctl(tmp_path, "bob", new_owner=True)
    write_json(c.r.lease, {"holder": "old", "owner": "alice", "released": True, "heartbeat": "2026-01-01T00:00:00Z"})
    write_json(c.r.state("eb1"), {"eb": "eb1", "stage": "CALIBRATING", "activity": "running", "attempt": 1})
    with pytest.raises(SystemExit, match="live attempt under alice: eb1"):
        c.acquire_lease()


def test_new_owner_allowed_when_nothing_runs(tmp_path):
    c = ctl(tmp_path, "bob", new_owner=True)
    write_json(c.r.lease, {"holder": "old", "owner": "alice", "released": True, "heartbeat": "2026-01-01T00:00:00Z"})
    write_json(c.r.state("eb1"), {"eb": "eb1", "stage": "AWAITING_REVIEW", "attempt": 1})
    c.acquire_lease()
    assert read_json(c.r.lease)["owner"] == "bob"
    assert any(e["from"] == "lease" and e["to"] == "owner" for e in read_jsonl(c.r.events))


def test_lease_without_owner_is_accepted(tmp_path):
    """Run roots from before M5 have no owner in the lease."""
    c = ctl(tmp_path, "bob")
    write_json(c.r.lease, {"holder": "old", "released": True, "heartbeat": "2026-01-01T00:00:00Z"})
    c.acquire_lease()
    assert read_json(c.r.lease)["owner"] == "bob"


def test_summary_row_has_config_target_and_failure(tmp_path):
    c = ctl(tmp_path, "alice")
    st = {"eb": "x", "stage": "AWAITING_DECISION", "reason": "failed", "failure_class": "oom",
          "failed_from": "CALIBRATING", "attempt": 2, "preflight": {"targets": ["IC10"]},
          "spec": {"config": "D"}}
    row = c.summary_row(st)
    assert row["config"] == "D" and row["target"] == "IC10"
    assert row["failure_class"] == "oom" and row["failed_from"] == "CALIBRATING"


# ---- the controller's own rows in the job log ------------------------------------------------
from trackmanager import jobs as joblog  # noqa: E402


def controller_jobs(c):
    return {k: j for k, j in joblog.fold(read_jsonl(c.r.jobs)).items() if j.get("kind") == "controller"}


def test_controller_records_itself_however_it_was_started(tmp_path):
    c = ctl(tmp_path, "alice", me="sessA")
    c.acquire_lease()
    j = controller_jobs(c)["sessA"]
    assert j["status"] == "Running" and j["started"] and j["name"] == "local-sessA"


def test_manual_relaunches_are_separate_rows(tmp_path):
    """Every submit_controller.sh session has the same name; rows are keyed by session id."""
    for me in ("sessA", "sessB"):
        c = ctl(tmp_path, "alice", me=me)
        c.acquire_lease()
        lease = read_json(c.r.lease)
        write_json(c.r.lease, {**lease, "released": True})
        c.job_self("released", ended="2026-11-26T01:00:00Z")
    jobs = controller_jobs(c)
    assert set(jobs) == {"sessA", "sessB"} and all(j["status"] == "released" for j in jobs.values())


def test_successor_keeps_its_submitted_name(tmp_path):
    c = ctl(tmp_path, "alice", me="succ1")
    from trackmanager.store import append_jsonl
    append_jsonl(c.r.jobs, {"ts": "2026-11-26T00:00:00Z", "kind": "controller", "eb": "-",
                            "name": "tmrun-ctrl-7", "job_id": "succ1", "status": "submitted"})
    c.acquire_lease()
    j = controller_jobs(c)["succ1"]
    assert j["name"] == "tmrun-ctrl-7" and j["status"] == "Running" and j["submitted"] == "2026-11-26T00:00:00Z"


def test_dead_predecessor_is_marked_lost_with_wall_time(tmp_path):
    c = ctl(tmp_path, "alice", me="new1")
    from trackmanager.store import append_jsonl
    append_jsonl(c.r.jobs, {"ts": "2026-11-26T00:00:00Z", "kind": "controller", "eb": "-", "name": "tm-ctrl-run",
                            "job_id": "old1", "status": "Running", "started": "2026-11-26T00:00:00Z"})
    write_json(c.r.lease, {"holder": "old1", "owner": "alice", "released": False,
                           "heartbeat": "2026-11-26T02:00:00Z"})  # stale: long before now
    c.acquire_lease()
    old = controller_jobs(c)["old1"]
    assert old["status"] == "lost" and old["ended"] == "2026-11-26T02:00:00Z" and old["wall_h"] == 2.0
    assert "new1" in old["detail"]


def test_released_predecessor_is_not_marked_lost(tmp_path):
    c = ctl(tmp_path, "alice", me="new1")
    write_json(c.r.lease, {"holder": "old1", "owner": "alice", "released": True, "heartbeat": "2026-11-26T02:00:00Z"})
    c.acquire_lease()
    assert "old1" not in controller_jobs(c)
