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
    assert st["link"]["first_attempt"] == 1
    assert links.read_secret(ctl.r, "eb1") == URL
    sec = ctl.r.secret_link("eb1")
    assert stat.S_IMODE(sec.stat().st_mode) == 0o600 and stat.S_IMODE(sec.parent.stat().st_mode) == 0o700
    assert not p.exists()
    arch = read_json(ctl.r.inbox_archive / f"link-{p.name}")
    assert arch["result"] == "applied" and "url" not in arch and arch["sha12"] == st["link"]["sha12"]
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
