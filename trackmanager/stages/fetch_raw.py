"""STAGING from an NRAO download link (M6, plan §3.4 `fetch_raw`; docs/ingest.md).

    submit(ctl, st)      one flexible session per attempt: trackmanager/fetch_worker.py downloads the
                         SDM from the link in secrets/links/<EB>.json into tracks/<EB>/raw/.partial/,
                         verifies it and renames it to raw/<SDM>, writing stage/manifest.json
    reconcile(ctl, st)   watch it (stages/workers.py), then verify()
    verify(ctl, st, att) stage_local.verify (the same manifest, SDM and intent checks); an attempt cut
                         short (no manifest) is resumed automatically while attempts add bytes

It shares stage_local's attempt files, session names (kind `stage`, so `max_workers.stage` and the
disk gate apply) and counter (`stage_attempt`). The worker's env carries only the link file's path:
attempt files and session records are in tracks/, which viewers read.
"""
from __future__ import annotations

from pathlib import Path

from .. import links
from .. import states as S
from ..store import iso, read_json
from . import stage_local, workers
from .workers import create, submit_session

attempt_ref = stage_local.attempt_ref


def progress(ctl, st, k) -> dict:
    return read_json(ctl.r.stage_logs(st["eb"], k) / "progress.json") or {}


def resume_ok(ctl, st, att, k) -> bool:
    """Resume a download that left no manifest: always while each attempt adds bytes (up to
    inputs.fetch.max_attempts per link); an attempt that added nothing counts against
    controller.auto_retry, as any staging attempt does."""
    p = progress(ctl, st, k)
    added = (p.get("bytes") or 0) - (p.get("start_bytes") or 0)
    first = int((st.get("link") or {}).get("first_attempt") or 1)
    if added > 0:
        st["fetch_stalls"] = 0
        return k - first + 1 < ctl.cfg.inputs.fetch.max_attempts
    st["fetch_stalls"] = int(st.get("fetch_stalls") or 0) + 1
    return st["fetch_stalls"] <= ctl.cfg.controller.auto_retry


def submit(ctl, st):
    eb, spec = st["eb"], ctl.spec(st)
    k = st.get("stage_attempt", 0) + 1
    link_file = ctl.r.secret_link(eb)
    if not links.read_secret(ctl.r, eb):
        st["stage_attempt"] = k
        return ctl.fail(st, "download cannot start: no link on file; paste the NRAO link again", "failed")
    (ctl.r.track(eb) / "worker.lock").unlink(missing_ok=True)   # every earlier attempt is terminal
    sw, fc = ctl.cfg.pipeline.stage_worker, ctl.cfg.inputs.fetch
    env = {"TM_ROOT": str(ctl.r.path), "EB": eb, "ATTEMPT": str(k), "LINK_FILE": str(link_file),
           "SIZE_TOLERANCE": str(sw.size_tolerance), "MODE": spec.get("fetch_mode", "ok"),
           "PROGRESS_S": str(fc.progress_s), "CHECKSUMS": "1" if fc.checksums else "0"}
    if spec.get("fetch_limit_rate") or fc.limit_rate:
        env["LIMIT_RATE"] = str(spec.get("fetch_limit_rate") or fc.limit_rate)
    sdm = (st.get("spec") or {}).get("sdm") or spec.get("sdm")
    if sdm:
        env["EXPECT_SDM"] = sdm
    if st.get("est_size_gb"):
        env["EST_BYTES"] = str(int(float(st["est_size_gb"]) * 1e9))
    args = str(Path(ctl.cfg.stage_worker_args()).with_name("fetch_worker.py"))   # beside stage_worker.py
    att = {"name": ctl.session_name(eb, None, k), "kind": "stage", "source": "nrao_link", "attempt": k,
           "requested_at": iso(), "link": {key: (st.get("link") or {}).get(key) for key in ("host", "sha12", "rel")},
           "request": {"image": ctl.cfg.stage_image(), "cmd": sw.cmd, "args": args, "env": env,
                       "cores": None, "ram": None},
           "ids": None, "last_status": None, "platform_saved": False, "code": ctl.code_revs()}
    a = attempt_ref(ctl, st, k)
    st["stage_attempt"] = k
    if not create(a, att):
        return ctl.set_activity(st, S.RUNNING, f"found existing download attempt {k}")
    p = progress(ctl, st, k - 1) if k > 1 else {}
    resumed = f", resuming from {p['bytes'] / 1e9:.2f} GB" if p.get("bytes") else ""
    ctl.set_activity(st, S.RUNNING, f"submitting download attempt {k}{resumed}")
    submit_session(ctl, a, att, env)


def verify(ctl, st, att):
    stage_local.verify(ctl, st, att, retry_ok=resume_ok)
    if st["stage"] == S.CALIBRATING:   # downloaded and verified: the link is no longer needed
        try:
            ctl.r.secret_link(st["eb"]).unlink()
        except FileNotFoundError:
            pass


def reconcile(ctl, st):
    workers.reconcile(ctl, st, attempt_ref(ctl, st), verify)
