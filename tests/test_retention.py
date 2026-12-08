"""Retention of failed and abandoned attempts (retention.py): the latest failure keeps its work/ with
a diag/ bundle in its logs, the next attempt deletes it, skip / needs_manual / purge free the track's
work dirs, and the per-cycle sweep removes *.stale.* dirs of settled tracks."""
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import config as projconfig  # noqa: E402
from trackmanager import inbox, retention, states as S  # noqa: E402
from trackmanager.controller import Controller  # noqa: E402
from trackmanager.store import read_json, read_jsonl, write_json  # noqa: E402

from helpers import make_project  # noqa: E402
from test_fake_backend import controller, setup, stages  # noqa: E402


def events(root, to):
    return [e for e in read_jsonl(root / "events.jsonl") if e.get("to") == to]


def decide_and_run(cfg, root, eb, action, **kw):
    path = inbox.write_decision(root, eb, action, notes="test", **kw)
    controller(cfg, root)
    return read_json(root / "inbox" / "archive" / path.name)["result"]


def test_latest_failure_kept_then_dropped_by_the_next_attempt(tmp_path):
    cfg, root = setup(tmp_path, [{"eb": "flaky", "mode": "fail_first", "sleep_s": 1},
                                 {"eb": "bad", "mode": "fail", "sleep_s": 1}])
    controller(cfg, root)
    assert stages(root) == {"flaky": "DONE", "bad": "AWAITING_DECISION"}
    for eb in ("flaky", "bad"):
        diag = root / "tracks" / eb / "iter_1" / "logs" / "attempt_1" / "diag"
        assert (diag / "casa-a1.log").exists() and (diag / "pipeline-x.context").exists()
        with tarfile.open(diag / "weblog_partial.tgz") as tar:
            assert "pipeline-x/html/index.html" in tar.getnames()
    # flaky: attempt 2 deleted attempt 1's work/, then verified and trimmed its own
    idir = root / "tracks" / "flaky" / "iter_1"
    assert not list(idir.glob("work*"))
    assert sorted(e["eb"] for e in events(root, "failed_work_deleted")) == ["bad", "flaky"]
    # bad: only the latest failure's work/ is left, nothing set aside, raw/ untouched
    idir = root / "tracks" / "bad" / "iter_1"
    assert [p.name for p in idir.glob("work*")] == ["work"]
    assert (idir / "work" / "casa-a2.log").exists() and not (idir / "work" / "casa-a1.log").exists()
    assert (idir / "logs" / "attempt_2" / "diag" / "casa-a2.log").exists()
    assert (root / "tracks" / "bad" / "raw" / "sdm.txt").exists()


def test_needs_manual_purges_work_and_keeps_raw(tmp_path):
    cfg, root = setup(tmp_path, [{"eb": "bad", "mode": "fail", "sleep_s": 1}], auto_retry=0)
    controller(cfg, root)
    assert decide_and_run(cfg, root, "bad", "needs_manual") == "applied"
    st = read_json(root / "state" / "bad.json")
    assert st["stage"] == "NEEDS_MANUAL" and st["work_purged"]
    track = root / "tracks" / "bad"
    assert not list((track / "iter_1").glob("work*"))
    assert (track / "raw" / "sdm.txt").exists()          # work/ linked to raw/: the link went, not the data
    assert (track / "iter_1" / "logs" / "attempt_1" / "diag" / "casa-a1.log").exists()
    assert events(root, "purged")[0]["freed_bytes"] > 0


def test_skip_purges_and_purge_raw_only_when_abandoned(tmp_path):
    cfg, root = setup(tmp_path, [{"eb": "bad", "mode": "fail", "sleep_s": 1}], auto_retry=0)
    controller(cfg, root)
    track = root / "tracks" / "bad"
    assert decide_and_run(cfg, root, "bad", "purge", raw=True).startswith("ignored: raw is purged only")
    assert (track / "raw").exists() and (track / "iter_1" / "work").exists()
    assert decide_and_run(cfg, root, "bad", "purge") == "applied"
    assert not (track / "iter_1" / "work").exists() and (track / "raw").exists()
    assert decide_and_run(cfg, root, "bad", "skip") == "applied"
    assert decide_and_run(cfg, root, "bad", "purge", raw=True) == "applied"
    st = read_json(root / "state" / "bad.json")
    assert st["stage"] == "SKIPPED" and st["raw_purged"] and not (track / "raw").exists()


def test_keep_failed_work_false_deletes_at_failure(tmp_path):
    cfg, root = setup(tmp_path, [{"eb": "bad", "mode": "fail", "sleep_s": 1}], auto_retry=0,
                      retention={"keep_failed_work": False})
    controller(cfg, root)
    idir = root / "tracks" / "bad" / "iter_1"
    assert not list(idir.glob("work*"))
    assert (idir / "logs" / "attempt_1" / "diag" / "weblog_partial.tgz").exists()


@pytest.fixture
def ctl(tmp_path):
    path, root = make_project(tmp_path, [])
    root.mkdir()
    c = Controller(projconfig.load(path, check_paths=False), root, backend=None, me="t-local1", config_path=path)
    c.sessions = []
    return c


def track(ctl, eb, stage, activity=None, **kw):
    st = {"eb": eb, "stage": stage, "activity": activity, "iteration": 1, "attempt": 1, "hold": False, **kw}
    write_json(ctl.r.state(eb), st)
    idir = ctl.r.iter_dir(eb, 1)
    for d in ("work", "work.stale.a2.123", "products.stale.a2.123"):
        (idir / d).mkdir(parents=True)
        (idir / d / "table.f0").write_text("x" * 100)
    raw = ctl.r.raw(eb)
    raw.mkdir(parents=True)
    (raw / "ASDM.xml").write_text("sdm")
    (idir / "work" / "sdm").symlink_to(raw)
    return st, idir


def names(idir):
    return sorted(p.name for p in idir.glob("*.stale.*")) + sorted(p.name for p in idir.glob("work"))


def test_sweep_by_stage(ctl):
    review, ridir = track(ctl, "rev", S.AWAITING_REVIEW)
    running, cidir = track(ctl, "run", S.CALIBRATING, S.RUNNING)
    failed, fidir = track(ctl, "dec", S.AWAITING_DECISION, reason="failed", failed_from=S.CALIBRATING)
    manual, midir = track(ctl, "man", S.NEEDS_MANUAL)
    for st in (review, running, failed, manual):
        retention.sweep(ctl, st)
    assert names(ridir) == ["work"]                       # stale dirs go, a settled track's work/ (if any) stays
    assert names(cidir) == ["products.stale.a2.123", "work.stale.a2.123", "work"]   # never while it runs
    assert names(fidir) == ["work"]                       # the latest failure is kept
    assert names(midir) == []                             # abandoned: work/ goes too
    assert (ctl.r.raw("man") / "ASDM.xml").exists()       # the link inside work/ was not followed
    assert read_json(ctl.r.state("man"))["work_purged"]


def test_nothing_is_deleted_while_a_session_is_live(ctl):
    st, idir = track(ctl, "man", S.NEEDS_MANUAL)
    write_json(ctl.r.attempt("man", 1, 1), {"name": "tm-man-i1-a1"})
    ctl.sessions = [{"id": "s1", "name": "tm-man-i1-a1", "status": "Running"}]
    retention.sweep(ctl, st)
    assert retention.purge(ctl, st).startswith("ignored")
    assert names(idir) == ["products.stale.a2.123", "work.stale.a2.123", "work"]


def test_delete_refuses_paths_outside_the_track(ctl, tmp_path):
    st, _ = track(ctl, "a", S.SKIPPED)
    outside = tmp_path / "precious"
    outside.mkdir()
    assert retention._delete(ctl, "a", [outside, ctl.r.track("a")], "x", "test") == 0
    assert outside.exists() and ctl.r.track("a").exists()
