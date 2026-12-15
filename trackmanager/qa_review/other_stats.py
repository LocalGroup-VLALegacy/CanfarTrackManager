"""Corpus statistics other than RFI frequencies: issue categories, antennas, time flags.

Reviewer agreement is not measured: the corpus has no independent reviews of one track (the
`<project>_<n>` tabs that look like it are different tracks with a stale E1), and the two-round
EBs (early 20A-346 `Lines X` / `X`, then `X_sp` / `X_co`) hold only the flags each round added, so
they never overlap. The agreement ceiling comes from the phase-2 blind benchmark instead.
"""
from __future__ import annotations

import datetime as dt

from . import flag_corpus as fc
from .rfi_stats import track_year
from .taxonomy import FAMILY

CASA = "%Y/%m/%d/%H:%M:%S"


def _applied(rows):
    return rows[rows.applied & ~rows.is_template]


def category_summary(rows, tabs):
    """Per project, data type and category: rows, tracks with at least one row, fraction of tracks."""
    import pandas as pd
    a = _applied(rows)
    kept = tabs[tabs.dup_of == ""]
    n_tracks = kept.groupby(["project", "dtype"]).track_id.nunique()
    g = a.groupby(["project", "dtype", "category"]).agg(n_rows=("desc", "size"), n_tracks=("track_id", "nunique"))
    g = g.reset_index()
    g["family"] = g.category.map(FAMILY).fillna("other")
    g["n_tracks_total"] = [n_tracks.get((p, d), 0) for p, d in zip(g.project, g.dtype)]
    g["frac_tracks"] = (g.n_tracks / g.n_tracks_total.clip(lower=1)).round(3)
    overall = a.groupby("category").agg(n_rows=("desc", "size"), n_tracks=("track_id", "nunique")).reset_index()
    overall["frac_tracks"] = (overall.n_tracks / max(kept.track_id.nunique(), 1)).round(3)
    overall["family"] = overall.category.map(FAMILY).fillna("other")
    kinds = a.groupby(["category", "kind"]).size().rename("n").reset_index().sort_values(["category", "n", "kind"], ascending=[True, False, True], kind="stable")
    return g, overall.sort_values(["n_rows", "category"], ascending=[False, True], kind="stable"), kinds


def antenna_history(rows, tabs):
    """Per antenna, year and configuration: tracks where a reviewer flagged it (alone, or in a
    baseline) against tracks reviewed, plus refant-avoid mentions."""
    import pandas as pd
    a = _applied(rows)
    a = a[a.antennas != ""].copy()
    a["year"] = [track_year(t, d) for t, d in zip(a.track_id, a.obs_date)]
    kept = tabs[tabs.dup_of == ""].copy()
    kept["year"] = [track_year(t, d) for t, d in zip(kept.track_id, kept.obs_date)]
    base = kept.groupby(["year", "config"]).track_id.nunique()
    out = []
    for (year, cfg), g in a.groupby(["year", "config"]):
        ants = {}
        for r in g.itertuples():
            for ant in r.antennas.split(","):
                d = ants.setdefault(ant, {"tracks": set(), "solo": set(), "baseline": set(), "cats": []})
                d["tracks"].add(r.track_id)
                (d["baseline"] if "&" in r.antenna else d["solo"]).add(r.track_id)
                d["cats"].append(r.category)
        for ant, d in ants.items():
            n = base.get((year, cfg), 0)
            out.append({"antenna": ant, "year": year, "config": cfg, "n_tracks_flagged": len(d["tracks"]),
                        "n_tracks_solo": len(d["solo"]), "n_tracks_baseline": len(d["baseline"]),
                        "n_tracks_reviewed": n, "frac_tracks": round(len(d["tracks"]) / n, 3) if n else None,
                        "top_categories": ", ".join(pd.Series(d["cats"]).value_counts().head(3).index)})
    ah = pd.DataFrame(out)
    ref = []
    for r in kept.itertuples():
        for ant in fc.antennas_in(r.refant_avoid):
            ref.append({"antenna": ant, "year": r.year, "config": r.config, "track_id": r.track_id})
    ref = pd.DataFrame(ref, columns=["antenna", "year", "config", "track_id"])
    if len(ah):
        cnt = ref.groupby(["antenna", "year", "config"]).track_id.nunique()
        ah["n_refant_avoid"] = [int(cnt.get((x, y, c), 0)) for x, y, c in zip(ah.antenna, ah.year, ah.config)]
        ah = ah.sort_values(["year", "config", "frac_tracks", "antenna"], ascending=[True, True, False, True], kind="stable")
    return ah


def _secs(a: str, b: str):
    try:
        return (dt.datetime.strptime(b, CASA) - dt.datetime.strptime(a, CASA)).total_seconds()
    except (TypeError, ValueError):
        return None


def time_flags(rows):
    """Durations (s) of rows with both a start and an end time, per category."""
    import pandas as pd
    a = _applied(rows)
    a = a[(a.start != "") & (a.end != "")].copy()
    a["duration_s"] = [_secs(s, e) for s, e in zip(a.start, a.end)]
    a = a[a.duration_s.notna() & (a.duration_s >= 0)]
    if not len(a):
        return pd.DataFrame()
    q = a.groupby("category").duration_s.describe(percentiles=[0.1, 0.5, 0.9])
    return q.round(1).reset_index()
