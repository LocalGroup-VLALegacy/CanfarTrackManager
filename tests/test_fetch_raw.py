"""M6: NRAO ingest under the controller, on the fake backend. An archive EB stops at AWAITING_DATA;
the operator marks it requested and pastes the link; fetch_raw downloads it from a local stand-in
for NRAO (tests/fake_nrao.py), and staging's checks pass it on to CALIBRATING.

These are driver tests: tests/test_zz_edge_coverage.py reads their events.jsonl."""
import json
import os
import shutil
import time

import pytest
import yaml

from fake_nrao import FakeNrao
from helpers import FIXTURES, make_archive_project, make_fake_sdm
from test_fake_backend import controller
from test_stages import decide, events
from trackmanager import links, sdm as sdmlib
from trackmanager.backend import FakeBackend
from trackmanager.store import read_json, read_jsonl, write_json

pytestmark = pytest.mark.skipif(shutil.which("wget") is None, reason="needs wget")

EB = "99A-001.sb1001.eb2001.60000.10000000000"
TOKEN = "req55501234"
SCANS = [(1, "TESTA_1", ["OBSERVE_TARGET"]), (2, "3C48", ["CALIBRATE_FLUX"]), (3, "J0000+0000", ["CALIBRATE_PHASE"])]
ENV = {"TM_TEST_HTTP_LINKS": "1"}


@pytest.fixture(autouse=True)
def http_links(monkeypatch):
    monkeypatch.setenv("TM_TEST_HTTP_LINKS", "1")


def project(tmp_path, bdf_bytes=200_000, fetch=None, **over):
    """One archive EB (nrao_link) and the folder the fake NRAO serves it from."""
    srv = tmp_path / "nrao"
    sdm = make_fake_sdm(srv / "anonymous" / TOKEN, name=EB, bdf_bytes=bdf_bytes, scans=SCANS)
    cal = sdmlib.byte_size(sdm) / 40e9           # TAP says 40 GB: make the estimate equal this SDM
    (tmp_path / "ebs.csv").write_text(f"eb\n{EB}\n")
    cfg, root = make_archive_project(
        tmp_path, "tap_synthetic.csv", ["99A-001"],
        archive={"size_calibration": cal, "include_ebs": [EB]},     # tiny SDM: not a skip candidate
        inputs={"source": "nrao_link", "eb_list": f"file:{tmp_path / 'ebs.csv'}",
                "fetch": {"link_hosts": ["127.0.0.1"], "progress_s": 0.3, **(fetch or {})}},
        pipeline={"source_configs": str(FIXTURES / "pipeline_cfg")}, **over)
    return cfg, root, srv


def state(root):
    return read_json(root / "state" / f"{EB}.json")


def run(cfg, root, cycles, **kw):
    p = controller(cfg, root, "--max-cycles", str(cycles), env=ENV, **kw)
    if kw.get("wait", True):
        assert p.returncode == 0, p.output
    return p


def to_awaiting_data(cfg, root):
    run(cfg, root, 2)
    assert (state(root)["stage"], state(root)["request_state"]) == ("AWAITING_DATA", "needs_request")


def outside_secrets(root):
    text = []
    for p in root.rglob("*"):
        rel = p.relative_to(root).parts
        if p.is_file() and rel[0] != "secrets" and rel[:2] != ("inbox", "links") and rel[0] != "fake_backend":
            text.append(p.read_text(errors="replace"))
    return "\n".join(text)


def test_request_link_download_verify(tmp_path):
    cfg, root, srv = project(tmp_path, max_workers=0)        # stop at CALIBRATING/queued
    to_awaiting_data(cfg, root)
    decide(root, EB, "requested")
    run(cfg, root, 1)
    st = state(root)
    assert st["request_state"] == "requested" and st["requested_at"]
    with FakeNrao(srv) as nrao:
        url = nrao.url(f"anonymous/{TOKEN}/{EB}/")
        links.write_link(root, EB, url, hosts=["127.0.0.1"])
        run(cfg, root, 8)
    st = state(root)
    assert (st["stage"], st["activity"]) == ("CALIBRATING", "queued"), st["detail"]
    assert st["sdm"] == EB and 0.99 < st["size_ratio"] < 1.01 and st["link"]["host"] == "127.0.0.1"
    man = read_json(root / "tracks" / EB / "stage" / "manifest.json")
    assert man["ok"] and man["mode"] == "download" and man["source"] == "nrao_link"
    assert (root / "tracks" / EB / "raw" / EB / "ASDM.xml").is_file()
    assert not (root / "tracks" / EB / "raw" / ".partial").exists()
    assert not root.joinpath("secrets", "links", f"{EB}.json").exists()   # used up: dropped
    att = read_json(root / "tracks" / EB / "stage" / "attempt_1.json")
    assert att["source"] == "nrao_link" and "INPUT_PATH" not in att["request"]["env"]
    text = outside_secrets(root)
    assert TOKEN not in text and url not in text
    path = [(e["from"], e["to"]) for e in events(root) if e["eb"] == EB and e["from"] != e["to"]]
    assert ("AWAITING_DATA", "STAGING") in path and ("STAGING", "CALIBRATING") in path
    job = read_json(root / "jobs" / "summary.json")[f"{EB}#stage-a1"]
    assert job["kind"] == "stage" and job["outcome"] == "verified"


def test_killed_download_is_resumed_automatically(tmp_path):
    cfg, root, srv = project(tmp_path, bdf_bytes=600_000, max_workers=0)   # 3 BDFs, ~1.8 MB
    to_awaiting_data(cfg, root)
    with FakeNrao(srv, rate=150_000) as nrao:                              # ~12 s at full length
        links.write_link(root, EB, nrao.url(f"anonymous/{TOKEN}/{EB}/"), hosts=["127.0.0.1"])
        p = run(cfg, root, 40, wait=False)
        fake, killed = FakeBackend(root), None
        deadline = time.time() + 60
        while time.time() < deadline and not killed:
            prog = read_json(root / "tracks" / EB / "stage" / "logs" / "attempt_1" / "progress.json") or {}
            if (prog.get("bytes") or 0) > 300_000:
                [sid] = [r["id"] for r in fake.fetch() if r["name"].endswith("-stage-a1") and r["status"] == "Running"]
                killed = fake.destroy(sid)                                   # canfar delete
            time.sleep(0.2)
        assert killed
        nrao.rate = None
        out, _ = p.communicate(timeout=120)
    st = state(root)
    assert (st["stage"], st["activity"]) == ("CALIBRATING", "queued"), out[-2000:]
    assert st["stage_attempt"] == 2
    p2 = read_json(root / "tracks" / EB / "stage" / "logs" / "attempt_2" / "progress.json")
    assert p2["start_bytes"] > 300_000                                       # it went on from the partial
    assert any("resuming from" in e["reason"] for e in events(root) if e["eb"] == EB)
    assert not any(e["to"] == "AWAITING_DECISION" for e in events(root) if e["eb"] == EB)


def test_expired_link_goes_to_the_operator_and_a_new_link_resumes(tmp_path):
    cfg, root, srv = project(tmp_path, max_workers=0)
    to_awaiting_data(cfg, root)
    with FakeNrao(srv, status=404) as nrao:
        links.write_link(root, EB, nrao.url(f"anonymous/{TOKEN}/{EB}/"), hosts=["127.0.0.1"])
        run(cfg, root, 6)
        st = state(root)
        assert (st["stage"], st["reason"], st["failed_from"]) == ("AWAITING_DECISION", "failed", "STAGING")
        assert "link refused (HTTP 404" in st["detail"]
        nrao.status = None
        links.write_link(root, EB, nrao.url(f"anonymous/{TOKEN}/{EB}/") + "?again", hosts=["127.0.0.1"])
        run(cfg, root, 8)
    st = state(root)
    assert (st["stage"], st["activity"]) == ("CALIBRATING", "queued"), st["detail"]
    assert any("download link replaced" in e["reason"] for e in events(root) if e["eb"] == EB)


def test_a_download_that_makes_no_progress_goes_to_the_operator(tmp_path):
    cfg, root, srv = project(tmp_path, max_workers=0, auto_retry=1)
    to_awaiting_data(cfg, root)
    with FakeNrao(srv) as nrao:
        url = nrao.url(f"anonymous/{TOKEN}/{EB}/")
    links.write_link(root, EB, url, hosts=["127.0.0.1"])     # nothing listens: every attempt adds 0 bytes
    run(cfg, root, 12)
    st = state(root)
    assert (st["stage"], st["failed_from"]) == ("AWAITING_DECISION", "STAGING") and st["stage_attempt"] == 2
    decide(root, EB, "skip")
    run(cfg, root, 1)
    assert state(root)["stage"] == "SKIPPED"


def test_skip_while_waiting_for_data(tmp_path):
    cfg, root, _ = project(tmp_path)
    to_awaiting_data(cfg, root)
    decide(root, EB, "skip")
    run(cfg, root, 1)
    assert state(root)["stage"] == "SKIPPED"


def test_reopen_of_a_done_nrao_track_requests_the_data_again(tmp_path):
    """DONE -> AWAITING_DATA: raw data is deleted at DONE, so a reopened nrao_link track needs a new
    request and a new link; the old manifest is kept aside and the old link dropped."""
    cfg, root, srv = project(tmp_path)                      # review off: the placeholder run goes to DONE
    to_awaiting_data(cfg, root)
    st = state(root)                                        # placeholder calibration: 1 s, not 60
    write_json(root / "state" / f"{EB}.json", {**st, "spec": {**st["spec"], "sleep_s": 1}})
    with FakeNrao(srv) as nrao:
        links.write_link(root, EB, nrao.url(f"anonymous/{TOKEN}/{EB}/"), hosts=["127.0.0.1"])
        run(cfg, root, 20)
        st = state(root)
        assert st["stage"] == "DONE", st["detail"]
        assert not (root / "tracks" / EB / "raw").exists() or not any((root / "tracks" / EB / "raw").iterdir())
        decide(root, EB, "reopen", "--notes", "completed by mistake")
        run(cfg, root, 1)
        st = state(root)
        assert (st["stage"], st["request_state"], st["iteration"]) == ("AWAITING_DATA", "needs_request", 2)
        assert "link" not in st and st["reopened"][-1]["link_before"]["host"] == "127.0.0.1"
        assert not (root / "tracks" / EB / "stage" / "manifest.json").exists()
        assert st["reopened"][-1]["manifest_before"]
        links.write_link(root, EB, nrao.url(f"anonymous/{TOKEN}/{EB}/") + "?2", hosts=["127.0.0.1"])
        run(cfg, root, 20)
    st = state(root)
    assert st["stage"] == "DONE" and st["iteration"] == 2 and st["stage_attempt"] == 2, st["detail"]
    path = [(e["from"], e["to"]) for e in events(root) if e["eb"] == EB and e["from"] != e["to"]]
    assert ("DONE", "AWAITING_DATA") in path and path.count(("AWAITING_DATA", "STAGING")) == 2
