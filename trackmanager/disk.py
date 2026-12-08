"""Disk gate (plan §3.3 item 7): how much of the project's space each track holds or will need.

The quota is the project space's CephFS allocation, read each cycle from the `ceph.quota.max_bytes`
xattr of the nearest folder above the root that has one (`controller.quota_tb: auto`), or a
configured number. `quota_frac` of it is this project's budget, and `min_free_tb` is always kept
unreserved. What the space holds outside this project (other projects, other data: `ceph.dir.rbytes`
of the space minus this project's folders) is taken off too, so the gate respects the real limit.

The footprint of each of this project's tracks is modelled from the size of its SDM, S, by what
phase it is in (plan §3.2 quota model, IC10 ratios):

    STAGING, running                 S               raw data arriving
    CALIBRATING, queued              S               raw staged, workdir not yet made
    CALIBRATING, running/publishing  disk_factor x S raw + workdir (+ earlier iterations' products)
    AWAITING_REVIEW, PROMOTING       (1 + SPLIT + PRODUCTS x iteration) x S   raw + splits + products
    DONE                             (KEPT + PRODUCTS x iteration) x S        target splits + products
    AWAITING_DECISION                the phase it failed in (a failed run keeps its workdir;
                                     S once an operator purged it)
    NEEDS_MANUAL, SKIPPED            S while a staged raw/ is kept (work dirs are purged), else 0
    anything else                    0

A track that is queued is admitted if what it would hold once started, minus what it holds now,
fits in what is left. Nothing is persisted: the figure is derived from state each cycle, so a
restarted controller agrees with the one it replaced. Reservations made earlier in the same
cycle count (the admitted tracks only change state when they are submitted). A track whose size
is unknown (no manifest, TAP estimate or `size_gb`) holds nothing and is always admitted; the
dashboard counts such tracks.

Raw data reached through a symlink (arc_path) is counted as if it were copied: the input may or
may not count against the same allocation, and the model errs on the side of keeping room.
"""
from __future__ import annotations

from . import states as S

import os
from pathlib import Path

SPLIT_FACTOR = 0.83        # all four splits (targets + calibrators), as a multiple of the SDM size
TARGET_SPLIT_FACTOR = 0.2  # the target splits kept after DONE (first estimate: 0.18 on one C-config EB)
PRODUCTS_FACTOR = 0.056    # QA products per iteration


def kept_factor(keep_calibrator_splits: bool) -> float:
    """Splits a DONE track keeps (retention.keep_calibrator_splits)."""
    return SPLIT_FACTOR if keep_calibrator_splits else TARGET_SPLIT_FACTOR


def _xattr_int(path, name):
    try:
        return int(os.getxattr(str(path), name))
    except (OSError, ValueError, AttributeError):
        return None


def space_usage(root, own=(), getx=_xattr_int) -> dict | None:
    """The space's quota and usage, from CephFS xattrs: the first folder at or above `root` with a
    `ceph.quota.max_bytes`, its `ceph.dir.rbytes`, and the bytes under `root` and the other folders
    in `own` (products_dir, science_dir) that are not inside one another. None off CephFS."""
    root = Path(root).resolve()
    for d in [root, *root.parents]:
        q = getx(d, "ceph.quota.max_bytes")
        if q:
            used = getx(d, "ceph.dir.rbytes")
            if used is None:
                return None
            dirs = []
            for p in sorted({Path(x).resolve() for x in (root, *own)}, key=lambda x: len(x.parts)):
                if not any(p == q_ or q_ in p.parents for q_ in dirs):
                    dirs.append(p)
            mine = sum(getx(p, "ceph.dir.rbytes") or 0 for p in dirs if p.exists())
            return {"space": str(d), "quota_gb": q / 1e9, "space_used_gb": used / 1e9, "project_used_gb": mine / 1e9}
    return None


def size_gb(st: dict, spec: dict | None = None) -> float | None:
    """S: the staged SDM's real size, else the TAP estimate, else the config's `size_gb`."""
    if st.get("sdm_bytes"):
        return st["sdm_bytes"] / 1e9
    return st.get("est_size_gb") or (spec or {}).get("size_gb") or None


def _phase(st: dict) -> tuple[str, str | None]:
    """(stage, activity) the track is in, looking through AWAITING_DECISION to where it failed."""
    if st["stage"] == S.AWAITING_DECISION and st.get("reason") == "failed":
        return st.get("failed_from") or "", st.get("failed_activity")
    return st["stage"], st.get("activity")


def held_gb(st: dict, size: float | None, factor: float, started: bool = False,
            kept_split: float = TARGET_SPLIT_FACTOR) -> float:
    """GB the track holds now; with started=True, what it will hold once its queued activity runs.
    `kept_split`: the splits a DONE track keeps (kept_factor)."""
    if not size:
        return 0.0
    stage, activity = _phase(st)
    n = st.get("iteration", 1) or 1
    earlier = PRODUCTS_FACTOR * max(n - 1, 0)
    # a reopened track (reopen.py) keeps each earlier promotion's splits aside (<EB>.superseded-*)
    kept = size * kept_split * len(st.get("reopened") or [])
    if stage == S.STAGING:
        return (size if (activity == S.RUNNING or started) else 0.0) + size * earlier + kept
    if stage == S.CALIBRATING:
        purged = st["stage"] == S.AWAITING_DECISION and st.get("work_purged")
        if (activity in (S.RUNNING, S.PUBLISHING) and not purged) or started:
            return size * (factor + earlier) + kept
        return size * (1 + earlier) + kept
    if stage in (S.AWAITING_REVIEW, S.PROMOTING):
        return size * (1 + SPLIT_FACTOR + PRODUCTS_FACTOR * n) + kept
    if stage == S.DONE:
        n = st.get("completed_iteration") or n
        return size * (kept_split + PRODUCTS_FACTOR * n) + kept
    if stage in (S.NEEDS_MANUAL, S.SKIPPED) and st.get("sdm_bytes") and not st.get("raw_purged"):
        return size * (1 + earlier) + kept   # its work dirs are purged; the staged raw/ stays
    return 0.0


class Gate:
    """One cycle's disk budget. `gate.admit` is the scheduler's admit() hook."""

    def __init__(self, states, limits, spec_of=lambda st: {}, usage: dict | None = None):
        """`usage`: space_usage() for this cycle (None: not on CephFS, or not read)."""
        self.usage = usage
        q = limits.quota_tb
        if q == "auto":
            q = usage["quota_gb"] / 1e3 if usage else None
        self.quota = q * 1e3 if q else None
        self.frac = getattr(limits, "quota_frac", 1.0) or 1.0
        self.min_free = (limits.min_free_tb or 0) * 1e3
        self.factor = limits.disk_factor
        self.kept = kept_factor(getattr(limits, "keep_calibrator_splits", False))
        self.outside = max(usage["space_used_gb"] - usage["project_used_gb"], 0.0) if usage else 0.0
        self.spec_of = spec_of
        self.used = 0.0
        self.unsized = 0
        for st in states:
            size = size_gb(st, spec_of(st))
            self.used += held_gb(st, size, self.factor, kept_split=self.kept)
            self.unsized += size is None and st["stage"] in (S.STAGING, S.CALIBRATING)

    def free(self) -> float | None:
        """The smaller of the project's budget and what the space has left, after reservations."""
        if self.quota is None:
            return None
        project = self.quota * self.frac - self.min_free - self.used
        space = self.quota - self.outside - self.min_free - self.used
        return min(project, space)

    def admit(self, st: dict) -> str | None:
        if self.quota is None:
            return None
        size = size_gb(st, self.spec_of(st))
        need = held_gb(st, size, self.factor, True, self.kept) - held_gb(st, size, self.factor, kept_split=self.kept)
        free = self.free()
        if need > free:
            return (f"disk: needs {need / 1e3:.2f} TB, {max(free, 0) / 1e3:.2f} TB free "
                    f"(quota {self.quota / 1e3:g} TB{f' x {self.frac:g}' if self.frac != 1 else ''}, "
                    f"keep {self.min_free / 1e3:g} TB, {self.used / 1e3:.2f} TB held"
                    f"{f', {self.outside / 1e3:.2f} TB used outside the project' if self.usage else ''})")
        self.used += need
        return None

    def summary(self) -> dict:
        tb = lambda gb: None if gb is None else round(gb / 1e3, 3)
        out = {"quota_tb": tb(self.quota), "min_free_tb": tb(self.min_free),
               "modelled_used_tb": tb(self.used), "free_tb": tb(self.free()),
               "disk_factor": self.factor, "unsized_tracks": self.unsized}
        if self.frac != 1:
            out["quota_frac"] = self.frac
        if self.usage:
            out.update(space=self.usage["space"], space_quota_tb=tb(self.usage["quota_gb"]),
                       space_used_tb=tb(self.usage["space_used_gb"]),
                       project_used_tb=tb(self.usage["project_used_gb"]),
                       outside_used_tb=tb(self.outside),
                       space_used_frac=round(self.usage["space_used_gb"] / self.usage["quota_gb"], 3))
        return out
