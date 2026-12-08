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


@pytest.fixture(autouse=True)
def no_canfar(monkeypatch):
    """The dashboard lists the account's sessions before offering a relaunch: never the real platform here."""
    from trackmanager.dashboard import model
    monkeypatch.setattr(model, "canfar_headless_sessions", lambda: [])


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


def texts(obj) -> str:
    """All pane text inside a panel layout (alarms are rows of an Alert and its (?) icon)."""
    out = [str(getattr(obj, "object", "") or ""), str(getattr(obj, "value", "") or "")]
    for child in getattr(obj, "objects", []) or []:
        out.append(texts(child))
    return "\n".join(out)


def test_app_builds_and_sends_actions(tmp_path):
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, ebs=EBS)
    for eb, st in EBS.items():
        write_json(r.state(eb), {"eb": eb, "attempt": 1, "iteration": 1, **st})
    d = Dashboard(r.path, refresh_s=0)
    assert set(d.tracks.value["eb"]) == set(EBS)
    assert len(d.needs.value) == len(RunView(r).needs_you())
    d.eb_select.value = "fail"
    assert d.action.options == ["retry", "skip", "needs_manual", "purge", "hold"]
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
    assert d.refant_keep.visible
    d.refant_keep.value = "ea07, ea26"
    d.send(confirmed=True)
    assert "both avoided and kept" in d.action_msg.object and not d.written[1:]
    d.refant_keep.value = "ea7"
    d.send(confirmed=True)
    assert "must look like" in d.action_msg.object
    d.refant_keep.value = "ea07, ea05"
    d.send(confirmed=True)
    sent = read_json(r.inbox / d.written[-1])
    assert sent["iteration"] == 7 and sent["inputs"] == {"manual_flagging.txt": "mode='manual' antenna='ea10'\n",
                                                         "refant_ignore.txt": "ea26\n", "refant_keep.txt": "ea07,ea05\n"}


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
    assert "Only **alice**" in texts(d.alarm_box)
    monkeypatch.setenv("skaha_username", "alice")
    d.refresh()
    assert d.relaunch_btn.visible


def test_no_relaunch_while_a_controller_is_submitted(tmp_path, monkeypatch, request):
    """A submitted controller still Pending in the queue leaves no trace in the run root: the dashboard
    lists the account's sessions instead of offering a second one (seen live 2026-11-26)."""
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, hb_age_s=4000, released=True, owner="alice")
    monkeypatch.setenv("skaha_username", "alice")
    sessions = [{"id": "p1", "name": "tm-ctrl-run", "status": "Pending"}]
    d = Dashboard(r.path, refresh_s=0, session_lister=lambda: sessions)
    assert not d.relaunch_btn.visible and "**p1** (Pending)" in texts(d.alarm_box)
    d.relaunch()  # a stale click is refused too, without submitting
    assert "already submitted" in d.relaunch_out.object
    sessions[0]["status"] = "Failed"
    d.refresh()
    assert d.relaunch_btn.visible

    def down():
        raise RuntimeError("platform down")
    d.session_lister = down  # sessions cannot be listed: the button stays, with a caution
    d.refresh()
    assert d.relaunch_btn.visible and "canfar ps" in texts(d.alarm_box)


def test_help_is_built_in(tmp_path):
    from trackmanager.dashboard import help as H
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, ebs=EBS, hb_age_s=5000)
    d = Dashboard(r.path, refresh_s=0)
    tabs = dict(zip(d.tabs._names, d.tabs.objects))
    assert "Help" in tabs and "### Needs-you items" in texts(tabs["Help"])
    if "header_tooltips" in d.jobs.param:  # column help on hover
        assert d.jobs.header_tooltips["failure_class" if "failure_class" in d.jobs.header_tooltips else "outcome"]
        assert set(d.tracks.header_tooltips) == set(d.tracks.value.columns)
    if "description" in d.submit.param:
        assert d.submit.description == H.PARTS["send"]
    d.eb_select.value = "fail"
    d.action.value = "retry"
    assert H.ACTIONS["retry"] in d.action_help.object
    assert not hasattr(d, "job_eb")  # tracks are found by typing under the jobs table's eb header


def test_clicking_a_row_selects_it(tmp_path):
    from types import SimpleNamespace
    from trackmanager.dashboard.app import Dashboard
    r = make_root(tmp_path, ebs=EBS)
    for eb, st in EBS.items():
        write_json(r.state(eb), {"eb": eb, "attempt": 1, "iteration": 1, **st})
    write_json(r.jobs_summary, {"fail#i1a1": {"eb": "fail", "kind": "calibrate", "submitted": "1"},
                                "req#i1a1": {"eb": "req", "kind": "calibrate", "submitted": "2"}})
    d = Dashboard(r.path, refresh_s=0)
    row = list(d.tracks.value["eb"]).index("nm")
    Dashboard._pick(d.tracks, SimpleNamespace(row=row), "eb", d.eb_select)
    assert d.eb_select.value == "nm"
    row = list(d.jobs.value["key"]).index("fail#i1a1")
    Dashboard._pick(d.jobs, SimpleNamespace(row=row), "key", d.log_job)
    assert d.log_job.value == "fail#i1a1"


def fake_link(monkeypatch, sdms=None, error=None):
    """What the pasted link holds, as nrao_bundle.contents would read it from NRAO."""
    from trackmanager import nrao_bundle

    def contents(url, timeout=30):
        if error:
            raise error
        return {"sdms": sdms or {}, "sums": True, "source": "SHA1SUMS"}
    monkeypatch.setattr(nrao_bundle, "contents", contents)


def test_link_box_sends_a_link_and_shows_download_progress(tmp_path, monkeypatch):
    """M6: the link box appears only where the controller takes a link; the field is cleared after
    sending, and a running download's progress shows in the table and the track detail."""
    from trackmanager.dashboard.app import Dashboard
    fake_link(monkeypatch, {"req": "P/o1/req/"})
    url = "https://dl-dsoc.nrao.edu/anonymous/7777777/x/"
    dl = {"stage": "STAGING", "activity": "running", "stage_attempt": 2, "config": "B",
          "link": {"host": "dl-dsoc.nrao.edu", "sha12": "abcdef012345", "by": "alice", "at": "2026-11-27T00:00:00Z"}}
    ebs = {**EBS, "dl": dl}
    r = make_root(tmp_path, ebs=ebs)
    for eb, st in ebs.items():
        write_json(r.state(eb), {"eb": eb, "attempt": 1, "iteration": 1, **st})
    write_json(r.stage_logs("dl", 2) / "progress.json", {"bytes": 4.2e9, "est_bytes": 16.9e9, "start_bytes": 1e9,
                                                         "ts": "2026-11-27T01:00:00Z"})
    d = Dashboard(r.path, refresh_s=0)
    row = d.tracks.value.set_index("eb").loc["dl"]
    assert row["progress"] == "downloading 4.2 / 16.9 GB (25%)"
    d.eb_select.value = "dl"
    assert not d.link_box.visible and "downloading 4.2 / 16.9 GB" in d.track_md.object
    assert "#abcdef012345" in d.track_md.object
    d.eb_select.value = "req"
    assert d.link_box.visible and "archive page" in d.track_md.object
    d.link.value = "http://not-https.example/x/"
    d.send_link()
    assert "Not sent" in d.link_msg.object and d.link.value == "" and not d.written
    d.link.value = url
    d.send_link()
    sent = read_json(r.inbox_links / d.written[-1])
    assert sent["url"] == url and sent["eb"] == "req" and d.link.value == ""
    assert "7777777" not in d.link_msg.object and "`req`: **starts**" in d.link_msg.object
    d.eb_select.value = "fail"                     # a failed calibration takes no link
    assert not d.link_box.visible


def test_one_link_for_several_ebs_from_the_overview(tmp_path, monkeypatch):
    """M6: one NRAO link can hold several EBs. The Overview's box takes it without a track; the
    dashboard reads what the link holds and says which EBs start, and refuses a link that starts none."""
    from trackmanager import nrao_bundle
    from trackmanager.dashboard.app import Dashboard
    url = "https://dl-dsoc.nrao.edu/anonymous/7777777/"
    ebs = {**EBS, "req2": {**EBS["req"]}}
    r = make_root(tmp_path, ebs=ebs)
    for eb, st in ebs.items():
        write_json(r.state(eb), {"eb": eb, "attempt": 1, "iteration": 1, **st})
    d = Dashboard(r.path, refresh_s=0)
    assert d.ov_link_box.visible
    fake_link(monkeypatch, {"req": "P/o1/req/", "req2": "P/o2/req2/", "done": "P/o3/done/"})
    d.ov_link.value = url
    d.ov_send_link_btn.clicks += 1
    sent = read_json(r.inbox_links / d.written[-1])
    assert sent["eb"] is None and sent["url"] == url and d.ov_link.value == ""
    m = d.ov_link_msg.object
    assert "holds 3 EB(s)" in m and "`req`: **starts**" in m and "`req2`: **starts**" in m
    assert "`done`: not used (DONE)" in m and "7777777" not in m
    n = len(d.written)
    fake_link(monkeypatch, {"done": "P/o3/done/"})
    d.ov_link.value = url
    d.send_link(eb=None)
    assert "no EB in this link is waiting for data" in d.ov_link_msg.object and len(d.written) == n
    fake_link(monkeypatch, error=nrao_bundle.LinkError(410, "HTTP 410 gone"))
    d.ov_link.value = url
    d.send_link(eb=None)
    assert "NRAO refused the link (HTTP 410 gone)" in d.ov_link_msg.object and len(d.written) == n
    fake_link(monkeypatch, {"req2": "P/o2/req2/"})        # pasted for a track the link does not hold
    d.eb_select.value = "req"
    d.link.value = url
    d.send_link()
    assert "not `req`" in d.link_msg.object and len(d.written) == n
    fake_link(monkeypatch, error=nrao_bundle.LinkError(None, "no answer from the server (timed out)"))
    d.link.value = url
    d.send_link()                                         # unreadable from here: the controller decides
    assert len(d.written) == n + 1 and "could not be read from here" in d.link_msg.object


def test_refresh_draws_no_new_tooltip_icons(tmp_path):
    """Panel's TooltipIcon puts a DOM element in a synced property when it is drawn. Drawn after the page
    has loaded, that cannot be serialized, and no later click or menu choice reaches Python."""
    from trackmanager.dashboard.app import Dashboard
    if not hasattr(pn.widgets, "TooltipIcon"):
        pytest.skip("this panel has no TooltipIcon")
    r = make_root(tmp_path, ebs=EBS, hb_age_s=5000)  # a stale heartbeat: at least one alarm, with its (?)
    d = Dashboard(r.path, refresh_s=0)
    icons = {id(i) for i in d.layout.select(pn.widgets.TooltipIcon)}
    assert icons and "heartbeat" in texts(d.alarm_box)
    d.refresh()
    assert {id(i) for i in d.layout.select(pn.widgets.TooltipIcon)} <= icons
    assert "(?)" in texts(d.alarm_box)  # the alarms keep their help, as plain HTML


def test_the_refresh_timer_runs_in_the_browser(tmp_path):
    """The periodic refresh is a browser-side Ticker whose ticks reach Python like a click: a kernel-side
    periodic callback (pn.state.add_periodic_callback) stalls the page's widgets in a notebook."""
    from trackmanager.dashboard import app
    r = make_root(tmp_path, ebs=EBS)
    d = app.Dashboard(r.path, refresh_s=60).start_refresh()
    assert isinstance(d._periodic, app.Ticker) and d._periodic in d.layout.objects
    assert d._periodic.period_s == 60
    calls = []
    d.refresh = lambda: calls.append(1)
    d._periodic.ticks += 1
    assert calls == [1]
    assert app.Dashboard(r.path, refresh_s=0).start_refresh()._periodic is None
