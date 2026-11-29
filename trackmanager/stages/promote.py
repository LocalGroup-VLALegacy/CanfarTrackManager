"""PROMOTING: move the approved iteration out of the track database (plan §3.2 Retention)."""
from __future__ import annotations
import os
import re
import shutil
from pathlib import Path

from .. import qa
from ..store import iso, read_json, write_json
from .. import retention
from .. import states as S


RAW_DELETE_LIMIT = 5      # cycles a raw/ that will not delete may stay in PROMOTING before the operator is asked
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def image_info(ctl, eb, n, k):
    """The image the approved run used: the configured name, plus a digest if the platform's
    session record (saved when the attempt ended) carries one, and the code revisions the
    controller recorded at submit (trackmanager_rev, pipeline_rev)."""
    att = read_json(ctl.r.attempt(eb, n, k)) if k else None
    if not att:
        return {}
    info = {"image": att.get("request", {}).get("image"), **(att.get("code") or {})}
    saved = ctl.r.logs(eb, n, k) / "session_info.json"
    m = DIGEST.search(saved.read_text(errors="ignore")) if saved.exists() else None
    if m:
        info["image_digest"] = m.group(0)
    return info


def manifest_info(ctl, eb):
    """What stage_local verified about the raw data, kept after raw/ is deleted."""
    man = read_json(ctl.r.manifest(eb))
    if not man:
        return None
    return {k: man.get(k) for k in ("sdm", "bytes", "source", "mode", "input_path", "est_bytes", "ratio",
                                    "main_rows", "bdf_files", "session", "finished")}


CALIBRATOR_SPLIT = "split_calibrators"   # *.ms.split_calibrators: the pipeline's calibrator-only splits


def tree_bytes(path: Path) -> int:
    """Bytes under path (CephFS rbytes when available, else a walk)."""
    try:
        return int(os.getxattr(str(path), "ceph.dir.rbytes"))
    except (OSError, ValueError, AttributeError):
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink()) \
            if path.is_dir() else path.stat().st_size


def drop_calibrator_splits(ctl, st, splits_dir: Path):
    """Delete the calibrator splits before promotion (retention.keep_calibrator_splits false): only the
    target splits are kept. Names and sizes go into the state first, so a controller stopped part way
    still reports them in provenance.json."""
    gone = st.setdefault("calibrator_splits_deleted", [])
    for src in sorted(splits_dir.glob(f"*{CALIBRATOR_SPLIT}")) if splits_dir.is_dir() else []:
        if not any(g["name"] == src.name for g in gone):
            gone.append({"name": src.name, "bytes": tree_bytes(src)})
            write_json(ctl.r.state(st["eb"]), st)
        shutil.rmtree(src) if src.is_dir() and not src.is_symlink() else src.unlink()
        ctl.event(st["eb"], "retention", "calibrator_splits_deleted",
                  f"{src.name} ({next(g['bytes'] for g in gone if g['name'] == src.name) / 1e9:.1f} GB) "
                  "deleted; only target splits are kept")


def run(ctl, st):
    """PROMOTING -> DONE: delete the calibrator splits (unless keep_calibrator_splits), move the
    approved iteration's target splits to science_dir/<EB>/ and its products to products_dir/<EB>/,
    write provenance.json, then delete raw/ (unless keep_raw_after_done). Every step is a rename or a check, so a controller killed part way
    repeats it safely on the next cycle. Conflicts go to AWAITING_DECISION."""
    eb, n = st["eb"], st.get("iteration", 1)
    idir, res = ctl.r.iter_dir(eb, n), read_json(ctl.r.result(eb, n)) or {}
    sci, prod = ctl.out_dir("science_dir", eb), Path(res.get("qa_dir") or qa.qa_dir(ctl, eb, n))
    try:
        sci.mkdir(parents=True, exist_ok=True)
        if not ctl.retention("keep_calibrator_splits"):
            drop_calibrator_splits(ctl, st, idir / "splits")
        moved = []
        for src in sorted((idir / "splits").glob("*")) if (idir / "splits").is_dir() else []:
            if (sci / src.name).exists():
                raise FileExistsError(f"{sci / src.name} already exists")
            shutil.move(str(src), str(sci / src.name))
            moved.append(src.name)
        if (idir / "splits").is_dir() and not any((idir / "splits").iterdir()):
            (idir / "splits").rmdir()
        splits = sorted(p.name for p in sci.iterdir() if p.name != "provenance.json")
        if not splits:
            raise FileNotFoundError(f"no splits in {idir / 'splits'} or {sci}")
        if not prod.is_dir():
            raise FileNotFoundError(f"no QA products in {prod}")
        review = read_json(ctl.r.review(eb, n)) or {}
        prov = {"eb": eb, "iteration": n, "sdm": res.get("sdm"), "splits": splits,
                "products": str(prod), "qa_url": qa.qa_url(ctl, prod / "index.html"),
                "inputs_sha256": res.get("inputs", {}),
                "inputs_dir": str(ctl.r.inputs(eb, n)), "reviewer": review.get("by"),
                "verdict_at": review.get("decided") or review.get("applied"),
                "worker_session": res.get("session"), "qaplotter": res.get("qaplotter"),
                "casa_version": res.get("casa_version"), "pipeline_version": res.get("pipeline_version"),
                "casa_home": res.get("casa_home"), "reduction_pipeline_sha": res.get("reduction_pipeline_sha"),
                **image_info(ctl, eb, n, st.get("attempt") or 0), "raw": manifest_info(ctl, eb),
                "calibrator_splits_deleted": st.get("calibrator_splits_deleted") or [],
                "track_db": str(ctl.r.track(eb)), "promoted": st.get("promoting_at") or iso(),
                "controller": ctl.me}
        write_json(sci / "provenance.json", prov)
        write_json(prod / "provenance.json", prov)
        write_json(prod.parent / "approved.json", prov)  # marks the approved iteration
    except OSError as e:
        ctl.fail(st, f"promotion of iteration {n} failed: {e}")
        return
    if moved:
        ctl.event(eb, "retention", "promoted", f"iter_{n}: {len(moved)} split(s) -> {sci}; "
                   f"approved QA {prod}")
    retention.trim_work(ctl, eb, n)
    raw = ctl.r.raw(eb)
    if not ctl.retention("keep_raw_after_done") and (raw.exists() or raw.is_symlink()):
        if raw.is_symlink():
            raw.unlink()  # never follow a link into the operator's own data
        else:
            shutil.rmtree(raw, ignore_errors=True)  # rmtree does not follow links inside raw/
        if raw.exists() or raw.is_symlink():
            # Not gone: stay in PROMOTING and repeat (every step above is a no-op the second time).
            # DONE with raw data left behind would hide the disk it still uses.
            fails = st["raw_delete_failures"] = st.get("raw_delete_failures", 0) + 1
            st["promoting_at"] = prov["promoted"]
            ctl.event(eb, "retention", "raw_delete_failed", f"{raw} still exists after deleting it "
                      f"({fails} of {RAW_DELETE_LIMIT} cycles)")
            if fails >= RAW_DELETE_LIMIT:
                return ctl.fail(st, f"raw data could not be deleted ({raw}); fix the permissions, then retry")
            return write_json(ctl.r.state(eb), st)
        ctl.event(eb, "retention", "raw_deleted", "raw data deleted after the track passed")
    st.pop("raw_delete_failures", None)
    st.pop("promoting_at", None)
    raw_gone = not (raw.exists() or raw.is_symlink())
    st.update(science_dir=str(sci), products_dir=str(prod), completed_iteration=n,
              completed_attempt=st.get("attempt"), completed_by=prov["reviewer"],
              completed_at=st.get("completed_at") or iso(),
              raw_deleted_at=(st.get("raw_deleted_at") or iso()) if raw_gone else None)
    k = st.get("attempt") or 0
    att = read_json(ctl.r.attempt(eb, n, k)) if k else None
    if att:
        ctl.job_row(eb, n, k, att, promoted=st["completed_at"])
    ctl.set_stage(st, S.DONE, None, f"iteration {n} promoted to {sci}")
