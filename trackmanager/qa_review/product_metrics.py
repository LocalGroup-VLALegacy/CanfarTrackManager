"""Numbers from one set of pipeline products (a products folder, or the products tar), for review.

`compute(src)` -> a JSON-able dict, one section per product. Every section carries `status`:
COMPLETE, PARTIAL (some inputs missing or unreadable) or UNAVAILABLE (none): a check that could
not run is never reported as a clean one. The module measures and does not judge: thresholds live
in docs/qa_review/thresholds.yaml and guidelines.md.

Sections:
  inventory    which expected products are present
  aqua         pipeline_aquareport.xml: per-stage QA scores, applycal flagged fractions
  weblog       weblog.tgz stage pages: title, QA scores and reasons, notifications, tables
  manual_flags manual_flagging.txt rows, and whether each fits this track's SPW setup
  spw          spw_definitions.npy (the exact per-SPW frequencies)
  delays, bandpass, gains   final caltables (final_caltable_txt/): per-antenna statistics and
               robust z-scores against the array
  spectra      calibrator and target amp-vs-channel (scan_plots_txt/*_amp_chan.txt): narrow
               spikes above the local median, in MHz; HI-window spikes on targets are kept apart
               (`possible_line`): a target's own HI/OH at its velocities (target_velocity_ranges.ecsv), or HI windows
  time         amp-vs-time per field: outlier integrations, as CASA time ranges
  antennas     calibrator amp per antenna (amp_ant1): antennas off the array median
  uvresid      calibrator residual amplitude vs uv distance: scatter and outlier baselines
  weights      visibility weight outliers after statwt (ReductionPipeline's
               products/weight_outliers.json: infinite and >100-sigma weights per SPW and scan, and the
               "hub" antenna of each scan); UNAVAILABLE for products made before that check existed
  casa_logs    SEVERE / WARN counts and known failure signatures

Tarballs are read in place (tarfile seeks over the members it skips); FITS images are never read.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import tarfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

from . import flag_corpus as fc
from .spw_freq import intervals, load_spw_definitions, table_from_spw_definitions

# Bump when a section's output changes: cached metrics of an older version are recomputed.
METRICS_VERSION = 5
# A CanfarTrackManager iteration folder: calibrated/products/<EB>/iter_<n>/
ITER_DIR = re.compile(r"^iter_(\d+)$")


def source_name(src) -> str:
    """A product set's unique name: the tar or folder name, or `<EB>__iter_<n>` for an iteration
    folder (whose own name repeats across EBs)."""
    src = Path(src)
    return f"{src.parent.name}__{src.name}" if ITER_DIR.match(src.name) else src.name


TXT_COLS = ["x", "y", "chan", "scan", "field", "ant1", "ant2", "ant1name", "ant2name", "time", "freq",
            "spw", "corr", "obs"]
MJD0 = dt.datetime(1858, 11, 17)
EXPECTED = ["pipeline_aquareport.xml", "weblog.tgz", "manual_flagging.txt", "spw_definitions.npy",
            "casa_pipescript.py", "final_caltable_txt/", "scan_plots_txt/", "uvresid_plots/",
            "quicklook_imaging/", "weight_outliers.json"]
LOG_SIGNATURES = {
    "no_unflagged_data": r"[Nn]o unflagged data|Found no unflagged|All data.*flagged|entirely flagged",
    "insufficient_antennas": r"[Ii]nsufficient unflagged antennas|too few antennas",
    "fluxscale_failure": r"fluxscale.*(fail|error|exception)|[Nn]o flux density.*determined",
    "solve_failure": r"(gaincal|bandpass).*(fail|exception)|[Ss]olution.*failed",
    "exception": r"raised an exception|Traceback",
    "memory": r"MemoryError|[Oo]ut of memory|std::bad_alloc",
    "missing_file": r"[Nn]o such file|not found",
}
# The current ReductionPipeline writes ECSV: scan plots one file per field and scan
# (scan_plots_txt/field_<F>_<kind>.scan_<N>.ecsv), caltables one per antenna or SPW
# (final_caltable_txt/<vis>.<stage>.<table>_<x>_<y>_ant<N>.ecsv). Products presents each group under
# the older plotms text name (field_<F>_<kind>.txt, ..._ant<N>.txt) so every reader works on both.
SCAN_KINDS = ("ampresid_uvwave", "amp_uvdist", "amp_chan", "amp_time", "amp_ant1", "amp_phase",
              "phase_uvdist", "phase_chan", "phase_time", "phase_ant1")
SCAN_ECSV = re.compile(rf"^scan_plots_txt/field_(.+)_({'|'.join(SCAN_KINDS)})\.scan_(\d+)\.ecsv$")
SCAN_TXT = re.compile(rf"^scan_plots_txt/field_(.+)_({'|'.join(SCAN_KINDS)})\.scan_(\d+)\.txt$")   # 2023-24 exports
CAL_ECSV = re.compile(r"^final_caltable_txt/.*\.([A-Za-z0-9]+_(freq|time)_[a-z]+)_(?:ant|spw)\d+\.ecsv$")
# Lines a target can show in L band (rest GHz; ReductionPipeline lband_pipeline/spw_setup.py
# linerest_dict_GHz). Radio recombination lines are left out: faint in these galaxies, and masking
# ~26 of them would hide real RFI across the band.
TARGET_LINES_GHZ = {"HI": 1.420405752, "OH1612": 1.612231, "OH1665": 1.66540180, "OH1667": 1.66735900,
                    "OH1720": 1.72053}
C_KMS = 299792.458
# CASA's flagcmd raises this when no unapplied commands exist; harmless, listed to be ignored.
BENIGN_SEVERE = [r"There are no unapplied flags in the input"]


def mjds_to_casa(t: float) -> str:
    return (MJD0 + dt.timedelta(seconds=float(t))).strftime("%Y/%m/%d/%H:%M:%S")


# ---- access to a products folder or tar ---------------------------------------------------------
class Products:
    """Uniform read access to `products/` inside a folder or a tar. Names are relative to products/."""

    def __init__(self, src):
        self.src = Path(src)
        self.tar = None
        self.members: dict[str, object] = {}
        if self.src.is_dir():
            base = self.src / "products" if (self.src / "products").is_dir() else self.src
            self.base = base
            for p in base.rglob("*"):
                if p.is_file():
                    self.members[str(p.relative_to(base))] = p
        else:
            self.tar = tarfile.open(self.src, "r:")
            for m in self.tar:          # headers only: the data of skipped members is seeked over
                if m.isfile():
                    name = m.name.split("products/", 1)[-1] if "products/" in m.name else m.name
                    self.members[name] = m
        # CanfarTrackManager iterations keep the applied flags in inputs/
        if "manual_flagging.txt" not in self.members and "inputs/manual_flagging.txt" in self.members:
            self.members["manual_flagging.txt"] = self.members["inputs/manual_flagging.txt"]
        self.virtual: dict[str, tuple[str, list[str]]] = {}     # old .txt name -> (x column, ECSV members)
        for n in sorted(self.members):
            m = SCAN_ECSV.match(n) or SCAN_TXT.match(n)
            if m:
                # per-scan text exports read as they are (x None); ECSV through read_ecsv
                v, x = f"scan_plots_txt/field_{m[1]}_{m[2]}.txt", None if n.endswith(".txt") else m[2].split("_")[-1]
            else:
                m = CAL_ECSV.match(n)
                if not m:
                    continue
                v, x = n[:-len(".ecsv")] + ".txt", m[2]
            if v not in self.members:                            # a real text export wins
                self.virtual.setdefault(v, (x, []))[1].append(n)

    def names(self, prefix="", suffix=""):
        return sorted(n for n in (*self.members, *self.virtual) if n.startswith(prefix) and n.endswith(suffix))

    def has(self, name):
        if name.endswith("/"):
            return any(n.startswith(name) for n in self.members)
        return name in self.members or name in self.virtual

    def table(self, name):
        """A plot or caltable export as a TXT_COLS DataFrame, from a text export or its ECSV files."""
        if name not in self.virtual:
            return read_txt(self.text(name))
        import pandas as pd
        x, parts = self.virtual[name]
        frames = [read_txt(self.text(n)) if x is None else read_ecsv(self.text(n), x) for n in parts]
        return pd.concat([f for f in frames if len(f)] or frames[:1], ignore_index=True)

    def read(self, name) -> bytes:
        m = self.members[name]
        if self.tar is None:
            return Path(m).read_bytes()
        return self.tar.extractfile(m).read()

    def text(self, name) -> str:
        return self.read(name).decode(errors="replace")

    def close(self):
        if self.tar is not None:
            self.tar.close()


def read_txt(text: str):
    """A plotms text export -> DataFrame (TXT_COLS)."""
    import pandas as pd
    df = pd.read_csv(io.StringIO(text), sep=r"\s+", comment="#", header=None, names=TXT_COLS,
                     engine="c", dtype={"ant1name": str, "ant2name": str, "corr": str})
    return df


def read_ecsv(text: str, x: str):
    """One ECSV export of the current pipeline -> DataFrame with the TXT_COLS of read_txt: `y` is the
    plotted quantity (the last column), `x` the named axis column; absent columns are NaN."""
    import pandas as pd
    body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    df = pd.read_csv(io.StringIO(body), sep=r"\s+", quotechar='"', engine="c",
                     dtype={"ant1name": str, "ant2name": str, "corr": str})
    out = pd.DataFrame(index=df.index)
    out["x"] = df[x] if x in df else float("nan")
    out["y"] = df[df.columns[-1]]
    for c in TXT_COLS[2:]:
        out[c] = df[c] if c in df else float("nan")
    return out


def target_line_windows(p: "Products", margin_kms: float = 50.0) -> dict[str, list[tuple[float, float, str]]]:
    """{target: [(lo_MHz, hi_MHz, line)]} from target_velocity_ranges.ecsv (the pipeline's velocity
    range per target, written for HI): each target's range, widened by `margin_kms` for frame and
    convention, applied to every line in TARGET_LINES_GHZ. Empty when the products lack the file."""
    if not p.has("target_velocity_ranges.ecsv"):
        return {}
    import pandas as pd
    body = "\n".join(x for x in p.text("target_velocity_ranges.ecsv").splitlines() if not x.startswith("#"))
    t = pd.read_csv(io.StringIO(body), sep=r"\s+", quotechar='"')
    out: dict[str, list] = {}
    for r in t.itertuples():
        for line, f0 in TARGET_LINES_GHZ.items():
            hi = f0 * 1e3 * (1 - (r.vlow_kms - margin_kms) / C_KMS)
            lo = f0 * 1e3 * (1 - (r.vhigh_kms + margin_kms) / C_KMS)
            out.setdefault(str(r.target), []).append((lo, hi, line))
    return out


def _status(n_ok: int, n_total: int) -> str:
    if n_total == 0 or n_ok == 0:
        return "UNAVAILABLE"
    return "COMPLETE" if n_ok == n_total else "PARTIAL"


def _robust_z(values: dict) -> dict:
    """{key: robust z of value against the others} (median / 1.4826*MAD)."""
    import numpy as np
    keys = list(values)
    v = np.array([values[k] for k in keys], float)
    ok = np.isfinite(v)
    if ok.sum() < 4:
        return {k: None for k in keys}
    med = np.median(v[ok])
    mad = 1.4826 * np.median(np.abs(v[ok] - med)) or 1e-12
    return {k: (None if not np.isfinite(x) else round(float((x - med) / mad), 2)) for k, x in zip(keys, v)}


def _ant(name: str) -> str:
    return str(name).split("@")[0]


# ---- sections ------------------------------------------------------------------------------------
def _score(v):
    return None if v in (None, "", "None", "Undefined") else float(v)


def aqua(p: Products) -> dict:
    """Stage scores, QA metrics and the target's flagged fraction from pipeline_aquareport.xml.
    Reads the older layout (Score / Metric on each Stage) and pipeline 2025.1's (RepresentativeScore
    and SubScore/Metric under each Stage, plus ObservationSummary)."""
    if not p.has("pipeline_aquareport.xml"):
        return {"status": "UNAVAILABLE"}
    root = ET.fromstring(p.read("pipeline_aquareport.xml"))
    stages, metrics = [], []
    per_stage = root.find("QaPerStage")
    for st in (list(per_stage) if per_stage is not None else []):
        n, task = int(st.get("Number")), st.get("Name")
        rep = st.find("RepresentativeScore")
        score = _score(st.get("Score")) if st.get("Score") is not None else \
            (_score(rep.get("Score")) if rep is not None else None)
        stages.append({"n": n, "task": task, "score": score,
                       "reason": rep.get("Reason") if rep is not None else None})
        for m in st.findall("Metric"):                      # older layout
            metrics.append({"stage": n, "task": task, "name": m.get("Name"), "value": m.get("Value"),
                            "score": m.get("QaScore"), "message": m.get("QaMessage")})
        for sub in st.findall("SubScore"):                  # 2025.1
            for m in sub.findall("Metric") or [None]:
                metrics.append({"stage": n, "task": task, "name": m.get("Name") if m is not None else None,
                                "value": m.get("Value") if m is not None else None,
                                "score": _score(sub.get("Score")), "message": sub.get("Reason")})
    summ = root.find("QaSummary")
    get = lambda k: summ.findtext(k) if summ is not None else None
    msgs = [x["message"] or "" for x in metrics] + [s_["reason"] or "" for s_ in stages]
    rx = re.compile(r"newly flagged.*?for a total of ([0-9.]+)%")
    hit = next((rx.search(t) for t in msgs if "TARGET" in t and rx.search(t)), None) or rx.search(" ".join(msgs))
    obs = root.find("ObservationSummary")
    flagdata = {}
    if obs is not None and obs.find("FlaggedFraction/Flagdata") is not None:
        flagdata = {e.tag: _score(e.text) for e in obs.find("FlaggedFraction/Flagdata")}
    statwt = {e.get("name"): _score(e.text) for e in (obs.findall("FlaggedFraction/StatWt/Target") if obs is not None else [])}
    return {"status": "COMPLETE", "casa_version": get("CasaVersion"), "pipeline_version": get("PipelineVersion"),
            "processing_time": get("ProcessingTime"), "stages": stages, "metrics": metrics,
            "target_total_flagged_pct": float(hit.group(1)) if hit else None,
            "min_stage_score": min((s_["score"] for s_ in stages if s_["score"] is not None), default=None),
            "flagdata_fractions": flagdata, "statwt_flagged_fraction": statwt}


_TAG = re.compile(r"<[^>]+>")


def _clean(s: str) -> str:
    import html
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub(" ", s))).strip()


def weblog(p: Products, max_rows: int = 40) -> dict:
    """Per stage page: number, title, QA scores and reasons, notifications, tables."""
    import warnings

    import pandas as pd
    if not p.has("weblog.tgz"):
        return {"status": "UNAVAILABLE"}
    out = []
    with tarfile.open(fileobj=io.BytesIO(p.read("weblog.tgz")), mode="r:gz") as tf:
        for m in tf:
            mm = re.search(r"/html/stage(\d+)/t2-4m_details\.html$", m.name)
            if not mm or not m.isfile():
                continue
            s = tf.extractfile(m).read().decode(errors="replace")
            title = _clean((re.search(r"<h1>(.*?)</h1>", s, re.S) or re.search(r"<title>(.*?)</title>", s, re.S) or [None, ""])[1])
            qa = []
            qa_part = s[s.find("Pipeline QA"):] if "Pipeline QA" in s else ""
            qa_part = qa_part[:qa_part.find("</table>")] if "</table>" in qa_part else qa_part   # not the stage's own tables (statwt)
            for sc, reason in re.findall(r"<td[^>]*>\s*(-?[0-9]\.[0-9]+)\s*</td>\s*<td[^>]*>(.*?)</td>", qa_part, re.S):
                qa.append({"score": float(sc), "reason": _clean(reason)[:400]})
            notes = []
            for kind, body in re.findall(r"<strong>\s*(Warning|Error|Attention|Info)!?\s*</strong>(.*?)</div>", s, re.S):
                notes.append({"level": kind.lower(), "text": _clean(body)[:400]})
            tables = []
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    for t in pd.read_html(io.StringIO(s)):
                        t.columns = [" ".join(str(c) for c in (col if isinstance(col, tuple) else (col,))
                                              if "Unnamed" not in str(c)).strip() for col in t.columns]
                        tables.append({"columns": list(t.columns), "rows": t.head(max_rows).astype(str).values.tolist(),
                                       "n_rows": len(t)})
            except (ValueError, ImportError):
                pass
            num = int(mm.group(1))
            out.append({"n": num, "title": re.sub(r"^\d+\.\s*", "", title), "page": f"weblog/html/stage{num}/t2-4m_details.html",
                        "qa": qa, "notifications": notes, "tables": tables})
    out.sort(key=lambda x: x["n"])
    return {"status": "COMPLETE" if out else "UNAVAILABLE", "stages": out,
            "n_warnings": sum(n["level"] in ("warning", "error") for st in out for n in st["notifications"])}


def spw_section(p: Products) -> tuple[dict, dict | None]:
    if not p.has("spw_definitions.npy"):
        return {"status": "UNAVAILABLE"}, None
    defs = load_spw_definitions(p.read("spw_definitions.npy"))
    table, same = table_from_spw_definitions(defs)
    return {"status": "COMPLETE", "ms_ids_equal_sdm_index": same,
            "spws": [{"spw": k, "label": s["label"], "name": s["name"], "sdm_index": s["sdm_index"],
                      "f0_hz": s["f0"], "df_hz": s["df"], "nchan": s["nchan"], "chan_khz": round(abs(s["df"]) / 1e3, 4),
                      "lo_mhz": round(s.span_mhz[0], 4), "hi_mhz": round(s.span_mhz[1], 4)}
                     for k, s in sorted(table.items())]}, table


def manual_flags(p: Products, table: dict | None) -> dict:
    if not p.has("manual_flagging.txt"):
        return {"status": "UNAVAILABLE"}
    rows = fc.parse_manual_flagging(p.text("manual_flagging.txt"))
    out = []
    for r in rows:
        sel = fc.parse_spw(r["spw"])
        fit = []
        ivs = []
        if table is not None and sel:
            iv, fit = intervals(sel, table)
            ivs = [[round(a, 4), round(b, 4)] for a, b, _, _ in iv]
        out.append({"desc": r["desc"], "template": r["reviewer"] == "TEMPLATE" or "template" in r["desc"].lower(),
                    "field": r["field"], "scan": r["scan"], "spw": r["spw"], "antenna": r["antenna"],
                    "timerange": "~".join(x for x in (r["start"], r["end"]) if x), "corr": r["corr"],
                    "mhz": ivs, "setup_problems": fit})
    return {"status": "COMPLETE", "n_rows": len(out), "rows": out,
            "n_rows_not_fitting_setup": sum(bool(r["setup_problems"]) for r in out)}


def _caltable_files(p: Products, kind: str):
    rx = re.compile(rf"final_caltable_txt/.*\.{kind}_(?:ant|spw)(\d+)\.txt$")
    return [(n, int(rx.search(n).group(1))) for n in p.names("final_caltable_txt/") if rx.search(n)]


def delays(p: Products) -> dict:
    files = _caltable_files(p, r"finaldelay_freq_delay")
    if not files:
        return {"status": "UNAVAILABLE"}
    per_ant, ok = {}, 0
    for name, _ in files:
        try:
            d = p.table(name)
        except Exception:      # a malformed export: counted, not fatal
            continue
        ok += 1
        if len(d):
            per_ant[_ant(d.ant1name.iloc[0])] = float(d.y.abs().max())
    z = _robust_z(per_ant)
    return {"status": _status(ok, len(files)), "max_abs_delay_ns": {a: round(v, 3) for a, v in sorted(per_ant.items())},
            "z": z, "array_max_ns": round(max(per_ant.values()), 3) if per_ant else None}


def _running_median(y, w):
    import pandas as pd
    return pd.Series(y).rolling(w, center=True, min_periods=max(3, w // 3)).median().to_numpy()


def _chan_z(chan, y, w=15):
    """(sorted channels, robust z of y against its running median)."""
    import numpy as np
    order = np.argsort(chan)
    chan, y = np.asarray(chan)[order], np.asarray(y, float)[order]
    if len(y) < 8:
        return chan, np.zeros(len(y))
    med = _running_median(y, min(w, max(5, len(y) // 4)))
    resid = y - med
    # a floor of 0.1% of the level: a few channels with near-identical values give a MAD of ~0
    sig = max(1.4826 * float(np.nanmedian(np.abs(resid - np.nanmedian(resid)))), 1e-3 * abs(float(np.nanmedian(y))), 1e-12)
    return chan, resid / sig


def gap_clusters(chan_ranges, island_max: int = 16) -> list[dict]:
    """Interior flagged gaps of one field's SPW (between its first and last channel), joined when the
    unflagged island between them is at most `island_max` channels: [{"lo", "hi", "islands"}]."""
    out = []
    for (a0, a1), (b0, b1) in zip(chan_ranges, chan_ranges[1:]):
        gap = [a1 + 1, b0 - 1]
        if out and (gap[0] - out[-1]["hi"] - 1) <= island_max:
            out[-1]["islands"].append([out[-1]["hi"] + 1, gap[0] - 1])
            out[-1]["hi"] = gap[1]
        else:
            out.append({"lo": gap[0], "hi": gap[1], "islands": []})
    return out


def _spikes(chan, freq_ghz, y, w=15, k=6.0, min_frac=0.05):
    """Channels where y rises k robust sigmas above its running median (and by min_frac of it),
    merged into ranges: [(c0, c1, f_lo_MHz, f_hi_MHz, peak_z)]."""
    import numpy as np
    order = np.argsort(chan)
    chan, freq_ghz, y = np.asarray(chan)[order], np.asarray(freq_ghz)[order], np.asarray(y, float)[order]
    if len(y) < 8:
        return []
    med = _running_median(y, min(w, max(5, len(y) // 4)))
    resid = y - med
    # the same floor as _chan_z: a flat bandpass gives a MAD of ~0 and absurd z
    sig = max(1.4826 * float(np.nanmedian(np.abs(resid - np.nanmedian(resid)))), 1e-3 * abs(float(np.nanmedian(y))), 1e-12)
    z = resid / sig
    hit = (z > k) & (resid > min_frac * np.abs(med))
    out, cur = [], None
    for i in np.where(hit)[0]:
        if cur and chan[i] - cur[1] <= 1:
            cur[1], cur[3], cur[4] = chan[i], freq_ghz[i], max(cur[4], z[i])
        else:
            if cur:
                out.append(cur)
            cur = [chan[i], chan[i], freq_ghz[i], freq_ghz[i], z[i]]
    if cur:
        out.append(cur)
    return [(int(a), int(b), round(float(min(f, g)) * 1e3, 4), round(float(max(f, g)) * 1e3, 4), round(float(zz), 1))
            for a, b, f, g, zz in out]


def ranges(values) -> list[list[int]]:
    """[0,1,2,5,6] -> [[0,2],[5,6]]"""
    out = []
    for v in sorted(int(x) for x in values):
        if out and v == out[-1][1] + 1:
            out[-1][1] = v
        else:
            out.append([v, v])
    return out


def bandpass(p: Products, table: dict | None) -> dict:
    """Per SPW: antennas whose normalized BP amplitude departs from the array (median |ant/array-1|,
    robust z), BP phase scatter per antenna, and channel spikes in the array-median amplitude."""
    import numpy as np
    files = _caltable_files(p, r"finalBPcal_freq_amp")
    if not files:
        return {"status": "UNAVAILABLE"}
    res, ok = {}, 0
    for name, spw in sorted(files, key=lambda x: x[1]):
        try:
            d = p.table(name)
        except Exception:
            continue
        ok += 1
        d["ant"] = d.ant1name.map(_ant)
        dev, phase_rms = {}, {}
        spikes = []
        for corr, g in d.groupby("corr"):
            piv = g.pivot_table(index="chan", columns="ant", values="y", aggfunc="mean")
            norm = piv / piv.median()
            arr = norm.median(axis=1)
            for ant in norm.columns:
                v = float(np.nanmedian(np.abs(norm[ant] / arr - 1)))
                dev[ant] = max(dev.get(ant, 0.0), v)
            freq = g.groupby("chan").freq.first().reindex(arr.index).to_numpy()
            spikes += [{"corr": str(corr), "chan": [a, b], "mhz": [lo, hi], "z": zz}
                       for a, b, lo, hi, zz in _spikes(arr.index.to_numpy(), freq, arr.to_numpy())]
        nchan_seen = int(d.chan.nunique())
        nchan = table[spw]["nchan"] if table and spw in table else None
        ph_name = name.replace("finalBPcal_freq_amp", "finalBPcal_freq_phase")
        if p.has(ph_name):
            try:
                ph = p.table(ph_name)
                ph["ant"] = ph.ant1name.map(_ant)
                for (ant, corr), g in ph.groupby(["ant", "corr"]):
                    y = g.sort_values("chan").y.to_numpy()
                    r = y - _running_median(y, 9)
                    phase_rms[ant] = max(phase_rms.get(ant, 0.0), float(np.nanstd(r)))
            except Exception:
                pass
        z = _robust_z(dev)
        res[str(spw)] = {"n_ant": len(dev), "chan_unflagged": nchan_seen, "nchan": nchan,
                         "frac_chan_flagged": round(1 - nchan_seen / nchan, 3) if nchan else None,
                         "amp_dev": {a: round(v, 4) for a, v in sorted(dev.items())},
                         "amp_dev_z": z, "phase_rms_deg": {a: round(v, 2) for a, v in sorted(phase_rms.items())},
                         "phase_rms_z": _robust_z(phase_rms), "array_amp_spikes": spikes}
    return {"status": _status(ok, len(files)), "spws": res}


def _wrap(d):
    import numpy as np
    return (np.asarray(d) + 180) % 360 - 180


def scan_times(p: Products) -> list[tuple[int, float, float]]:
    """[(scan, first time, last time)] (MJD seconds) from the amp_time exports of every field."""
    if getattr(p, "_scan_times", None) is None:
        spans = {}
        for name in p.names("scan_plots_txt/", "_amp_time.txt"):
            try:
                d = p.table(name)
            except Exception:
                continue
            for scan, g in d.groupby("scan"):
                lo, hi = float(g.x.min()), float(g.x.max())
                a, b = spans.get(int(scan), (lo, hi))
                spans[int(scan)] = (min(a, lo), max(b, hi))
        p._scan_times = sorted((k, a, b) for k, (a, b) in spans.items())
    return p._scan_times


def time_to_scan(t: float, scans: list[tuple[int, float, float]], slack: float = 60.0):
    """The scan holding time t (within `slack` s), else None."""
    for scan, a, b in scans:
        if a - slack <= t <= b + slack:
            return scan
    return None


def gains(p: Products) -> dict:
    """Per antenna and gain table: phase scatter and largest jump (deg), amplitude scatter and
    largest excursion (fraction); robust z against the array; worst times as CASA strings."""
    import numpy as np
    out = {}
    for kind, quantity in (("finalphasegaincal_time_phase", "phase"), ("phaseshortgaincal_time_phase", "phase"),
                           ("finalBPinitialgain_time_phase", "phase"), ("finalampgaincal_time_amp", "amp")):
        files = _caltable_files(p, kind)
        if not files:
            out[kind] = {"status": "UNAVAILABLE"}
            continue
        stat, worst, ok = defaultdict(dict), {}, 0
        devs = []       # (antenna, time, spw, deviation): which solutions are off, for scan-limited rows
        for name, _ in files:
            try:
                d = p.table(name)
            except Exception:
                continue
            ok += 1
            if not len(d):
                continue
            ant = _ant(d.ant1name.iloc[0])
            for (spw, corr), g in d.groupby(["spw", "corr"]):
                g = g.sort_values("x")
                y = g.y.to_numpy(float)
                dev = _wrap(y - np.median(y)) if quantity == "phase" else (y / np.median(y) - 1 if np.median(y) else y * 0)
                devs += [(ant, float(t_), int(spw), float(v_)) for t_, v_ in zip(g.x.to_numpy(), dev)]
                if quantity == "phase":
                    jump = np.abs(_wrap(np.diff(y))) if len(y) > 1 else np.array([0.0])
                    scatter = float(np.std(_wrap(y - np.median(y))))
                    big = float(jump.max())
                    t = g.x.to_numpy()[1:][int(jump.argmax())] if len(y) > 1 else g.x.iloc[0]
                else:
                    rel = y / np.median(y) - 1 if np.median(y) else y * 0
                    scatter = float(np.std(rel))
                    big = float(np.abs(rel).max())
                    t = g.x.to_numpy()[int(np.abs(rel).argmax())]
                key = ant
                if big > stat[key].get("max_step", -1):
                    worst[key] = {"spw": int(spw), "corr": str(corr), "time": mjds_to_casa(t)}
                stat[key]["scatter"] = max(stat[key].get("scatter", 0.0), scatter)
                stat[key]["max_step"] = max(stat[key].get("max_step", 0.0), big)
        sc = {a: v["scatter"] for a, v in stat.items()}
        st = {a: v["max_step"] for a, v in stat.items()}
        # solutions off by 5 robust sigma of the whole table, mapped to scans
        bad = {}
        if devs:
            v = np.array([x[3] for x in devs])
            sig = 1.4826 * float(np.median(np.abs(v - np.median(v)))) or 1e-12
            scans = scan_times(p)
            for ant, t_, spw, d_ in devs:
                if abs(d_) > 5 * sig:
                    b = bad.setdefault(ant, {"scans": set(), "spws": set(), "n_bad": 0})
                    b["n_bad"] += 1
                    b["spws"].add(spw)
                    sc_ = time_to_scan(t_, scans)
                    if sc_ is not None:
                        b["scans"].add(sc_)
        out[kind] = {"status": _status(ok, len(files)), "quantity": quantity,
                     "scatter": {a: round(v, 4) for a, v in sorted(sc.items())}, "scatter_z": _robust_z(sc),
                     "max_step": {a: round(v, 4) for a, v in sorted(st.items())}, "max_step_z": _robust_z(st),
                     "worst": worst, "bad_solutions": {a: {"scans": sorted(b["scans"]), "spws": sorted(b["spws"]),
                                                            "n_bad": b["n_bad"]} for a, b in sorted(bad.items())}}
    oks = [v["status"] for v in out.values()]
    return {"status": "UNAVAILABLE" if all(s == "UNAVAILABLE" for s in oks) else
            ("COMPLETE" if all(s == "COMPLETE" for s in oks) else "PARTIAL"), "tables": out}


def _field_of(name: str, suffix: str) -> str:
    return re.sub(rf"^scan_plots_txt/field_(.*)_{suffix}\.txt$", r"\1", name)


def spectra(p: Products, table: dict | None) -> dict:
    """Narrow spikes in each field's baseline- and time-averaged amp vs channel (RR, LL), per SPW."""
    names = p.names("scan_plots_txt/", "_amp_chan.txt")
    if not names:
        return {"status": "UNAVAILABLE"}
    labels = {k: s.get("label", "") for k, s in (table or {}).items()}
    windows = target_line_windows(p)
    fields, ok = {}, 0
    for name in names:
        field = _field_of(name, "amp_chan")
        try:
            d = p.table(name)
        except Exception:
            continue
        ok += 1
        role = fc.field_role(field)
        d = d[d["corr"].isin(["RR", "LL"])]
        found, coverage, gaps, edges = [], {}, {}, []
        for (spw, corr), g in d.groupby(["spw", "corr"]):
            g = g.groupby("chan").agg(y=("y", "mean"), freq=("freq", "first")).reset_index()
            nchan = table[spw]["nchan"] if table and spw in table else None
            cr = ranges(g.chan)
            coverage[str(spw)] = {"chan_present": int(len(g)), "nchan": nchan, "chan_ranges": cr}
            # RFI the pipeline flagged in part: gap clusters, and deviations of either sign at their
            # edges or on the islands between them
            gc = gap_clusters(cr)
            if gc:
                gaps.setdefault(int(spw), gc)
                ch, z = _chan_z(g.chan.to_numpy(), g.y.to_numpy())
                for c_, z_ in zip(ch, z):
                    if abs(z_) >= 6.0 and any(x["lo"] - 3 <= c_ <= x["hi"] + 3 for x in gc):
                        edges.append({"spw": int(spw), "chan": int(c_), "z": round(float(z_), 1), "corr": corr})
            for a, b, lo, hi, z in _spikes(g.chan.to_numpy(), g.freq.to_numpy(), g.y.to_numpy()):
                lab = labels.get(spw, "")
                lines = []
                if role == "target" and field in windows:      # the target's own velocities, any SPW
                    lines = sorted({ln for wlo, whi, ln in windows[field] if lo <= whi and hi >= wlo})
                elif role == "target" and lab.upper().startswith("HI"):   # no velocity file: HI windows
                    lines = ["HI"]
                found.append({"spw": int(spw), "label": lab, "corr": corr, "chan": [a, b], "mhz": [lo, hi],
                              "z": z, "kind": "possible_line" if lines else "spike", "lines": lines})
        fields[field] = {"role": role, "spikes": found, "coverage": coverage, "gap_clusters": gaps, "edges": edges}
    # Merge across fields: the same frequency in many fields is persistent RFI, not a one-off.
    merged = defaultdict(lambda: {"fields": set(), "roles": set(), "z": 0.0, "mhz": [1e9, 0], "spw": None,
                                  "chan": [1e9, -1], "kinds": set(), "lines": set()})
    for f, v in fields.items():
        for s in v["spikes"]:
            key = (s["spw"], round(s["mhz"][0], 1))
            m = merged[key]
            m["fields"].add(f)
            m["roles"].add(v["role"])
            m["z"] = max(m["z"], s["z"])
            m["mhz"] = [min(m["mhz"][0], s["mhz"][0]), max(m["mhz"][1], s["mhz"][1])]
            m["chan"] = [min(m["chan"][0], s["chan"][0]), max(m["chan"][1], s["chan"][1])]
            m["spw"], m["label"] = s["spw"], s["label"]
            m["kinds"].add(s["kind"])
            m["lines"].update(s.get("lines", []))
    n_targets = sum(v["role"] == "target" for v in fields.values())
    # Which targets observed each SPW: VVINGS targets can use different SPW sets in one track.
    observed = defaultdict(set)
    for f, v in fields.items():
        if v["role"] == "target":
            for spw_ in v["coverage"]:
                observed[int(spw_)].add(f)
    cands = sorted(({"spw": m["spw"], "label": m.get("label", ""), "chan": m["chan"], "mhz": m["mhz"],
                     "n_fields": len(m["fields"]), "frac_target_fields": round(
                         sum(fields[f]["role"] == "target" for f in m["fields"]) / n_targets, 3) if n_targets else None,
                     "n_target_fields_hit": sum(fields[f]["role"] == "target" for f in m["fields"]),
                     "n_target_fields_observed": len(observed.get(m["spw"], ())),
                     "roles": sorted(m["roles"]), "max_z": m["z"],
                     # a line only if every field showing it has it inside a line window: a spike
                     # also on a calibrator, or in a target at another velocity, is not a line
                     "kind": "possible_line" if m["kinds"] == {"possible_line"} else "spike",
                     "lines": sorted(m["lines"]),
                     "example_fields": sorted(m["fields"])[:5]} for m in merged.values()),
                   key=lambda c: (-c["n_fields"], -c["max_z"]))
    # The same frequency on a calibrator, in any SPW (targets may use other SPWs than the calibrators),
    # makes a target's "line" RFI.
    cal = [c["mhz"] for c in cands if "calibrator" in c["roles"]]
    for c in cands:
        if c["kind"] == "possible_line" and any(c["mhz"][0] <= hi + 0.05 and c["mhz"][1] >= lo - 0.05 for lo, hi in cal):
            c["kind"], c["also_on_calibrator"] = "spike", True
    return {"status": _status(ok, len(names)), "n_fields": len(fields), "n_target_fields": n_targets,
            "candidates": cands, "regions": rfi_regions(fields, cands, table, observed), "fields": fields}


def rfi_regions(fields: dict, cands: list[dict], table: dict | None, observed: dict, merge: int = 3) -> list[dict]:
    """RFI regions per SPW, the unit a reviewer flags: spikes, gap-edge deviations and the
    pipeline's partial flags (gap clusters) within `merge` channels of each other, joined. A region
    needs evidence of leftover RFI (a spike or an edge deviation); a cleanly flagged gap is none.
    `kind` is possible_line only for a region made of possible-line spikes alone."""
    items = defaultdict(list)       # spw -> [(lo, hi, field, role, kind, z, lines)]
    for f, v in fields.items():
        for s in v["spikes"]:
            items[s["spw"]].append((s["chan"][0], s["chan"][1], f, v["role"], s["kind"], s["z"], s.get("lines", [])))
        for e in v.get("edges", []):
            items[e["spw"]].append((e["chan"], e["chan"], f, v["role"], "edge", e["z"], []))
        for spw, gc in v.get("gap_clusters", {}).items():
            for x in gc:
                items[int(spw)].append((x["lo"], x["hi"], f, v["role"], "gap", 0.0, []))
    n_targets = sum(v["role"] == "target" for v in fields.values())
    out = []
    for spw, its in items.items():
        its.sort()
        groups, cur = [], None
        for it in its:
            if cur and it[0] <= cur["hi"] + merge:
                cur["hi"] = max(cur["hi"], it[1])
                cur["items"].append(it)
            else:
                cur = {"lo": it[0], "hi": it[1], "items": [it]}
                groups.append(cur)
        for g in groups:
            ev = [it for it in g["items"] if it[4] != "gap"]
            if not ev:
                continue
            kinds = {it[4] for it in ev}
            has_gap = any(it[4] == "gap" for it in g["items"])
            ev_fields = {it[2] for it in ev}
            roles = {fields[f]["role"] for f in ev_fields}
            line = kinds == {"possible_line"} and not has_gap
            t = table.get(spw) if table else None
            if t is not None:
                f0, df = t["f0"], t["df"]
                mhz = sorted([round((f0 + g["lo"] * df) / 1e6, 4), round((f0 + g["hi"] * df) / 1e6, 4)])
            else:
                ms = [c["mhz"] for c in cands if c["spw"] == spw and c["chan"][0] <= g["hi"] and c["chan"][1] >= g["lo"]]
                mhz = [min(m[0] for m in ms), max(m[1] for m in ms)] if ms else [None, None]
            n_hit = sum(fields[f]["role"] == "target" for f in ev_fields)
            out.append({"spw": spw, "label": (t or {}).get("label", "") if t is not None else "",
                        "chan": [int(g["lo"]), int(g["hi"])], "mhz": mhz, "width": int(g["hi"] - g["lo"] + 1),
                        "n_spikes": sum(it[4] in ("spike", "possible_line") for it in ev),
                        "n_edges": sum(it[4] == "edge" for it in ev), "has_gap": has_gap,
                        "max_z": max(abs(it[5]) for it in ev), "n_fields": len(ev_fields),
                        "n_target_fields_hit": n_hit, "n_target_fields_observed": len(observed.get(spw, ())),
                        "frac_target_fields": round(n_hit / n_targets, 3) if n_targets else None,
                        "roles": sorted(roles), "kind": "possible_line" if line else "rfi",
                        "lines": sorted({ln for it in ev for ln in it[6]}), "example_fields": sorted(ev_fields)[:5]})
    # a possible line also seen on a calibrator, in any SPW, is RFI (as for the candidates)
    cal = [r["mhz"] for r in out if "calibrator" in r["roles"] and None not in r["mhz"]]
    for r in out:
        if r["kind"] == "possible_line" and None not in r["mhz"] and any(
                r["mhz"][0] <= hi + 0.05 and r["mhz"][1] >= lo - 0.05 for lo, hi in cal):
            r["kind"], r["also_on_calibrator"] = "rfi", True
    return sorted(out, key=lambda r: (r["spw"], r["chan"][0]))


def time_outliers(p: Products, k: float = 8.0) -> dict:
    """Per field: integrations whose channel-averaged amplitude jumps k robust sigmas off the
    field's running median (RR, LL), merged into CASA time ranges."""
    import numpy as np
    names = p.names("scan_plots_txt/", "_amp_time.txt")
    if not names:
        return {"status": "UNAVAILABLE"}
    out, ok = {}, 0
    for name in names:
        field = _field_of(name, "amp_time")
        try:
            d = p.table(name)
        except Exception:
            continue
        ok += 1
        d = d[d["corr"].isin(["RR", "LL"])]
        events = []
        for (spw, corr), g in d.groupby(["spw", "corr"]):
            g = g.sort_values("x")
            y = g.y.to_numpy(float)
            if len(y) < 10:
                continue
            med = _running_median(y, 21)
            r = y - med
            sig = 1.4826 * np.median(np.abs(r - np.median(r))) or 1e-12
            z = r / sig
            for i in np.where(np.abs(z) > k)[0]:
                events.append((float(g.x.iloc[i]), int(g.scan.iloc[i]), int(spw), str(corr), round(float(z[i]), 1)))
        events.sort()
        merged = []
        for t, scan, spw, corr, z in events:
            if merged and t - merged[-1]["t1"] <= 60 and scan == merged[-1]["scan"]:
                m = merged[-1]
                m["t1"], m["max_abs_z"] = t, max(m["max_abs_z"], abs(z))
                m["spws"].add(spw)
                m["corrs"].add(corr)
            else:
                merged.append({"t0": t, "t1": t, "scan": scan, "spws": {spw}, "corrs": {corr}, "max_abs_z": abs(z)})
        # scan-level variability: each scan's scatter (std / level of the channel-averaged amplitude)
        # against the field's quiet scans (25th percentile over scans), per SPW and correlation
        var = []
        if d.scan.nunique() >= 4:
            st = []
            for (scan, spw, corr), g in d.groupby(["scan", "spw", "corr"]):
                y = g.y.to_numpy(float)
                lvl = float(np.median(y))
                if len(y) >= 5 and lvl:
                    st.append((int(scan), int(spw), str(corr), float(np.std(y)) / abs(lvl)))
            by = defaultdict(list)
            for scan, spw, corr, v in st:
                by[(spw, corr)].append((scan, v))
            for (spw, corr), xs in by.items():
                if len(xs) < 4:
                    continue
                base = float(np.percentile([v for _, v in xs], 25))
                for scan, v in xs:
                    if base and v / base >= 2.0:
                        var.append({"scan": scan, "spw": spw, "corr": corr, "scatter": round(v, 4),
                                    "base": round(base, 4), "ratio": round(v / base, 2)})
        out[field] = {"role": fc.field_role(field), "scan_variability": var,
                      "events": [{"start": mjds_to_casa(m["t0"]), "end": mjds_to_casa(m["t1"]), "scan": m["scan"],
                                  "spws": sorted(m["spws"]), "corrs": sorted(m["corrs"]), "max_abs_z": m["max_abs_z"]}
                                 for m in merged]}
    return {"status": _status(ok, len(names)), "fields": out,
            "n_events": sum(len(v["events"]) for v in out.values())}


def antennas(p: Products) -> dict:
    """Calibrators: each antenna's median amplitude (over its baselines, RR/LL) against the array."""
    import numpy as np
    names = [n for n in p.names("scan_plots_txt/", "_amp_ant1.txt") if fc.field_role(_field_of(n, "amp_ant1")) == "calibrator"]
    if not names:
        return {"status": "UNAVAILABLE"}
    out, ok = {}, 0
    for name in names:
        try:
            d = p.table(name)
        except Exception:
            continue
        ok += 1
        d = d[d["corr"].isin(["RR", "LL"])]
        long = []
        for col in ("ant1name", "ant2name"):
            long.append(d[[col, "y", "spw"]].rename(columns={col: "ant"}))
        import pandas as pd
        a = pd.concat(long)
        a["ant"] = a.ant.map(_ant)
        ratios = defaultdict(list)
        for spw, g in a.groupby("spw"):
            med = g.groupby("ant").y.median()
            arr = float(med.median())
            if arr:
                for ant, v in (med / arr).items():
                    ratios[ant].append(float(v))
        rel = {ant: float(np.median(v)) for ant, v in ratios.items()}
        z = _robust_z(rel)
        out[_field_of(name, "amp_ant1")] = {"amp_rel_to_array": {k: round(v, 3) for k, v in sorted(rel.items())}, "z": z}
    return {"status": _status(ok, len(names)), "fields": out}


BASELINE_KINDS = {"amp_ant1": "amp", "ampresid_uvwave": "resid", "phase_ant1": "phase"}


def _baseline_z(d, quantity: str):
    """One export of one calibrator field (RR/LL rows) -> {(spw, corr, baseline): (z, ratio, frac_scans)}:
    each baseline's median over scans against all baselines of that SPW and correlation (robust z),
    and the fraction of scans in which the baseline alone is that far off."""
    import numpy as np
    out = {}
    d = d[d["corr"].isin(["RR", "LL"]) & (d.ant1name.astype(str) != "*")]
    if not len(d):
        return out
    a1, a2 = d.ant1name.map(_ant), d.ant2name.map(_ant)
    d = d.assign(bl=[f"{min(x, y)}&{max(x, y)}" for x, y in zip(a1, a2)], v=d.y.astype(float))
    d = d[a1.to_numpy() != a2.to_numpy()]
    if quantity == "phase":
        d = d.assign(v=_wrap(d.v))
    for (spw, corr), g in d.groupby(["spw", "corr"]):
        per_bl = g.groupby("bl").v.median()
        if len(per_bl) < 8:
            continue
        med = float(per_bl.median())
        mad = 1.4826 * float(np.median(np.abs(per_bl - med))) or 1e-12
        z = (per_bl - med) / mad
        # per scan: the same z within each scan
        sc = g.groupby(["scan", "bl"]).v.median().reset_index()
        sc["z"] = sc.groupby("scan").v.transform(lambda v: (v - v.median()) / (1.4826 * np.median(np.abs(v - v.median())) or 1e-12))
        frac = sc.assign(hit=sc.z.abs() >= 5).groupby("bl").hit.mean()
        for bl, zz in z.items():
            ratio = float(per_bl[bl] / med) if quantity == "amp" and med else None
            out[(int(spw), str(corr), bl)] = (float(zz), ratio, float(frac.get(bl, 0.0)))
    return out


def baselines(p: Products, k: float = 6.0) -> dict:
    """Calibrators: baselines far from the others in amplitude, residual amplitude or phase
    (amp_ant1, ampresid_uvwave, phase_ant1 exports), per SPW and correlation. A bad baseline sits
    below the cloud in amp vs uvdist / antenna, often in one correlation only. Only |z| >= k in amp
    or resid is listed (with the phase z for context)."""
    fields = sorted({_field_of(n, kind) for kind in BASELINE_KINDS for n in p.names("scan_plots_txt/", f"_{kind}.txt")
                     if fc.field_role(_field_of(n, kind)) == "calibrator"})
    if not fields:
        return {"status": "UNAVAILABLE"}
    outliers, ok, total, field_spws = [], 0, 0, {}
    for field in fields:
        zs = {}
        for kind, q in BASELINE_KINDS.items():
            name = f"scan_plots_txt/field_{field}_{kind}.txt"
            if not p.has(name):
                continue
            total += 1
            try:
                zs[q] = _baseline_z(p.table(name), q)
                ok += 1
            except Exception:
                continue
        keys = set(zs.get("amp", {})) | set(zs.get("resid", {}))
        field_spws[field] = sorted({k[0] for k in keys})
        for key in sorted(keys):
            amp, resid, ph = (zs.get(q, {}).get(key) for q in ("amp", "resid", "phase"))
            if max(abs(amp[0]) if amp else 0, abs(resid[0]) if resid else 0) < k:
                continue
            spw, corr, bl = key
            outliers.append({"field": field, "baseline": bl, "spw": spw, "corr": corr,
                             "amp_z": round(amp[0], 1) if amp else None, "amp_ratio": round(amp[1], 3) if amp and amp[1] else None,
                             "resid_z": round(resid[0], 1) if resid else None, "phase_z": round(ph[0], 1) if ph else None,
                             "frac_scans": round(max(amp[2] if amp else 0, resid[2] if resid else 0), 3)})
    return {"status": _status(ok, total), "fields": fields, "field_spws": field_spws, "outliers": outliers}


def uvresid(p: Products) -> dict:
    """Calibrators: residual amplitude (data - model) vs uv distance; scatter relative to the
    calibrator's amplitude, and the baselines with the largest residuals."""
    import numpy as np
    names = p.names("scan_plots_txt/", "_ampresid_uvwave.txt")
    names = [n for n in names if fc.field_role(_field_of(n, "ampresid_uvwave")) == "calibrator"]
    if not names:
        return {"status": "UNAVAILABLE"}
    out, ok = {}, 0
    for name in names:
        field = _field_of(name, "ampresid_uvwave")
        try:
            d = p.table(name)
            amp = p.table(name.replace("_ampresid_uvwave", "_amp_uvdist")) if p.has(
                name.replace("_ampresid_uvwave", "_amp_uvdist")) else None
        except Exception:
            continue
        ok += 1
        d = d[d["corr"].isin(["RR", "LL"])]
        level = float(amp[amp["corr"].isin(["RR", "LL"])].y.median()) if amp is not None and len(amp) else None
        r = d.y.to_numpy(float)
        scatter = float(1.4826 * np.median(np.abs(r - np.median(r))))
        d = d.assign(absr=np.abs(r), bl=d.ant1name.map(_ant) + "&" + d.ant2name.map(_ant))
        worst = d.groupby("bl").absr.median().sort_values(ascending=False).head(5)
        out[field] = {"resid_scatter": round(scatter, 5), "amp_level": None if level is None else round(level, 5),
                      "resid_scatter_frac": round(scatter / level, 4) if level else None,
                      "worst_baselines": {k: round(float(v), 5) for k, v in worst.items()}}
    return {"status": _status(ok, len(names)), "fields": out}


def weights(p: Products) -> dict:
    """products/weight_outliers.json, condensed: per SPW the counts and threshold, and per scan the
    hub antennas (the suggested flags) and the other antennas on outlier baselines."""
    if not p.has("weight_outliers.json"):
        return {"status": "UNAVAILABLE", "reason": "no weight_outliers.json (products older than the check)"}
    d = json.loads(p.text("weight_outliers.json"))
    spws, hubs = {}, []
    for spw, s in (d.get("spws") or {}).items():
        spws[spw] = {k: s.get(k) for k in ("n_rows", "n_inf", "n_outliers", "median", "scaled_mad", "threshold",
                                           "max_finite", "column")}
        for cat in ("inf_weights", "finite_outliers"):
            for scan, info in (s.get(cat) or {}).items():
                for ant in info.get("hub", []):
                    hubs.append({"spw": int(spw), "scan": int(scan), "antenna": ant, "kind": cat,
                                 "fraction": info["hub_fractions"].get(ant), "n_rows": info.get("n_rows")})
                if not info.get("hub"):
                    hubs.append({"spw": int(spw), "scan": int(scan), "antenna": None, "kind": cat,
                                 "others": info.get("all", [])[:8], "n_rows": info.get("n_rows")})
    return {"status": "COMPLETE", "threshold_sigma": d.get("threshold_sigma"), "hub_threshold": d.get("hub_threshold"),
            "spws": spws, "scan_antenna": hubs,
            "n_inf": sum(v["n_inf"] or 0 for v in spws.values()),
            "n_outliers": sum(v["n_outliers"] or 0 for v in spws.values())}


def casa_logs(p: Products) -> dict:
    names = p.names("", ".log")
    names = [n for n in names if re.search(r"(^|/)casa-\d+-\d+\.log$", n)]
    if not names:
        return {"status": "UNAVAILABLE"}
    sev, warn = Counter(), 0
    sigs = Counter()
    benign = 0
    for n in names:
        for line in p.text(n).splitlines():
            if "\tSEVERE\t" in line:
                msg = line.split("\t", 3)[-1][:240]
                if any(re.search(b, msg) for b in BENIGN_SEVERE):
                    benign += 1
                    continue
                sev[re.sub(r"\d+(\.\d+)?", "#", msg)] += 1
                for k, rx in LOG_SIGNATURES.items():
                    if re.search(rx, msg):
                        sigs[k] += 1
            elif "\tWARN\t" in line:
                warn += 1
    return {"status": "COMPLETE", "n_logs": len(names), "n_severe": sum(sev.values()), "n_severe_benign": benign,
            "n_warn": warn, "signatures": dict(sigs), "top_severe": [{"message": m, "count": c} for m, c in sev.most_common(15)]}


def compute(src, sections=None) -> dict:
    """All sections for one products folder or tar."""
    p = Products(src)
    try:
        name = source_name(src)
        m = re.search(r"(\d\d[A-Z]-\d+\.sb\d+\.eb\d+\.\d+\.\d+)", name) or re.search(r"(\d\d[A-Z]-\d+\.sb\d+\.eb\d+\.\d+\.\d+)",
                                                                                   " ".join(p.names()[:50]))
        out = {"source": str(src), "sdm": m.group(1) if m else "",
               "dtype": "speclines" if "speclines" in name else ("continuum" if "continuum" in name else
                                                                 "combined" if ITER_DIR.match(Path(src).name) else ""),
               "inventory": {e: p.has(e) for e in EXPECTED}}
        try:
            spw_sec, table = spw_section(p)
        except Exception as e:      # the other sections still run, without a frequency table
            spw_sec, table = {"status": "UNAVAILABLE", "error": f"{type(e).__name__}: {e}"[:300]}, None
        steps = {"aqua": lambda: aqua(p), "weblog": lambda: weblog(p), "spw": lambda: spw_sec,
                 "manual_flags": lambda: manual_flags(p, table), "delays": lambda: delays(p),
                 "bandpass": lambda: bandpass(p, table), "gains": lambda: gains(p),
                 "spectra": lambda: spectra(p, table), "time": lambda: time_outliers(p),
                 "antennas": lambda: antennas(p), "baselines": lambda: baselines(p), "uvresid": lambda: uvresid(p), "weights": lambda: weights(p),
                 "casa_logs": lambda: casa_logs(p)}
        for k, f in steps.items():
            if sections and k not in sections:
                continue
            try:
                out[k] = f()
            except Exception as e:   # one broken product must not hide the others
                out[k] = {"status": "UNAVAILABLE", "error": f"{type(e).__name__}: {e}"[:300]}
        return out
    finally:
        p.close()


def dumps(metrics: dict) -> str:
    def default(o):
        if isinstance(o, set):
            return sorted(o)
        if hasattr(o, "item"):
            return o.item()
        return str(o)
    return json.dumps(metrics, indent=1, default=default)
