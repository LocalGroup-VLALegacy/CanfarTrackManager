"""SPW -> sky frequency, so flags from different correlator setups can be compared in MHz.

A track's table maps MS SPW id -> first-channel frequency, channel width, channel count. Sources,
best first:
  - `products`: the products' `spw_definitions.npy` (written by ReductionPipeline; exact, per EB;
    its `origname` ends in the SDM SPW index, which also tells whether the MS SPW id equals it);
  - `tap`: the NRAO archive record of the EB (SPW names `EVLA_L#A0C0#N`, center frequencies,
    bandwidths, channel counts and widths per scan; the commonest setup of the EB is used);
  - `tap_project`: tracks known only by a label (no SDM name): the project's setup, when the
    project used exactly one.
TAP lists SPWs by SDM index. The speclines / continuum MSes were split from the SDM with
`mstransform(reindex=...)` (ReductionPipeline `ms_split_tools.split_ms`), and `reindex` differed
between jobs: with it the MS numbers its selected SPWs 0..k-1. So the numbering is chosen per
project and data type (`choose_schemes`): each candidate SCHEMES entry is scored by how many of the
project's flag rows it leaves out of range (an SPW the MS would not have, a channel past the SPW's
count), and the best wins (ties: identity). 20A-346 speclines is identity (verified from
spw_definitions.npy, whose `origname` ends in the SDM index).

Topocentric frequencies; Doppler tracking moves line SPWs by up to ~1 channel between EBs, well
inside the 0.1 MHz bins used for occupancy.
"""
from __future__ import annotations

import io
import json
import pickle
import re
from collections import Counter, defaultdict
from pathlib import Path

from ..archive import TapClient, TapError, _spw_signature, parse_did
from ..store import read_json, write_json

SDM_INDEX = re.compile(r"#(\d+)$")


class Spw(dict):
    """{'f0': Hz of channel 0, 'df': signed channel width Hz, 'nchan', 'name', 'label', 'sdm_index'}"""

    def chan_freq(self, c: float) -> float:
        return self["f0"] + c * self["df"]

    def interval_mhz(self, c0=None, c1=None) -> tuple[float, float]:
        """Frequency span (MHz) covered by channels c0..c1 inclusive (whole SPW when None)."""
        n = self["nchan"]
        c0 = 0 if c0 is None else max(0, min(c0, n - 1))
        c1 = n - 1 if c1 is None else max(0, min(c1, n - 1))
        a, b = self.chan_freq(c0), self.chan_freq(c1)
        half = abs(self["df"]) / 2
        return (min(a, b) - half) / 1e6, (max(a, b) + half) / 1e6

    @property
    def span_mhz(self):
        return self.interval_mhz()


def table_from_spw_definitions(defs: dict) -> tuple[dict[int, Spw], bool]:
    """(table, ms ids equal SDM index) from a loaded spw_definitions.npy dict."""
    out, same = {}, True
    for k, d in defs.items():
        k = int(k)
        cw = float(d["chanwidth"])
        nchan = int(round(float(d["bandwidth"]) / abs(cw))) if cw else 0
        m = SDM_INDEX.search(str(d.get("origname", "")))
        idx = int(m.group(1)) if m else None
        same &= idx == k
        out[k] = Spw(f0=float(d["freq_0_topo"]), df=cw, nchan=nchan, name=str(d.get("origname", "")),
                     label=str(d.get("label", "")), sdm_index=idx)
    return out, same


# What a pickled numpy array of plain values needs (numpy 1.x and 2.x module names).
_NPY_GLOBALS = {("numpy", "ndarray"), ("numpy", "dtype"), ("_codecs", "encode")} | {
    (f"numpy.{core}.multiarray", fn) for core in ("core", "_core") for fn in ("_reconstruct", "scalar")}


class _DataUnpickler(pickle.Unpickler):
    """Unpickles numpy data only: any other class or function is refused, so a crafted file cannot
    run code."""

    def find_class(self, module, name):
        if (module, name) not in _NPY_GLOBALS:
            raise pickle.UnpicklingError(f"spw_definitions.npy: refusing to load {module}.{name}")
        return super().find_class(module, name)


def load_spw_definitions(path_or_bytes) -> dict:
    """The dict in a spw_definitions.npy. ReductionPipeline saves it with np.save, i.e. pickled, so
    np.load(allow_pickle=False) cannot read it; it is unpickled with _DataUnpickler instead."""
    import numpy as np
    data = path_or_bytes if isinstance(path_or_bytes, (bytes, bytearray)) else Path(path_or_bytes).read_bytes()
    f = io.BytesIO(data)
    version = np.lib.format.read_magic(f)
    header = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
    if not header(f)[2].hasobject:
        raise ValueError("spw_definitions.npy does not hold a dict")
    return _DataUnpickler(f).load().item()


def _split(v: str) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def table_from_tap_row(row: dict) -> dict[int, Spw]:
    """One TAP scan row -> {SDM SPW index: Spw}."""
    names, cf, bw = _split(row.get("spw_names")), _split(row.get("center_frequencies")), _split(row.get("bandwidths"))
    nch, res = _split(row.get("nums_channels")), _split(row.get("spectral_resolutions"))
    out = {}
    for i, name in enumerate(names):
        try:
            c, b, n, r = float(cf[i]), float(bw[i]), int(float(nch[i])), float(res[i])
        except (IndexError, ValueError):
            continue
        m = SDM_INDEX.search(name)
        idx = int(m.group(1)) if m else i
        width = b / n if n else r       # channel spacing; the resolution can differ from it
        # TAP's center frequency is half a channel above the band midpoint: channel 0 is at
        # center - bw/2 - width/2 (checked against spw_definitions.npy and plotms frequencies).
        out[idx] = Spw(f0=c - b / 2 - width / 2, df=width, nchan=n, name=name, label="", sdm_index=idx)
    return out


# ---- MS numbering ---------------------------------------------------------------------------
CONT_MIN_CHAN_HZ = 0.5e6      # continuum windows: 1 MHz channels; line windows: <= 125 kHz


def _is_cont(s: Spw) -> bool:
    return abs(s["df"]) >= CONT_MIN_CHAN_HZ


def _a0c0(s: Spw) -> bool:
    return "#A0C0#" in s.get("name", "")


SCHEMES = {
    "identity": None,
    "reindex_continuum": lambda s: _is_cont(s),
    "reindex_lines": lambda s: not _is_cont(s),
    "reindex_lines_backup": lambda s: (not _is_cont(s)) or _a0c0(s),
}


def remap(table: dict[int, Spw], scheme: str) -> dict[int, Spw]:
    """SDM-indexed table -> MS-indexed table under a numbering scheme."""
    keep = SCHEMES[scheme]
    if keep is None:
        return table
    return {i: s for i, (_, s) in enumerate(sorted((k, v) for k, v in table.items() if keep(v)))}


def scheme_problems(spw_sel: list[tuple], table: dict[int, Spw]) -> int:
    n = 0
    for spw, c0, c1 in spw_sel:
        s = table.get(spw)
        if s is None or (c1 is not None and c1 >= s["nchan"]):
            n += 1
    return n


def choose_schemes(rows, mapper: "FreqMapper", decode) -> dict:
    """{(project, dtype): {'scheme', 'scores': {scheme: rows out of range}, 'n_rows'}} from the
    applied rows with an SPW selection; tracks whose table came from products are not used (their
    numbering is known)."""
    from collections import defaultdict as dd
    scores = dd(lambda: dd(int))
    nrows = dd(int)
    for r in rows.itertuples():
        if not r.spw_sel or not r.applied:
            continue
        table, src = mapper.table(r.track_id, r.project)
        if not table or src == "products":
            continue
        sel = decode(r.spw_sel)
        nrows[(r.project, r.dtype)] += 1
        for name in SCHEMES:
            scores[(r.project, r.dtype)][name] += scheme_problems(sel, remap(table, name)) > 0
    out = {}
    for key, sc in scores.items():
        best = min(SCHEMES, key=lambda n: (sc[n], n != "identity"))
        out[key] = {"scheme": best, "scores": dict(sc), "n_rows": nrows[key]}
    return out


# ---- TAP cache: per project, the setups of every EB -------------------------------------------
def tap_setups(code: str, cache_dir, tap_url: str = "https://data-query.nrao.edu/tap", refresh=False) -> dict:
    """{'ebs': {sdm: signature}, 'setups': {signature: one representative TAP row}} for a project,
    cached as JSON in cache_dir/tap_<code>.json (the archive does not change these)."""
    path = Path(cache_dir) / f"tap_{code}.json"
    if path.exists() and not refresh:
        return read_json(path)
    rows = TapClient(tap_url).query(code)
    by_eb = defaultdict(list)
    for r in rows:
        by_eb[r["obs_publisher_did"]].append(r)
    ebs, setups = {}, {}
    keep = ("spw_names", "center_frequencies", "bandwidths", "nums_channels", "spectral_resolutions")
    eb_rows = {}
    for did, scans in by_eb.items():
        sigs = Counter(_spw_signature(r) for r in scans)
        sig = sigs.most_common(1)[0][0]
        ebs[did] = sig
        rep = next(r for r in scans if _spw_signature(r) == sig)
        eb_rows[did] = {k: rep.get(k, "") for k in keep}
        setups.setdefault(sig, eb_rows[did])
    data = {"code": code, "ebs": ebs, "setups": setups, "eb_rows": eb_rows}
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)
    return data


def overlay_products(tap: dict[int, Spw] | None, prod: dict[int, Spw], src: str) -> tuple[dict[int, Spw], str]:
    """A track's SDM-indexed table: TAP's full SPW list, with the exact entries of a products'
    spw_definitions.npy put in by SDM index. A products file lists only the SPWs of its own MS (8 of a
    20A-346 speclines track's 30+), so it refines TAP and never replaces it; without TAP it is all
    there is (re-keyed by SDM index where known)."""
    if not tap:
        return {(s["sdm_index"] if s.get("sdm_index") is not None else k): s for k, s in prod.items()}, "products"
    out, n = dict(tap), 0
    for s in prod.values():
        i = s.get("sdm_index")
        if i is not None and i in out:
            out[i] = s
            n += 1
    return out, (f"{src}+products" if n else src)


class FreqMapper:
    """Per-track SPW tables from products and TAP. `table(track_id, project)` -> (table, source)."""

    def __init__(self, cache_dir, tap_url="https://data-query.nrao.edu/tap", offline=False):
        self.cache_dir, self.tap_url, self.offline = Path(cache_dir), tap_url, offline
        self.products: dict[str, tuple[dict, bool]] = {}
        self._proj: dict[str, dict | None] = {}
        self.errors: dict[str, str] = {}
        self.schemes: dict[tuple, dict] = {}

    def add_products_table(self, sdm: str, defs: dict):
        self.products[sdm] = table_from_spw_definitions(defs)

    def project(self, code: str) -> dict | None:
        if code not in self._proj:
            try:
                if self.offline and not (self.cache_dir / f"tap_{code}.json").exists():
                    raise TapError("offline, no cached TAP answer")
                self._proj[code] = tap_setups(code, self.cache_dir, self.tap_url)
            except TapError as e:
                self.errors[code] = str(e)
                self._proj[code] = None
        return self._proj[code]

    @staticmethod
    def _did(p: dict, track_id: str) -> str | None:
        """The archive name of a track: the same SDM name, or the old-style name of the same SB and
        MJD ('20A-346_sb42966791_1_1.59887.167...' for '20A-346.sb42966791.eb42977143.59887.167...')."""
        if track_id in p.get("eb_rows", {}):
            return track_id
        alias = p.get("_alias")
        if alias is None:
            alias = p["_alias"] = {}
            for did in p.get("eb_rows", {}):
                d = parse_did(did)
                if d["sbid"] and d["mjd"]:
                    alias[(d["sbid"], round(d["mjd"], 6))] = did
        d = parse_did(track_id)
        return alias.get((d["sbid"], round(d["mjd"], 6))) if d["sbid"] and d["mjd"] else None

    def signature(self, track_id: str, project: str) -> str:
        """The track's correlator setup id ('products' / '' when unknown)."""
        p = self.project(project) if project else None
        if p:
            did = self._did(p, track_id)
            if did:
                return p["ebs"][did]
            if len(p.get("setups", {})) == 1:
                return next(iter(p["setups"]))
        return ""

    def table(self, track_id: str, project: str, dtype: str | None = None) -> tuple[dict[int, Spw] | None, str]:
        """The track's table, indexed by MS SPW id when `dtype` is given and a numbering scheme was
        chosen for (project, dtype); by SDM index otherwise."""
        p = self.project(project) if project else None
        table, src = None, "none"
        if p:
            did = self._did(p, track_id)
            if did:
                table, src = table_from_tap_row(p["eb_rows"][did]), "tap"
            elif len(p.get("setups", {})) == 1:
                table, src = table_from_tap_row(next(iter(p["setups"].values()))), "tap_project"
        if track_id in self.products:
            table, src = overlay_products(table or None, self.products[track_id][0], src)
        if not table:   # a setup TAP lists without SPWs
            return None, "none"
        if table is not None and dtype is not None:
            scheme = self.schemes.get((project, dtype), {}).get("scheme", "identity")
            table = remap(table, scheme)
            if scheme != "identity":
                src = f"{src}+{scheme}"
        return table, src


def intervals(spw_sel: list[tuple], table: dict[int, Spw]) -> tuple[list[tuple[float, float, int, bool]], list[str]]:
    """[(f_lo_MHz, f_hi_MHz, spw, whole_spw)], problems. Channels beyond an SPW's count are clipped
    and reported (a numbering mismatch or a typo)."""
    out, problems = [], []
    for spw, c0, c1 in spw_sel:
        s = table.get(spw)
        if s is None:
            problems.append(f"spw {spw} not in setup")
            continue
        if c1 is not None and c1 >= s["nchan"]:
            problems.append(f"spw {spw} channel {c1} >= nchan {s['nchan']}")
            if c0 is not None and c0 >= s["nchan"]:
                continue
        lo, hi = s.interval_mhz(c0, c1)
        out.append((lo, hi, spw, c0 is None))
    return out, problems


def setup_summary(table: dict[int, Spw]) -> list[dict]:
    return [{"spw": k, "name": s["name"], "label": s.get("label", ""), "nchan": s["nchan"],
             "chan_khz": round(abs(s["df"]) / 1e3, 4), "lo_mhz": round(s.span_mhz[0], 4),
             "hi_mhz": round(s.span_mhz[1], 4)} for k, s in sorted(table.items())]


def dumps_tables(tables: dict[str, tuple[dict, str]]) -> str:
    return json.dumps({tid: {"source": src, "spws": setup_summary(t)} for tid, (t, src) in tables.items()
                       if t is not None}, indent=1)
