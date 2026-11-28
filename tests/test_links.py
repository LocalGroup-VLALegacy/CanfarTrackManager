"""M6: pasted NRAO download links (trackmanager/links.py). The link is a secret: it is kept only in
inbox/links/ (until applied) and secrets/links/, never in state, events or the inbox archive."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import config as projconfig  # noqa: E402
from trackmanager import links, states as S  # noqa: E402
from trackmanager.controller import Controller  # noqa: E402
from trackmanager.store import read_json, write_json  # noqa: E402

from helpers import make_project  # noqa: E402

URL = "https://dl-dsoc.nrao.edu/anonymous/123456789/20A-346.sb1.eb2.59000.1/"
HOLDS = {}   # what the (faked) link holds: SDM name -> path under the link, or a LinkError to raise


@pytest.fixture(autouse=True)
def fake_contents(monkeypatch):
    """links.apply reads what a link holds from NRAO; here the link holds HOLDS (default: eb1)."""
    HOLDS.clear()
    HOLDS["eb1"] = ""

    def contents(url, timeout=30):
        if isinstance(HOLDS.get("error"), Exception):
            raise HOLDS["error"]
        return {"sdms": dict(HOLDS), "sums": False, "source": "listing"}
    monkeypatch.setattr(links.nrao_bundle, "contents", contents)


@pytest.fixture
def ctl(tmp_path):
    path, root = make_project(tmp_path, [], review=True)
    root.mkdir()
    return Controller(projconfig.load(path, check_paths=False), root, backend=None, me="t-local1",
                      config_path=path)


def put(ctl, eb, **st):
    write_json(ctl.r.state(eb), {"eb": eb, "attempt": 0, "hold": False, "iteration": 1, **st})


def everything_but_secrets(root: Path) -> str:
    out = []
    for p in root.rglob("*"):
        if p.is_file() and "secrets" not in p.parts and "links" not in p.relative_to(root).parts[:2]:
            out.append(p.read_text(errors="replace"))
    return "\n".join(out)


@pytest.mark.parametrize("url,ok", [
    (URL, True),
    ("https://data.nrao.edu/x/y", True),
    ("http://dl-dsoc.nrao.edu/x/", False),            # not https
    ("https://evil.example/x/", False),               # not an NRAO host
    ("https://nrao.edu.evil.example/x/", False),      # suffix trick
    ("https://dl-dsoc.nrao.edu/", False),             # no path
    ("https://u:p@dl-dsoc.nrao.edu/x/", False),       # credentials
    ("https://dl-dsoc.nrao.edu/x y/", False),         # whitespace
    ("https://dl-dsoc.nrao.edu/x';rm -rf ~'/", False),  # quotes
    ("", False),
])
def test_check_url(url, ok):
    assert (links.check_url(url) is None) == ok


def test_write_link_mode_and_validation(ctl):
    p = links.write_link(ctl.r, "eb1", URL + "\n")
    assert stat.S_IMODE(p.stat().st_mode) & 0o077 in (0o040, 0o000)  # group read at most, never other
    assert read_json(p)["url"] == URL
    assert links.write_link(ctl.r, "eb1", URL) != p   # never overwrites
    with pytest.raises(ValueError):
        links.write_link(ctl.r, "eb1", "https://evil.example/x/")
    with pytest.raises(ValueError):
        links.write_link(ctl.r, "../x", URL)


def test_link_at_awaiting_data_starts_staging_and_stays_secret(ctl):
    put(ctl, "eb1", stage=S.AWAITING_DATA, request_state="requested", requested_at="2026-11-26T00:00:00Z")
    p = links.write_link(ctl.r, "eb1", URL)
    links.apply(ctl)
    st = read_json(ctl.r.state("eb1"))
    assert (st["stage"], st["activity"]) == (S.STAGING, S.QUEUED)
    assert st["link"]["host"] == "dl-dsoc.nrao.edu" and len(st["link"]["sha12"]) == 12
    assert st["link"]["first_attempt"] == 1 and st["link"]["rel"] == "" and "bundle" not in st["link"]
    assert links.read_secret(ctl.r, "eb1") == URL
    sec = ctl.r.secret_link("eb1")
    assert stat.S_IMODE(sec.stat().st_mode) == 0o600 and stat.S_IMODE(sec.parent.stat().st_mode) == 0o700
    assert not p.exists()
    arch = read_json(ctl.r.inbox_archive / f"link-{p.name}")
    assert arch["result"] == "applied to 1 EB(s): eb1" and "url" not in arch and arch["sha12"] == st["link"]["sha12"]
    assert URL not in everything_but_secrets(ctl.r.path) and "123456789" not in everything_but_secrets(ctl.r.path)


def test_new_link_after_a_failed_download_retries(ctl):
    put(ctl, "eb1", stage=S.AWAITING_DECISION, reason="failed", failed_from=S.STAGING, failed_activity=S.RUNNING,
        failure_class="failed", stage_attempt=2, link={"host": "dl-dsoc.nrao.edu", "sha12": "old"})
    links.write_link(ctl.r, "eb1", URL)
    links.apply(ctl)
    st = read_json(ctl.r.state("eb1"))
    assert (st["stage"], st["activity"]) == (S.STAGING, S.QUEUED) and "reason" not in st
    assert st["link"]["sha12"] != "old" and st["link"]["first_attempt"] == 3


@pytest.mark.parametrize("st", [
    {"stage": S.CALIBRATING, "activity": S.QUEUED},
    {"stage": S.DONE},
    {"stage": S.AWAITING_DECISION, "reason": "failed", "failed_from": S.CALIBRATING},
    {"stage": S.AWAITING_DECISION, "reason": "failed", "failed_from": S.STAGING},  # a local stage, no link
])
def test_link_ignored_elsewhere(ctl, st):
    put(ctl, "eb1", **st)
    p = links.write_link(ctl.r, "eb1", URL)
    links.apply(ctl)
    assert read_json(ctl.r.state("eb1"))["stage"] == st["stage"]
    assert read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"].startswith("ignored")
    assert not ctl.r.secret_link("eb1").exists()


def test_bad_or_unknown_links_are_ignored(ctl):
    p = links.write_link(ctl.r, "nosuch", URL)
    links.apply(ctl)
    assert read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"] == "ignored: unknown track"
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    ctl.r.inbox_links.mkdir(parents=True, exist_ok=True)
    (ctl.r.inbox_links / "eb1.hand.json").write_text(json.dumps({"eb": "eb1", "url": "https://evil.example/a/"}))
    links.apply(ctl)
    assert "not one of" in read_json(ctl.r.inbox_archive / "link-eb1.hand.json")["result"]
    assert read_json(ctl.r.state("eb1"))["stage"] == S.AWAITING_DATA


def test_cli_reads_the_link_from_stdin(ctl):
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    repo = Path(__file__).resolve().parent.parent
    p = subprocess.run([sys.executable, "-m", "trackmanager.link", "--root", str(ctl.r.path), "--eb", "eb1"],
                       input=URL + "\n", text=True, capture_output=True, cwd=repo)
    assert p.returncode == 0, p.stderr
    assert URL not in p.stdout + p.stderr
    [f] = list(ctl.r.inbox_links.glob("eb1.*.json"))
    assert read_json(f)["url"] == URL
    bad = subprocess.run([sys.executable, "-m", "trackmanager.link", "--root", str(ctl.r.path), "--eb", "eb1"],
                         input="http://x/\n", text=True, capture_output=True, cwd=repo)
    assert bad.returncode == 2


def test_one_link_for_several_ebs_starts_every_waiting_track(ctl):
    """One NRAO request for several EBs: one link, pasted once (no EB named), starts each waiting
    track with its own copy of the link and the path of its SDM in it."""
    HOLDS.clear()
    HOLDS.update({"eb1": "P/observation.1/eb1/", "eb2": "P/observation.2/eb2/", "eb3": "P/observation.3/eb3/",
                  "other": "P/observation.4/other/"})
    put(ctl, "eb1", stage=S.AWAITING_DATA, request_state="requested")
    put(ctl, "eb2", stage=S.AWAITING_DECISION, reason="failed", failed_from=S.STAGING, failed_activity=S.RUNNING,
        failure_class="failed", stage_attempt=1, link={"host": "dl-dsoc.nrao.edu", "sha12": "old"})
    put(ctl, "eb3", stage=S.DONE)
    put(ctl, "eb4", stage=S.AWAITING_DATA)              # not in the link: keeps waiting
    p = links.write_link(ctl.r, None, URL)
    assert p.name.startswith("link.")
    links.apply(ctl)
    for eb, rel in (("eb1", "P/observation.1/eb1/"), ("eb2", "P/observation.2/eb2/")):
        st = read_json(ctl.r.state(eb))
        assert (st["stage"], st["activity"]) == (S.STAGING, S.QUEUED)
        assert st["link"]["rel"] == rel and st["link"]["bundle"] == {"ebs": 4, "pasted_for": None}
        assert read_json(ctl.r.secret_link(eb)) | {} and links.read_secret(ctl.r, eb) == URL
        assert read_json(ctl.r.secret_link(eb))["rel"] == rel
    assert read_json(ctl.r.state("eb3"))["stage"] == S.DONE and not ctl.r.secret_link("eb3").exists()
    assert read_json(ctl.r.state("eb4"))["stage"] == S.AWAITING_DATA
    res = read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"]
    assert res == "applied to 2 EB(s): eb1, eb2; also in the link: eb3 (DONE); other (not a track here)"
    reasons = [e["reason"] for e in (json.loads(x) for x in ctl.r.events.read_text().splitlines())]
    assert sum("one link for 4 EBs" in r for r in reasons) == 2
    assert URL not in everything_but_secrets(ctl.r.path)


def test_a_link_pasted_for_one_eb_starts_the_others_in_it_too(ctl):
    HOLDS.clear()
    HOLDS.update({"eb1": "P/o1/eb1/", "eb2": "P/o2/eb2/"})
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    put(ctl, "eb2", stage=S.AWAITING_DATA)
    links.write_link(ctl.r, "eb2", URL)
    links.apply(ctl)
    assert {read_json(ctl.r.state(eb))["stage"] for eb in ("eb1", "eb2")} == {S.STAGING}
    assert read_json(ctl.r.state("eb1"))["link"]["bundle"]["pasted_for"] == "eb2"


def test_a_link_without_the_named_eb_is_refused(ctl):
    HOLDS.clear()
    HOLDS.update({"eb2": "P/o2/eb2/", "eb3": "P/o3/eb3/"})
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    put(ctl, "eb2", stage=S.AWAITING_DATA)
    p = links.write_link(ctl.r, "eb1", URL)
    links.apply(ctl)
    assert read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"] == "ignored: the link holds eb2, eb3, not eb1"
    assert {read_json(ctl.r.state(eb))["stage"] for eb in ("eb1", "eb2")} == {S.AWAITING_DATA}
    assert "not this EB's SDM" in ctl.r.events.read_text()


def test_a_refused_link_is_dropped_and_the_track_told(ctl):
    HOLDS["error"] = links.nrao_bundle.LinkError(404, "HTTP 404 not found")
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    p = links.write_link(ctl.r, "eb1", URL)
    links.apply(ctl)
    assert not p.exists() and read_json(ctl.r.state("eb1"))["stage"] == S.AWAITING_DATA
    assert "link refused (HTTP 404" in read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"]
    assert "request the data again" in ctl.r.events.read_text()


def test_an_unanswered_link_is_kept_and_tried_again(ctl):
    HOLDS["error"] = links.nrao_bundle.LinkError(None, "no answer from the server (timed out)")
    put(ctl, "eb1", stage=S.AWAITING_DATA)
    p = links.write_link(ctl.r, "eb1", URL)
    for _ in range(links.RESOLVE_TRIES - 1):
        links.apply(ctl)
        assert p.exists()
    HOLDS.pop("error")
    links.apply(ctl)                                  # the server answers again
    assert not p.exists() and read_json(ctl.r.state("eb1"))["stage"] == S.STAGING
    HOLDS["error"] = links.nrao_bundle.LinkError(None, "no answer from the server (timed out)")
    put(ctl, "eb2", stage=S.AWAITING_DATA)
    p = links.write_link(ctl.r, "eb2", URL)
    for _ in range(links.RESOLVE_TRIES):
        links.apply(ctl)
    assert not p.exists() and "could not read the link" in read_json(ctl.r.inbox_archive / f"link-{p.name}")["result"]


def test_cli_without_an_eb(ctl):
    repo = Path(__file__).resolve().parent.parent
    p = subprocess.run([sys.executable, "-m", "trackmanager.link", "--root", str(ctl.r.path)],
                       input=URL + "\n", text=True, capture_output=True, cwd=repo)
    assert p.returncode == 0, p.stderr
    [f] = list(ctl.r.inbox_links.glob("link.*.json"))
    assert read_json(f)["eb"] is None and read_json(f)["url"] == URL
