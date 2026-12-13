"""Issue categories for manual flag rows, from the reviewer's free-text description.

Rules are ordered regular expressions; the first match wins, so specific wording (template rows,
band edges, Galactic HI, "not on source") comes before the broad words (rfi, phase, amp). Where the
flag sits (calibrator or target) comes from the Field column, not from the text: see
`flag_corpus.field_role`. `python -m trackmanager.qa_review taxonomy` lists the commonest
descriptions that fall through to `other`, to extend the rules.
"""
from __future__ import annotations

import re

# (category, pattern) in priority order. Patterns run on the lower-cased, whitespace-collapsed text.
RULES: list[tuple[str, str]] = [
    ("template", r"\btemplate\b"),
    ("band_edge", r"\bbb noise\b|band ?edge|\bedge\b|noisy part of (the )?band|baseband"),
    ("galactic_hi", r"galactic h ?i\b|\bmw h ?i\b|milky way"),
    ("observatory_log", r"obs(ervation|erving)? log|operator log"),
    ("hardware", r"correlator|\bsystem problem|\bbad record|\bwind\b"),
    ("not_on_source", r"not on source|off source|\bslew|settl|\blate\b|\blate\?"),
    ("rfi", r"\brfi|interference|\bspikes?\b|hopeless|\bnuke|\bmess\b|satellite|\bgps\b|\biridium\b"
            r"|persistent|windows?\b.*(bad|flag)|\bwindow\b"),
    ("imaging_artifact", r"strip(e|ing)|\bql image|quicklook|\bimage\b"),
    ("bad_baseline", r"baselines?\b|\bbl\b"),
    ("bad_channels", r"\bbad spws?\b|\bba[dn] chan|\bchannels?\b|noisy (upper|lower)|\ball spws?\b|\bspw\b"),
    ("bandpass", r"bandpass|\bbp\b|\bbp[0-9]|\bbpinitial|bp initial"),
    ("delay", r"\bdelays?\b"),
    ("scan_start", r"beg+i?n+n?i?n?g|beginnng|begginning|\bscan start|\bstart(ing|up)?\b|\bfirst (scan|integration)|quack"),
    ("scan_end", r"\bscan end\b|\bend of scan\b|\bend(ing)?\b"),
    ("gain_phase", r"phase"),
    ("gain_amp", r"\bamps?\b|amplitude|\bgains?\b|ripple|\bdip\b|\bdrop\b|\bjump\b"),
    ("bad_antenna", r"antenna|\bant\b|\bea\d\d\b"),
    ("polarization", r"\bpol|leakage|polangle|cross.?hand"),
    ("uv_outlier", r"\buv|scatter"),
    ("bad_scan", r"\bscans?\b"),
    ("calibration", r"calibrat|\bcal\b|solution"),
]
_COMPILED = [(c, re.compile(p)) for c, p in RULES]
CATEGORIES = [c for c, _ in RULES] + ["other", "blank"]

# Broad families, for summary tables.
FAMILY = {"template": "rfi", "rfi": "rfi", "galactic_hi": "rfi", "band_edge": "band_edge",
          "not_on_source": "time", "scan_start": "time", "scan_end": "time",
          "bad_baseline": "antenna", "bad_antenna": "antenna", "delay": "calibration",
          "bandpass": "calibration", "gain_phase": "calibration", "gain_amp": "calibration",
          "calibration": "calibration", "polarization": "calibration", "uv_outlier": "calibration",
          "bad_scan": "time", "bad_channels": "rfi", "observatory_log": "other", "hardware": "antenna",
          "imaging_artifact": "other", "other": "other", "blank": "other"}


def normalize(text) -> str:
    if text is None:
        return ""
    s = str(text).strip().lower()
    if s in ("nan", "none"):
        return ""
    return " ".join(s.split())


def categorize(text) -> str:
    """Category of one description ('blank' for an empty one)."""
    s = normalize(text)
    if not s:
        return "blank"
    for cat, rx in _COMPILED:
        if rx.search(s):
            return cat
    return "other"


def structural_kind(field: str, scan: str, spw: str, antenna: str, start: str, end: str,
                    uvrange: str, corr: str) -> str:
    """Which selection axes a row uses, e.g. 'chan+scan+field' or 'bl'. 'ALL' when none."""
    parts = []
    if spw:
        parts.append("chan" if ":" in spw else "spw")
    if antenna:
        parts.append("bl" if "&" in antenna else "ant")
    if scan:
        parts.append("scan")
    if start or end:
        parts.append("time")
    if uvrange:
        parts.append("uv")
    if corr and corr not in ("*",):
        parts.append("corr")
    if field and field != "*":
        parts.append("field")
    return "+".join(parts) or "ALL"
