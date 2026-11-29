"""fetch_raw worker (M6, plan §3.4): download one track's SDM from its NRAO link into
tracks/<EB>/raw/.partial/, resumably, then verify it and rename it to raw/<SDM>.

Standalone and stdlib-only; the session image needs python3 and wget (skaha/base-notebook has
wget 1.21.2). It follows the worker rules of §3.4, like stage_worker.py, whose checks it reuses:
exit 0 at once if a valid manifest exists, take worker.lock, tee the log to /arc as it runs,
write run.json on exit and the manifest last.

The link is a secret (trackmanager/links.py). It is read from LINK_FILE (secrets/links/<EB>.json,
owner only) and never written anywhere else: wget's output is redacted before it reaches the log.

One link can hold several EBs (trackmanager/nrao_bundle.py). The link file then also names `rel`,
this SDM's folder under the link (e.g. 20A-346/observation.59436.4399/<SDM>/), and only that
folder is downloaded. When the link has a SHA1SUMS, every file of the SDM is checked against it;
a file that fails is deleted, and the attempt ends as incomplete so the next one fetches it again.

Resuming: wget runs with --continue into raw/.partial/dl/, which is never deleted between
attempts; complete files are skipped and a partial one continues where it stopped. A download
cut short (session killed, network error) writes no manifest, so the controller treats it as
retryable (stages/fetch_raw.py resumes it automatically while attempts add bytes). progress.json
in the attempt's log folder holds the bytes on disk, updated every PROGRESS_S seconds.

Environment: TM_ROOT, EB, ATTEMPT, LINK_FILE; optional EXPECT_SDM, EST_BYTES, SIZE_TOLERANCE,
LIMIT_RATE (wget --limit-rate), PROGRESS_S (default 60), CHECKSUMS (default 1; 0 skips the SHA1SUMS
check), MODE (ok | fail | no_result).
Exit codes: 0 ok, 3 lock held, 10 download incomplete (no manifest: retryable), 11 SDM invalid,
12 size outside the tolerance, 13 link refused by the server, 1 anything else.
"""
from __future__ import annotations

import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # run by path, not -m
from trackmanager import nrao_bundle  # noqa: E402
from trackmanager.stage_worker import Fail, iso, verify, write_atomic  # noqa: E402

REFUSED = {401: "unauthorized", 403: "forbidden", 404: "not found", 410: "gone"}


class Terminated(Exception):
    """SIGTERM (the session is being deleted): record progress and exit as resumable."""


def on_term(*_):
    raise Terminated()


class Redactor:
    """Replace the link (and its path, which carries the request id) with <link> in any text."""

    def __init__(self, url: str):
        path = urlsplit(url).path
        parts = [url, url.rstrip("/"), path.rstrip("/")] + [p for p in path.split("/") if len(p) >= 6]
        self.secrets = sorted({s for s in parts if s and s != "/"}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "<link>")
        return text


def tree_bytes(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def http_status(url: str, rate: str | None) -> tuple[int | None, str]:
    """The server's answer to the link itself (wget --spider), before any recursion."""
    cmd = ["wget", "--spider", "-S", "-e", "robots=off", "--tries=3", "--timeout=60", url]
    r = subprocess.run(cmd, capture_output=True, text=True)
    codes = [int(c) for c in re.findall(r"HTTP/\S+\s+(\d{3})", r.stderr + r.stdout)]
    return (codes[-1] if codes else None), (r.stderr + r.stdout)


def find_sdm(dl: Path, link_name: str, expect: str | None) -> tuple[Path, str]:
    """The downloaded SDM directory and its name. The link may point at the SDM folder itself
    (its files land directly in dl/) or at a folder holding it."""
    if (dl / "ASDM.xml").is_file():
        return dl, link_name
    found = [p.parent for p in dl.glob("*/ASDM.xml")] + [p.parent for p in dl.glob("*/*/ASDM.xml")]
    if expect:
        named = [p for p in found if p.name == expect]
        if named:
            return named[0], expect
    if len(found) == 1:
        return found[0], found[0].name
    raise Fail(11, f"expected one SDM folder (with ASDM.xml) in the download, found {sorted(p.name for p in found)}")


def clean(sdm_path: Path, say) -> None:
    """Remove what a web download can leave inside an SDM (directory listings, robots.txt);
    sdm.bdf_count counts every file in ASDMBinary/."""
    for p in list(sdm_path.rglob("index.html*")) + list(sdm_path.rglob("robots.txt*")):
        if p.is_file():
            p.unlink()
            say(f"removed stray {p.relative_to(sdm_path)}")


def check_sums(url: str, rel: str, sdm_path: Path, say) -> int | None:
    """Check the SDM's files against the link's SHA1SUMS. The number checked; None when the link has
    no SHA1SUMS or it lists none of this SDM's files. Fail(10) when a file is missing or wrong (the
    wrong ones are deleted, so the next attempt downloads them again)."""
    try:
        sums = nrao_bundle.sums_for(nrao_bundle.parse_sha1sums(
            nrao_bundle.get(nrao_bundle.folder(url) + "SHA1SUMS").decode("utf-8", "replace")), rel)
    except nrao_bundle.LinkError as e:
        say(f"no SHA1SUMS for the link ({e}); checksums not checked")
        return None
    if not sums:
        say("SHA1SUMS lists none of this SDM's files; checksums not checked")
        return None
    say(f"checking {len(sums)} files against SHA1SUMS")
    missing, bad = [], []
    for name, want in sorted(sums.items()):
        f = sdm_path / name
        if not f.is_file():
            missing.append(name)
        elif nrao_bundle.sha1(f) != want:
            bad.append(name)
            f.unlink()
    if missing or bad:
        raise Fail(10, "checksums: " + "; ".join(
            x for x in (f"{len(missing)} file(s) missing ({', '.join(missing[:5])})" if missing else "",
                        f"{len(bad)} file(s) wrong and deleted ({', '.join(bad[:5])})" if bad else "") if x)
            + "; a later attempt downloads them again")
    return len(sums)


def main():
    env = os.environ
    root, eb, attempt = Path(env["TM_ROOT"]), env["EB"], int(env["ATTEMPT"])
    session = env.get("skaha_sessionid", "nosession")
    mode = env.get("MODE", "ok")
    track = root / "tracks" / eb
    stage, raw = track / "stage", track / "raw"
    logdir = stage / "logs" / f"attempt_{attempt}"
    logdir.mkdir(parents=True, exist_ok=True)
    raw.mkdir(parents=True, exist_ok=True)
    logf = open(logdir / "stdout.log", "a", buffering=1)
    redact = lambda s: s  # noqa: E731  (replaced once the link is read)

    def say(msg):
        line = f"{iso()} [{session}] {redact(msg)}"
        print(line, flush=True)
        logf.write(line + "\n")

    say(f"start eb={eb} attempt={attempt} expect={env.get('EXPECT_SDM')} limit_rate={env.get('LIMIT_RATE')}")
    manifest = stage / "manifest.json"
    try:
        old = json.loads(manifest.read_text())
        if old.get("ok") and Path(old["sdm_path"]).exists():
            say("a valid manifest.json already exists; nothing to do")
            return 0
    except (OSError, ValueError, KeyError):
        pass

    lock = track / "worker.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660)
        os.write(fd, session.encode())
        os.close(fd)
    except FileExistsError:
        holder = lock.read_text().strip()
        if holder != session:
            say(f"worker.lock is held by {holder}; refusing to run a second worker")
            return 3

    started, code = time.time(), 1
    run = {"eb": eb, "kind": "stage", "source": "nrao_link", "attempt": attempt, "session": session,
           "mode": mode, "started": iso()}
    part, dl = raw / ".partial", raw / ".partial" / "dl"
    progress = {"start_bytes": tree_bytes(dl) if dl.exists() else 0}
    est = int(float(env.get("EST_BYTES") or 0)) or None
    stop = threading.Event()

    def write_progress(final=False):
        """bytes: on disk in .partial now; at the end, what the download reached (the SDM may have
        been moved out of .partial by then). The controller compares it with start_bytes."""
        b = tree_bytes(dl) if dl.exists() else 0
        if final and "after_download" in progress:
            b = max(b, progress["after_download"])
        progress.update(bytes=b, est_bytes=est, ts=iso(), final=final)
        try:
            write_atomic(logdir / "progress.json", progress)
        except OSError:
            pass

    def ticker():
        while not stop.wait(float(env.get("PROGRESS_S") or 60)):
            write_progress()

    signal.signal(signal.SIGTERM, on_term)
    wget = None
    try:
        if mode == "fail":
            say("simulated failure")
            return 1
        if mode == "no_result":
            say("exiting 0 without writing manifest.json")
            code = 0
            return 0
        try:
            secret = json.loads(Path(env["LINK_FILE"]).read_text()) or {}
            url, rel = secret["url"], secret.get("rel")
        except (KeyError, OSError, ValueError) as e:
            say(f"no download link readable at LINK_FILE ({type(e).__name__}); a later attempt may find it")
            code = 10
            return code
        redact = Redactor(url)
        u = urlsplit(url)
        link_name = [p for p in u.path.split("/") if p][-1]
        man = {"ok": False, "problems": [], "eb": eb, "session": session, "source": "nrao_link", "mode": "download",
               "input_path": f"nrao:{u.hostname}"}
        expect = env.get("EXPECT_SDM") or None
        try:
            # an earlier attempt that renamed the SDM but was not accepted: put it back so wget checks it
            back = raw / ".fetch.json"
            if back.exists():
                prev = json.loads(back.read_text())
                src = raw / prev["sdm"]
                dst = dl if prev["rel"] == "." else dl / prev["rel"]
                if src.is_dir() and not src.is_symlink() and not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, dst)
                    say(f"moved {prev['sdm']} back into .partial to resume and recheck it")
                back.unlink()
            dl.mkdir(parents=True, exist_ok=True)
            progress["start_bytes"] = tree_bytes(dl)
            say(f"{progress['start_bytes'] / 1e9:.3f} GB already in .partial from earlier attempts")
            # rel: this SDM's folder in a link that may hold several; None: download the whole link
            target = nrao_bundle.folder(url) + rel if rel else (url if url.endswith("/") else url + "/")
            if rel:
                say(f"the SDM is at <link>/{rel}")
            status, _ = http_status(target, env.get("LIMIT_RATE"))
            if status in REFUSED:
                raise Fail(13, f"link refused (HTTP {status} {REFUSED[status]}): the NRAO link has expired "
                               "or is wrong; request the data again and paste the new link")
            depth = len([p for p in u.path.split("/") if p])
            if rel:      # keep the SDM's own folder: it lands at dl/<SDM>/
                depth += len(nrao_bundle.parts(rel)) - 1
            cmd = ["wget", "-r", "-np", "-nH", f"--cut-dirs={depth}", "--reject", "index.html*", "-e", "robots=off",
                   "--continue", "-nv", "--tries=20", "--timeout=120", "--waitretry=30", "-P", str(dl)]
            if env.get("LIMIT_RATE"):
                cmd.append(f"--limit-rate={env['LIMIT_RATE']}")
            say("wget " + " ".join(cmd[1:]) + " <link>")
            threading.Thread(target=ticker, daemon=True).start()
            wget = p = subprocess.Popen(cmd + [target], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, bufsize=1)
            for line in p.stdout:
                say("wget: " + line.rstrip())
            rc = p.wait()
            stop.set()
            write_progress()
            progress["after_download"] = progress["bytes"]
            say(f"wget exit {rc}; {progress['bytes'] / 1e9:.3f} GB in .partial "
                f"(+{(progress['bytes'] - progress['start_bytes']) / 1e9:.3f} GB this attempt)")
            if rc not in (0, 8):   # 8: some file answered with an error; the checks below decide
                raise Fail(10, f"download incomplete (wget exit {rc}); a later attempt resumes it")
            sdm_path, name = find_sdm(dl, link_name, expect)
            if expect and name != expect:
                raise Fail(11, f"the download holds {name}, the archive says {expect}")
            clean(sdm_path, say)
            if rel is not None and env.get("CHECKSUMS", "1") != "0":
                man["sha1_checked"] = check_sums(url, rel, sdm_path, say)
            problems, code = verify(sdm_path, est, float(env.get("SIZE_TOLERANCE") or 0.05), man)
            if rc == 8 and problems:
                raise Fail(10, f"download incomplete (wget exit 8: a file was refused): {'; '.join(problems)}")
            dest = raw / name
            if dest.is_symlink():
                dest.unlink()
            elif dest.exists():
                shutil.rmtree(dest)
            in_dl = str(sdm_path.relative_to(dl)) if sdm_path != dl else "."
            if sdm_path == dl:
                os.replace(dl, dest)
            else:
                os.replace(sdm_path, dest)
            write_atomic(back, {"sdm": name, "rel": in_dl})
            man.update(sdm=name, sdm_path=str(dest))
            if not problems:
                back.unlink()
                shutil.rmtree(part, ignore_errors=True)
        except Fail as f:
            if f.code == 10:   # cut short: no manifest, so the controller may resume it
                say(str(f))
                code = 10
                return code
            problems, code = [str(f)], f.code
        man.update(ok=not problems, problems=problems, finished=iso())
        write_atomic(manifest, man)
        say("manifest.json written: " + ("ok" if not problems else "; ".join(problems)))
        run.update(sdm_bytes=man.get("bytes"))
        return code
    except Terminated:
        if wget and wget.poll() is None:
            wget.terminate()
        say("terminated (SIGTERM); a later attempt resumes the download")
        code = 10
        return code
    finally:
        stop.set()
        write_progress(final=True)
        run.update(exit_code=code, ended=iso(), wall_s=round(time.time() - started, 1),
                   peak_rss_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                   downloaded_bytes=progress.get("after_download", progress.get("bytes", 0))
                   - progress.get("start_bytes", 0))
        write_atomic(logdir / "run.json", run)
        if lock.exists() and lock.read_text().strip() == session:
            lock.unlink()
        say(f"exit code {code}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:      # unexpected: still leave the reason in the session log (no link in repr)
        print(f"{iso()} fetch_worker crashed: {type(e).__name__}", flush=True)
        sys.exit(1)
