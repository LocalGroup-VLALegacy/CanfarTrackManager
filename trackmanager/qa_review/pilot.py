"""Pilot of the checks on current-pipeline tracks (docs/qa_review/README.md, step 2).

    python -m trackmanager.qa_review pilot --config qa_review.yaml --tracks <run root>/tracks \
        --products <run root>/calibrated/products [--out DIR]

For each EB with products:
  - run `check` on every iteration;
  - turn the findings into candidate flag rows with the simple rules of the guidelines
    (`candidate_rows`): the baseline an agent would refine;
  - where a reviewer flagged iteration n (the rows added in iteration n+1's
    `inputs/manual_flagging.txt`), score iteration n's candidates against those rows.

Scoring is a graded overlap (`set_f1`). Each row selects a set on four axes: fields, scans,
(spw, channel) and baselines; an empty selection means the whole axis. Two rows match with the
product of their per-axis Jaccard indices, so a row that flags too widely scores low as well as one
that misses. Precision is the mean best match of each candidate, recall that of each human row.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from itertools import combinations
from pathlib import Path

from . import flag_corpus as fc
from . import product_metrics, residual_check

AXES = ("field", "scan", "chan", "baseline")


# ---- rows ---------------------------------------------------------------------------------------
def _spw_sel(spec: str) -> list[tuple]:
    """'3:108~146,5' -> [(3, 108, 146), (5, None, None)]."""
    out = []
    for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
        spw, _, rng = part.partition(":")
        a, _, b = rng.partition("~")
        lo, hi = (spw.split("~") + [spw])[:2]
        for s in range(int(lo), int(hi) + 1):
            out.append((s, int(a) if a else None, int(b or a) if a else None))
    return out


def _ints(spec: str) -> list[int]:
    out = []
    for part in [p.strip() for p in (spec or "").split(",") if p.strip()]:
        lo, _, hi = part.partition("~")
        out += list(range(int(lo), int(hi or lo) + 1))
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
                    "antenna": kv.get("antenna", "").replace("&&", "&"), "desc": r["desc"], "source": "human"})
    return out


def candidate_rows(chk: dict) -> list[dict]:
    """Baseline proposer: one row per actionable finding, by the guidelines' rules (§3.2, §3.3).
    Possible lines, report-only findings and pipeline findings give no row."""
    rows = []
    add = lambda check, desc, **sel: rows.append({"field": "", "scan": "", "spw": "", "antenna": "",
                                                  **sel, "desc": desc, "check": check, "source": "candidate"})
    for f in chk.get("residual_rfi", {}).get("findings", []):
        if f["check"] != "residual_rfi":
            continue
        c0, c1 = f["chan"]
        fields = "" if f.get("persistent") else ",".join(f.get("example_fields", []))
        add("residual_rfi", f"RFI {', '.join(f.get('known_sources') or [])}".strip(),
            spw=f"{f['spw']}:{max(c0 - 1, 0)}~{c1 + 1}", field=fields)
    for f in chk.get("calibration", {}).get("findings", []):
        ant, spw, k = f.get("antenna", ""), f.get("spw"), f["check"]
        if k in ("bp_amp_outlier", "bp_phase_outlier", "bp_channel_spike"):
            add(k, "bad antenna: bandpass", antenna=ant, spw=str(spw))
        elif k in ("delay_outlier", "calibrator_antenna_amp"):
            add(k, "bad antenna", antenna=ant)
        elif k.startswith("gain_") and "scatter" in k:
            add(k, "gain scatter", antenna=ant)
        elif k.startswith("gain_") and "step" in k:
            add(k, "gain step", antenna=ant, spw=str((f.get("worst") or {}).get("spw", "")))
        elif k == "calibrator_residual_scatter":
            for b in f.get("worst_baselines", [])[:3]:
                add(k, "bad baseline", antenna=str(b).replace("-", "&"))
    for f in chk.get("weights", {}).get("findings", []):
        if f["check"] == "weight_outlier_hub":
            r = f.get("suggested_row", {})
            add("weight_outlier_hub", "weight outliers", scan=str(r.get("Scan", "")), antenna=r.get("Antenna", f.get("antenna", "")),
                spw=str(r.get("SPW", "")))
    return rows


# ---- scoring ------------------------------------------------------------------------------------
def universe(src, metrics: dict) -> dict:
    """What each axis holds for this track: target and calibrator fields, scans, (spw, chan) and
    baselines."""
    p = product_metrics.Products(src)
    try:
        scans = sorted({int(m[3]) for n in p.names("scan_plots_txt/", ".ecsv") if (m := product_metrics.SCAN_ECSV.match(n))})
    finally:
        p.close()
    fields = sorted((metrics.get("spectra") or {}).get("fields", {}))
    chans = {(s["spw"], c) for s in (metrics.get("spw") or {}).get("spws", []) for c in range(s["nchan"])}
    ants = sorted((metrics.get("delays") or {}).get("max_abs_delay_ns", {}))
    return {"field": set(fields), "scan": set(scans), "chan": chans,
            "baseline": {frozenset(b) for b in combinations(ants, 2)}}


def selection(row: dict, uni: dict) -> dict:
    """A row's set on each axis (empty spec = the whole axis)."""
    out = {}
    out["field"] = {x.strip() for x in row["field"].split(",") if x.strip()} or uni["field"]
    out["scan"] = set(_ints(row["scan"])) or uni["scan"]
    ch = set()
    for spw, a, b in _spw_sel(row["spw"]):
        ch |= {(s, c) for s, c in uni["chan"] if s == spw and (a is None or a <= c <= b)}
    out["chan"] = ch if row["spw"] else uni["chan"]
    bl = set()
    for part in [p.strip() for p in row["antenna"].split(",") if p.strip()]:
        if "&" in part:
            a, b = [x.strip() for x in part.split("&") if x.strip()][:2]
            bl.add(frozenset((a, b)))
        else:
            bl |= {b for b in uni["baseline"] if part in b}
    out["baseline"] = bl if row["antenna"] else uni["baseline"]
    return out


def _jac(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 1.0


def match(r1: dict, r2: dict, uni: dict) -> tuple[float, dict]:
    s1, s2 = selection(r1, uni), selection(r2, uni)
    per = {k: round(_jac(s1[k], s2[k]), 3) for k in AXES}
    score = 1.0
    for v in per.values():
        score *= v
    return score, per


def set_f1(candidates: list[dict], human: list[dict], uni: dict) -> dict:
    """Graded precision / recall / F1 of candidate rows against human rows."""
    if not candidates and not human:
        return {"precision": None, "recall": None, "f1": None, "per_human": [], "per_candidate": []}
    m = [[match(c, h, uni) for h in human] for c in candidates]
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
                rec["score"] = set_f1(cands, human, universe(it, metrics))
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
    sel = ", ".join(f"{k}={r[k]}" for k in ("field", "scan", "spw", "antenna") if r.get(k))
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
