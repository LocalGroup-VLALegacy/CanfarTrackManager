"""The reference bundle: build it (rarely, when inputs grow), and read it (every review).

    python -m trackmanager.qa_review build-reference --config qa_review.yaml [--docs-dir docs/qa_review]

Layout under `reference_root` (docs/qa_review/README.md, section 1b):
    inputs/      raw inputs as received (optional; the config may point anywhere)
    cache/       workbooks/ (parsed, anonymized), tap/ (archive setups), metrics/ (per product set)
    reference/<id>/   one immutable bundle per build; reference/current -> the last valid one

A build never edits an existing bundle. It writes a new one, validates it against the previous
`current`, and moves `current` only when validation passes (the failed bundle stays, with the
reasons in its manifest).

Config (YAML; relative paths are taken from the config file's folder):
    reference_root: /arc/projects/VVINGS/qa_review
    tap_url: https://data-query.nrao.edu/tap          # optional
    inputs:
      flag_workbooks: [manual_flags/]                   # folders of *.xlsx exports
      flag_csv_roots: [/arc/projects/VVINGS/vvings_processing]   # run roots: tracks/*/flag_tab.csv
      rfi_scans: [rfi_scans/]                           # survey CSVs or tarballs
      products: [VLAXL_products/, calibrated/products/]  # *.tar, folders holding products/, <EB>/iter_<n>/
    thresholds: {bp_amp_dev_z: 5.0}                     # optional overrides
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pickle
import re
import subprocess
import time
from pathlib import Path

import yaml

from ..store import read_json, write_json
from . import flag_corpus as fc
from . import docs_gen, other_stats, product_metrics, residual_check, rfi_reference, rfi_stats
from .spw_freq import FreqMapper, choose_schemes, setup_summary, table_from_tap_row

BUNDLE_FILES = ["manifest.json", "flags_normalized.parquet", "flag_tabs.parquet", "flag_intervals.parquet",
                "spw_setups.json", "rfi_reference.csv", "rfi_survey_bins.parquet", "rfi_occupancy.parquet",
                "rfi_bands.csv", "template_audit.csv", "categories.csv", "categories_by_project.csv",
                "category_kinds.csv", "antenna_history.csv", "time_flags.csv", "track_metrics_summary.csv",
                "thresholds.yaml"]
KNOWN_SURVEY_BANDS_MHZ = [1030.0, 1090.0, 1575.4, 1626.0]


# ---- config ---------------------------------------------------------------------------------------
def load_config(path) -> dict:
    path = Path(path).resolve()
    cfg = yaml.safe_load(path.read_text()) or {}
    base = path.parent
    rel = lambda p: str((base / p).resolve()) if not os.path.isabs(str(p)) else str(p)
    cfg["reference_root"] = rel(cfg["reference_root"])
    ins = cfg.setdefault("inputs", {})
    for k in ("flag_workbooks", "flag_csv_roots", "rfi_scans", "products"):
        ins[k] = [rel(p) for p in (ins.get(k) or [])]
    cfg.setdefault("tap_url", "https://data-query.nrao.edu/tap")
    cfg.setdefault("thresholds", {})
    cfg.setdefault("products_settle_minutes", 30)
    return cfg


def code_versions() -> dict:
    return {"metrics": product_metrics.METRICS_VERSION, "workbooks": fc.CORPUS_VERSION}


def _key(p: Path, kind: str = "metrics", version=None) -> str:
    """The cache name of one input. Not its mtime: a copy or a rewritten transfer of the same bytes
    stays cached.
      - tar: name + size;
      - folder (an iteration's products): unique name + total size and newest mtime of its members
        (a folder is changed in place, file by file, so its members are what tells);
      - workbook: name + content hash (exports are re-saved with new mtimes and often the same size).
    The code version of the step is part of the key, so a version bump recomputes."""
    p = Path(p)
    v = code_versions().get(kind, 0) if version is None else version
    if p.is_dir():
        size, newest = 0, 0.0
        for dirpath, _, files in os.walk(p):
            for f in files:
                st = os.stat(os.path.join(dirpath, f))
                size, newest = size + st.st_size, max(newest, st.st_mtime)
        base = f"{product_metrics.source_name(p)}-{size}-{int(newest)}"
    elif kind == "workbooks":
        base = f"{p.name}-{hashlib.sha1(p.read_bytes()).hexdigest()[:16]}"
    else:
        base = f"{p.name}-{p.stat().st_size}"
    return f"{base}-v{v}"


class FileCache:
    """Results of slow steps keyed by `_key` (pickle or JSON)."""

    def __init__(self, root):
        self.root = Path(root)

    def key(self, path, kind="workbooks") -> str:
        return _key(Path(path), kind)

    def get(self, path, fn, kind="workbooks", fmt="pickle"):
        path = Path(path)
        d = self.root / kind
        d.mkdir(parents=True, exist_ok=True)
        f = d / (self.key(path, kind) + (".pkl" if fmt == "pickle" else ".json"))
        if f.exists():
            return pickle.loads(f.read_bytes()) if fmt == "pickle" else json.loads(f.read_text())
        val = fn(path)
        tmp = f.with_name("." + f.name + ".tmp")
        if fmt == "pickle":
            tmp.write_bytes(pickle.dumps(val))
        else:
            tmp.write_text(product_metrics.dumps(val))
            val = json.loads(tmp.read_text())   # what a cache hit would return: plain JSON types
        os.replace(tmp, f)
        return val


def _iter_dirs(eb: Path) -> list[Path]:
    """The finished iterations of one EB folder (CanfarTrackManager calibrated/products/<EB>/iter_<n>/).
    An iteration counts once its AQUA report is written, the pipeline's last product."""
    return [x for x in eb.iterdir() if x.is_dir() and product_metrics.ITER_DIR.match(x.name)
            and (x / "pipeline_aquareport.xml").is_file()]


def product_sources(paths, settle_minutes: float = 0, log=None, stats=None) -> list[Path]:
    """Product tars and folders: `*.tar`, folders holding `products/`, and CanfarTrackManager
    iteration folders (`<dir>/<EB>/iter_<n>/`, or `<EB>/iter_<n>/` given directly). A tar or an
    iteration's AQUA report modified within `settle_minutes` may still be arriving: it is left for the
    next build (and logged) rather than read half-written. `stats["arriving"]` counts them."""
    out = []
    for p in map(Path, paths):
        if p.is_file() and p.name.endswith(".tar"):
            out.append(p)
        elif p.is_dir():
            if product_metrics.ITER_DIR.match(p.name):
                out.append(p)
                continue
            if (p / "products").is_dir():
                out.append(p)
            out += sorted(p.glob("*.tar"))
            out += _iter_dirs(p)
            for x in sorted(p.iterdir()):
                if x.is_dir() and (x / "products").is_dir():
                    out.append(x)
                elif x.is_dir() and not product_metrics.ITER_DIR.match(x.name):
                    out += _iter_dirs(x)
    if settle_minutes:
        cutoff = time.time() - 60 * settle_minutes
        mark = lambda x: x if x.is_file() else x / "pipeline_aquareport.xml"
        fresh = [x for x in out if mark(x).is_file() and mark(x).stat().st_mtime > cutoff]
        if stats is not None:
            stats["arriving"] = len(fresh)
        if fresh and log:
            log(f"products: skipping {len(fresh)} tar(s) modified in the last {settle_minutes:g} min "
                f"(still arriving?): " + ", ".join(x.name for x in fresh[:5]) + (" ..." if len(fresh) > 5 else ""))
        out = [x for x in out if x not in fresh]
    return sorted(set(out))


_ITER_RE = re.compile(r"^(?P<stem>.+_(?:speclines|continuum|pipeline)_products)(?:-(?P<i>\d+))?\.tar$")


def iteration_groups(srcs: list[Path]) -> dict[str, list[Path]]:
    """Product sets grouped by EB and product type, latest iteration first.
      - AutoDataIngest tars: `<track>_<type>_products-<i>.tar` (no suffix = iteration 0; the job
        templates), so the highest suffix is the latest run;
      - CanfarTrackManager folders: `<EB>/iter_<n>/`, the highest n.
    Any other tar or folder is a group of its own."""
    groups: dict[str, list[tuple[int, Path]]] = {}
    for x in srcs:
        m = _ITER_RE.match(x.name) if x.is_file() else None
        d = product_metrics.ITER_DIR.match(x.name) if x.is_dir() else None
        if m:
            k, i = m["stem"], int(m["i"] or 0)
        elif d:
            k, i = str(x.parent), int(d[1])
        else:
            k, i = str(x), 0
        groups.setdefault(k, []).append((i, x))
    return {k: [x for _, x in sorted(v, key=lambda t: -t[0])] for k, v in groups.items()}


def latest_iterations(srcs: list[Path], log=None, stats=None) -> list[Path]:
    """Only the latest pipeline iteration of each EB and product type (`iteration_groups`). Earlier
    iterations are dropped, so an EB counts once in the corpus statistics however often it was
    rerun; `build` falls back to them only when the latest cannot be read. `stats["superseded"]`
    counts the dropped ones."""
    groups = iteration_groups(srcs)
    n_old = len(srcs) - len(groups)
    if stats is not None:
        stats["superseded"] = n_old
    if log and n_old:
        log(f"products: {n_old} earlier iteration(s) superseded; {len(groups)} latest kept")
    return sorted(v[0] for v in groups.values())


def _metrics_one(args):
    """Worker of warm_metrics (top level, so a process pool can pickle it)."""
    cache_root, src = args
    try:
        FileCache(cache_root).get(Path(src), product_metrics.compute, kind="metrics", fmt="json")
        return src, None
    except Exception as e:      # e.g. a truncated tar: reported, and the build goes on without it
        return src, f"{type(e).__name__}: {e}"[:300]


def warm_metrics(cache: "FileCache", srcs: list[Path], jobs: int, log=print) -> dict[str, str]:
    """Compute the metrics of every uncached product set with `jobs` processes, largest tars first
    (so the pool does not end on one long tar). Cache writes are atomic, so an interrupted run
    resumes where it stopped. Returns {source: error} for the sets that failed."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    have = {f.name[:-5] for f in (cache.root / "metrics").glob("*.json")} if (cache.root / "metrics").is_dir() else set()
    todo = [x for x in srcs if cache.key(x, "metrics") not in have]
    todo.sort(key=lambda x: x.stat().st_size if x.is_file() else 0, reverse=True)
    log(f"products: {len(srcs) - len(todo)} cached, {len(todo)} to compute with {jobs} process(es)")
    errors, t0 = {}, time.time()
    import multiprocessing as mp
    with ProcessPoolExecutor(max_workers=jobs, mp_context=mp.get_context("spawn")) as pool:   # no fork of a threaded parent
        futs = [pool.submit(_metrics_one, (str(cache.root), str(x))) for x in todo]
        for i, f in enumerate(as_completed(futs), 1):
            src, err = f.result()
            if err:
                errors[src] = err
                log(f"products: FAILED {Path(src).name}: {err}")
            if i % 25 == 0 or i == len(todo):
                log(f"products: {i}/{len(todo)} done, {time.time() - t0:.0f} s, {len(errors)} failed")
    return errors


def _git_commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _inputs_record(cfg) -> list[dict]:
    rec = []
    for kind, paths in cfg["inputs"].items():
        files = []
        if kind == "products":      # the product sets, not every file inside an iteration folder
            files = product_sources(paths)
        else:
            for p in map(Path, paths):
                files += [p] if p.is_file() else sorted(x for x in p.rglob("*") if x.is_file() and not x.name.startswith("."))
        for f in files:
            st = f.stat()
            r = {"kind": kind, "path": str(f), "bytes": st.st_size, "mtime": int(st.st_mtime)}
            if st.st_size < 50e6 and kind != "products":
                r["sha1"] = hashlib.sha1(f.read_bytes()).hexdigest()
            rec.append(r)
    return rec


def _new_bundle_dir(root: Path) -> Path:
    day = dt.date.today().isoformat()
    for i in range(1, 100):
        d = root / "reference" / (day if i == 1 else f"{day}-{i}")
        if not d.exists():
            d.mkdir(parents=True)
            return d
    raise RuntimeError("too many bundles today")


# ---- build ----------------------------------------------------------------------------------------
def build(cfg: dict, log=print, offline: bool = False, products_limit: int | None = None, jobs: int = 1) -> Path:
    """Build a new bundle; returns its folder. `current` moves only if it validates."""
    import numpy as np
    import pandas as pd
    root = Path(cfg["reference_root"])
    cache = FileCache(root / "cache")
    out = _new_bundle_dir(root)
    log(f"bundle {out}")
    th = {**residual_check.DEFAULT_THRESHOLDS, **cfg.get("thresholds", {})}

    # 1. the manual-flag corpus (anonymized when read)
    tabs = []
    for d in cfg["inputs"]["flag_workbooks"]:
        books = sorted(Path(d).glob("*.xlsx"), key=fc._book_order) if Path(d).is_dir() else [Path(d)]
        for b in books:
            if not b.name.startswith("~$"):
                tabs += cache.get(b, fc.read_workbook)
    tabs += fc.collect(flag_csv_roots=cfg["inputs"]["flag_csv_roots"])
    rows, tabs_df = fc.build(tabs)
    log(f"corpus: {len(tabs_df)} tabs ({(tabs_df.dup_of == '').sum()} kept), {len(rows)} rows")

    # 2. product sets: metrics (cached per tar) and their exact SPW tables
    pstats: dict[str, int] = {}
    found = product_sources(cfg["inputs"]["products"], cfg.get("products_settle_minutes", 30), log, pstats)
    groups = iteration_groups(found)
    srcs = latest_iterations(found, log, pstats)[:products_limit]
    failed = warm_metrics(cache, srcs, jobs, log) if jobs > 1 else {}
    older = {v[0]: v[1:] for v in groups.values()}
    metrics, fallbacks = {}, {}
    for s in srcs:
        for t in [s, *older.get(s, [])]:    # an unreadable latest iteration: the newest earlier one that reads
            if str(t) in failed:
                continue
            if jobs <= 1 or t is not s:
                log(f"products: {product_metrics.source_name(t)}")
            try:
                metrics[product_metrics.source_name(t)] = cache.get(t, product_metrics.compute, kind="metrics", fmt="json")
            except Exception as e:      # a truncated tar must not end the build
                failed[str(t)] = f"{type(e).__name__}: {e}"[:300]
                log(f"products: FAILED {product_metrics.source_name(t)}: {failed[str(t)]}")
                continue
            if t is not s:
                fallbacks[product_metrics.source_name(s)] = product_metrics.source_name(t)
                log(f"products: {product_metrics.source_name(s)} unreadable, using {product_metrics.source_name(t)}")
            break
    mapper = FreqMapper(root / "cache" / "tap", tap_url=cfg["tap_url"], offline=offline)
    for name, m in metrics.items():
        if m.get("sdm") and m.get("spw", {}).get("status") == "COMPLETE":
            mapper.products[m["sdm"]] = (_table_from_metrics(m), True)

    # 3. frequencies: numbering schemes, intervals, coverage, occupancy, bands
    mapper.schemes = choose_schemes(rows, mapper, fc.decode_spw_sel)
    ivals, tables = rfi_stats.flag_intervals(rows, mapper)
    bb = rfi_stats.ms_basebands(rows, mapper)
    occ = rfi_stats.occupancy(rows, ivals, tables, bb)
    tmpl = rfi_stats.template_rows(rows, mapper)
    scans = rfi_reference.load_scans(cfg["inputs"]["rfi_scans"]) if cfg["inputs"]["rfi_scans"] else []
    survey_bins = rfi_reference.per_bin(scans) if scans else None
    survey_bands = rfi_reference.bands(survey_bins) if scans else pd.DataFrame()
    flag_bands = rfi_stats.bands(occ, survey_bins, tmpl.dropna(subset=["lo_mhz"]) if len(tmpl) else None)
    log(f"frequency: {len(ivals)} intervals, {len(flag_bands)} manual-flag bands, {len(survey_bands)} survey bands")

    # 4. other statistics
    cats, cats_overall, kinds = other_stats.category_summary(rows, tabs_df)
    ants = other_stats.antenna_history(rows, tabs_df)
    times = other_stats.time_flags(rows)

    # 5. per-track checks of the product sets, against this bundle
    ref = Reference.from_frames(occ, flag_bands, survey_bands, th)
    checks_dir = out / "product_checks"
    checks_dir.mkdir()
    summary = []
    for name, m in metrics.items():
        chk = residual_check.run(m, ref, th)
        # one file per product set: an EB has speclines and continuum tars, and often several iterations
        (checks_dir / f"{name.removesuffix('.tar')}.json").write_text(product_metrics.dumps(chk))
        summary.append(_track_summary(name, m, chk, rows))
    track_summary = pd.DataFrame(summary)

    # 6. thresholds: the values used, and the corpus distribution behind each
    thresholds = _thresholds(th, metrics)

    # 7. write
    rows.to_parquet(out / "flags_normalized.parquet")
    tabs_df.drop(columns=[c for c in ("verdict",) if c in tabs_df]).to_parquet(out / "flag_tabs.parquet")
    ivals.to_parquet(out / "flag_intervals.parquet")
    (out / "spw_setups.json").write_text(json.dumps(_setups_record(mapper, tables, bb), indent=1))
    survey_bands.to_csv(out / "rfi_reference.csv", index=False)
    if survey_bins is not None:
        survey_bins.to_parquet(out / "rfi_survey_bins.parquet")
    occ.to_parquet(out / "rfi_occupancy.parquet")
    flag_bands.to_csv(out / "rfi_bands.csv", index=False)
    tmpl.to_csv(out / "template_audit.csv", index=False)
    cats_overall.to_csv(out / "categories.csv", index=False)
    cats.to_csv(out / "categories_by_project.csv", index=False)
    kinds.to_csv(out / "category_kinds.csv", index=False)
    ants.to_csv(out / "antenna_history.csv", index=False)
    times.to_csv(out / "time_flags.csv", index=False)
    track_summary.to_csv(out / "track_metrics_summary.csv", index=False)
    (out / "thresholds.yaml").write_text(yaml.safe_dump(thresholds, sort_keys=False))

    counts = {"tabs": int(len(tabs_df)), "tabs_kept": int((tabs_df.dup_of == "").sum()),
              "tracks": int(tabs_df[tabs_df.dup_of == ""].track_id.nunique()), "rows": int(len(rows)),
              "rows_applied_non_template": int((rows.applied & ~rows.is_template).sum()),
              "rows_spw_unparsed": int((~rows.spw_parse_ok).sum()),
              "intervals": int(len(ivals)), "flag_bands": int(len(flag_bands)), "survey_scans": len(scans),
              "survey_bands": int(len(survey_bands)), "product_sets": len(metrics),
              "product_sets_failed": len({str(s) for s in srcs if product_metrics.source_name(s) not in metrics
                                          and product_metrics.source_name(s) not in fallbacks}),
              "product_sets_fallback": len(fallbacks), "product_sets_superseded": pstats.get("superseded", 0),
              "product_sets_arriving": pstats.get("arriving", 0),
              "tracks_unmapped": int(sum(1 for t, s in tables.values() if t is None))}
    manifest = {"id": out.name, "built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "code_commit": _git_commit(), "code_versions": code_versions(), "config": {k: v for k, v in cfg.items() if k != "inputs"},
                "inputs": _inputs_record(cfg), "counts": counts, "tap_errors": mapper.errors,
                "product_errors": {product_metrics.source_name(k): v for k, v in failed.items()},
                "product_fallbacks": fallbacks}
    prev = current(root)
    valid, problems, diff = validate(counts, survey_bands, read_json(prev / "manifest.json") if prev else None,
                                     manifest["inputs"])
    manifest.update(valid=valid, validation_problems=problems, diff_vs_previous=diff,
                    previous=prev.name if prev else None)
    write_json(out / "manifest.json", manifest)
    for p in docs_gen.write_docs(out):      # <bundle>/docs/, before `current` can point here
        log(f"wrote {p}")
    if valid:
        link = root / "reference" / "current"
        tmp = root / "reference" / ".current.tmp"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        tmp.symlink_to(out.name)
        os.replace(tmp, link)
        log(f"current -> {out.name}")
    else:
        log("NOT valid, current unchanged: " + "; ".join(problems))
    return out


def _table_from_metrics(m: dict):
    from .spw_freq import Spw
    t = {}
    for s in m["spw"]["spws"]:
        t[int(s["spw"])] = Spw(f0=s["f0_hz"], df=s["df_hz"], nchan=s["nchan"], name=s.get("name", ""),
                              label=s["label"], sdm_index=s.get("sdm_index"))
    return t


def _setups_record(mapper, tables, bb) -> dict:
    from collections import Counter
    projects = {}
    for code, p in mapper._proj.items():
        if not p:
            continue
        projects[code] = {"n_ebs": len(p["ebs"]), "setups": {
            sig: {"n_ebs": n, "spws": setup_summary(table_from_tap_row(p["setups"][sig]))}
            for sig, n in Counter(p["ebs"].values()).most_common()}}
    src = Counter(s for _, s in tables.values())
    return {"numbering": {f"{k[0]}|{k[1]}": v for k, v in mapper.schemes.items()},
            "coverage_groups": {f"{k[0]}|{k[1]}": sorted(v) for k, v in bb.items()},
            "track_map_source": dict(src), "projects": projects, "tap_errors": mapper.errors}


def _track_summary(name, m, chk, rows) -> dict:
    sdm = m.get("sdm", "")
    cfg = rows[rows.track_id == sdm].config.iloc[0] if sdm and (rows.track_id == sdm).any() else name.split("_")[1] if "_" in name else ""
    f = lambda k: chk.get(k, {}).get("findings", [])
    return {"source": name, "sdm": sdm, "config": cfg, "dtype": m.get("dtype"),
            "aqua_min_stage_score": m.get("aqua", {}).get("min_stage_score"),
            "target_flagged_pct": m.get("aqua", {}).get("target_total_flagged_pct"),
            "weblog_warnings": m.get("weblog", {}).get("n_warnings"),
            "manual_flag_rows": m.get("manual_flags", {}).get("n_rows"),
            "flags_not_applied": len(f("flags_applied")), "rows_misfit_setup": len(f("setup_fit")),
            "residual_rfi_persistent": sum(bool(x.get("persistent")) for x in f("residual_rfi")),
            "residual_rfi_all": sum(x["check"] == "residual_rfi" for x in f("residual_rfi")),
            "possible_lines": sum(x["check"] == "possible_line" for x in f("residual_rfi")),
            "spws_absent": sum(x["check"] == "spw_absent" for x in f("coverage")),
            "calibration_findings": len(f("calibration")),
            "weight_hubs": sum(x["check"] == "weight_outlier_hub" for x in f("weights")),
            "weights_status": chk.get("weights", {}).get("status"),
            "time_events": m.get("time", {}).get("n_events"),
            "casa_severe": m.get("casa_logs", {}).get("n_severe"),
            "sections_unavailable": ",".join(k for k, v in m.items() if isinstance(v, dict) and v.get("status") == "UNAVAILABLE")}


def _thresholds(th: dict, metrics: dict) -> dict:
    """The thresholds in use, each with the corpus distribution of the statistic it applies to
    (percentiles over every antenna/SPW value in the product sets), for tuning by hand."""
    import numpy as np
    vals = {k: [] for k in th}
    for m in metrics.values():
        for spw in (m.get("bandpass", {}).get("spws") or {}).values():
            vals["bp_amp_dev_z"] += [v for v in (spw.get("amp_dev_z") or {}).values() if v is not None]
            vals["bp_phase_rms_z"] += [v for v in (spw.get("phase_rms_z") or {}).values() if v is not None]
        for t in (m.get("gains", {}).get("tables") or {}).values():
            vals["gain_max_step_z"] += [v for v in (t.get("max_step_z") or {}).values() if v is not None]
            vals["gain_scatter_z"] += [v for v in (t.get("scatter_z") or {}).values() if v is not None]
        vals["delay_z"] += [abs(v) for v in (m.get("delays", {}).get("z") or {}).values() if v is not None]
        vals["delay_abs_ns"] += list((m.get("delays", {}).get("max_abs_delay_ns") or {}).values())
        for f in (m.get("antennas", {}).get("fields") or {}).values():
            vals["antenna_amp_z"] += [abs(v) for v in (f.get("z") or {}).values() if v is not None]
        for f in (m.get("uvresid", {}).get("fields") or {}).values():
            if f.get("resid_scatter_frac") is not None:
                vals["uvresid_scatter_frac"].append(f["resid_scatter_frac"])
    out = {}
    for k, v in th.items():
        a = np.asarray(vals.get(k) or [], float)
        out[k] = {"value": float(v), "basis": "default" if k in residual_check.DEFAULT_THRESHOLDS and
                  v == residual_check.DEFAULT_THRESHOLDS[k] else "config",
                  "corpus_n": int(a.size),
                  **({f"corpus_p{q}": round(float(np.percentile(a, q)), 3) for q in (50, 90, 95, 99)} if a.size else {}),
                  "corpus_frac_above": round(float((a >= v).mean()), 4) if a.size else None}
    return out


def validate(counts: dict, survey_bands, prev_manifest: dict | None, inputs: list[dict] | None = None):
    problems, diff = [], {}
    if counts["rows"] and counts["rows_spw_unparsed"] / counts["rows"] > 0.02:
        problems.append(f"{counts['rows_spw_unparsed']} of {counts['rows']} rows have an unreadable SPW (>2%)")
    if counts["rows"] == 0:
        problems.append("no flag rows")
    if counts["survey_scans"]:
        for f in KNOWN_SURVEY_BANDS_MHZ:
            if not ((survey_bands.lo_mhz <= f + 1) & (survey_bands.hi_mhz >= f - 1)).any():
                problems.append(f"RFI survey: no band at {f} MHz")
    if prev_manifest:
        pc = prev_manifest.get("counts", {})
        diff = {k: counts[k] - pc.get(k, 0) for k in counts if isinstance(counts[k], int)}
        removed = {i["path"] for i in prev_manifest.get("inputs", [])} - {i["path"] for i in (inputs or [])}
        diff["inputs_removed"] = sorted(removed)
        for k in ("tracks", "rows_applied_non_template", "product_sets"):
            if counts[k] < pc.get(k, 0) and not removed:
                problems.append(f"{k} fell from {pc.get(k)} to {counts[k]} with no input removed")
    return not problems, problems, diff


def current(root) -> Path | None:
    link = Path(root) / "reference" / "current"
    return link.resolve() if link.exists() else None


# ---- read -----------------------------------------------------------------------------------------
class Reference:
    """Read-only view of a bundle, for a review: `lookup(fmin, fmax)`, `thresholds`, `version`."""

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self._occ = self._bands = self._survey = None
        self._th = None
        self.version = read_json(self.path / "manifest.json", {}).get("id") if self.path else None

    @classmethod
    def at(cls, reference_root):
        cur = current(reference_root)
        if cur is None:
            raise FileNotFoundError(f"no reference/current under {reference_root}")
        return cls(cur)

    @classmethod
    def from_frames(cls, occ, bands, survey_bands, thresholds):
        r = cls()
        r._occ, r._bands, r._survey, r._th = occ, bands, survey_bands, thresholds
        r.version = "in-build"
        return r

    def _load(self):
        import pandas as pd
        if self._occ is None and self.path:
            self._occ = pd.read_parquet(self.path / "rfi_occupancy.parquet")
            self._bands = pd.read_csv(self.path / "rfi_bands.csv") if (self.path / "rfi_bands.csv").stat().st_size > 1 else pd.DataFrame()
            p = self.path / "rfi_reference.csv"
            self._survey = pd.read_csv(p) if p.exists() and p.stat().st_size > 1 else pd.DataFrame()

    @property
    def thresholds(self) -> dict:
        if self._th is None:
            y = yaml.safe_load((self.path / "thresholds.yaml").read_text()) if self.path else {}
            self._th = {k: v["value"] for k, v in (y or {}).items()}
        return self._th

    def lookup(self, fmin: float, fmax: float) -> dict:
        self._load()
        res = rfi_stats.lookup(fmin, fmax, self._occ, self._bands, self._survey)
        res["reference_version"] = self.version
        return res
