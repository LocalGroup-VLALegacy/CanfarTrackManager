"""Pilot of the checks on current-pipeline tracks (docs/qa_review/README.md, step 2).

    python -m trackmanager.qa_review pilot --config qa_review.yaml --tracks <run root>/tracks \
        --products <run root>/calibrated/products [--out DIR]

For each EB with products:
  - run `check` on every iteration;
  - turn the findings into candidate flag rows with the simple rules of the guidelines
    (`candidate_rows`): the baseline an agent would refine;
  - where a reviewer flagged iteration n (the rows added in iteration n+1's
    `inputs/manual_flagging.txt`), score iteration n's candidates against those rows.

Scoring is a graded overlap (`set_f1`). Each row selects a set on five axes: fields, scans,
(spw, channel), baselines and parallel-hand correlations; an empty selection means the whole axis.
Channels count only where some field still has data. A sixth, time, compares the integrations of
the scans the two rows share, so a few seconds does not score as the whole scan. Two rows match
with the product of their per-axis Jaccard indices, so a row that flags too widely scores low as
well as one that misses. Precision is the mean best match of each candidate, recall that of each
human row.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections import defaultdict
from itertools import combinations
from pathlib import Path

from . import flag_corpus as fc
from . import product_metrics, residual_check

CASA_TIME = re.compile(r"^(\d{4})/(\d\d)/(\d\d)/(\d\d):(\d\d):(\d\d(?:\.\d*)?)$")

AXES = ("field", "scan", "chan", "baseline", "corr", "time")
CORRS = frozenset({"RR", "LL"})


# ---- rows ---------------------------------------------------------------------------------------
def _spw_sel(spec: str) -> list[tuple]:
    """'3:108~146,5' -> [(3, 108, 146), (5, None, None)]."""
    out = []
    for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
        spw, _, rng = part.partition(":")
        a, _, b = rng.partition("~")
        lo, hi = (spw.split("~") + [spw])[:2]
        try:
            spws_ = range(int(lo), int(hi) + 1)
            a_, b_ = (int(a), int(b or a)) if a and a != "*" else (None, None)
        except ValueError:          # '*' or a malformed sheet entry: not a selection we can score
            continue
        out += [(s, a_, b_) for s in spws_]
    return out


def _ints(spec: str) -> list[int]:
    out = []
    for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
        lo, _, hi = part.partition("~")
        try:
            out += list(range(int(lo), int(hi or lo) + 1))
        except ValueError:          # '*': the whole axis
            return []
    return out


def human_rows(prev_text: str, next_text: str) -> list[dict]:
    """The rows a reviewer added between two iterations' manual_flagging.txt (template rows and
    rows already applied excluded). Names are dropped (fc.parse_manual_flagging)."""
    keep = lambda t: [ln for ln in t.splitlines() if ln.strip() and not ln.startswith("#")]
    before = set(keep(prev_text))
    out = []
    for line in keep(next_text):
        if line in before:
            continue
        kv = dict(fc.FLAG_LINE.findall(line))
        r = fc.parse_manual_flagging(line)[0]
        if r["reviewer"] == "TEMPLATE":
            continue
        out.append({"field": kv.get("field", ""), "scan": kv.get("scan", ""), "spw": kv.get("spw", ""),
                    "antenna": kv.get("antenna", "").replace("&&", "&"), "corr": r["corr"], "start": r["start"],
                    "end": r["end"], "desc": r["desc"], "source": "human"})
    return out


def candidate_rows(chk: dict) -> list[dict]:
    """Baseline proposer: one row per finding that carries a confidence (residual_check), by the
    guidelines' rules (§3.2, §3.3, §4). The description is `<category>: <reason> (confidence: c)`;
    findings without a confidence (possible lines, report-only checks) give no row."""
    rows = []
    spws = lambda v: ",".join(str(x) for x in sorted(v))

    def add(f, desc, **sel):
        c = f.get("confidence") or "low"
        rows.append({"field": "", "scan": "", "spw": "", "antenna": "", "corr": "", **sel,
                     "desc": f"{desc} (confidence: {c})", "confidence": c, "check": f["check"], "source": "candidate"})

    for f in chk.get("residual_rfi", {}).get("findings", []):
        if not f.get("confidence"):
            continue
        if f["check"] == "spw_rfi_dominated":
            add(f, f"rfi: SPW {f['spw']} mostly lost ({f['frac_pipeline_flagged']:.0%} pipeline-flagged, "
                   f"{f['frac_rfi_regions']:.0%} RFI regions); alternative to its region rows", spw=str(f["spw"]))
            continue
        c0, c1 = f["chan"]
        lo, hi = f.get("mhz") or [None, None]
        where = f" {lo:.1f}-{hi:.1f} MHz" if lo is not None else ""
        known = f" ({', '.join(f['known_sources'])})" if f.get("known_sources") else ""
        seen = (f"{f.get('n_target_fields_hit', 0)}/{f.get('n_target_fields_observed', 0)} targets"
                + (", calibrator" if "calibrator" in f.get("roles", []) else ""))
        bp = f", bandpass spike z {f['bp_spike_z']:.0f}" if f.get("bp_spike_z") else ""
        add(f, f"rfi:{where}{known}, z {f['max_z']:.0f}, {seen}{bp}",
            spw=f"{f['spw']}:{max(c0 - 1, 0)}~{c1 + 1}",
            field="" if f.get("persistent") else ",".join(f.get("example_fields", [])))
    gains: dict[str, dict] = {}
    for f in chk.get("calibration", {}).get("findings", []):
        ant, k = f.get("antenna", ""), f["check"]
        if not f.get("confidence"):
            continue
        if k == "bp_phase_outlier":
            add(f, f"bad_antenna: bandpass phase, z {f['z']:.0f}", antenna=ant, spw=str(f["spw"]))
        elif k in ("delay_outlier", "calibrator_antenna_amp"):
            add(f, "bad_antenna: " + ("delay" if k == "delay_outlier" else "calibrator amplitude") + f", z {abs(f['z'] or 0):.0f}",
                antenna=ant)
        elif k.startswith("gain_") and (ant not in gains or f["z"] > gains[ant]["z"]):
            gains[ant] = f           # one row per antenna, from its strongest gain finding
        elif k == "baseline_outlier":
            corrs = f.get("corrs", [])
            add(f, f"bad_baseline: low amplitude on {len({x for d in f['detail'] for x in d['fields']})} calibrators",
                antenna=f["baseline"], spw=spws(f["spws"]), corr=corrs[0] if len(corrs) == 1 else "")
    for ant, f in sorted(gains.items()):
        b = f.get("bad_solutions") or {}
        sc = b.get("scans") or []
        add(f, f"bad_antenna: gain {'step' if 'step' in f['check'] else 'scatter'}, z {f['z']:.0f}", antenna=ant,
            scan=f"{sc[0]}~{sc[-1]}" if len(sc) > 1 else (str(sc[0]) if sc else ""), spw=spws(b.get("spws") or []))
    for f in chk.get("weights", {}).get("findings", []):
        if f["check"] == "weight_outlier_hub":
            r = f.get("suggested_row", {})
            add(f, "bad_antenna: weight outliers", scan=str(r.get("Scan", "")), antenna=r.get("Antenna", f.get("antenna", "")),
                spw=str(r.get("SPW", "")))
    return rows


# ---- scoring ------------------------------------------------------------------------------------
def casa_to_mjds(text) -> float | None:
    """'2026/08/15/22:07:12' (decimals allowed) -> MJD seconds; None when blank or malformed."""
    m = CASA_TIME.match(str(text or "").strip())
    if not m:
        return None
    y, mo, d, h, mi = (int(x) for x in m.groups()[:5])
    try:
        t = dt.datetime(y, mo, d, h, mi) + dt.timedelta(seconds=float(m[6]))
    except ValueError:
        return None
    return (t - product_metrics.MJD0).total_seconds()


def _time_range(row: dict) -> tuple[float, float] | None:
    """A row's (start, end) in MJD seconds, open ends as infinities; None when it has no time limit."""
    a, b = casa_to_mjds(row.get("start")), casa_to_mjds(row.get("end"))
    if a is None and b is None:
        return None
    return (-math.inf if a is None else a, math.inf if b is None else b)


def scan_times(p) -> dict[int, list[float]]:
    """{scan: integration times (MJD s)} from the amp-vs-time exports."""
    times = defaultdict(set)
    for name in p.names("scan_plots_txt/", "_amp_time.txt"):
        try:
            d = p.table(name)
        except Exception:
            continue
        for scan, t in d[["scan", "x"]].drop_duplicates().itertuples(index=False):
            times[int(scan)].add(float(t))
    return {k: sorted(v) for k, v in times.items()}


def universe(src, metrics: dict, rows=()) -> dict:
    """What each axis holds for this track: target and calibrator fields, scans, (spw, chan) and
    baselines. Integration times are read only when one of `rows` has a time limit."""
    p = product_metrics.Products(src)
    try:
        times = scan_times(p) if any(_time_range(r) for r in rows) else {}
        scans = sorted({int(m[3]) for n in p.names("scan_plots_txt/") if (m := product_metrics.SCAN_ECSV.match(n)
                                                                            or product_metrics.SCAN_TXT.match(n))})
    finally:
        p.close()
    fields = sorted((metrics.get("spectra") or {}).get("fields", {}))
    # channels still present in some field: flagging an already-flagged channel changes nothing, so
    # rows are compared on the channels they would actually remove
    present = set()
    for v in ((metrics.get("spectra") or {}).get("fields") or {}).values():
        for spw, c in (v.get("coverage") or {}).items():
            for a, b in c.get("chan_ranges", []):
                present |= {(int(spw), ch) for ch in range(a, b + 1)}
    chans = present or {(s["spw"], c) for s in (metrics.get("spw") or {}).get("spws", []) for c in range(s["nchan"])}
    ants = sorted((metrics.get("delays") or {}).get("max_abs_delay_ns", {}))
    return {"field": set(fields), "scan": set(scans), "chan": chans,
            "baseline": {frozenset(b) for b in combinations(ants, 2)}, "times": times}


def _integrations(times: list[float], span: tuple[float, float] | None) -> set[float]:
    """The integrations of one scan inside `span` (all without one). A stamp is an integration's
    midpoint, so half an integration either side still counts."""
    if span is None:
        return set(times)
    steps = sorted(b - a for a, b in zip(times, times[1:]))
    half = steps[len(steps) // 2] / 2 if steps else 2.5
    return {t for t in times if t + half >= span[0] and t - half <= span[1]}


def selection(row: dict, uni: dict) -> dict:
    """A row's set on each axis (empty spec = the whole axis)."""
    out = {}
    f = (row["field"] or "").strip()
    out["field"] = uni["field"] if f in ("", "*") else (set(residual_check._fields_matching(f, sorted(uni["field"])))
                                                         or {x.strip() for x in f.split(",") if x.strip()})
    out["scan"] = set(_ints(row["scan"])) or uni["scan"]
    ch = set()
    for spw, a, b in _spw_sel(row["spw"]):
        ch |= {(s, c) for s, c in uni["chan"] if s == spw and (a is None or a <= c <= b)} if a is None or b - a > 64 \
            else {(spw, c) for c in range(a, b + 1)} & uni["chan"]
    out["chan"] = ch if row["spw"] else uni["chan"]
    bl = set()
    for part in [p.strip() for p in row["antenna"].split(",") if p.strip()]:
        if "&" in part:
            a, b = [x.strip() for x in part.split("&") if x.strip()][:2]
            bl.add(frozenset((a, b)))
        else:
            bl |= {b for b in uni["baseline"] if part in b}
    out["baseline"] = bl if row["antenna"] else uni["baseline"]
    corr = {x.strip().upper() for x in str(row.get("corr") or "").split(",") if x.strip()}
    out["corr"] = set(CORRS) if not corr or "*" in corr else corr
    out["span"] = _time_range(row)
    times = uni.get("times") or {}
    if out["span"] and times:       # only the scans the time range reaches
        hit = {s for s in out["scan"] if _integrations(times.get(s, []), out["span"])}
        out["scan"] = hit or out["scan"]
    return out


def _jac(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def _time_match(s1: dict, s2: dict, uni: dict) -> float:
    """Jaccard of the two rows' integrations within the scans both select (the scan axis already
    scores the scans they don't share). 1 when neither row has a time limit, or times are unknown."""
    if not (s1["span"] or s2["span"]):
        return 1.0
    times = uni.get("times") or {}
    sets = [{(sc, t) for sc in s1["scan"] & s2["scan"] for t in _integrations(times.get(sc, []), s["span"])}
            for s in (s1, s2)]
    return _jac(*sets)


def match(r1: dict, r2: dict, uni: dict, s1=None, s2=None) -> tuple[float, dict]:
    s1, s2 = s1 or selection(r1, uni), s2 or selection(r2, uni)
    per = {k: round(_jac(s1[k], s2[k]), 3) for k in AXES if k != "time"}
    per["time"] = round(_time_match(s1, s2, uni), 3)
    score = 1.0
    for v in per.values():
        score *= v
    return score, per


def set_f1(candidates: list[dict], human: list[dict], uni: dict) -> dict:
    """Graded precision / recall / F1 of candidate rows against human rows."""
    if not candidates and not human:
        return {"precision": None, "recall": None, "f1": None, "per_human": [], "per_candidate": []}
    sc = [selection(c, uni) for c in candidates]        # each row's sets once, not per pair
    sh = [selection(h, uni) for h in human]
    m = [[match(c, h, uni, a, b) for h, b in zip(human, sh)] for c, a in zip(candidates, sc)]
    per_c = [max((x[0] for x in row), default=0.0) for row in m]
    per_h = []
    for j, h in enumerate(human):
        best = max(range(len(candidates)), key=lambda i: m[i][j][0], default=None)
        per_h.append({"row": h, "best": round(m[best][j][0], 3) if best is not None else 0.0,
                      "axes": m[best][j][1] if best is not None else None,
                      "candidate": candidates[best] if best is not None else None})
    prec = sum(per_c) / len(per_c) if per_c else None
    rec = sum(x["best"] for x in per_h) / len(per_h) if per_h else None
    f1 = 2 * prec * rec / (prec + rec) if prec and rec else 0.0
    return {"precision": round(prec, 3) if prec is not None else None, "recall": round(rec, 3) if rec is not None else None,
            "f1": round(f1, 3), "per_human": per_h,
            "per_candidate": [{"row": c, "best": round(s, 3)} for c, s in zip(candidates, per_c)]}


# ---- the pilot ----------------------------------------------------------------------------------
def run(products_root, tracks_root, ref=None, thresholds=None, out=None, log=print) -> dict:
    products_root, tracks_root = Path(products_root), Path(tracks_root)
    out = Path(out) if out else None
    if out:
        (out / "checks").mkdir(parents=True, exist_ok=True)
    results = []
    for eb in sorted(x for x in products_root.iterdir() if x.is_dir()):
        iters = sorted((x for x in eb.iterdir() if product_metrics.ITER_DIR.match(x.name)
                        and (x / "pipeline_aquareport.xml").is_file()), key=lambda x: int(x.name[5:]))
        for it in iters:
            n = int(it.name[5:])
            name = product_metrics.source_name(it)
            log(f"pilot: {name}")
            metrics = json.loads(product_metrics.dumps(product_metrics.compute(it)))
            chk = json.loads(product_metrics.dumps(residual_check.run(metrics, ref, thresholds)))
            cands = candidate_rows(chk)
            rec = {"source": name, "eb": eb.name, "iteration": n, "n_candidates": len(cands),
                   "findings": {k: len(v.get("findings", [])) for k, v in chk.items() if isinstance(v, dict) and "findings" in v},
                   "candidates": cands}
            nxt = tracks_root / eb.name / f"iter_{n + 1}" / "inputs" / "manual_flagging.txt"
            cur = tracks_root / eb.name / it.name / "inputs" / "manual_flagging.txt"
            if nxt.is_file():
                human = human_rows(cur.read_text() if cur.is_file() else "", nxt.read_text())
                rec["human"] = human
                rec["score"] = set_f1(cands, human, universe(it, metrics, cands + human))
            if out:
                (out / "checks" / f"{name}.json").write_text(product_metrics.dumps(chk))
            results.append(rec)
    summary = {"built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
               "reference_version": getattr(ref, "version", None), "tracks": results}
    if out:
        (out / "pilot.json").write_text(product_metrics.dumps(summary))
        (out / "pilot.md").write_text(report(summary))
    return summary


def _row_text(r: dict) -> str:
    sel = ", ".join(f"{k}={r[k]}" for k in ("field", "scan", "spw", "antenna", "corr", "start", "end") if r.get(k))
    return f"`{sel or 'all'}` {r.get('desc', '')}".strip()


def report(summary: dict) -> str:
    lines = ["# QA review pilot", "", f"Built {summary['built']}; reference `{summary['reference_version']}`.", "",
             "| Iteration | Candidates | Human rows | Precision | Recall | F1 |", "|---|---|---|---|---|---|"]
    for t in summary["tracks"]:
        s = t.get("score") or {}
        h = len(t.get("human", [])) if "human" in t else "–"
        lines.append(f"| {t['source']} | {t['n_candidates']} | {h} | {s.get('precision', '–')} | {s.get('recall', '–')} | {s.get('f1', '–')} |")
    for t in summary["tracks"]:
        if "score" not in t:
            continue
        lines += ["", f"## {t['source']}", "", "Human rows and the best candidate for each:", ""]
        for x in t["score"]["per_human"]:
            c = x["candidate"]
            lines.append(f"- {_row_text(x['row'])}: best {x['best']} "
                         f"({', '.join(f'{k} {v}' for k, v in (x['axes'] or {}).items())})"
                         + (f" ← {c['check']} {_row_text(c)}" if c else ""))
        by_check: dict[str, list[float]] = {}
        for x in t["score"]["per_candidate"]:
            by_check.setdefault(x["row"]["check"], []).append(x["best"])
        lines += ["", "Candidates by check (count, mean best match, matched > 0):", ""]
        for k, v in sorted(by_check.items()):
            lines.append(f"- {k}: {len(v)}, {sum(v) / len(v):.3f}, {sum(1 for s in v if s > 0)}")
    return "\n".join(lines) + "\n"


# ---- the corpus benchmark -------------------------------------------------------------------------
LINE_LABEL = re.compile(r"^(HI|OH|H\d|RRL)", re.I)


def corpus_rows(rows_df, sdm: str, dtype: str) -> list[dict]:
    """A track's applied, non-template corpus rows (flags_normalized.parquet) as pilot rows."""
    r = rows_df[(rows_df.track_id == sdm) & rows_df.applied & ~rows_df.is_template]
    if dtype:
        r = r[r.dtype == dtype]
    return [{"field": x.field or "", "scan": str(x.scan or ""), "spw": str(x.spw or "").replace(" ", ""),
             "antenna": str(x.antenna or "").replace("&&", "&"), "corr": x.corr or "", "start": str(x.start or ""),
             "end": str(x.end or ""), "desc": x.category,
             "category": x.category, "source": "human"} for x in r.itertuples()]


def _overlaps(region: dict, row: dict) -> str:
    """'chan' if an rfi row's channel range meets the region, 'spw' if it flags the region's whole
    SPW, '' otherwise."""
    for spw, a, b in _spw_sel(row["spw"]):
        if spw != region["spw"]:
            continue
        if a is None:
            return "spw"
        if a <= region["chan"][1] and b >= region["chan"][0]:
            return "chan"
    return ""


def region_labels(chk: dict, human: list[dict]) -> list[dict]:
    """Each RFI region of a check, labelled by whether a reviewer flagged its channels, with the
    features that may explain the choice."""
    rfi = [h for h in human if h["category"] == "rfi"]
    out = []
    for f in chk.get("residual_rfi", {}).get("findings", []):
        if f["check"] not in ("residual_rfi", "possible_line"):
            continue
        hit = {_overlaps(f, h) for h in rfi} - {""}
        out.append({"check": f["check"], "spw": f["spw"], "chan": f["chan"], "label": f.get("label", ""),
                    "line_spw": bool(LINE_LABEL.match(f.get("label", "") or "")), "width": f.get("width"),
                    "max_z": f.get("max_z"), "n_spikes": f.get("n_spikes"), "n_edges": f.get("n_edges"),
                    "has_gap": f.get("has_gap"), "n_fields": f.get("n_fields") or len(f.get("fields", [])),
                    "frac_target_fields": f.get("frac_target_fields"), "on_calibrator": "calibrator" in (f.get("roles") or []),
                    "persistent": f.get("persistent"), "reference_max_occ": f.get("reference_max_occ"),
                    "known_source": bool(f.get("known_sources")), "confidence": f.get("confidence"),
                    "flagged": "chan" in hit, "flagged_whole_spw": hit == {"spw"}})
    return out


def baseline_recall(chk: dict, human: list[dict]) -> list[dict]:
    """Each reviewer baseline row, and what the checks said about that baseline."""
    found = defaultdict(set)
    for f in chk.get("calibration", {}).get("findings", []):
        if f["check"].startswith("baseline_"):
            found[f["baseline"]].add(f["check"])
    out = []
    for h in human:
        for part in [x.strip() for x in h["antenna"].split(",") if "&" in x]:
            a, b = sorted(x.strip() for x in part.split("&") if x.strip())[:2]
            out.append({"baseline": f"{a}&{b}", "category": h["category"], "spw": h["spw"],
                        "found": sorted(found.get(f"{a}&{b}", ()))})
    return out


def benchmark(cfg: dict, ref, jobs: int = 1, out=None, limit: int | None = None, log=print) -> dict:
    """Score the checks on the first iteration of every rerun EB (products from before any review)
    against the corpus rows applied to that track."""
    import pandas as pd

    from . import reference
    root = Path(cfg["reference_root"])
    cache = reference.FileCache(root / "cache")
    groups = reference.iteration_groups(reference.product_sources(cfg["inputs"]["products"], cfg.get("products_settle_minutes", 30)))
    first = sorted(v[-1] for v in groups.values() if len(v) > 1)[:limit]
    log(f"benchmark: {len(first)} first iterations of rerun EBs")
    failed = reference.warm_metrics(cache, first, jobs, log) if jobs > 1 else {}
    rows_df = pd.read_parquet(ref.path / "flags_normalized.parquet")
    th = ref.thresholds
    tracks, regions, baselines_ = [], [], []
    for src in first:
        if str(src) in failed:
            continue
        name = product_metrics.source_name(src)
        try:
            m = cache.get(src, product_metrics.compute, kind="metrics", fmt="json")
        except Exception as e:
            log(f"benchmark: FAILED {name}: {e}")
            continue
        human = corpus_rows(rows_df, m.get("sdm", ""), m.get("dtype", ""))
        if not human:
            continue
        chk = json.loads(product_metrics.dumps(residual_check.run(m, ref, th)))
        cands = candidate_rows(chk)
        try:
            uni = universe(src, m, cands + human)
        except Exception as e:
            log(f"benchmark: no universe for {name}: {e}")
            continue
        try:
            sc = set_f1(cands, human, uni)
        except Exception as e:      # one odd sheet row must not end the run
            log(f"benchmark: FAILED scoring {name}: {type(e).__name__}: {e}")
            continue
        by_check = defaultdict(list)
        for x in sc["per_candidate"]:
            by_check[x["row"]["check"]].append(x["best"])
        by_cat = defaultdict(list)
        for x in sc["per_human"]:
            by_cat[x["row"]["category"]].append(x["best"])
        by_conf = defaultdict(list)
        for x in sc["per_candidate"]:
            by_conf[x["row"].get("confidence", "")].append(x["best"])
        sure = [c for c in cands if c.get("confidence") in ("high", "medium")]
        sc_sure = set_f1(sure, human, uni) if sure else {"precision": 0.0, "recall": 0.0, "f1": 0.0}
        log(f"benchmark: {name}: {len(cands)} candidates, {len(human)} rows, F1 {sc['f1']} (high+medium {sc_sure['f1']})")
        tracks.append({"source": name, "sdm": m.get("sdm"), "dtype": m.get("dtype"), "n_candidates": len(cands),
                       "n_human": len(human), "precision": sc["precision"], "recall": sc["recall"], "f1": sc["f1"],
                       "n_sure": len(sure), "precision_sure": sc_sure["precision"], "recall_sure": sc_sure["recall"],
                       "f1_sure": sc_sure["f1"],
                       "candidate_best_by_confidence": {k: [round(sum(v) / len(v), 3), len(v)] for k, v in by_conf.items()},
                       "candidate_best_by_check": {k: [round(sum(v) / len(v), 3), len(v)] for k, v in by_check.items()},
                       "human_best_by_category": {k: [round(sum(v) / len(v), 3), len(v)] for k, v in by_cat.items()}})
        regions += [{"source": name, **r} for r in region_labels(chk, human)]
        baselines_ += [{"source": name, **b} for b in baseline_recall(chk, human)]
    summary = {"built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "reference_version": ref.version,
               "n_first_iterations": len(first), "tracks": tracks, "regions": regions, "baselines": baselines_}
    if out:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "benchmark.json").write_text(product_metrics.dumps(summary))
        (out / "benchmark.md").write_text(benchmark_report(summary))
    return summary


def benchmark_report(summary: dict) -> str:
    import pandas as pd
    t, r, b = (pd.DataFrame(summary[k]) for k in ("tracks", "regions", "baselines"))
    L = ["# QA review benchmark: first iterations against reviewers' rows", "",
         f"Built {summary['built']}; reference `{summary['reference_version']}`; "
         f"{summary['n_first_iterations']} first iterations of rerun EBs, {len(t)} with reviewer rows.", ""]
    if len(t):
        L += ["## Overall", "", f"- Median precision {t.precision.median():.3f}, recall {t.recall.median():.3f}, "
              f"F1 {t.f1.median():.3f} (per track); candidates per track: median {t.n_candidates.median():.0f}, "
              f"reviewer rows: median {t.n_human.median():.0f}.", ""]
        if "f1_sure" in t:
            L += [f"- High and medium rows only: median {t.n_sure.median():.0f} per track; precision "
                  f"{t.precision_sure.median():.3f}, recall {t.recall_sure.median():.3f}, F1 {t.f1_sure.median():.3f}.", ""]
        agg = defaultdict(list)
        for d in t.get("candidate_best_by_confidence", []):
            for k, (v, n) in d.items():
                agg[k].append((v, n))
        if agg:
            L += ["Mean best match of the candidates, by confidence:", "", "| Confidence | Rows | Per track | Mean |", "|---|---|---|---|"]
            for k in ("high", "medium", "low"):
                if k in agg:
                    n = sum(x[1] for x in agg[k])
                    L.append(f"| {k} | {n} | {n / len(t):.1f} | {sum(v * m for v, m in agg[k]) / n:.3f} |")
            L.append("")
        agg = defaultdict(list)
        for d in t.candidate_best_by_check:
            for k, (v, n) in d.items():
                agg[k].append((v, n))
        L += ["Mean best match of the candidates, by check (precision side):", "", "| Check | Tracks | Rows | Mean |", "|---|---|---|---|"]
        for k, vs in sorted(agg.items()):
            n = sum(x[1] for x in vs)
            L.append(f"| {k} | {len(vs)} | {n} | {sum(v * m for v, m in vs) / n:.3f} |")
        agg = defaultdict(list)
        for d in t.human_best_by_category:
            for k, (v, n) in d.items():
                agg[k].append((v, n))
        L += ["", "Mean best match of the reviewer rows, by category (recall side):", "", "| Category | Rows | Mean |", "|---|---|---|"]
        for k, vs in sorted(agg.items(), key=lambda kv: -sum(x[1] for x in kv[1])):
            n = sum(x[1] for x in vs)
            L.append(f"| {k} | {n} | {sum(v * m for v, m in vs) / n:.3f} |")
    if len(r):
        rr = r[r.check == "residual_rfi"].copy()
        L += ["", "## RFI regions: which ones reviewers flagged", "",
              f"{len(rr)} regions; {int(rr.flagged.sum())} flagged by channel range, "
              f"{int(rr.flagged_whole_spw.sum())} only through a whole-SPW row.", "",
              "| Feature | Flagged | Not flagged |", "|---|---|---|"]
        f, nf = rr[rr.flagged], rr[~rr.flagged & ~rr.flagged_whole_spw]
        for col, how in (("max_z", "median"), ("width", "median"), ("n_spikes", "median"), ("n_edges", "median"),
                         ("n_fields", "median"), ("frac_target_fields", "median"), ("reference_max_occ", "median"),
                         ("line_spw", "mean"), ("has_gap", "mean"), ("on_calibrator", "mean"), ("persistent", "mean"),
                         ("known_source", "mean")):
            g = lambda d: getattr(pd.to_numeric(d[col], errors="coerce").astype(float), how)()
            L.append(f"| {col} ({'median' if how == 'median' else 'fraction'}) | {g(f):.3g} | {g(nf):.3g} |")
        if "confidence" in rr:
            L += ["", "Fraction flagged, by the region's confidence (none: reported only):", ""]
            for k, g in rr.groupby(rr.confidence.fillna("none")):
                L.append(f"- {k}: {g.flagged.mean():.2f} by channel range, "
                         f"{(g.flagged | g.flagged_whole_spw).mean():.2f} with whole-SPW rows, of {len(g)}")
        L += ["", "Fraction flagged, by max z:", ""]
        bins = pd.cut(pd.to_numeric(rr.max_z, errors="coerce"), [0, 8, 15, 30, 100, 1e9])
        for k, g in rr.groupby(bins, observed=True):
            L.append(f"- z {k}: {g.flagged.mean():.2f} of {len(g)}")
        for col in ("line_spw", "has_gap", "on_calibrator"):
            L += ["", f"Fraction flagged, by {col}:", ""]
            for k, g in rr.groupby(col):
                L.append(f"- {k}: {g.flagged.mean():.2f} of {len(g)}")
    if len(b):
        bb = b[b.category == "bad_baseline"]
        L += ["", "## Reviewer baseline rows and the baseline check", "",
              f"{len(bb)} `bad_baseline` rows (of {len(b)} rows naming a baseline):", ""]
        for k in ("baseline_outlier", "baseline_outlier_one_field", "baseline_high_amp"):
            L.append(f"- found as {k}: {sum(k in x for x in bb.found)}")
        L.append(f"- not found: {sum(not x for x in bb.found)}")
        rfi_b = b[b.category == "rfi"]
        if len(rfi_b):
            L.append(f"- `rfi` rows on a baseline: {len(rfi_b)}; found as baseline_high_amp: "
                     f"{sum('baseline_high_amp' in x for x in rfi_b.found)}")
    return "\n".join(L) + "\n"
