"""M5: the panel app and the static status page build from a run root, and the app's actions
reach inbox/decisions/. Skipped where panel is not installed."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager.dashboard import static  # noqa: E402
from trackmanager.dashboard.model import RunView  # noqa: E402
from trackmanager.store import read_json, write_json  # noqa: E402

from test_dashboard_model import EBS, make_root  # noqa: E402


def test_static_page_escapes_and_lists_everything(tmp_path):
    ebs = {**EBS, "x<y": {"stage": "AWAITING_DECISION", "reason": "failed", "detail": "<script>alert(1)</script>"}}
    r = make_root(tmp_path, ebs=ebs)
    hb = read_json(r.heartbeat)
    write_json(r.heartbeat, {**hb, "ts": "2026-01-01T00:00:00Z"})  # static.write uses the real clock
    path = static.write(r)
    text = path.read_text()
    assert path == r.path / "status.html"
    assert "<script>alert" not in text and "&lt;script&gt;" in text
    assert "heartbeat" in text and "request_data" in text and "M31" in text
    assert not list(r.path.glob(".status.html.*"))


def test_controller_cycle_writes_status_page(tmp_path):
    from trackmanager import config as projconfig
    from trackmanager.controller import Controller
    from helpers import make_project
    path, root = make_project(tmp_path, [])
    root.mkdir()
    c = Controller(projconfig.load(path, check_paths=False), root, backend=None, me="t-local1", config_path=path)
    write_json(c.r.summary, {"ebs": {}})
    c.write_status_page()
    assert (root / "status.html").exists()


pn = pytest.importorskip("panel")


def test_app_builds_and_sends_actions(tmp_path):
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, ebs=EBS)
    for eb, st in EBS.items():
        write_json(r.state(eb), {"eb": eb, "attempt": 1, "iteration": 1, **st})
    d = Dashboard(r.path, refresh_s=0)
    assert set(d.tracks.value["eb"]) == set(EBS)
    assert len(d.needs.value) == len(RunView(r).needs_you())
    d.eb_select.value = "fail"
    assert d.action.options == ["retry", "skip", "needs_manual", "hold"]
    d.action.value = "retry"
    d.notes.value = "fixed the cfg"
    d.send()
    sent = read_json(r.inbox / d.written[-1])
    assert sent["action"] == "retry" and sent["eb"] == "fail" and sent["notes"] == "fixed the cfg"
    d.action.value = "skip"           # needs a second press
    d.send()
    assert d.confirm.visible and len(d.written) == 1
    d.send(confirmed=True)
    assert len(d.written) == 2 and read_json(r.inbox / d.written[-1])["action"] == "skip"
    assert len(d.pending.value) == 2


def test_app_restart_carries_flags(tmp_path):
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, ebs=EBS)
    write_json(r.state("many"), {"eb": "many", "attempt": 1, "iteration": 7, **EBS["many"]})
    d = Dashboard(r.path, refresh_s=0)
    d.eb_select.value = "many"
    d.action.value = "restart"
    assert d.flags.visible
    d.flags.value = "mode='manual' antenna='ea10'"
    d.refant.value = "ea26"
    d.send(confirmed=True)
    sent = read_json(r.inbox / d.written[-1])
    assert sent["iteration"] == 7 and sent["inputs"] == {"manual_flagging.txt": "mode='manual' antenna='ea10'\n",
                                                         "refant_ignore.txt": "ea26\n"}


def test_read_only_account_gets_no_actions(tmp_path, monkeypatch):
    from trackmanager.dashboard import app as appmod
    r = make_root(tmp_path, ebs=EBS)
    monkeypatch.setattr(appmod.RunView, "can_write", property(lambda self: False))
    d = appmod.Dashboard(r.path, refresh_s=0)
    assert not d.actions_box.visible and "read-only" in d.title.object


def test_relaunch_only_for_the_controller_account(tmp_path, monkeypatch):
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, hb_age_s=4000, released=True, owner="alice")
    monkeypatch.setenv("skaha_username", "bob")
    d = Dashboard(r.path, refresh_s=0)
    assert not d.relaunch_btn.visible
    assert any("Only **alice**" in str(a.object) for a in d.alarm_box.objects)
    monkeypatch.setenv("skaha_username", "alice")
    d.refresh()
    assert d.relaunch_btn.visible
