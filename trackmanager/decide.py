"""Write an operator or reviewer decision into inbox/ (what the dashboard and Sheets bridge will do).

    python -m trackmanager.decide --root ../runs/r1 --eb bad --action retry
    python -m trackmanager.decide --root ../runs/r1 --eb X --action restart \\
        --flags my_flags.txt --refant-ignore ea26 --notes "RFI in scan 5"
    python -m trackmanager.decide --root ../runs/r1 --eb X --action restart --refant-keep ea07,ea05,ea02
    python -m trackmanager.decide --root ../runs/r1 --eb X --action pass
    python -m trackmanager.decide --root ../runs/r1 --eb X --action reopen --notes "completed by mistake"
    python -m trackmanager.decide --root ../runs/r1 --eb bad --action purge [--raw]
Actions: retry | recheck | include | skip | needs_manual (only applied in AWAITING_DECISION; skip also
in AWAITING_DATA). `recheck` reruns preflight after a cfg fix; `include` lets a skip candidate
(short or tiny EB) through; `retry` applies to failures. hold | release (any stage),
pass | restart | manual_review | help_requested (only applied in AWAITING_REVIEW, and only
to the iteration it names; by default the track's current iteration, read from state/).
manual_review and help_requested put the track on HOLD for the operator, with no rerun.
purge (a failed run, NEEDS_MANUAL or SKIPPED) deletes the track's work/ and *.stale.* dirs now;
--raw also deletes raw/ (NEEDS_MANUAL or SKIPPED only). Products, inputs/ and logs/ stay.
reopen (DONE only) runs the track again as iteration n+1: promoted outputs are renamed aside, the raw
data is staged again, and the run uses the ticked rows of the track's flag sheet (trackmanager/reopen.py). A restart carries the full text
of the flag and refant files, so the controller freezes exactly what was decided.
"""
import argparse
import re
from pathlib import Path

from .inbox import write_decision
from .states import ACTIONS


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", required=True)
    p.add_argument("--eb", required=True)
    p.add_argument("--action", required=True,
                   choices=list(ACTIONS))
    p.add_argument("--iteration", type=int, help="iteration the verdict is for (default: current)")
    p.add_argument("--flags", type=Path, help="manual_flagging.txt for the next iteration (restart)")
    p.add_argument("--refant-ignore", help="antennas to avoid as refant, e.g. ea26,ea10 (restart)")
    p.add_argument("--refant-keep", help="the only antennas the pipeline may use as refant, in order of "
                                         "preference, e.g. ea07,ea05,ea02 (restart)")
    p.add_argument("--raw", action="store_true", help="purge: also delete the raw SDM (NEEDS_MANUAL or SKIPPED)")
    p.add_argument("--notes", default="")
    a = p.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", a.eb):
        p.error(f"invalid EB name {a.eb!r} (letters, digits, '.', '_', '-')")
    if a.action != "restart" and (a.flags or a.refant_ignore or a.refant_keep):
        p.error("--flags, --refant-ignore and --refant-keep go with --action restart")
    if a.raw and a.action != "purge":
        p.error("--raw goes with --action purge")
    inputs = None
    if a.action == "restart":
        inputs = {}
        if a.flags:
            inputs["manual_flagging.txt"] = a.flags.read_text()
        for opt, name in (("refant_ignore", "refant_ignore.txt"), ("refant_keep", "refant_keep.txt")):
            v = getattr(a, opt)
            if v:
                if not re.fullmatch(r"ea\d\d(,ea\d\d)*", v):
                    p.error(f"--{opt.replace('_', '-')} must look like ea07 or ea07,ea05")
                inputs[name] = v + "\n"
    try:
        path = write_decision(Path(a.root).resolve(), a.eb, a.action, iteration=a.iteration, notes=a.notes,
                              inputs=inputs, raw=a.raw)
    except ValueError as e:
        p.error(str(e))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
