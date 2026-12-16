"""Checks on products whose manual flags are already applied (all the product sets we have so far).

  flags_applied      a manual flag row that selects channels for the whole track (no scan, time or
                     antenna limit) must leave those channels absent from every matching field's
                     amp-vs-channel export; a row that did not take effect is a pipeline problem
  residual_rfi       spikes still in the spectra, ranked by how often reviewers flag that frequency
                     (reference occupancy) and what the RFI survey sees there
  calibration        antennas and baselines past the thresholds in the caltable / calibrator metrics
  weights            hub antennas of visibility-weight outliers (a suggested flag: scan + antenna
                     + SPW), and scans with outliers but no hub antenna (inspect, don't flag)
  setup_fit          manual flag rows that do not fit this track's SPW setup (a template written for
                     another correlator setup)

Input: a `product_metrics.compute` dict and, optionally, a `reference.Reference`. Output: findings,
each with the metric path it rests on (`evidence`), so a report can cite it.
"""
from __future__ import annotations

import fnmatch
from collections import defaultdict

DEFAULT_THRESHOLDS = {
    "bp_amp_dev_z": 5.0, "bp_phase_rms_z": 5.0, "gain_max_step_z": 5.0, "gain_scatter_z": 5.0,
    "delay_z": 5.0, "delay_abs_ns": 10.0, "antenna_amp_z": 5.0, "uvresid_scatter_frac": 0.05,
    "spike_min_fields_frac": 0.1, "time_event_min_z": 8.0,
    # a target-only spike is persistent when at least this many of the targets that observed the SPW
    # show it (and spike_min_fields_frac of them): with 3 targets, one is not enough
    "spike_min_fields": 2,
    # calibrator antenna amplitude: also at least this far from the array (fraction); a tight array
    # gives large z for a 2% difference
    "antenna_amp_min_dev": 0.1,
    # an SPW whose best field keeps less than this fraction of its channels is reported
    "spw_min_chan_frac": 0.5,
    # calibrator baselines (amp_ant1 / ampresid_uvwave): |z| against the SPW's other baselines, at
    # least this far from them (fraction), on at least this many calibrators (and half of those
    # observing the SPW); one calibrator alone is reported only (often RFI on a short baseline)
    "baseline_z": 8.0, "baseline_min_dev": 0.2, "baseline_min_fields": 2,
    # a scan whose amplitude scatter is this many times the field's quiet scans (both correlations),
    # in a field whose quiet scatter is at most scan_var_max_base of its level (not noise-dominated)
    "scan_var_ratio": 2.5, "scan_var_max_base": 0.25,
    # single-integration amplitude jumps (time_event_min_z) are reported when they span this many SPWs
    "time_burst_min_spws": 2,
    # confidence of a proposed RFI row (benchmark 2026-12-15, guidelines §3.2): high = persistent,
    # max z >= rfi_high_z and in >= rfi_high_frac of the targets or on a calibrator; medium =
    # persistent and max z >= rfi_medium_z; low = the rfi_low_rows strongest of the rest; the
    # others are reported only
    "rfi_high_z": 30.0, "rfi_high_frac": 0.5, "rfi_medium_z": 15.0, "rfi_low_rows": 1,
    # a bandpass channel spike this strong raises the RFI region on its channels to high (RFI on the
    # bandpass calibrator that the pipeline left); weaker spikes are reported only
    "bp_spike_z": 15.0,
    # an SPW losing at least this fraction of its channels (pipeline flags in the median target,
    # plus RFI regions) gets a medium-confidence whole-SPW row
    "spw_lost_frac": 0.4,
    # an antenna whose gain phase steps at least this far (degrees) with off solutions on two or
    # more scans is high confidence (benchmark 2026-12-16: reviewers flagged 91% of such antennas,
    # 29% of all gain rows' antennas)
    "gain_phase_step_deg": 90.0,
}

# confidence of a proposed row, written into its description: high, medium or low; a finding
# without one is reported, not proposed
CONFIDENCE = ("high", "medium", "low")


def _fields_matching(pattern: str, fields: list[str]) -> list[str]:
    if pattern in ("", "*"):
        return fields
    out = []
    for p in [x.strip() for x in pattern.split(",") if x.strip()]:
        out += fnmatch.filter(fields, p) if any(c in p for c in "*?[") else [f for f in fields if f == p]
    return sorted(set(out))


def flags_applied(metrics: dict) -> dict:
    from .flag_corpus import parse_spw
    mf, sp = metrics.get("manual_flags", {}), metrics.get("spectra", {})
    if mf.get("status") != "COMPLETE" or sp.get("status") == "UNAVAILABLE":
        return {"status": "UNAVAILABLE", "findings": []}
    fields = list(sp.get("fields", {}))
    findings, checked, skipped = [], 0, 0
    for i, r in enumerate(mf["rows"]):
        sel = parse_spw(r["spw"]) or []
        chan_sel = [(s, a, b) for s, a, b in sel if a is not None]
        if not chan_sel or r["scan"] or r["timerange"] or r["antenna"] or r["corr"]:
            skipped += 1
            continue
        checked += 1
        bad = []
        for f in _fields_matching(r["field"], fields):
            cov = sp["fields"][f]["coverage"]
            for s, a, b in chan_sel:
                present = cov.get(str(s), {}).get("chan_ranges", [])
                n = sum(max(0, min(b, hi) - max(a, lo) + 1) for lo, hi in present)
                if n:
                    bad.append({"field": f, "spw": s, "chan": [a, b], "n_chan_present": n})
        if bad:
            findings.append({"check": "flag_not_applied", "row": i, "flag": r, "where": bad[:10],
                             "n_fields": len({x["field"] for x in bad}),
                             "evidence": [f"manual_flags.rows[{i}]", "spectra.fields.*.coverage"]})
    return {"status": "COMPLETE", "n_rows_checked": checked, "n_rows_not_checkable": skipped, "findings": findings}


def _baseline_findings(b: dict, th) -> list[dict]:
    """One finding per baseline and kind, with the SPWs and correlations behind it:
      - baseline_outlier: low amplitude on enough calibrators (a bad baseline: propose the row);
      - baseline_outlier_one_field: low on one calibrator only (report);
      - baseline_high_amp: high amplitude, usually RFI on a short baseline (report)."""
    hits = defaultdict(list)
    for o in b.get("outliers", []):
        z = max(abs(o["amp_z"] or 0), abs(o["resid_z"] or 0))
        if z >= th["baseline_z"] and abs((o["amp_ratio"] or 1) - 1) >= th["baseline_min_dev"]:
            hits[(o["baseline"], o["spw"], o["corr"])].append(o)
    per_bl = defaultdict(lambda: {"multi": [], "single": [], "high": []})
    for (bl, spw, corr), os_ in hits.items():
        n_obs = max(sum(spw in v for v in (b.get("field_spws") or {}).values()), len(os_))
        enough = len(os_) >= th["baseline_min_fields"] and len(os_) >= n_obs / 2
        low = sorted(o["amp_ratio"] or 1 for o in os_)[len(os_) // 2] < 1
        per_bl[bl]["high" if not low else "multi" if enough else "single"].append(
            {"spw": spw, "corr": corr, "fields": sorted(o["field"] for o in os_), "n_fields_observed": n_obs,
             "amp_z": max((o["amp_z"] for o in os_), key=lambda v: abs(v or 0)),
             "amp_ratio": sorted(o["amp_ratio"] or 1 for o in os_)[len(os_) // 2],
             "phase_z": max((o["phase_z"] for o in os_), key=lambda v: abs(v or 0)),
             "frac_scans": max(o["frac_scans"] for o in os_)})
    out = []
    for bl, v in sorted(per_bl.items()):
        for kind, check in (("multi", "baseline_outlier"), ("single", "baseline_outlier_one_field"),
                            ("high", "baseline_high_amp")):
            if v[kind]:
                corrs = sorted({x["corr"] for x in v[kind]})
                out.append({"check": check, "baseline": bl, "spws": sorted({x["spw"] for x in v[kind]}),
                            "corrs": corrs, "detail": v[kind], "evidence": ["baselines.outliers"]})
    return out


# antenna checks by family: an antenna named by two families is medium confidence, one family low
# (benchmark 2026-12-15: each alone matches reviewers' rows at 0.06-0.10); bp_amp_outlier is reported
# only (0.013) but corroborates
ANTENNA_FAMILY = {"bp_amp_outlier": "bandpass", "bp_phase_outlier": "bandpass", "delay_outlier": "delay",
                  "gain_max_step_outlier": "gain", "gain_scatter_outlier": "gain", "calibrator_antenna_amp": "amp"}


def _calibration_confidence(findings: list[dict], th=DEFAULT_THRESHOLDS) -> None:
    fams = defaultdict(set)
    severe = {f["antenna"] for f in findings
              if f["check"] == "gain_max_step_outlier" and "phase" in f.get("table", "")
              and (f.get("value") or 0) >= th["gain_phase_step_deg"]
              and len((f.get("bad_solutions") or {}).get("scans") or []) >= 2}
    for f in findings:
        if f["check"] in ANTENNA_FAMILY:
            fams[f["antenna"]].add(ANTENNA_FAMILY[f["check"]])
    for f in findings:
        k = f["check"]
        if k == "baseline_outlier":
            f["confidence"] = "high"          # matches reviewers' rows at 0.81
        elif k.startswith("gain_") and f["antenna"] in severe:
            f["confidence"] = "high"
        elif k in ANTENNA_FAMILY and k != "bp_amp_outlier":
            f["confidence"] = "medium" if len(fams[f["antenna"]]) >= 2 else "low"


def time_checks(metrics: dict, th=DEFAULT_THRESHOLDS) -> dict:
    """Problems confined in time, which the time-averaged spectra dilute:
      - scan_variability: scans whose amplitude varies far more than the field's quiet scans
        (a row: field + scans + SPWs);
      - time_burst: single-integration jumps across several SPWs (reported only: scan starts,
        RFI bursts, dropouts)."""
    t = metrics.get("time", {})
    if t.get("status") in (None, "UNAVAILABLE"):
        return {"status": "UNAVAILABLE", "findings": []}
    out = []
    for field, v in (t.get("fields") or {}).items():
        hits = defaultdict(list)
        for x in v.get("scan_variability", []):
            if x["ratio"] >= th["scan_var_ratio"] and x["base"] <= th["scan_var_max_base"]:
                hits[(x["scan"], x["spw"])].append(x)
        corrs_seen = {x["corr"] for x in v.get("scan_variability", [])} or {"RR", "LL"}
        both = {k: xs for k, xs in hits.items() if {x["corr"] for x in xs} >= (corrs_seen & {"RR", "LL"})}
        if both:
            scans = sorted({k[0] for k in both})
            out.append({"check": "scan_variability", "field": field, "role": v.get("role"), "scans": scans,
                        "spws": sorted({k[1] for k in both}), "max_ratio": max(x["ratio"] for xs in both.values() for x in xs),
                        "detail": [{"scan": k[0], "spw": k[1], "ratios": {x["corr"]: x["ratio"] for x in xs}}
                                   for k, xs in sorted(both.items())],
                        "evidence": [f"time.fields.{field}.scan_variability"]})
        for e in v.get("events", []):
            if e["max_abs_z"] >= th["time_event_min_z"] and len(e["spws"]) >= th["time_burst_min_spws"]:
                out.append({"check": "time_burst", "field": field, "role": v.get("role"), **e,
                            "evidence": [f"time.fields.{field}.events"]})
    return {"status": "COMPLETE", "findings": out}


def residual_rfi(metrics: dict, reference=None, th=DEFAULT_THRESHOLDS) -> dict:
    sp = metrics.get("spectra", {})
    if sp.get("status") == "UNAVAILABLE":
        return {"status": "UNAVAILABLE", "findings": []}
    out = []
    # regions (spikes, edge deviations and partial pipeline flags joined: what a reviewer flags);
    # metrics older than METRICS_VERSION 3 have only the spike candidates
    for c in sp["regions"] if "regions" in sp else sp.get("candidates", []):
        if c["kind"] == "possible_line":      # the target's own line: shown, never proposed as a flag
            out.append({"check": "possible_line", "spw": c["spw"], "label": c["label"], "chan": c["chan"],
                        "mhz": [round(c["mhz"][0], 3), round(c["mhz"][1], 3)], "lines": c.get("lines", []),
                        "fields": c["example_fields"], "max_z": c["max_z"], "evidence": ["spectra.candidates"]})
            continue
        if c["kind"] not in ("spike", "rfi"):
            continue
        lo, hi = c["mhz"]
        ref = reference.lookup(lo - 0.5, hi + 0.5) if reference is not None and lo is not None else {}
        target_frac = c.get("frac_target_fields") or 0
        n_hit = c.get("n_target_fields_hit", round(target_frac * (sp.get("n_target_fields") or 0)))
        n_obs = c.get("n_target_fields_observed") or sp.get("n_target_fields") or 0
        persistent = "calibrator" in c["roles"] or (
            n_hit >= th["spike_min_fields"] and n_obs and n_hit / n_obs >= th["spike_min_fields_frac"])
        out.append({"check": "residual_rfi", "spw": c["spw"], "label": c["label"], "chan": c["chan"],
                    "mhz": [round(lo, 3), round(hi, 3)] if lo is not None else [None, None],
                    **{k: c[k] for k in ("width", "n_spikes", "n_edges", "has_gap") if k in c},
                    "n_fields": c["n_fields"], "frac_target_fields": target_frac,
                    "n_target_fields_hit": n_hit, "n_target_fields_observed": n_obs,
                    "roles": c["roles"], "max_z": c["max_z"], "persistent": persistent,
                    "reference_max_occ": ref.get("max_occ_chan"), "known_sources": ref.get("known_sources", []),
                    "survey_hit": bool(ref.get("survey_bands")), "example_fields": c["example_fields"],
                    "evidence": ["spectra.candidates", *(["reference.rfi_occupancy"] if ref else [])]})
    _rfi_confidence(out, th)
    out += _spw_lost(metrics, out, th)
    rank = {c: i for i, c in enumerate(CONFIDENCE)}
    out.sort(key=lambda f: (f["check"] != "residual_rfi", rank.get(f.get("confidence"), 9), not f.get("persistent"),
                            -(f.get("reference_max_occ") or 0), -f.get("n_fields", 0)))
    return {"status": "COMPLETE", "findings": out}


def _rfi_confidence(findings: list[dict], th) -> None:
    rest = []
    for f in findings:
        if f["check"] != "residual_rfi":
            continue
        z, wide = f["max_z"] or 0, (f["frac_target_fields"] or 0) >= th["rfi_high_frac"] or "calibrator" in f["roles"]
        f["confidence"] = ("high" if f["persistent"] and z >= th["rfi_high_z"] and wide
                           else "medium" if f["persistent"] and z >= th["rfi_medium_z"] else None)
        if f["confidence"] is None:
            rest.append(f)
    for f in sorted(rest, key=lambda f: -(f["max_z"] or 0))[:int(th["rfi_low_rows"])]:
        f["confidence"] = "low"


def _bp_spike_support(rfi: list[dict], cal: list[dict], th) -> None:
    """A strong bandpass channel spike on an RFI region's channels raises the region to high
    confidence. bp_channel_spike alone gives no row: across the benchmark its rows matched no
    reviewer row, and most were one recurring weak channel."""
    for s in cal:
        if s["check"] != "bp_channel_spike" or (s.get("z") or 0) < th["bp_spike_z"]:
            continue
        for f in rfi:
            if f["check"] == "residual_rfi" and f["spw"] == s["spw"] \
                    and f["chan"][0] <= s["chan"][1] + 1 and f["chan"][1] >= s["chan"][0] - 1:
                f["confidence"], f["bp_spike_z"] = "high", s["z"]
                s["supports_region"] = f["chan"]


def _spw_lost(metrics: dict, findings: list[dict], th) -> list[dict]:
    """SPWs mostly lost to the pipeline's flags (median target field) and RFI regions: a whole-SPW
    row, medium confidence (its rows match reviewers' better than medium RFI regions)."""
    import statistics
    present: dict[int, list[float]] = defaultdict(list)
    nchan: dict[int, int] = {}
    for v in (metrics.get("spectra", {}).get("fields") or {}).values():
        if v.get("role") != "target":
            continue
        for spw, c in (v.get("coverage") or {}).items():
            if c.get("nchan"):
                present[int(spw)].append(c["chan_present"] / c["nchan"])
                nchan[int(spw)] = c["nchan"]
    chans: dict[int, set] = defaultdict(set)
    for f in findings:
        if f["check"] == "residual_rfi":
            chans[f["spw"]] |= set(range(f["chan"][0], f["chan"][1] + 1))
    out = []
    for spw, fr in sorted(present.items()):
        flagged, rfi = 1 - statistics.median(fr), len(chans[spw]) / nchan[spw]
        if flagged + rfi >= th["spw_lost_frac"] and chans[spw]:
            out.append({"check": "spw_rfi_dominated", "spw": spw, "frac_pipeline_flagged": round(flagged, 3),
                        "frac_rfi_regions": round(rfi, 3), "confidence": "medium",
                        "evidence": ["spectra.fields.*.coverage", "residual_rfi"]})
    return out


def calibration(metrics: dict, th=DEFAULT_THRESHOLDS) -> dict:
    out = []
    d = metrics.get("delays", {})
    for ant, z in (d.get("z") or {}).items():
        v = d["max_abs_delay_ns"].get(ant)
        if (z is not None and abs(z) >= th["delay_z"]) or (v is not None and v >= th["delay_abs_ns"]):
            out.append({"check": "delay_outlier", "antenna": ant, "value_ns": v, "z": z, "evidence": ["delays"]})
    for spw, v in (metrics.get("bandpass", {}).get("spws") or {}).items():
        for key, thr, name in (("amp_dev_z", th["bp_amp_dev_z"], "bp_amp_outlier"), ("phase_rms_z", th["bp_phase_rms_z"], "bp_phase_outlier")):
            for ant, z in (v.get(key) or {}).items():
                if z is not None and z >= thr:
                    out.append({"check": name, "antenna": ant, "spw": int(spw), "z": z,
                                "evidence": [f"bandpass.spws.{spw}.{key}"]})
        for s in v.get("array_amp_spikes", []):
            out.append({"check": "bp_channel_spike", "spw": int(spw), **s, "evidence": [f"bandpass.spws.{spw}.array_amp_spikes"]})
    for table, v in (metrics.get("gains", {}).get("tables") or {}).items():
        for key, thr in (("max_step_z", th["gain_max_step_z"]), ("scatter_z", th["gain_scatter_z"])):
            for ant, z in (v.get(key) or {}).items():
                if z is not None and z >= thr:
                    out.append({"check": f"gain_{key.replace('_z', '')}_outlier", "table": table, "antenna": ant, "z": z,
                                "value": v.get(key.replace("_z", ""), {}).get(ant), "worst": v.get("worst", {}).get(ant),
                                # the scans and SPWs of its off solutions, for a scan-limited row
                                "bad_solutions": (v.get("bad_solutions") or {}).get(ant),
                                "evidence": [f"gains.tables.{table}.{key}"]})
    for field, v in (metrics.get("antennas", {}).get("fields") or {}).items():
        for ant, z in (v.get("z") or {}).items():
            ratio = v["amp_rel_to_array"].get(ant)
            if z is not None and abs(z) >= th["antenna_amp_z"] and ratio is not None \
                    and abs(ratio - 1) >= th["antenna_amp_min_dev"]:
                out.append({"check": "calibrator_antenna_amp", "field": field, "antenna": ant, "z": z,
                            "ratio": v["amp_rel_to_array"].get(ant), "evidence": [f"antennas.fields.{field}"]})
    out += _baseline_findings(metrics.get("baselines") or {}, th)
    _calibration_confidence(out, th)
    for field, v in (metrics.get("uvresid", {}).get("fields") or {}).items():
        if v.get("resid_scatter_frac") and v["resid_scatter_frac"] >= th["uvresid_scatter_frac"]:
            out.append({"check": "calibrator_residual_scatter", "field": field, "value": v["resid_scatter_frac"],
                        "worst_baselines": v["worst_baselines"], "evidence": [f"uvresid.fields.{field}"]})
    return {"status": "COMPLETE", "findings": out}


def coverage(metrics: dict, th=DEFAULT_THRESHOLDS) -> dict:
    """SPWs of the setup with no spectrum in any field (spw_absent: entirely flagged, or not exported)
    or with few channels left in their best field (spw_low_coverage)."""
    spws = metrics.get("spw", {}).get("spws") or []
    sp = metrics.get("spectra", {})
    if not spws or sp.get("status") == "UNAVAILABLE":
        return {"status": "UNAVAILABLE", "findings": []}
    best = {}
    for f, v in (sp.get("fields") or {}).items():
        for spw, c in (v.get("coverage") or {}).items():
            frac = c["chan_present"] / c["nchan"] if c.get("nchan") else None
            if frac is not None and frac > best.get(int(spw), (-1, ""))[0]:
                best[int(spw)] = (frac, f)
    out = []
    for s in spws:
        lab = {"spw": s["spw"], "label": s.get("label", ""), "mhz": [s.get("lo_mhz"), s.get("hi_mhz")]}
        if s["spw"] not in best:
            out.append({"check": "spw_absent", **lab, "evidence": ["spectra.fields[*].coverage", "spw"]})
        elif best[s["spw"]][0] < th["spw_min_chan_frac"]:
            out.append({"check": "spw_low_coverage", **lab, "best_chan_frac": round(best[s["spw"]][0], 3),
                        "best_field": best[s["spw"]][1], "evidence": ["spectra.fields[*].coverage"]})
    return {"status": "COMPLETE", "findings": out}


def weights(metrics: dict) -> dict:
    w = metrics.get("weights", {})
    if w.get("status") != "COMPLETE":
        return {"status": "UNAVAILABLE", "findings": []}
    out = []
    by_key = {}
    for e in w["scan_antenna"]:
        if e["antenna"]:     # same antenna and scan in several SPWs -> one suggested row
            k = (e["antenna"], e["scan"], e["kind"])
            by_key.setdefault(k, []).append(e)
        else:
            out.append({"check": "weight_outliers_no_hub", **e, "evidence": [f"weights.spws.{e['spw']}"]})
    for (ant, scan, kind), es in sorted(by_key.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        spws = sorted({e["spw"] for e in es})
        out.append({"check": "weight_outlier_hub", "antenna": ant, "scan": scan, "kind": kind, "spws": spws,
                    "suggested_row": {"Issue Description": f"Weight outlier ({'inf' if kind == 'inf_weights' else '>100 sigma'})",
                                      "Scan": str(scan), "Antenna Name": ant,
                                      "SPW": ",".join(map(str, spws))},
                    "evidence": [f"weights.spws.{s}" for s in spws]})
    return {"status": "COMPLETE", "findings": out}


def setup_fit(metrics: dict) -> dict:
    mf = metrics.get("manual_flags", {})
    if mf.get("status") != "COMPLETE":
        return {"status": "UNAVAILABLE", "findings": []}
    out = [{"check": "flag_row_misfits_setup", "row": i, "flag": r, "problems": r["setup_problems"],
            "evidence": [f"manual_flags.rows[{i}]", "spw"]} for i, r in enumerate(mf["rows"]) if r["setup_problems"]]
    return {"status": "COMPLETE" if metrics.get("spw", {}).get("status") == "COMPLETE" else "PARTIAL", "findings": out}


def pipeline_notices(metrics: dict) -> dict:
    """Weblog warnings, low stage scores and CASA log failure signatures, as findings."""
    out = []
    for st in metrics.get("weblog", {}).get("stages", []):
        for n in st["notifications"]:
            if n["level"] in ("warning", "error"):
                out.append({"check": "weblog_notification", "stage": st["n"], "title": st["title"], "level": n["level"],
                            "text": n["text"], "page": st["page"], "evidence": [f"weblog.stages[n={st['n']}]"]})
        for q in st["qa"]:
            if q["score"] < 0.9:
                out.append({"check": "low_stage_score", "stage": st["n"], "title": st["title"], "score": q["score"],
                            "reason": q["reason"], "page": st["page"], "evidence": [f"weblog.stages[n={st['n']}].qa"]})
    logs = metrics.get("casa_logs", {})
    for k, n in (logs.get("signatures") or {}).items():
        out.append({"check": "casa_log_signature", "signature": k, "count": n, "evidence": ["casa_logs.signatures"]})
    # optional: weight_outliers.json is new (2026-12); uvresid_plots/ is from the old split pipeline only
    missing = [k for k, v in (metrics.get("inventory") or {}).items() if not v and k not in OPTIONAL_PRODUCTS]
    if missing:
        out.append({"check": "missing_products", "missing": missing, "evidence": ["inventory"]})
    return {"status": "COMPLETE", "findings": out}


OPTIONAL_PRODUCTS = ("weight_outliers.json", "uvresid_plots/")


def run(metrics: dict, reference=None, thresholds=None) -> dict:
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    rfi, cal = residual_rfi(metrics, reference, th), calibration(metrics, th)
    _bp_spike_support(rfi["findings"], cal["findings"], th)
    return {"sdm": metrics.get("sdm"), "flags_applied": flags_applied(metrics),
            "residual_rfi": rfi, "calibration": cal,
            "coverage": coverage(metrics, th), "time": time_checks(metrics, th), "weights": weights(metrics), "setup_fit": setup_fit(metrics),
            "pipeline": pipeline_notices(metrics)}
