"""trackmanager/fetch_worker.py run directly, the way a session runs it, against a local stand-in
for NRAO's download server (tests/fake_nrao.py)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fake_nrao import FakeNrao, make_bundle
from helpers import REPO, make_fake_sdm

pytestmark = pytest.mark.skipif(shutil.which("wget") is None, reason="needs wget")
WORKER = REPO / "trackmanager" / "fetch_worker.py"
SDM = "20A-346.sb1.eb1.59786.37"
TOKEN = "req987654321"   # stands for the request id in a real NRAO link: must never reach a log


def serve_dir(tmp_path, bdf_bytes=50_000):
    srv = tmp_path / "nrao"
    make_fake_sdm(srv / "anonymous" / TOKEN, SDM, bdf_bytes=bdf_bytes)
    return srv


def env_for(tmp_path, url, attempt=1, session="s1", rel=None, **extra):
    link = tmp_path / "run" / "secrets" / "links" / "eb1.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text(json.dumps({"eb": "eb1", "url": url, **({"rel": rel} if rel is not None else {})}))
    e = {**os.environ, "TM_ROOT": str(tmp_path / "run"), "EB": "eb1", "ATTEMPT": str(attempt),
         "skaha_sessionid": session, "LINK_FILE": str(link), "EXPECT_SDM": SDM, "PROGRESS_S": "0.2"}
    e.update({k: str(v) for k, v in extra.items()})
    return e


def run(tmp_path, url, **kw):
    return subprocess.run([sys.executable, str(WORKER)], env=env_for(tmp_path, url, **kw),
                          capture_output=True, text=True, timeout=120)


def track(tmp_path):
    return tmp_path / "run" / "tracks" / "eb1"


def manifest(tmp_path):
    p = track(tmp_path) / "stage" / "manifest.json"
    return json.loads(p.read_text()) if p.exists() else None


def logs(tmp_path):
    return "\n".join(p.read_text() for p in (track(tmp_path) / "stage" / "logs").rglob("*") if p.is_file())


@pytest.mark.parametrize("rel", [f"anonymous/{TOKEN}/{SDM}/", f"anonymous/{TOKEN}/", f"anonymous/{TOKEN}/{SDM}"])
def test_download_verify_and_place(tmp_path, rel):
    """The link may be the SDM folder itself or the folder holding it (with or without a slash)."""
    srv = serve_dir(tmp_path)
    with FakeNrao(srv) as nrao:
        p = run(tmp_path, nrao.url(rel))
    assert p.returncode == 0, p.stdout + p.stderr
    m = manifest(tmp_path)
    assert m["ok"] and m["sdm"] == SDM and m["mode"] == "download" and m["source"] == "nrao_link"
    assert m["bdf_files"] == m["main_rows"] and m["bytes"] > 0
    raw = track(tmp_path) / "raw"
    assert (raw / SDM / "ASDM.xml").is_file() and not (raw / SDM).is_symlink()
    assert not (raw / ".partial").exists() and not (raw / ".fetch.json").exists()
    assert not list((raw / SDM).rglob("index.html*"))
    text = logs(tmp_path) + p.stdout + p.stderr + json.dumps(m)
    assert TOKEN not in text and "127.0.0.1" not in text.replace("nrao:127.0.0.1", "")
    prog = json.loads(next((track(tmp_path) / "stage" / "logs").rglob("progress.json")).read_text())
    assert prog["final"] and prog["start_bytes"] == 0 and prog["bytes"] >= m["bytes"]


def test_a_killed_download_resumes(tmp_path):
    srv = serve_dir(tmp_path, bdf_bytes=400_000)   # 7 BDFs, ~2.8 MB
    total = sum(f.stat().st_size for f in (srv / "anonymous" / TOKEN / SDM).rglob("*") if f.is_file())
    with FakeNrao(srv, rate=400_000) as nrao:          # ~7 s for the whole SDM
        url = nrao.url(f"anonymous/{TOKEN}/{SDM}/")
        proc = subprocess.Popen([sys.executable, str(WORKER)], env=env_for(tmp_path, url, session="s1"),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        part = track(tmp_path) / "raw" / ".partial"
        deadline = time.time() + 30
        while time.time() < deadline:
            got = sum(f.stat().st_size for f in part.rglob("*") if f.is_file()) if part.exists() else 0
            if got > total * 0.3:
                break
            time.sleep(0.1)
        os.killpg(proc.pid, signal.SIGKILL)   # the session is deleted: no cleanup runs
        proc.wait()
        assert manifest(tmp_path) is None
        (track(tmp_path) / "worker.lock").unlink()   # the controller clears a dead attempt's lock
        before = sum(f.stat().st_size for f in part.rglob("*") if f.is_file())
        assert 0 < before < total
        nrao.rate, nrao.requests[:] = None, []
        p = run(tmp_path, url, attempt=2, session="s2")
    assert p.returncode == 0, p.stdout
    assert manifest(tmp_path)["ok"]
    resumed = [r for _, r in nrao.requests if r and r not in ("HEAD",) and r != "bytes=0-"]
    assert resumed, nrao.requests           # wget asked for the rest of a partial file
    run2 = json.loads((track(tmp_path) / "stage" / "logs" / "attempt_2" / "run.json").read_text())
    assert 0 < run2["downloaded_bytes"] <= total - before + 10_000   # only the rest was fetched
    prog2 = json.loads((track(tmp_path) / "stage" / "logs" / "attempt_2" / "progress.json").read_text())
    assert prog2["start_bytes"] == before and prog2["bytes"] >= total
    assert "already in .partial" in (track(tmp_path) / "stage" / "logs" / "attempt_2" / "stdout.log").read_text()


@pytest.mark.parametrize("status", [404, 403, 410])
def test_an_expired_link_is_a_verdict(tmp_path, status):
    srv = serve_dir(tmp_path)
    with FakeNrao(srv, status=status) as nrao:
        p = run(tmp_path, nrao.url(f"anonymous/{TOKEN}/{SDM}/"))
    assert p.returncode == 13
    m = manifest(tmp_path)
    assert not m["ok"] and f"link refused (HTTP {status}" in m["problems"][0]


def test_wrong_sdm_name(tmp_path):
    srv = serve_dir(tmp_path)
    with FakeNrao(srv) as nrao:
        p = run(tmp_path, nrao.url(f"anonymous/{TOKEN}/{SDM}/"), EXPECT_SDM="20A-346.sb9.eb9.1.1")
    assert p.returncode == 11 and "the archive says" in manifest(tmp_path)["problems"][0]


def test_server_down_is_retryable(tmp_path):
    with FakeNrao(serve_dir(tmp_path)) as nrao:
        url = nrao.url(f"anonymous/{TOKEN}/{SDM}/")
    p = run(tmp_path, url)                       # nothing listens any more
    assert p.returncode == 10 and manifest(tmp_path) is None


def test_existing_valid_manifest_is_a_no_op(tmp_path):
    srv = serve_dir(tmp_path)
    with FakeNrao(srv) as nrao:
        assert run(tmp_path, nrao.url(f"anonymous/{TOKEN}/{SDM}/")).returncode == 0
        nrao.requests[:] = []
        assert run(tmp_path, nrao.url(f"anonymous/{TOKEN}/{SDM}/"), attempt=2).returncode == 0
    assert nrao.requests == []


def test_unreadable_link_file_is_retryable_without_a_manifest(tmp_path):
    e = env_for(tmp_path, "https://x.nrao.edu/a/")
    os.unlink(e["LINK_FILE"])
    p = subprocess.run([sys.executable, str(WORKER)], env=e, capture_output=True, text=True)
    assert p.returncode == 10 and manifest(tmp_path) is None


OTHER = "20A-346.sb2.eb2.59800.5"


def test_one_sdm_of_a_bundle_is_downloaded_and_checked(tmp_path):
    """A link holding two SDMs: the worker fetches only its own (`rel` in the link file) and checks
    every file of it against the link's SHA1SUMS."""
    rels = make_bundle(tmp_path / "nrao" / "anonymous" / TOKEN, [SDM, OTHER], bdf_bytes=50_000)
    with FakeNrao(tmp_path / "nrao") as nrao:
        p = run(tmp_path, nrao.url(f"anonymous/{TOKEN}/"), rel=rels[SDM])
    assert p.returncode == 0, p.stdout + p.stderr
    m = manifest(tmp_path)
    assert m["ok"] and m["sdm"] == SDM and m["sha1_checked"] > 5
    raw = track(tmp_path) / "raw"
    assert (raw / SDM / "ASDM.xml").is_file() and not (raw / ".partial").exists()
    assert not any(OTHER in path for path, _ in nrao.requests)          # the other SDM was not fetched
    assert not any(path.endswith("fetch-all.sh") for path, _ in nrao.requests)
    text = logs(tmp_path) + p.stdout + p.stderr + json.dumps(m)
    assert TOKEN not in text and "checking" in text and "observation.60000.1" in text


def test_a_file_failing_its_checksum_is_fetched_again(tmp_path):
    folder = tmp_path / "nrao" / "anonymous" / TOKEN
    rels = make_bundle(folder, [SDM, OTHER], bdf_bytes=50_000)
    good = (folder / "SHA1SUMS").read_text()
    bad_line = next(x for x in good.splitlines() if x.endswith(f"{SDM}/Main.xml"))
    (folder / "SHA1SUMS").write_text(good.replace(bad_line, "0" * 40 + bad_line[40:]))
    with FakeNrao(tmp_path / "nrao") as nrao:
        url = nrao.url(f"anonymous/{TOKEN}/")
        p = run(tmp_path, url, rel=rels[SDM])
        assert p.returncode == 10 and manifest(tmp_path) is None, p.stdout   # resumable: no manifest
        assert "1 file(s) wrong and deleted (Main.xml)" in logs(tmp_path)
        (folder / "SHA1SUMS").write_text(good)
        (track(tmp_path) / "worker.lock").unlink(missing_ok=True)
        nrao.requests[:] = []
        p = run(tmp_path, url, rel=rels[SDM], attempt=2, session="s2")
    assert p.returncode == 0, p.stdout
    assert manifest(tmp_path)["ok"]
    assert any(path.endswith(f"{SDM}/Main.xml") and r is None for path, r in nrao.requests)


def test_checksums_can_be_turned_off(tmp_path):
    folder = tmp_path / "nrao" / "anonymous" / TOKEN
    rels = make_bundle(folder, [SDM], bdf_bytes=50_000)
    (folder / "SHA1SUMS").write_text((folder / "SHA1SUMS").read_text().replace("a", "b"))
    with FakeNrao(tmp_path / "nrao") as nrao:
        p = run(tmp_path, nrao.url(f"anonymous/{TOKEN}/"), rel=rels[SDM], CHECKSUMS=0)
    assert p.returncode == 0 and "sha1_checked" not in manifest(tmp_path)
