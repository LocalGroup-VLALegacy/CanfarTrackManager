"""python -m trackmanager.qa_review <command>

  build-reference --config qa_review.yaml [--docs-dir DIR] [--offline] [--products-limit N] [--jobs N]
        build a new reference bundle (and the generated docs); `current` moves if it validates
  docs --bundle DIR|--config qa_review.yaml [--docs-dir DIR]
        regenerate rfi_frequencies.md / corpus_summary.md in <bundle>/docs/ (or a copy in DIR)
  metrics <products tar or folder> [--out metrics.json]
        the numbers of one product set
  check <products tar or folder> [--config qa_review.yaml] [--out checks.json]
        residual checks of one product set, against reference/current when a config is given
  lookup FMIN FMAX --config qa_review.yaml
        what the current reference says about a frequency range (MHz)
  pilot --config qa_review.yaml --tracks DIR --products DIR [--out DIR]
        check every iteration of a run root; score candidate rows against the reviewers' rows
  benchmark --config qa_review.yaml [--jobs N] [--limit N] [--out DIR]
        the checks on the first iteration of every rerun EB, against the corpus rows of that track
  taxonomy --flags DIR [--top N]
        commonest flag descriptions that no category rule matches
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv=None) -> int:
    from . import require
    require()
    from . import docs_gen, flag_corpus, product_metrics, reference, residual_check
    ap = argparse.ArgumentParser(prog="python -m trackmanager.qa_review", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build-reference")
    b.add_argument("--config", required=True)
    b.add_argument("--docs-dir", help="also copy the docs here (they are always written to <bundle>/docs/)")
    b.add_argument("--offline", action="store_true", help="no NRAO TAP queries; use cached archive answers only")
    b.add_argument("--products-limit", type=int)
    b.add_argument("--jobs", type=int, default=1, help="processes for the product metrics (default 1)")
    d = sub.add_parser("docs")
    d.add_argument("--bundle")
    d.add_argument("--config")
    d.add_argument("--docs-dir", help="a copy elsewhere (default: <bundle>/docs/)")
    m = sub.add_parser("metrics")
    m.add_argument("src")
    m.add_argument("--out")
    c = sub.add_parser("check")
    c.add_argument("src")
    c.add_argument("--config")
    c.add_argument("--out")
    lk = sub.add_parser("lookup")
    lk.add_argument("fmin", type=float)
    lk.add_argument("fmax", type=float)
    lk.add_argument("--config", required=True)
    pl = sub.add_parser("pilot")
    pl.add_argument("--config", required=True)
    pl.add_argument("--tracks", required=True, help="run root's tracks/ (iter_<n>/inputs/manual_flagging.txt)")
    pl.add_argument("--products", required=True, help="run root's calibrated/products/")
    pl.add_argument("--out", help="default: <reference_root>/pilot/<date>/")
    bm = sub.add_parser("benchmark")
    bm.add_argument("--config", required=True)
    bm.add_argument("--jobs", type=int, default=1)
    bm.add_argument("--limit", type=int)
    bm.add_argument("--out", help="default: <reference_root>/pilot/<date>/")
    tx = sub.add_parser("taxonomy")
    tx.add_argument("--flags", required=True)
    tx.add_argument("--top", type=int, default=40)
    a = ap.parse_args(argv)

    if a.cmd == "build-reference":
        cfg = reference.load_config(a.config)
        bundle = reference.build(cfg, offline=a.offline, products_limit=a.products_limit, jobs=a.jobs)
        if a.docs_dir:
            for p in docs_gen.write_docs(bundle, a.docs_dir):
                print(f"wrote {p}")
        return 0
    if a.cmd == "docs":
        bundle = Path(a.bundle) if a.bundle else reference.current(reference.load_config(a.config)["reference_root"])
        for p in docs_gen.write_docs(bundle, a.docs_dir):
            print(f"wrote {p}")
        return 0
    if a.cmd == "metrics":
        text = product_metrics.dumps(product_metrics.compute(a.src))
        Path(a.out).write_text(text) if a.out else print(text)
        return 0
    if a.cmd == "check":
        ref, th = None, None
        if a.config:
            ref = reference.Reference.at(reference.load_config(a.config)["reference_root"])
            th = ref.thresholds
        metrics = json.loads(product_metrics.dumps(product_metrics.compute(a.src)))
        out = residual_check.run(metrics, ref, th)
        out["reference_version"] = ref.version if ref else None
        text = product_metrics.dumps(out)
        Path(a.out).write_text(text) if a.out else print(text)
        return 0
    if a.cmd == "lookup":
        ref = reference.Reference.at(reference.load_config(a.config)["reference_root"])
        print(json.dumps(ref.lookup(a.fmin, a.fmax), indent=1, default=str))
        return 0
    if a.cmd == "pilot":
        import datetime as dt

        from . import pilot
        root = reference.load_config(a.config)["reference_root"]
        ref = reference.Reference.at(root)
        out = Path(a.out) if a.out else Path(root) / "pilot" / dt.date.today().isoformat()
        pilot.run(a.products, a.tracks, ref, ref.thresholds, out)
        print(f"wrote {out / 'pilot.md'}")
        return 0
    if a.cmd == "benchmark":
        import datetime as dt

        from . import pilot
        cfg = reference.load_config(a.config)
        ref = reference.Reference.at(cfg["reference_root"])
        out = Path(a.out) if a.out else Path(cfg["reference_root"]) / "pilot" / dt.date.today().isoformat()
        pilot.benchmark(cfg, ref, a.jobs, out, a.limit)
        print(f"wrote {out / 'benchmark.md'}")
        return 0
    if a.cmd == "taxonomy":
        import pandas as pd
        rows, _ = flag_corpus.build(flag_corpus.collect([a.flags]))
        other = rows[rows.category.isin(["other"])].desc.str.lower().str.strip().value_counts().head(a.top)
        print(pd.DataFrame({"n": other}).to_string())
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
