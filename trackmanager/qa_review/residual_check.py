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

DEFAULT_THRESHOLDS = {
    "bp_amp_dev_z": 5.0, "bp_phase_rms_z": 5.0, "gain_max_step_z": 5.0, "gain_scatter_z": 5.0,
    "delay_z": 5.0, "delay_abs_ns": 10.0, "antenna_amp_z": 5.0, "uvresid_scatter_frac": 0.05,
    "spike_min_fields_frac": 0.1, "time_event_min_z": 8.0,
}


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


def residual_rfi(metrics: dict, reference=None, th=DEFAULT_THRESHOLDS) -> dict:
    sp = metrics.get("spectra", {})
    if sp.get("status") == "UNAVAILABLE":
        return {"status": "UNAVAILABLE", "findings": []}
    out = []
    for c in sp.get("candidates", []):
        if c["kind"] != "spike":
            continue
        lo, hi = c["mhz"]
        ref = reference.lookup(lo - 0.5, hi + 0.5) if reference is not None else {}
        target_frac = c.get("frac_target_fields") or 0
        persistent = target_frac >= th["spike_min_fields_frac"] or "calibrator" in c["roles"]
        out.append({"check": "residual_rfi", "spw": c["spw"], "label": c["label"], "chan": c["chan"],
                    "mhz": [round(lo, 3), round(hi, 3)], "n_fields": c["n_fields"], "frac_target_fields": target_frac,
                    "roles": c["roles"], "max_z": c["max_z"], "persistent": persistent,
                    "reference_max_occ": ref.get("max_occ_chan"), "known_sources": ref.get("known_sources", []),
                    "survey_hit": bool(ref.get("survey_bands")), "example_fields": c["example_fields"],
                    "evidence": ["spectra.candidates", *(["reference.rfi_occupancy"] if ref else [])]})
    out.sort(key=lambda f: (not f["persistent"], -(f["reference_max_occ"] or 0), -f["n_fields"]))
    return {"status": "COMPLETE", "findings": out}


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
                                "evidence": [f"gains.tables.{table}.{key}"]})
    for field, v in (metrics.get("antennas", {}).get("fields") or {}).items():
        for ant, z in (v.get("z") or {}).items():
            if z is not None and abs(z) >= th["antenna_amp_z"]:
                out.append({"check": "calibrator_antenna_amp", "field": field, "antenna": ant, "z": z,
                            "ratio": v["amp_rel_to_array"].get(ant), "evidence": [f"antennas.fields.{field}"]})
    for field, v in (metrics.get("uvresid", {}).get("fields") or {}).items():
        if v.get("resid_scatter_frac") and v["resid_scatter_frac"] >= th["uvresid_scatter_frac"]:
            out.append({"check": "calibrator_residual_scatter", "field": field, "value": v["resid_scatter_frac"],
                        "worst_baselines": v["worst_baselines"], "evidence": [f"uvresid.fields.{field}"]})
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
    missing = [k for k, v in (metrics.get("inventory") or {}).items() if not v and k != "weight_outliers.json"]
    if missing:
        out.append({"check": "missing_products", "missing": missing, "evidence": ["inventory"]})
    return {"status": "COMPLETE", "findings": out}


def run(metrics: dict, reference=None, thresholds=None) -> dict:
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    return {"sdm": metrics.get("sdm"), "flags_applied": flags_applied(metrics),
            "residual_rfi": residual_rfi(metrics, reference, th), "calibration": calibration(metrics, th),
            "weights": weights(metrics), "setup_fit": setup_fit(metrics), "pipeline": pipeline_notices(metrics)}
