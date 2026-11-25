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
