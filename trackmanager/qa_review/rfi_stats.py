"""Where reviewers flag in frequency: occupancy of manual flags in sky-frequency bins.

For each track (all reviews of one track and data type pooled), the applied, non-template flag rows
with an SPW selection become MHz intervals (`spw_freq`). A bin's occupancy is the fraction of
tracks that *observed* it and flagged it. What a track observed: the SPWs of its setup that belong
to its MS type, i.e. the basebands that project's reviewers flag in for that data type (20A-346:
speclines -> A0C0, continuum -> B0D0); see `ms_basebands`.

Two occupancies are kept apart, because whole-SPW flags on 64-128 MHz continuum windows would swamp
the picture: `occ_chan` (channel-range rows only, which localize RFI) and `occ_any` (also whole SPWs).
Splits: configuration, era, calibrator vs target fields, time-limited vs whole-track rows.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from . import flag_corpus as fc
from . import rfi_reference
from .spw_freq import FreqMapper, intervals

F_LO, F_HI, BIN = 950.0, 2050.0, 0.1          # MHz
ERAS = [(0, 2017, "2013-2017"), (2018, 2021, "2018-2021"), (2022, 2023, "2022-2023"), (2024, 9999, "2024+")]
BASEBAND = re.compile(r"#([A-D]0[A-D]0)#")


def nbins() -> int:
    return int(round((F_HI - F_LO) / BIN))


def bin_edges():
    import numpy as np
    return F_LO + BIN * np.arange(nbins() + 1)


def _slice(lo: float, hi: float) -> slice:
    a = int((lo - F_LO) / BIN)
    b = int(-(-(hi - F_LO) // BIN))
    return slice(max(a, 0), min(max(b, a + 1), nbins()))


def track_year(track_id: str, obs_date: str) -> int | None:
    m = re.match(r"^(\d{4})[/-]", obs_date or "")
    if m:
        return int(m.group(1))
    m = re.search(r"\.(\d{5})\.\d+$", track_id or "")
    if m:  # MJD of the SDM name
        import datetime as dt
        return (dt.datetime(1858, 11, 17) + dt.timedelta(days=int(m.group(1)))).year
    return None


def era(year: int | None) -> str:
    for a, b, name in ERAS:
        if year is not None and a <= year <= b:
            return name
    return "unknown"


def baseband_of(spw) -> str:
    """Coverage group of an SPW: baseband and window kind, e.g. 'A0C0:cont' or 'B0D0:line'."""
    m = BASEBAND.search(spw.get("name", ""))
    kind = "cont" if abs(spw["df"]) >= 0.5e6 else "line"
    return f"{m.group(1) if m else '?'}:{kind}"


def ms_basebands(rows, mapper: FreqMapper, min_frac: float = 0.05) -> dict:
    """{(project, dtype): set of coverage groups ('A0C0:line', 'B0D0:cont', ...)} from where that
    project's rows point: what the MS of that data type holds."""
    cnt: dict[tuple, Counter] = defaultdict(Counter)
    for r in rows.itertuples():
        if not r.spw_sel:
            continue
        table, _ = mapper.table(r.track_id, r.project, r.dtype)
        if not table:
            continue
        for spw, _, _ in fc.decode_spw_sel(r.spw_sel):
            if spw in table:
                cnt[(r.project, r.dtype)][baseband_of(table[spw])] += 1
    out = {}
    for key, c in cnt.items():
        total = sum(c.values())
        out[key] = {bb for bb, n in c.items() if n / total >= min_frac}
    return out


def flag_intervals(rows, mapper: FreqMapper):
    """One row per (flag row, SPW piece) with its MHz interval. Also returns per-track setups."""
    import pandas as pd
    out, tables = [], {}
    for r in rows.itertuples():
        key = (r.track_id, r.project, r.dtype)
        if key not in tables:
            tables[key] = mapper.table(r.track_id, r.project, r.dtype)
        table, src = tables[key]
        if not r.spw_sel or not table:
            continue
        ivs, problems = intervals(fc.decode_spw_sel(r.spw_sel), table)
        for lo, hi, spw, whole in ivs:
            out.append({"review_id": r.review_id, "track_id": r.track_id, "project": r.project,
                        "dtype": r.dtype, "config": r.config, "year": track_year(r.track_id, r.obs_date),
                        "applied": r.applied, "is_template": r.is_template, "category": r.category,
                        "role": fc.field_role(r.field), "time_limited": bool(r.scan or r.start or r.end),
                        "spw": spw, "whole_spw": whole, "lo_mhz": lo, "hi_mhz": hi, "map_source": src,
                        "problems": " | ".join(problems)})
        if problems and not ivs:
            out.append({"review_id": r.review_id, "track_id": r.track_id, "project": r.project, "dtype": r.dtype,
                        "config": r.config, "year": track_year(r.track_id, r.obs_date), "applied": r.applied,
                        "is_template": r.is_template, "category": r.category, "role": fc.field_role(r.field),
                        "time_limited": bool(r.scan or r.start or r.end), "spw": None, "whole_spw": None,
                        "lo_mhz": None, "hi_mhz": None, "map_source": src, "problems": " | ".join(problems)})
    return pd.DataFrame(out), tables


def occupancy(rows, ivals, tables, bb_map) -> "pd.DataFrame":
    """Per 0.1 MHz bin: tracks covering it, tracks flagging it, occupancies and splits."""
    import numpy as np
    import pandas as pd
    nb = nbins()
    tracks = rows.drop_duplicates(["track_id", "dtype"])[["track_id", "project", "dtype", "config", "obs_date"]]
    cols = defaultdict(lambda: np.zeros(nb, dtype=np.int32))
    use = ivals[ivals.applied & ~ivals.is_template & ivals.lo_mhz.notna()]
    by_track = {k: g for k, g in use.groupby(["track_id", "dtype"])}
    for t in tracks.itertuples():
        table, _ = tables.get((t.track_id, t.project, t.dtype), (None, "none"))
        if not table:
            continue
        bbs = bb_map.get((t.project, t.dtype))
        cov = np.zeros(nb, bool)
        for s in table.values():
            if bbs and baseband_of(s) not in bbs:
                continue
            cov[_slice(*s.span_mhz)] = True
        if not cov.any():
            continue
        cfg = (t.config or "?").upper().replace("NB", "nB")
        er = era(track_year(t.track_id, t.obs_date))
        masks = defaultdict(lambda: np.zeros(nb, bool))
        for iv in by_track.get((t.track_id, t.dtype), pd.DataFrame()).itertuples():
            sl = _slice(iv.lo_mhz, iv.hi_mhz)
            masks["any"][sl] = True
            if not iv.whole_spw:
                masks["chan"][sl] = True
                masks[f"chan_role_{iv.role}"][sl] = True
                masks["chan_timelimited" if iv.time_limited else "chan_wholetrack"][sl] = True
        groups = ["all", f"cfg_{cfg}", f"era_{er}", f"dtype_{t.dtype}"]
        for g in groups:
            cols[f"ncov_{g}"] += cov
            cols[f"nchan_{g}"] += masks["chan"] & cov
        cols["nany_all"] += masks["any"] & cov
        for k in ("chan_role_calibrator", "chan_role_target", "chan_role_all", "chan_timelimited", "chan_wholetrack"):
            cols[f"n{k}"] += masks[k] & cov
    edges = bin_edges()
    df = pd.DataFrame({"lo_mhz": edges[:-1].round(3), "hi_mhz": edges[1:].round(3)})
    for k in sorted(cols):
        df[k] = cols[k]
    with np.errstate(divide="ignore", invalid="ignore"):
        df["occ_chan"] = np.where(df.ncov_all > 0, df.nchan_all / df.ncov_all, np.nan)
        df["occ_any"] = np.where(df.ncov_all > 0, df.nany_all / df.ncov_all, np.nan)
        for g in [c[len("ncov_"):] for c in df.columns if c.startswith("ncov_") and c != "ncov_all"]:
            df[f"occ_chan_{g}"] = np.where(df[f"ncov_{g}"] > 0, df[f"nchan_{g}"] / df[f"ncov_{g}"], np.nan)
    return df


def bands(occ, survey_bins=None, template_ivals=None, min_occ: float = 0.05, min_cov: int = 20,
          merge_mhz: float = 0.3):
    """Contiguous frequency ranges reviewers flag often (occ_chan >= min_occ where at least min_cov
    tracks observed), with the RFI survey and template coverage alongside."""
    import numpy as np
    import pandas as pd
    hot = occ[(occ.ncov_all >= min_cov) & (occ.occ_chan >= min_occ)]
    groups, cur = [], []
    for i in hot.index:
        if cur and occ.lo_mhz[i] - occ.hi_mhz[cur[-1]] > merge_mhz:
            groups.append(cur)
            cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    res = []
    for g in groups:
        sub = occ.loc[g[0]:g[-1]]
        lo, hi = float(sub.lo_mhz.iloc[0]), float(sub.hi_mhz.iloc[-1])
        peak = sub.loc[sub.occ_chan.idxmax()]
        row = {"lo_mhz": round(lo, 2), "hi_mhz": round(hi, 2), "width_mhz": round(hi - lo, 2),
               "peak_mhz": round(float(peak.lo_mhz + BIN / 2), 2), "occ_chan_peak": round(float(peak.occ_chan), 3),
               "occ_chan_mean": round(float(sub.occ_chan.mean()), 3), "n_tracks_cover": int(peak.ncov_all),
               "n_tracks_flag": int(peak.nchan_all),
               "frac_on_calibrators": round(float(peak.nchan_role_calibrator / max(peak.nchan_all, 1)), 3),
               "frac_time_limited": round(float(peak.nchan_timelimited / max(peak.nchan_all, 1)), 3)}
        for c in sorted(x for x in occ.columns if x.startswith("occ_chan_cfg_") or x.startswith("occ_chan_era_")):
            v = peak[c]
            row[c.replace("occ_chan_", "occ_")] = None if v != v else round(float(v), 3)
        if survey_bins is not None:
            s = survey_bins[(survey_bins.freq_mhz >= lo) & (survey_bins.freq_mhz <= hi)]
            row["survey_occupancy"] = round(float(s.occupancy.max()), 3) if len(s) else None
            row["survey_median_ratio"] = round(float(s.median_ratio.max()), 2) if len(s) else None
        if template_ivals is not None and len(template_ivals):
            t = template_ivals[(template_ivals.lo_mhz < hi) & (template_ivals.hi_mhz > lo)]
            row["template_rows"] = "; ".join(sorted({f"{p}:{d} spw {s}" for p, d, s in
                                                      zip(t.project, t.dtype, t.spw_label)}))
        row["known_source"] = "; ".join(rfi_reference.known_sources(lo, hi))
        res.append(row)
    out = pd.DataFrame(res)
    return out.sort_values("occ_chan_peak", ascending=False).reset_index(drop=True) if len(out) else out


def template_rows(tabs_rows, mapper: FreqMapper):
    """The template flag rows (reviewer TEMPLATE, or a description saying template) per project,
    data type and correlator setup: how often reviewers left each one ticked, the MHz interval it
    flags in that setup, and how many tracks of that setup it does not fit (an SPW the setup lacks,
    or channels past the SPW's end: the template was written for another setup)."""
    import pandas as pd
    t = tabs_rows[tabs_rows.is_template & (tabs_rows.spw != "")]
    out = []
    for (project, dtype, spw, desc), g in t.groupby(["project", "dtype", "spw", "desc"]):
        per_setup = defaultdict(lambda: {"tracks": set(), "applied": set(), "misfit": set(), "iv": Counter()})
        for r in g.itertuples():
            sig = mapper.signature(r.track_id, project)
            d = per_setup[sig]
            d["tracks"].add(r.track_id)
            if r.applied:
                d["applied"].add(r.track_id)
            table, _ = mapper.table(r.track_id, project, dtype)
            if not table or not r.spw_sel:
                continue
            ivs, problems = intervals(fc.decode_spw_sel(r.spw_sel), table)
            if problems:
                d["misfit"].add(r.track_id)
            for lo, hi, s, whole in ivs:   # 0.1 MHz: Doppler tracking moves line windows a little
                d["iv"][(round(lo, 1), round(hi, 1), s)] += 1
        for sig, d in per_setup.items():
            n, n_on = len(d["tracks"]), len(d["applied"])
            by_spw = {}
            for (lo, hi, s), c in d["iv"].most_common():
                by_spw.setdefault(s, (lo, hi, s))       # the commonest interval of each SPW piece
            for lo, hi, s in by_spw.values() or [(None, None, None)]:
                out.append({"project": project, "dtype": dtype, "setup": sig, "desc": desc, "spw_label": spw,
                            "n_tracks": n, "n_tracks_applied": n_on,
                            "frac_applied": round(n_on / n, 3) if n else None,
                            "n_tracks_misfit": len(d["misfit"]), "lo_mhz": lo, "hi_mhz": hi})
    return pd.DataFrame(out)


def lookup(fmin: float, fmax: float, occ, bands_df=None, survey_bands=None) -> dict:
    """What the reference says about fmin..fmax (MHz): the agent's `rfi_history` tool."""
    sub = occ[(occ.hi_mhz > fmin) & (occ.lo_mhz < fmax)]
    res = {"range_mhz": [fmin, fmax], "status": "COMPLETE" if len(sub) else "UNAVAILABLE"}
    if len(sub):
        res.update(max_occ_chan=round(float(sub.occ_chan.max()), 3), mean_occ_chan=round(float(sub.occ_chan.mean()), 3),
                   n_tracks_cover=int(sub.ncov_all.max()))
        res["by_config"] = {c.replace("occ_chan_cfg_", ""): round(float(sub[c].max()), 3)
                            for c in sub.columns if c.startswith("occ_chan_cfg_") and sub[c].notna().any()}
    for name, df in (("manual_flag_bands", bands_df), ("survey_bands", survey_bands)):
        if df is not None and len(df):
            hit = df[(df.lo_mhz < fmax) & (df.hi_mhz > fmin)]
            res[name] = hit.head(5).to_dict("records")
    res["known_sources"] = rfi_reference.known_sources(fmin, fmax)
    return res
