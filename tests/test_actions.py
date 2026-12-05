"""M5: the actions the dashboard offers (states.actions_for) are exactly what the controller's inbox
applies, so an operator is never offered a button whose decision is then ignored."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import config as projconfig  # noqa: E402
from trackmanager import inbox, states as S  # noqa: E402
from trackmanager.controller import Controller  # noqa: E402
from trackmanager.store import read_json, read_jsonl, write_json  # noqa: E402

from helpers import make_project  # noqa: E402

FAILED = {"reason": "failed", "failed_from": S.CALIBRATING, "failed_activity": S.RUNNING, "failure_class": "failed"}
TRACK_STATES = {
    "discovered": {"stage": S.DISCOVERED},
    "awaiting_data": {"stage": S.AWAITING_DATA, "request_state": "needs_request"},
    "awaiting_data_requested": {"stage": S.AWAITING_DATA, "request_state": "requested",
                                "requested_at": "2026-11-20T00:00:00Z"},
    "staging_queued": {"stage": S.STAGING, "activity": S.QUEUED},
    "staging_running": {"stage": S.STAGING, "activity": S.RUNNING},
    "cal_queued": {"stage": S.CALIBRATING, "activity": S.QUEUED},
    "cal_running": {"stage": S.CALIBRATING, "activity": S.RUNNING},
    "cal_publishing": {"stage": S.CALIBRATING, "activity": S.PUBLISHING},
    "review": {"stage": S.AWAITING_REVIEW},
    "review_held": {"stage": S.AWAITING_REVIEW, "hold": True, "hold_reason": "manual_review"},
    "promoting": {"stage": S.PROMOTING},
    "done": {"stage": S.DONE, "completed_at": "2026-11-24T00:00:00Z", "completed_iteration": 1},
    "decision_failed": {"stage": S.AWAITING_DECISION, **FAILED},
    "decision_preflight": {"stage": S.AWAITING_DECISION, "reason": "preflight_failed", "failed_from": S.DISCOVERED},
    "decision_skip_candidate": {"stage": S.AWAITING_DECISION, "reason": "skip_candidate"},
    "decision_held": {"stage": S.AWAITING_DECISION, "hold": True, **FAILED},
    "needs_manual": {"stage": S.NEEDS_MANUAL},
    "skipped": {"stage": S.SKIPPED},
}
# hold/release are accepted by the inbox in any stage; the dashboard offers only the useful one
NOT_REQUIRED_OFFERED = {"hold", "release"}


@pytest.fixture
def ctl(tmp_path):
    path, root = make_project(tmp_path, [], review=True)
    root.mkdir()
    return Controller(projconfig.load(path, check_paths=False), root, backend=None, me="t-local1",
                      config_path=path)


def apply_one(ctl, name, action):
    st = {"eb": name, "iteration": 1, "attempt": 1, "hold": False, **TRACK_STATES[name]}
    write_json(ctl.r.state(name), st)
    path = inbox.write_decision(ctl.r, name, action, notes="test")
    inbox.apply(ctl)
    return read_json(ctl.r.inbox_archive / path.name)["result"]


@pytest.mark.parametrize("name", sorted(TRACK_STATES))
def test_offered_actions_are_applied_and_others_ignored(ctl, name):
    offered = S.actions_for({"eb": name, **TRACK_STATES[name]})
    for action in S.ACTIONS:
        for f in ctl.r.state(name).parent.glob(f"{name}.json"):
            f.unlink()  # each action starts from the same state
        result = apply_one(ctl, name, action)
        if action in offered:
            assert result == "applied", (name, action, result)
        elif action not in NOT_REQUIRED_OFFERED:
            assert result != "applied", (name, action, result)


def test_verdicts_can_be_left_out():
    assert "pass" in S.actions_for({"stage": S.AWAITING_REVIEW})
    assert S.actions_for({"stage": S.AWAITING_REVIEW}, verdicts=False) == ["hold"]


def test_write_decision_never_overwrites_and_validates(ctl):
    a = inbox.write_decision(ctl.r, "eb1", "hold")
    b = inbox.write_decision(ctl.r, "eb1", "hold")
    assert a != b and a.exists() and b.exists()
    with pytest.raises(ValueError):
        inbox.write_decision(ctl.r, "../x", "hold")
    with pytest.raises(ValueError):
        inbox.write_decision(ctl.r, "eb1", "explode")
    with pytest.raises(ValueError):
        inbox.write_decision(ctl.r, "eb1", "hold", inputs={"manual_flagging.txt": "x"})
    with pytest.raises(ValueError, match="ea07 both avoided and kept"):
        inbox.write_decision(ctl.r, "eb1", "restart", inputs={"refant_ignore.txt": "ea26,ea07\n",
                                                              "refant_keep.txt": "ea07,ea05\n"})


def test_decide_refant_keep(ctl, capsys):
    from trackmanager import decide
    root = str(ctl.r.path)
    for action, extra, msg in (("restart", ["--refant-keep", "ea7"], "must look like"),
                               ("restart", ["--refant-keep", "ea07", "--refant-ignore", "ea07"], "both avoided and kept"),
                               ("hold", ["--refant-keep", "ea07"], "go with --action restart")):
        with pytest.raises(SystemExit):
            decide.main(["--root", root, "--eb", "eb1", "--action", action, *extra])
        assert msg in capsys.readouterr().err
    decide.main(["--root", root, "--eb", "eb1", "--action", "restart", "--refant-keep", "ea07,ea05"])
    sent = [read_json(p) for p in ctl.r.inbox.glob("*.json")]
    assert [d["inputs"] for d in sent] == [{"refant_keep.txt": "ea07,ea05\n"}]


def test_actor_is_the_file_owner_when_another_account_wrote_it(ctl, monkeypatch):
    write_json(ctl.r.state("eb1"), {"eb": "eb1", "stage": S.CALIBRATING, "activity": S.QUEUED, "attempt": 0,
                                    "hold": False, "iteration": 1})
    path = inbox.write_decision(ctl.r, "eb1", "hold", by="someone-else")
    me = inbox.file_owner(path)
    ctl.owner = "the-controller-account"  # as if the controller ran under another account than the writer
    inbox.apply(ctl)
    arch = read_json(ctl.r.inbox_archive / path.name)
    assert arch["by"] == me and arch["by_claimed"] == "someone-else" and arch["by_owner"] == me
    assert read_json(ctl.r.state("eb1"))["hold"] is True


def test_actor_kept_when_the_controller_account_wrote_it(ctl):
    """The Sheets bridge and the owner's CLI write as the controller's account: `by` is kept."""
    write_json(ctl.r.state("eb1"), {"eb": "eb1", "stage": S.CALIBRATING, "activity": S.QUEUED, "attempt": 0,
                                    "hold": False, "iteration": 1})
    path = inbox.write_decision(ctl.r, "eb1", "hold", by="reviewer name")
    ctl.owner = inbox.file_owner(path)
    inbox.apply(ctl)
    arch = read_json(ctl.r.inbox_archive / path.name)
    assert arch["by"] == "reviewer name" and "by_claimed" not in arch
