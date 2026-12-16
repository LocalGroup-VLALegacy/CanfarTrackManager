"""The manual-flag corpus: every reviewer flag row we have, in one normalized table.

Sources (all share the flag-sheet layout: header block in rows 1-4, column names in row 5,
example in row 6, rows from 7; columns found by NAME so old and new layouts both read):
  - exported flag workbooks (*.xlsx, one tab per track and data type; the AutoDataIngest era);
  - CanfarTrackManager's `tracks/<EB>/flag_tab.csv` (saved at DONE by the Sheets bridge);
  - `manual_flagging.txt` from a products folder (commands only; used to check products).

What normalization does:
  - cell values become plain strings ('56.0' -> '56', datetimes -> CASA 'YYYY/MM/DD/HH:mm:ss');
  - the track id is the SDM name from E1 when it is one; tabs named like '14A-235_3' use the tab
    name instead (several of those carry a stale E1 copied from another sheet);
  - the data type (speclines / continuum) comes from J1, else the tab name ('Lines ...', '_sp',
    '_co'), else the other tab of the same track;
  - tabs whose rows are identical to a tab already read (the same sheet copied into another
    workbook) are dropped; tabs for the same track and data type with different rows are kept as
    separate *reviews* (later review rounds, or independent reviewers);
  - no person's name leaves the readers (`anonymize`): the reviewer cell is reduced to TEMPLATE or
    blank (`by_template`), free-text notes are dropped, and names that appear inside descriptions
    are replaced by "[reviewer]";
  - SPW/channel selections are parsed (tolerantly: '0:30' and '5, 7' are accepted) into
    (spw, first_chan, last_chan) tuples; `sheet_problems` holds what `flagcmds.check_row` would
    refuse today, so the agent's own rows can be held to the same rules.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import re
from pathlib import Path

from .. import flagcmds
from ..archive import DID, DID_OLD
from . import taxonomy

# Bump when read_workbook's output changes: cached workbooks of an older version are re-read.
CORPUS_VERSION = 1
HEADER_ROW = 5          # 1-based, as in spec_v1.yaml
FIRST_ROW = 7
COLS = {  # sheet column name -> corpus column
    "Apply Row": "apply", "Issue Description": "desc", "Field Name": "field", "Scan": "scan",
    "SPW": "spw", "Antenna Name": "antenna", "Start Date/Time": "start", "End Date/Time": "end",
    "UVrange": "uvrange", "Correlation": "corr", "Name of QA person": "reviewer",
    "Other Notes": "notes", "Added in iter": "added_in_iter",
}
SELECTION = ("field", "scan", "spw", "antenna", "start", "end", "uvrange", "corr")
LABEL_TAB = re.compile(r"^(?P<code>\d\d[A-Z]-\d+)_\d+$")    # '14A-235_3': an internal track label
CASA_TIME = "%Y/%m/%d/%H:%M:%S"
_SPW_PART = re.compile(r"^(\d+)(?:~(\d+))?(?::(.+))?$")
_CHAN_PART = re.compile(r"^(\d+)(?:~(\d+))?$")
# Book order matters when a tab appears in several workbooks: the per-target books win.
COMBINED_BOOKS = ("SB_Issue_Tracking.xlsx",)


# ---- cell normalization ------------------------------------------------------------------------
def cell(v) -> str:
    """One cell as a stripped string; empty for None, NaN and lone spaces."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, dt.datetime):
        return v.strftime(CASA_TIME)
    if isinstance(v, dt.date):
        return v.strftime("%Y/%m/%d")
    if isinstance(v, float):
        if v != v:  # NaN
            return ""
        if v.is_integer():
            return str(int(v))
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none") else s


def _ints(s: str) -> str:
    """'56.0' -> '56', '58, 64.0' -> '58,64' (scan and spw lists typed into number cells)."""
    s = s.replace(" ", "")
    return re.sub(r"(\d+)\.0+(?=$|[,~:;&])", r"\1", s)


def norm_time(s: str) -> str:
    """CASA time string without fractional seconds; other text is kept as typed."""
    s = s.strip()
    m = re.match(r"^(\d{4}/\d\d/\d\d/\d\d:\d\d:\d\d)(\.\d*)?$", s)
    if m:
        return m.group(1)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return dt.datetime.strptime(s.split(".")[0], fmt).strftime(CASA_TIME)
        except ValueError:
            pass
    return s


def truthy(v) -> bool:
    return cell(v).upper() == "TRUE"


# ---- selections --------------------------------------------------------------------------------
def parse_spw(spec: str):
    """'0:27~33;38~44,5,8~10' -> [(0,27,33), (0,38,44), (5,None,None), (8,None,None), ...].
    Channel ranges are inclusive; None means the whole SPW. Returns None when it can't be read."""
    spec = _ints(spec)
    if not spec:
        return []
    out = []
    for part in [p for p in spec.split(",") if p]:
        m = _SPW_PART.match(part)
        if not m:
            return None
        a, b, chans = int(m.group(1)), int(m.group(2) or m.group(1)), m.group(3)
        if b < a:
            return None
        if chans in (None, "", "*"):
            out += [(s, None, None) for s in range(a, b + 1)]
            continue
        ranges = []
        for c in chans.split(";"):
            cm = _CHAN_PART.match(c)
            if not cm:
                return None
            c0, c1 = int(cm.group(1)), int(cm.group(2) or cm.group(1))
            if c1 < c0:
                return None
            ranges.append((c0, c1))
        out += [(s, c0, c1) for s in range(a, b + 1) for c0, c1 in ranges]
    return out


def antennas_in(spec: str) -> list[str]:
    return sorted(set(re.findall(r"ea\d\d", spec or "")))


def track_identity(header_sb: str, tab: str) -> tuple[str, bool, str]:
    """(track_id, is_sdm_name, project code)."""
    sb = header_sb.strip()
    lab = LABEL_TAB.match(tab.strip())
    if lab:  # E1 on these tabs is not reliable; the tab name is the track label
        return tab.strip(), False, lab.group("code")
    for rx in (DID, DID_OLD):
        m = rx.match(sb)
        if m:
            return sb, True, m.group("code")
    m = LABEL_TAB.match(sb)
    if m:
        return sb, False, m.group("code")
    return sb or tab.strip(), False, (sb.split(".")[0].split("_")[0] if sb else "")


def dtype_from(value: str, tab: str) -> str:
    v = value.strip().lower()
    if v.startswith("spec") or v.startswith("line"):
        return "speclines"
    if v.startswith("cont"):
        return "continuum"
    t = tab.strip().lower()
    if t.startswith("lines") or t.endswith("_sp") or t.endswith("_spec") or "speclines" in t:
        return "speclines"
    if t.endswith("_co") or t.endswith("_cont") or "continuum" in t:
        return "continuum"
    return ""


# ---- one grid (a tab or a flag_tab.csv) ----------------------------------------------------------
def parse_grid(grid: list[list], source: str, book: str, tab: str, default_dtype: str = "") -> dict | None:
    """The header and rows of one flag tab. None when the grid is not a flag tab."""
    grid = [list(r) for r in grid]
    if len(grid) < HEADER_ROW or cell(grid[0][0] if grid[0] else "") != "Scheduling Block":
        return None
    get = lambda r, c: cell(grid[r][c]) if r < len(grid) and c < len(grid[r]) else ""
    header = [cell(c) for c in grid[HEADER_ROW - 1]]
    idx = {COLS[h]: i for i, h in enumerate(header) if h in COLS}
    if "desc" not in idx or "spw" not in idx:
        return None
    sb = get(0, 4)
    track_id, is_sdm, project = track_identity(sb, tab)
    dtype = dtype_from(get(0, 9), tab) or default_dtype
    meta = {"source": source, "book": book, "tab": tab, "header_sb": sb, "track_id": track_id,
            "is_sdm": is_sdm, "project": project, "obs_date": get(1, 4)[:10],
            "target": get(2, 4), "config": get(3, 4).replace(" ", ""), "dtype": dtype,
            "refant_avoid": get(0, 14), "verdict": get(0, 12)}
    rows = []
    for r in range(FIRST_ROW - 1, len(grid)):
        v = {k: (cell(grid[r][i]) if i < len(grid[r]) else "") for k, i in idx.items()}
        if not any(v.get(k) for k in ("desc", *SELECTION)):
            continue
        v["scan"] = _ints(v.get("scan", ""))
        v["spw"] = _ints(v.get("spw", ""))
        v["start"], v["end"] = norm_time(v.get("start", "")), norm_time(v.get("end", ""))
        v["corr"] = v.get("corr", "").replace(" ", "")
        v["uvrange"] = v.get("uvrange", "").replace(" ", "")
        v["antenna"] = v.get("antenna", "").replace(" ", "")
        v["sheet_row"] = r + 1
        rows.append(v)
    return {"meta": meta, "rows": rows}


def read_workbook(path) -> list[dict]:
    import openpyxl
    path = Path(path)
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            grid = [list(r) for r in ws.iter_rows(min_row=1, max_row=400, max_col=21, values_only=True)]
            t = parse_grid(grid, "workbook", path.name, name)
            if t:
                out.append(t)
    finally:
        wb.close()
    anonymize(out)
    # A tab without a data type: the other tab of the same track decides ('Lines X' + 'X').
    by_track: dict[str, list[dict]] = {}
    for t in out:
        by_track.setdefault(t["meta"]["track_id"], []).append(t)
    for tabs in by_track.values():
        typed = {t["meta"]["dtype"] for t in tabs if t["meta"]["dtype"]}
        for t in tabs:
            m = t["meta"]
            if m["dtype"]:
                continue
            m["dtype_inferred"] = True
            has_lines_tab = any(x["meta"]["tab"].strip().lower().startswith("lines") for x in tabs)
            if typed == {"speclines"} or (has_lines_tab and not m["tab"].strip().lower().startswith("lines")):
                m["dtype"] = "continuum"
            elif typed == {"continuum"}:
                m["dtype"] = "speclines"
            elif LABEL_TAB.match(m["tab"]):
                m["dtype"] = "continuum"   # the archival 14A-235/15A-175 tabs are continuum reviews
            else:
                m["dtype"] = "unknown"
    return out


def read_flag_tab_csv(path, eb: str | None = None) -> dict | None:
    """A CanfarTrackManager flag tab saved at DONE (one tab per track: data type 'combined')."""
    path = Path(path)
    with open(path, newline="") as f:
        grid = list(csv.reader(f))
    t = parse_grid(grid, "flag_tab_csv", str(path.parent), eb or path.parent.name, default_dtype="combined")
    if t:
        anonymize([t])
    return t


FLAG_LINE = re.compile(r"(\w+)='([^']*)'")


def read_manual_flagging(path) -> list[dict]:
    """manual_flagging.txt -> rows in corpus columns (see parse_manual_flagging)."""
    return parse_manual_flagging(Path(path).read_text())


def parse_manual_flagging(text: str) -> list[dict]:
    """manual_flagging.txt contents -> rows in corpus columns (the reason split back into the
    description; the "Flagged by" name is dropped, TEMPLATE kept)."""
    rows = []
    for line in text.splitlines():
        if not line.strip().startswith("mode="):
            continue
        kv = dict(FLAG_LINE.findall(line))
        reason = kv.get("reason", "")
        m = re.match(r"\[MANUAL\] Issue: (.*?)\.\s*Flagged by (.*)$", reason)
        desc, who = (m.group(1), m.group(2).strip()) if m else (reason, "")
        who = "TEMPLATE" if who.upper() == "TEMPLATE" else ""      # names are not kept
        start = end = ""
        tr = kv.get("timerange", "")
        if "~" in tr:
            start, end = tr.split("~", 1)
        elif tr.startswith(">"):
            start = tr[1:]
        elif tr.startswith("<"):
            end = tr[1:]
        rows.append({"apply": "TRUE", "desc": desc, "reviewer": who, "field": kv.get("field", ""),
                     "scan": _ints(kv.get("scan", "")), "spw": _ints(kv.get("spw", "")),
                     "antenna": kv.get("antenna", ""), "start": start, "end": end,
                     "uvrange": kv.get("uvrange", ""), "corr": kv.get("correlation", "").strip()})
    return rows


# ---- the corpus --------------------------------------------------------------------------------
def _row_key(r: dict) -> tuple:
    return tuple(r.get(k, "") for k in ("desc", *SELECTION, "reviewer"))


def _tab_signature(t: dict) -> str:
    keys = sorted("|".join(_row_key(r)) for r in t["rows"]
                  if r.get("reviewer", "").upper() != "TEMPLATE")
    return hashlib.sha1("\n".join(keys).encode()).hexdigest()[:16]


def _book_order(path: Path):
    return (path.name in COMBINED_BOOKS, path.name)


def collect(workbook_dirs=(), flag_csv_roots=(), cache=None) -> list[dict]:
    """Every flag tab from the sources, in a stable order (per-target books first)."""
    tabs = []
    books = sorted({p for d in workbook_dirs for p in Path(d).glob("*.xlsx")
                    if not p.name.startswith("~$")}, key=_book_order)
    for p in books:
        tabs += cache.get(p, read_workbook) if cache else read_workbook(p)
    for root in flag_csv_roots:
        for p in sorted(Path(root).glob("tracks/*/flag_tab.csv")):
            t = read_flag_tab_csv(p, eb=p.parent.name)
            if t:
                tabs.append(t)
    return tabs


def build(tabs: list[dict]):
    """(rows DataFrame, tabs DataFrame). Drops copied tabs, numbers the reviews of each track."""
    import pandas as pd
    seen: dict[tuple, str] = {}
    tab_rows, flag_rows = [], []
    for t in tabs:
        m = t["meta"]
        sig = _tab_signature(t)
        key = (m["track_id"], m["dtype"], sig)
        review_id = f"{m['book']}::{m['tab']}"
        dup_of = seen.get(key) if t["rows"] else None
        if not dup_of and t["rows"]:
            seen[key] = review_id
        n_template = sum(r.get("reviewer", "").upper() == "TEMPLATE" for r in t["rows"])
        tab_rows.append({**m, "review_id": review_id, "signature": sig, "dup_of": dup_of or "",
                         "n_rows": len(t["rows"]), "n_template_rows": n_template,
                         "dtype_inferred": bool(m.get("dtype_inferred"))})
        if dup_of:
            continue
        for r in t["rows"]:
            flag_rows.append(normalized_row(r, m, review_id))
    tabs_df = pd.DataFrame(tab_rows)
    rows_df = pd.DataFrame(flag_rows)
    if len(tabs_df):
        kept = tabs_df[tabs_df.dup_of == ""]
        n_reviews = kept.groupby(["track_id", "dtype"]).review_id.nunique()
        tabs_df["n_reviews_of_track"] = [n_reviews.get((a, b), 0) for a, b in zip(tabs_df.track_id, tabs_df.dtype)]
    return rows_df, tabs_df


def anonymize(tabs: list[dict]) -> None:
    """Drop people's names from parsed tabs, in place: the reviewer cell becomes 'TEMPLATE' or '',
    notes are dropped, and those names are redacted from descriptions."""
    redact = name_redactor(r.get("reviewer", "") for t in tabs for r in t["rows"])
    for t in tabs:
        for r in t["rows"]:
            r["reviewer"] = "TEMPLATE" if r.get("reviewer", "").strip().upper() == "TEMPLATE" else ""
            r["desc"] = redact(r.get("desc", ""))
            r.pop("notes", None)


_NOT_NAMES = {"and", "the", "for", "with", "check", "rfi", "qa", "eb", "track", "template", "manual",
              "flag", "flags", "review", "reviewer", "pipeline", "issue", "phase", "amp", "scan"}


def name_redactor(names):
    """A function replacing the given reviewer names (and their single words) in free text."""
    words = set()
    for n in names:
        n = (n or "").strip()
        if not n or n.upper() == "TEMPLATE":
            continue
        words.add(n)
        words.update(w for w in re.split(r"[\s,;/&()]+", n)
                     if len(w) >= 3 and w[0].isupper() and w.lower() not in _NOT_NAMES)
    if not words:
        return lambda text: text
    rx = re.compile(r"\b(" + "|".join(sorted(map(re.escape, words), key=len, reverse=True)) + r")\b")
    return lambda text: rx.sub("[reviewer]", text or "")


def normalized_row(r: dict, m: dict, review_id: str) -> dict:
    who = r.get("reviewer", "")
    desc = r.get("desc", "")
    by_template = who.upper() == "TEMPLATE"
    is_template = by_template or "template" in desc.lower()
    sel = {k: r.get(k, "") for k in SELECTION}
    spw = parse_spw(sel["spw"])
    problems = flagcmds.check_row({"Field Name": sel["field"], "Scan": sel["scan"], "SPW": sel["spw"],
                                   "Antenna Name": sel["antenna"], "Start Date/Time": sel["start"],
                                   "End Date/Time": sel["end"], "UVrange": sel["uvrange"],
                                   "Correlation": sel["corr"]}, {})
    return {"review_id": review_id, "track_id": m["track_id"], "is_sdm": m["is_sdm"],
            "project": m["project"], "target": m["target"], "config": m["config"],
            "obs_date": m["obs_date"], "dtype": m["dtype"], "source": m["source"],
            "sheet_row": r.get("sheet_row"), "applied": truthy(r.get("apply")), "is_template": is_template,
            "by_template": by_template, "desc": desc, "category": taxonomy.categorize(desc),
            "kind": taxonomy.structural_kind(*(sel[k] for k in SELECTION)),
            **sel, "spw_sel": "" if spw is None else ";".join(
                f"{s}:{'' if a is None else a}-{'' if b is None else b}" for s, a, b in spw),
            "spw_parse_ok": spw is not None, "antennas": ",".join(antennas_in(sel["antenna"])),
            "sheet_problems": " | ".join(problems)}


def decode_spw_sel(s: str) -> list[tuple]:
    """Inverse of the `spw_sel` column: [(spw, c0|None, c1|None), ...]."""
    out = []
    for part in [p for p in (s or "").split(";") if p]:
        spw, _, rng = part.partition(":")
        a, _, b = rng.partition("-")
        out.append((int(spw), int(a) if a else None, int(b) if b else None))
    return out


def field_role(field: str, calibrators: set[str] | None = None) -> str:
    """'calibrator', 'target', 'all' (no field) or 'unknown'. Calibrator names follow the VLA
    patterns (3C*, J*, or a name in `calibrators`); anything else named is a target."""
    f = (field or "").strip()
    if f in ("", "*"):
        return "all"
    names = [x.strip() for x in f.split(",") if x.strip()]
    cal = [bool(re.match(r"^(3C\d|J\d{4}[+-]\d|0137\+331|1331\+305|0521\+166)", n)) or
           (calibrators is not None and n in calibrators) for n in names]
    if all(cal):
        return "calibrator"
    if not any(cal):
        return "target"
    return "mixed"
