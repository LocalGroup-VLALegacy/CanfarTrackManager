"""Retention rules for the track database (plan §3.2): what is deleted after a verified run, after a
failed one, on a restart, on an operator decision, and when a track is promoted. Each function takes
the controller (`ctl`). Every deletion is an event in events.jsonl with the bytes it freed.

A verified run keeps splits/, products, inputs/ and logs/ (trim_work). A failed attempt keeps its
work/ for diagnosis, with a small bundle copied to logs/attempt_<k>/diag/ (save_failure_diagnostics),
until the next attempt starts (drop_failed_work) or an operator decides (purge). Earlier failures'
work dirs (*.stale.*) never accumulate (sweep)."""
from __future__ import annotations

import os
import shutil
import tarfile
from pathlib import Path

from . import qa
from . import states as S
from .backend import LIVE
from .store import iso, log, read_json, write_json

# Small files from a failed work/ worth keeping after it is deleted (globs, relative to work/).
DIAG_FILES = ("casa-*.log", "pipeline-*.context", "pipeline-*.timetracker.json", "*.flagcmds.txt",
              "*.flagonline.txt", "cont.dat", "flux.csv", "manual_flagging.txt", "refant_*.txt")
DIAG_WEBLOG = "weblog_partial.tgz"


def tree_bytes(path: Path) -> int:
    """Bytes under path (CephFS rbytes when available, else a walk)."""
    try:
        return int(os.getxattr(str(path), "ceph.dir.rbytes"))
    except (OSError, ValueError, AttributeError):
        if path.is_symlink():
            return 0
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink()) \
            if path.is_dir() else path.stat().st_size


def _inside(path: Path, top: Path) -> bool:
    try:
        Path(os.path.abspath(path)).relative_to(os.path.abspath(top))
        return True
    except ValueError:
        return False


def delete_tree(path: Path):
    """Delete a dir or file; a symlink is unlinked, never followed (rmtree does not follow links inside)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _delete(ctl, eb, paths, to, why) -> int:
    """Delete `paths` (only inside the track's own folder), with one event; returns bytes freed."""
    top, gone, freed = ctl.r.track(eb), [], 0
    for p in paths:
        if not (p.exists() or p.is_symlink()):
            continue
        if not _inside(p, top) or p == top:
            log(f"retention: refusing to delete {p} (outside {top})")
            continue
        size = tree_bytes(p)
        delete_tree(p)
        if p.exists() or p.is_symlink():
            log(f"retention: {p} still exists after deleting it")
            continue
        gone.append(str(p.relative_to(top)))
        freed += size
    if gone:
        ctl.event(eb, "retention", to, f"{why}: deleted {', '.join(gone)} ({freed / 1e9:.1f} GB)",
                  freed_bytes=freed)
    return freed


def intermediate_dirs(idir):
    """work/ plus work and products dirs that failed attempts left aside (*.stale.*)."""
    return [idir / "work"] + stale_dirs(idir)


def stale_dirs(idir):
    return sorted(idir.glob("work.stale.*")) + sorted(idir.glob("products.stale.*"))


def iter_dirs(ctl, eb):
    return sorted(p for p in ctl.r.track(eb).glob("iter_*") if p.is_dir() and not p.is_symlink())


def live_attempt(ctl, st) -> bool:
    """True if a session of any of the current iteration's attempts is still live on the platform."""
    sessions = getattr(ctl, "sessions", None) or []
    if not sessions:
        return False
    eb, n = st["eb"], st.get("iteration", 1) or 1
    names = {(read_json(ctl.r.attempt(eb, n, k)) or {}).get("name") for k in range(1, (st.get("attempt") or 0) + 1)}
    names.discard(None)
    return any(s.get("status") in LIVE and s.get("name") in names for s in sessions)


def drop_previous_work(ctl, eb, prev):
    """retention.drop_prev_iter_work: a restart replaces iteration <prev>, so its splits/ and
    any work/ go; its products/, inputs/, logs/ and review.json stay as the record."""
    if not ctl.retention("drop_prev_iter_work"):
        return
    idir, res = ctl.r.iter_dir(eb, prev), read_json(ctl.r.result(eb, prev))
    if not (res and res.get("ok") and Path(res.get("qa_dir") or qa.qa_dir(ctl, eb, prev)).is_dir()):
        return
    _delete(ctl, eb, intermediate_dirs(idir) + [idir / "splits"], "dropped",
            f"iter_{prev} replaced by a restart; products kept")


def trim_work(ctl, eb, n):
    """retention.trim_work, after a verified run. The worker trims too; this catches a worker
    that was killed after writing result.json and covers older workers."""
    if not ctl.retention("trim_work"):
        return
    _delete(ctl, eb, intermediate_dirs(ctl.r.iter_dir(eb, n)), "trimmed", f"iter_{n} verified")


def save_failure_diagnostics(ctl, eb, n, k):
    """Copy what a failed attempt's work/ needs for diagnosis into logs/attempt_<k>/diag/: CASA logs,
    the pipeline context, flag command lists, and the partial weblog (pipeline-*/html) as a tgz.
    Best effort and idempotent: a later deletion of work/ then loses nothing a reader needs."""
    work, diag = ctl.r.iter_dir(eb, n) / "work", ctl.r.logs(eb, n, k) / "diag"
    if not work.is_dir() or work.is_symlink():
        return
    try:
        diag.mkdir(parents=True, exist_ok=True)
        for pat in DIAG_FILES:
            for f in work.glob(pat):
                if f.is_file() and not f.is_symlink() and not (diag / f.name).exists():
                    shutil.copy2(f, diag / f.name)
        html = [d for d in sorted(work.glob("pipeline-*/html")) if d.is_dir()]
        out = diag / DIAG_WEBLOG
        if html and not out.exists():
            tmp = diag / f"partial-{DIAG_WEBLOG}"
            with tarfile.open(tmp, "w:gz", compresslevel=1) as tar:
                for d in html:
                    tar.add(d, arcname=f"{d.parent.name}/html")
            tmp.replace(out)
    except OSError as e:
        log(f"retention: diagnostics for {eb} iter_{n} attempt {k} incomplete: {e!r}")


def drop_failed_work(ctl, st, why):
    """Delete the current iteration's work/ and every *.stale.* dir: the failed attempts' diagnostics
    are in logs/attempt_<k>/diag/. Skipped while one of the iteration's sessions is still live."""
    eb, n = st["eb"], st.get("iteration", 1) or 1
    if live_attempt(ctl, st):
        log(f"retention: {eb} has a live session; failed work kept for now")
        return 0
    return _delete(ctl, eb, intermediate_dirs(ctl.r.iter_dir(eb, n)), "failed_work_deleted", why)


def purge(ctl, st, raw=False, why="operator purge"):
    """Delete work/ and *.stale.* in every iteration (and raw/ with raw=True); products, inputs/ and
    logs/ stay. Marks the state (work_purged, raw_purged) for the disk model."""
    eb = st["eb"]
    if live_attempt(ctl, st):
        return "ignored: a session of this track is still live"
    paths = [p for idir in iter_dirs(ctl, eb) for p in intermediate_dirs(idir)]
    if raw:
        paths.append(ctl.r.raw(eb))
    _delete(ctl, eb, paths, "purged", why)
    st["work_purged"] = iso()
    if raw and not (ctl.r.raw(eb).exists() or ctl.r.raw(eb).is_symlink()):
        st["raw_purged"] = iso()
    write_json(ctl.r.state(eb), st)
    return "applied"


def sweep(ctl, st):
    """Each cycle, for a settled track (no worker of it should run): *.stale.* dirs go everywhere,
    and a SKIPPED or NEEDS_MANUAL track's work/ goes too (purge_on_decision). Idempotent."""
    if st.get("stage") not in S.SETTLED:
        return
    eb = st["eb"]
    paths = [p for idir in iter_dirs(ctl, eb) for p in stale_dirs(idir)]
    abandoned = st["stage"] in (S.SKIPPED, S.NEEDS_MANUAL) and ctl.retention("purge_on_decision")
    if abandoned:
        paths += [idir / "work" for idir in iter_dirs(ctl, eb)]
    paths = [p for p in paths if p.exists() or p.is_symlink()]
    if not paths or live_attempt(ctl, st):
        return
    _delete(ctl, eb, paths, "swept", f"{st['stage']}: intermediate data of earlier attempts")
    if abandoned and not st.get("work_purged"):
        st["work_purged"] = iso()
        write_json(ctl.r.state(eb), st)
