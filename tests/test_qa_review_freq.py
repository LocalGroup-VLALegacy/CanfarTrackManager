"""qa_review: SPW -> frequency tables, MS numbering schemes, occupancy, the RFI survey reader."""
import io
import pickle
import tarfile

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")

from trackmanager.qa_review import rfi_reference, rfi_stats  # noqa: E402
from trackmanager.qa_review import spw_freq as sf  # noqa: E402

# From one 20A-346 speclines spw_definitions.npy (two SPWs).
DEFS = {0: {"label": "continuum_A0", "origname": "EVLA_L#A0C0#0", "chanwidth": 1e6, "bandwidth": 64e6,
            "freq_0_topo": 1000204287.61778},
        7: {"label": "OH1612", "origname": "EVLA_L#A0C0#7", "chanwidth": 7812.5, "bandwidth": 4e6,
            "freq_0_topo": 1611918164.61778}}
# The matching TAP row: center frequency half a channel above the midpoint.
TAP = {"spw_names": "EVLA_L#A0C0#0,EVLA_L#A0C0#7,EVLA_L#B0D0#16",
       "center_frequencies": f"{1000204287.61778 + 32e6 + 0.5e6},{1611918164.61778 + 256.5 * 7812.5},1052.0e6",
       "bandwidths": "64000000.0,4000000.0,64000000.0", "nums_channels": "64,512,64",
       "spectral_resolutions": "1000000.0,7812.5,1000000.0"}


def test_tables_agree():
    npy, same = sf.table_from_spw_definitions(DEFS)
    tap = sf.table_from_tap_row(TAP)
    assert same
    for k in (0, 7):
        assert npy[k]["nchan"] == tap[k]["nchan"]
        assert abs(npy[k]["f0"] - tap[k]["f0"]) < 1.0
    lo, hi = npy[7].interval_mhz(400, 511)
    assert lo == pytest.approx(1611.918164 + 399.5 * 0.0078125, abs=1e-6)
    assert hi == pytest.approx(1611.918164 + 511.5 * 0.0078125, abs=1e-6)


def test_load_spw_definitions(tmp_path):
    # as ReductionPipeline saves it: a pickled dict holding numpy scalars
    defs = {np.int64(7): {**DEFS[7], "freq_0_topo": np.float64(DEFS[7]["freq_0_topo"]), "baseband": np.str_("A0C0")}}
    np.save(tmp_path / "s.npy", defs, allow_pickle=True)
    assert sf.load_spw_definitions(tmp_path / "s.npy") == defs
    assert sf.load_spw_definitions((tmp_path / "s.npy").read_bytes()) == defs


def test_load_spw_definitions_runs_no_code(tmp_path):
    class Evil:
        def __reduce__(self):
            return (exec, ("raise SystemExit('ran')",))

    np.save(tmp_path / "s.npy", {0: Evil()}, allow_pickle=True)
    with pytest.raises(pickle.UnpicklingError, match="refusing"):
        sf.load_spw_definitions(tmp_path / "s.npy")


def test_intervals_report_misfits():
    tap = sf.table_from_tap_row(TAP)
    ivs, problems = sf.intervals([(7, 400, 520), (3, None, None)], tap)
    assert len(ivs) == 1 and any("520 >= nchan 512" in p for p in problems) and any("spw 3" in p for p in problems)


def test_remap_schemes():
    tap = sf.table_from_tap_row(TAP)
    cont = sf.remap(tap, "reindex_continuum")
    assert [s["name"] for s in cont.values()] == ["EVLA_L#A0C0#0", "EVLA_L#B0D0#16"]
    assert sf.remap(tap, "reindex_lines")[0]["name"] == "EVLA_L#A0C0#7"


def test_did_alias(tmp_path):
    m = sf.FreqMapper(tmp_path, offline=True)
    p = {"ebs": {"20A-346_sb42966791_1_1.59887.167648726856": "x"},
         "eb_rows": {"20A-346_sb42966791_1_1.59887.167648726856": TAP}, "setups": {"x": TAP, "y": TAP}}
    assert m._did(p, "20A-346.sb42966791.eb42977143.59887.167648726856") == "20A-346_sb42966791_1_1.59887.167648726856"


def test_occupancy_counts_tracks():
    tap = sf.table_from_tap_row(TAP)
    rows = pd.DataFrame([{"track_id": t, "project": "P", "dtype": "speclines", "config": "A", "obs_date": "2021/01/01"}
                         for t in ("t1", "t2")])
    lo, hi = tap[7].interval_mhz(400, 410)
    ivals = pd.DataFrame([{"track_id": "t1", "dtype": "speclines", "applied": True, "is_template": False,
                           "lo_mhz": lo, "hi_mhz": hi, "whole_spw": False, "role": "all", "time_limited": False}])
    tables = {("t1", "P", "speclines"): (tap, "tap"), ("t2", "P", "speclines"): (tap, "tap")}
    occ = rfi_stats.occupancy(rows, ivals, tables, {("P", "speclines"): {"A0C0:line"}})
    hit = occ[(occ.lo_mhz <= (lo + hi) / 2) & (occ.hi_mhz > (lo + hi) / 2)].iloc[0]
    assert hit.ncov_all == 2 and hit.nchan_all == 1 and hit.occ_chan == 0.5
    far = occ[(occ.lo_mhz <= 1500) & (occ.hi_mhz > 1500)].iloc[0]
    assert far.ncov_all == 0                     # 1500 MHz is in no line window of this setup


def _survey_csv(pol, mjd, spike_at=1090.0):
    f = np.arange(1000.0, 1200.0, 0.142857)
    y = np.full(f.size, 0.03)
    y[np.argmin(abs(f - spike_at))] = 3.0
    out = io.StringIO()
    out.write("instrument,receiver,polarization,intensity_unit,scan_name,scan_datetime,scan_az,scan_el,configuration,frequency,intensity,spw_id\n")
    for i, (a, b) in enumerate(zip(f, y)):
        meta = f"VLA,L,{pol},Jy,L_{pol}_rfisurvey_143kHz_S.{mjd},2026-04-20T18:13:10+00:00,180.0,30.0,A" if i == 0 else " , , , , , , , , "
        out.write(f"{meta},{a:.6f},{b:.6f},0\n")
    return out.getvalue()


def test_survey_reader_and_bands(tmp_path):
    tarp = tmp_path / "drift.tar.gz"
    with tarfile.open(tarp, "w:gz") as tf:
        for pol in ("RR", "LL"):
            data = _survey_csv(pol, "61160.78").encode()
            ti = tarfile.TarInfo(f"./L_{pol}_rfisurvey_143kHz_S.61160.78.csv")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    scans = rfi_reference.load_scans([tarp])
    assert {s["pol"] for s in scans} == {"RR", "LL"} and scans[0]["series"] == "S"
    bins = rfi_reference.per_bin(scans)
    bands = rfi_reference.bands(bins)
    assert len(bands) == 1 and abs(bands.peak_mhz[0] - 1090.0) < 0.2
    assert "ADS-B" in bands.known_source[0]


def test_products_table_refines_tap_never_replaces_it():
    tap = {i: sf.Spw(f0=1.0e9 + i * 64e6, df=1e6, nchan=64, name=f"EVLA_L#A0C0#{i}", label="", sdm_index=i)
           for i in range(4)}
    exact = sf.Spw(f0=1.0e9 + 2 * 64e6 + 0.5e6, df=1e6, nchan=64, name="EVLA_L#A0C0#2", label="HI", sdm_index=2)
    table, src = sf.overlay_products(tap, {0: exact}, "tap")    # MS id 0 = SDM SPW 2
    assert sorted(table) == [0, 1, 2, 3] and table[2] is exact and table[0] is tap[0]
    assert src == "tap+products"
    alone, src = sf.overlay_products(None, {0: exact}, "none")
    assert list(alone) == [2] and src == "products"
