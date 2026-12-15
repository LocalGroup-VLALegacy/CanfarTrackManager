"""qa_review: metrics of a (tiny, synthetic) products folder and the residual checks on them."""
import json

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("pandas")

from trackmanager.qa_review import product_metrics as pm  # noqa: E402
from trackmanager.qa_review import residual_check as rc  # noqa: E402

SDM = "20A-346.sb41457331.eb41841859.59737.50267736111"
HEAD = ("# x y chan scan field ant1 ant2 ant1name ant2name time freq spw corr obs\n"
        "# Channel Amp None None None None None None None MJD(seconds) GHz None None None\n")
DEFS = {0: {"label": "continuum_A0", "origname": "EVLA_L#A0C0#0", "chanwidth": 1e6, "bandwidth": 64e6,
            "freq_0_topo": 1000204287.6}}


def _amp_chan(spike_chan=None, missing=()):
    lines = [HEAD]
    for c in range(64):
        if c in missing:
            continue
        y = 1.0 + 0.01 * np.sin(c)
        if c == spike_chan:
            y = 3.0
        f = 1.0002042876 + c * 0.001
        for corr in ("RR", "LL"):
            lines.append(f"{c} {y:.5f} {c} 9 4 -1 -1 * * 5161322549.0 {f:.9f} 0 {corr} 0\n")
    return "".join(lines)


@pytest.fixture
def products(tmp_path):
    p = tmp_path / "products"
    (p / "scan_plots_txt").mkdir(parents=True)
    np.save(p / "spw_definitions.npy", DEFS, allow_pickle=True)
    # 3C48 shows RFI at channel 30; both targets show it; channels 40-44 were flagged everywhere.
    (p / "scan_plots_txt" / "field_3C48_amp_chan.txt").write_text(_amp_chan(30, missing=range(40, 45)))
    (p / "scan_plots_txt" / "field_M31LARGE_1_amp_chan.txt").write_text(_amp_chan(30, missing=range(40, 45)))
    (p / "scan_plots_txt" / "field_M31LARGE_2_amp_chan.txt").write_text(_amp_chan(30))   # flag 0:40~44 did not apply here
    (p / "manual_flagging.txt").write_text(
        f"# Manual flagging for track {SDM}\n# Config: A\n"
        "mode='manual' field='' spw='0:40~44' reason='[MANUAL] Issue: RFI Template. Flagged by TEMPLATE'\n"
        "mode='manual' field='' spw='9:0~3' reason='[MANUAL] Issue: RFI. Flagged by TEMPLATE'\n")
    (p / "weight_outliers.json").write_text(json.dumps({"threshold_sigma": 100.0, "hub_threshold": 0.9, "spws": {
        "0": {"n_rows": 100, "n_inf": 2, "n_outliers": 5, "median": 10.0, "scaled_mad": 0.5, "threshold": 60.0,
              "max_finite": 1e6, "column": "WEIGHT_SPECTRUM",
              "inf_weights": {"7": {"all": ["ea01", "ea02"], "hub": [], "hub_fractions": {"ea01": 0.04, "ea02": 0.04}, "n_rows": 2}},
              "finite_outliers": {"12": {"all": ["ea03", "ea04"], "hub": ["ea03"], "hub_fractions": {"ea03": 1.0, "ea04": 0.04}, "n_rows": 5}}}}}))
    return tmp_path


def test_metrics_sections(products):
    m = json.loads(pm.dumps(pm.compute(products)))
    assert m["spw"]["status"] == "COMPLETE" and m["spw"]["ms_ids_equal_sdm_index"]
    assert m["aqua"]["status"] == "UNAVAILABLE"           # missing product: never reported as clean
    assert m["inventory"]["weight_outliers.json"] and not m["inventory"]["weblog.tgz"]
    c = m["spectra"]["candidates"][0]
    assert c["chan"] == [30, 30] and c["n_fields"] == 3 and c["mhz"][0] == pytest.approx(1030.2043, abs=1e-3)   # channel centre
    assert m["manual_flags"]["n_rows_not_fitting_setup"] == 1     # spw 9 is not in this setup
    assert m["weights"]["n_inf"] == 2 and m["weights"]["n_outliers"] == 5


def test_residual_checks(products):
    m = json.loads(pm.dumps(pm.compute(products)))
    out = rc.run(m)
    na = out["flags_applied"]["findings"]
    assert len(na) == 1 and na[0]["where"][0]["field"] == "M31LARGE_2" and na[0]["where"][0]["n_chan_present"] == 5
    rfi = out["residual_rfi"]["findings"]
    assert rfi[0]["persistent"] and rfi[0]["spw"] == 0
    assert out["setup_fit"]["findings"][0]["flag"]["spw"] == "9:0~3"
    hubs = [f for f in out["weights"]["findings"] if f["check"] == "weight_outlier_hub"]
    assert hubs == [{**hubs[0], "antenna": "ea03", "scan": 12, "spws": [0]}]
    assert hubs[0]["suggested_row"] == {"Issue Description": "Weight outlier (>100 sigma)", "Scan": "12",
                                        "Antenna Name": "ea03", "SPW": "0"}
    assert any(f["check"] == "weight_outliers_no_hub" for f in out["weights"]["findings"])
    assert any(f["check"] == "missing_products" for f in out["pipeline"]["findings"])


def test_weights_unavailable_for_old_products(products):
    (products / "products" / "weight_outliers.json").unlink()
    m = json.loads(pm.dumps(pm.compute(products)))
    assert m["weights"]["status"] == "UNAVAILABLE"
    assert rc.weights(m)["status"] == "UNAVAILABLE"
    missing = [f for f in rc.pipeline_notices(m)["findings"] if f["check"] == "missing_products"][0]
    assert "weight_outliers.json" not in missing["missing"]


def test_spikes_helper():
    chan = np.arange(100)
    y = np.ones(100)
    y[[50, 51]] = 5.0
    out = pm._spikes(chan, 1.0 + chan * 1e-3, y)
    assert len(out) == 1 and out[0][:2] == (50, 51)


def test_product_sources_skips_tars_still_arriving(tmp_path):
    import os
    import time
    from trackmanager.qa_review import reference as ref
    old, new = tmp_path / "a_speclines_products.tar", tmp_path / "a_continuum_products.tar"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    t = time.time() - 3600
    os.utime(old, (t, t))
    logged = []
    assert ref.product_sources([tmp_path], settle_minutes=30, log=logged.append) == [old]
    assert "a_continuum_products.tar" in logged[0]
    assert ref.product_sources([tmp_path]) == sorted([old, new])


def test_latest_iterations_only(tmp_path):
    from trackmanager.qa_review import reference as ref
    eb = "M31_A_20A-346.sb1.eb2.60162.4"
    names = [f"{eb}_speclines_products.tar", f"{eb}_speclines_products-1.tar", f"{eb}_speclines_products-2.tar",
             f"{eb}_continuum_products.tar", "other_eb.eb3_speclines_products-10.tar",
             "other_eb.eb3_speclines_products-9.tar"]
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    folder = tmp_path / "trackdir"
    (folder / "products").mkdir(parents=True)
    got = {p.name for p in ref.latest_iterations(sorted(tmp_path.iterdir()))}
    assert got == {f"{eb}_speclines_products-2.tar", f"{eb}_continuum_products.tar",
                   "other_eb.eb3_speclines_products-10.tar", "trackdir"}


def test_warm_metrics_parallel_and_broken_tar(products, tmp_path):
    import tarfile
    from trackmanager.qa_review import reference as ref
    good = tmp_path / f"M31_A_{SDM}_speclines_products.tar"
    with tarfile.open(good, "w") as t:
        t.add(products / "products", arcname="products")
    bad = tmp_path / f"M31_A_{SDM}_continuum_products.tar"
    bad.write_bytes(good.read_bytes()[:700])          # truncated mid-member
    cache = ref.FileCache(tmp_path / "cache")
    logged = []
    errors = ref.warm_metrics(cache, [good, bad], jobs=2, log=logged.append)
    assert (tmp_path / "cache" / "metrics" / (ref._key(good) + ".json")).exists()
    assert set(errors) <= {str(bad)}
    # a second run finds everything that succeeded cached
    ref.warm_metrics(cache, [good], jobs=2, log=logged.append)
    assert "1 cached, 0 to compute" in logged[-1] or "1 cached, 0 to compute" in " ".join(logged)


def _ecsv(cols, rows, meta=""):
    head = ["# %ECSV 1.0", "# ---", "# datatype:"] + [f"# - {{name: {c}, datatype: float64}}" for c in cols]
    head += [f"# meta: !!omap", f"# - {{{meta}}}", "# schema: astropy-2.0"] if meta else ["# schema: astropy-2.0"]
    return "\n".join(head + [" ".join(cols)] + [" ".join(str(v) for v in r) for r in rows]) + "\n"


def _amp_chan_ecsv(scan, spike_chan=None, missing=()):
    rows = []
    for c in range(64):
        if c in missing:
            continue
        y = 3.0 if c == spike_chan else 1.0 + 0.01 * np.sin(c)
        for corr in ("RR", "LL"):
            rows.append((0, scan, c, round(1.0002042876 + c * 0.001, 9), corr, round(y, 5)))
    return _ecsv(["spw", "scan", "chan", "freq", "corr", "amp"], rows, "field: x")


def test_ecsv_products_read_like_text_exports(products, tmp_path):
    """The current pipeline's per-scan / per-antenna ECSV files give the same metrics as the older
    text exports, and the applied flags are found in inputs/."""
    txt = pm.compute(products)
    e = tmp_path / "iter_1"
    (e / "scan_plots_txt").mkdir(parents=True)
    (e / "final_caltable_txt").mkdir()
    (e / "inputs").mkdir()
    np.save(e / "spw_definitions.npy", DEFS, allow_pickle=True)
    for scan in (4, 6):
        (e / "scan_plots_txt" / f"field_3C48_amp_chan.scan_{scan}.ecsv").write_text(_amp_chan_ecsv(scan, 30, range(40, 45)))
        (e / "scan_plots_txt" / f"field_M31LARGE_1_amp_chan.scan_{scan}.ecsv").write_text(_amp_chan_ecsv(scan, 30, range(40, 45)))
        (e / "scan_plots_txt" / f"field_M31LARGE_2_amp_chan.scan_{scan}.ecsv").write_text(_amp_chan_ecsv(scan, 30))
    cols = ["corr", "chan", "ant1", "ant1name", "ant2", "ant2name", "spw", "scan", "time", "freq", "delay"]
    for a in range(5):
        (e / "final_caltable_txt" / f"{SDM}.ms.hifv_finalcals.s13_2.finaldelay_freq_delay_ant{a}.ecsv").write_text(
            _ecsv(cols, [(0, 0, a, f"ea0{a + 1}", -1, "*", 0, 6, 5293456466.5, 1.61, 2.0 + (40 if a == 3 else a * 0.1))]))
    (e / "inputs" / "manual_flagging.txt").write_text((products / "products" / "manual_flagging.txt").read_text())
    ecsv = pm.compute(e)
    assert ecsv["spectra"]["status"] == "COMPLETE"
    strip = lambda c: [{k: v for k, v in x.items() if k != "example_fields"} for x in c]
    assert strip(ecsv["spectra"]["candidates"]) == strip(txt["spectra"]["candidates"])
    assert ecsv["delays"]["status"] == "COMPLETE" and ecsv["delays"]["max_abs_delay_ns"]["ea04"] == 42.0
    assert ecsv["manual_flags"]["status"] == "COMPLETE" and ecsv["manual_flags"]["n_rows"] == 2
    assert ecsv["inventory"]["manual_flagging.txt"]
