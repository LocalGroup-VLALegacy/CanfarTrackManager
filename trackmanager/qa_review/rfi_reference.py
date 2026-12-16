"""The VLA L-band RFI survey as a reference: where RFI is, how strong, how often.

Input: the survey CSVs (one spectrum per scan and polarization; metadata in the first row only:
receiver, polarization, scan name, time, az/el, configuration; then `frequency` in MHz, `intensity`
in Jy, `spw_id`), loose or inside the tarballs NRAO hands out. Tarballs are read in memory, never
extracted.

Each spectrum is divided by its own running median (the smooth bandpass/sky level), so the ratio is
~1 off RFI. Per frequency bin: the median ratio over scans, the 90th percentile, and the occupancy
(fraction of scans with ratio > `thresh`). Bins above `band_occupancy` or `band_ratio` merge into
bands, which are labelled with the allocation they overlap (KNOWN_BANDS, hand-written from the
ITU/NTIA tables for 1-2 GHz).

The survey (2026) is newer than most manual flags (2014-2025): a reference for where RFI lives, not
the truth for an older track.
"""
from __future__ import annotations

import csv
import io
import re
import tarfile
from pathlib import Path

# (lo MHz, hi MHz, source). Overlapping entries are all reported.
KNOWN_BANDS = [
    (960, 1215, "aeronautical radionavigation (DME/TACAN)"),
    (1029, 1031, "ATC interrogation 1030 MHz (SSR/IFF)"),
    (1089, 1091, "ATC reply / ADS-B 1090 MHz"),
    (1164, 1189, "GPS L5 / Galileo E5a"),
    (1189, 1214, "Galileo E5b / BeiDou B2"),
    (1215, 1240, "GPS L2 (1227.6)"),
    (1240, 1260, "GLONASS L2"),
    (1215, 1400, "long-range air surveillance radars"),
    (1260, 1300, "Galileo E6 / BeiDou B3"),
    (1380, 1382, "GPS L3 (1381.05)"),
    (1525, 1559, "Inmarsat / MSS downlink"),
    (1559, 1563, "BeiDou B1"),
    (1563, 1588, "GPS L1 / Galileo E1 (1575.42)"),
    (1592, 1610, "GLONASS L1"),
    (1610, 1626.5, "Iridium / Globalstar MSS"),
    (1610.6, 1613.8, "radio astronomy (OH 1612, protected)"),
    (1660, 1670, "radio astronomy (OH 1665/1667)"),
    (1670, 1710, "meteorological satellites / radiosondes (GOES 1686, NOAA HRPT)"),
    (1710, 1785, "mobile (LTE AWS uplink)"),
    (1850, 2000, "mobile (PCS)"),
]
NAME = re.compile(r"(?P<band>[A-Z]+)_(?P<pol>[RL]{2})_rfisurvey_(?P<res>[0-9.]+kHz)_(?P<series>[A-Za-z]+)\.(?P<mjd>\d+\.\d+)")


def known_sources(lo: float, hi: float) -> list[str]:
    return [name for a, b, name in KNOWN_BANDS if a < hi and b > lo]


def _parse_csv(text: str, label: str) -> dict:
    rows = list(csv.reader(io.StringIO(text)))
    head = rows[0]
    first = dict(zip(head, rows[1])) if len(rows) > 1 else {}
    fi, ii = head.index("frequency"), head.index("intensity")
    si = head.index("spw_id") if "spw_id" in head else None
    freq, inten, spw = [], [], []
    for r in rows[1:]:
        if len(r) <= max(fi, ii):
            continue
        try:
            freq.append(float(r[fi]))
            inten.append(float(r[ii]))
            spw.append(int(r[si]) if si is not None and r[si].strip() else -1)
        except ValueError:
            continue
    name = first.get("scan_name", "").strip() or Path(label).stem
    m = NAME.search(name)
    return {"file": label, "scan_name": name, "pol": first.get("polarization", "").strip() or (m and m["pol"]),
            "series": m["series"] if m else "", "mjd": float(m["mjd"]) if m else None,
            "datetime": first.get("scan_datetime", "").strip(), "az": first.get("scan_az", "").strip(),
            "el": first.get("scan_el", "").strip(), "config": first.get("configuration", "").strip(),
            "freq_mhz": freq, "intensity": inten, "spw_id": spw}


def load_scans(paths) -> list[dict]:
    """Every survey spectrum under the given files/dirs (.csv, or .tar/.tar.gz holding them)."""
    out = []
    files = []
    for p in map(Path, paths):
        files += sorted(p.rglob("*")) if p.is_dir() else [p]
    for f in files:
        name = f.name.lower()
        if name.endswith(".csv"):
            out.append(_parse_csv(f.read_text(), str(f)))
        elif name.endswith((".tar", ".tar.gz", ".tgz")):
            with tarfile.open(f) as tf:
                for m in tf.getmembers():
                    if m.isfile() and m.name.lower().endswith(".csv"):
                        out.append(_parse_csv(tf.extractfile(m).read().decode(), f"{f.name}:{m.name}"))
    return out


def spectra_matrix(scans: list[dict]):
    """(freq_mhz, ratio[n_scan, n_freq], meta list). Spectra are put on the first scan's grid."""
    import numpy as np
    import pandas as pd
    if not scans:
        raise ValueError("no RFI survey spectra found")
    grid = np.asarray(scans[0]["freq_mhz"])
    out, meta = [], []
    for s in scans:
        f, y = np.asarray(s["freq_mhz"]), np.asarray(s["intensity"], dtype=float)
        if len(f) != len(grid) or not np.allclose(f, grid):
            y = np.interp(grid, f, y, left=np.nan, right=np.nan)
        base = pd.Series(y).rolling(101, center=True, min_periods=11).median().to_numpy()
        with np.errstate(divide="ignore", invalid="ignore"):
            out.append(y / base)
        meta.append({k: s[k] for k in ("file", "scan_name", "pol", "series", "mjd", "datetime", "az", "el", "config")})
    return grid, np.vstack(out), meta


def per_bin(scans: list[dict], thresh: float = 3.0):
    """DataFrame, one row per frequency bin: median/p90 ratio, occupancy overall, per polarization
    and per pointing series."""
    import numpy as np
    import pandas as pd
    f, R, meta = spectra_matrix(scans)
    df = pd.DataFrame({"freq_mhz": f, "median_ratio": np.nanmedian(R, 0), "p90_ratio": np.nanpercentile(R, 90, 0),
                       "occupancy": np.nanmean(R > thresh, 0)})
    for key in ("pol", "series"):
        for val in sorted({m[key] for m in meta if m[key]}):
            idx = [i for i, m in enumerate(meta) if m[key] == val]
            df[f"occ_{key}_{val}"] = np.nanmean(R[idx] > thresh, 0)
    df.attrs["n_scans"] = len(meta)
    df.attrs["mjd_range"] = (min((m["mjd"] for m in meta if m["mjd"]), default=None),
                             max((m["mjd"] for m in meta if m["mjd"]), default=None))
    return df


def bands(bins, band_occupancy: float = 0.2, band_ratio: float = 2.0, merge_mhz: float = 0.5):
    """Contiguous RFI bands from `per_bin` output, strongest first."""
    import pandas as pd
    hot = bins[(bins.occupancy >= band_occupancy) | (bins.median_ratio >= band_ratio)]
    step = float(bins.freq_mhz.diff().median())
    out, cur = [], None
    for _, r in hot.iterrows():
        if cur and r.freq_mhz - cur["hi"] <= merge_mhz + step:
            cur["hi"] = r.freq_mhz
            cur["rows"].append(r)
        else:
            if cur:
                out.append(cur)
            cur = {"lo": r.freq_mhz, "hi": r.freq_mhz, "rows": [r]}
    if cur:
        out.append(cur)
    res = []
    pol_cols = [c for c in bins.columns if c.startswith("occ_pol_")]
    ser_cols = [c for c in bins.columns if c.startswith("occ_series_")]
    for b in out:
        rows = pd.DataFrame(b["rows"])
        peak = rows.loc[rows.median_ratio.idxmax()]
        lo, hi = b["lo"] - step / 2, b["hi"] + step / 2
        res.append({"lo_mhz": round(lo, 3), "hi_mhz": round(hi, 3), "width_mhz": round(hi - lo, 3),
                    "peak_mhz": round(peak.freq_mhz, 3), "peak_median_ratio": round(float(rows.median_ratio.max()), 2),
                    "max_p90_ratio": round(float(rows.p90_ratio.max()), 2),
                    "occupancy": round(float(rows.occupancy.max()), 3),
                    **{c.replace("occ_", "occupancy_"): round(float(rows[c].max()), 3) for c in pol_cols + ser_cols},
                    "known_source": "; ".join(known_sources(lo, hi))})
    return pd.DataFrame(res).sort_values("peak_median_ratio", ascending=False).reset_index(drop=True)
