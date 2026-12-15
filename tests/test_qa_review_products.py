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


AQUA_2025 = """<?xml version="1.0"?>
<PipelineAquaReport>
 <QaSummary><CasaVersion>6.6.6.18</CasaVersion><PipelineVersion>2025.1.0.37</PipelineVersion></QaSummary>
 <QaPerStage>
  <Stage Number="3" Name="hifv_flagdata">
   <RepresentativeScore Score="0.3" Reason="Clipping 13.65% in spectral line spw 0."/>
   <SubScore Score="0.3" Reason="Clipping 13.65% in spectral line spw 0."><Metric Name="clip" Value="0.13"/></SubScore>
  </Stage>
  <Stage Number="14" Name="hifv_applycals">
   <RepresentativeScore Score="0.73" Reason="For x.ms, intent(s): TARGET, 20.06% of the data was newly flagged by applycal flagging agents, for a total of 38.07% flagged."/>
   <SubScore Score="0.9" Reason="For x.ms, intent(s): BANDPASS, 1.00% of the data was newly flagged by applycal flagging agents, for a total of 38.94% flagged."/>
   <SubScore Score="0.73" Reason="For x.ms, intent(s): TARGET, 20.06% of the data was newly flagged by applycal flagging agents, for a total of 38.07% flagged."/>
  </Stage>
  <Stage Number="5" Name="hifv_priorcals"><RepresentativeScore Score="Undefined" Reason=""/></Stage>
 </QaPerStage>
 <ObservationSummary><FlaggedFraction><Flagdata><clip>0.076</clip><online>0.0</online></Flagdata>
  <StatWt><Target name="NGC4298">0.42</Target></StatWt></FlaggedFraction></ObservationSummary>
</PipelineAquaReport>
"""


def test_aqua_2025_layout(tmp_path):
    (tmp_path / "pipeline_aquareport.xml").write_text(AQUA_2025)
    a = pm.aqua(pm.Products(tmp_path))
    assert a["pipeline_version"] == "2025.1.0.37"
    assert a["target_total_flagged_pct"] == 38.07          # the TARGET intent, not the bandpass one
    assert a["min_stage_score"] == 0.3
    assert [s["score"] for s in a["stages"]] == [0.3, 0.73, None]
    assert a["flagdata_fractions"]["clip"] == 0.076 and a["statwt_flagged_fraction"] == {"NGC4298": 0.42}


def _line_products(tmp_path, cal_spike):
    """A target spike at 1030.2 MHz (chan 30), with the target's velocity range putting its HI there."""
    d = tmp_path / ("cal" if cal_spike else "nocal")
    (d / "scan_plots_txt").mkdir(parents=True)
    np.save(d / "spw_definitions.npy", DEFS, allow_pickle=True)
    (d / "scan_plots_txt" / "field_3C48_amp_chan.scan_4.ecsv").write_text(_amp_chan_ecsv(4, 30 if cal_spike else None))
    for f in ("NGC4298", "NGC4654", "NGC4569"):
        (d / "scan_plots_txt" / f"field_{f}_amp_chan.scan_6.ecsv").write_text(_amp_chan_ecsv(6, 30 if f == "NGC4298" else None))
    (d / "target_velocity_ranges.ecsv").write_text(
        "# %ECSV 1.0\n# ---\ntarget line restfreq_GHz vlow_kms vhigh_kms\n"
        "NGC4298 HI 1.420405752 82000.0 82800.0\nNGC4654 HI 1.420405752 0.0 100.0\nNGC4569 HI 1.420405752 0.0 100.0\n")
    return d


def test_target_line_in_any_spw_is_possible_line(tmp_path):
    m = pm.compute(_line_products(tmp_path, cal_spike=False))
    out = rc.residual_rfi(m)["findings"]
    assert [x["check"] for x in out] == ["possible_line"] and out[0]["lines"] == ["HI"]
    assert out[0]["fields"] == ["NGC4298"]


def test_line_also_on_calibrator_is_rfi(tmp_path):
    m = pm.compute(_line_products(tmp_path, cal_spike=True))
    out = rc.residual_rfi(m)["findings"]
    assert {x["check"] for x in out} == {"residual_rfi"}
    assert all(x["persistent"] for x in out)                 # on a calibrator


def _cands(n_hit, n_obs, roles=("target",)):
    return {"spectra": {"status": "COMPLETE", "n_target_fields": n_obs, "candidates": [
        {"spw": 0, "label": "", "chan": [1, 1], "mhz": [1000.0, 1000.0], "n_fields": n_hit, "frac_target_fields": n_hit / n_obs,
         "n_target_fields_hit": n_hit, "n_target_fields_observed": n_obs, "roles": list(roles), "max_z": 9.0,
         "kind": "spike", "example_fields": []}]}}


def test_persistence_needs_two_target_fields_or_a_calibrator():
    persistent = lambda m: rc.residual_rfi(m)["findings"][0]["persistent"]
    assert not persistent(_cands(1, 3))
    assert persistent(_cands(2, 3))
    assert persistent(_cands(1, 3, roles=("calibrator", "target")))
    assert not persistent(_cands(2, 40))                     # 5% of a mosaic is below spike_min_fields_frac


def test_coverage_and_antenna_floor():
    m = {"spw": {"spws": [{"spw": 0, "label": "HI", "lo_mhz": 1415, "hi_mhz": 1423},
                          {"spw": 4, "label": "continuum_B0", "lo_mhz": 988, "hi_mhz": 1116},
                          {"spw": 6, "label": "continuum_B2", "lo_mhz": 1244, "hi_mhz": 1372}]},
         "spectra": {"status": "COMPLETE", "fields": {
             "3C286": {"coverage": {"0": {"chan_present": 4000, "nchan": 4096}, "6": {"chan_present": 40, "nchan": 128}}}}},
         "antennas": {"fields": {"J1407+2827": {"z": {"ea06": -5.6, "ea10": -6.0},
                                                "amp_rel_to_array": {"ea06": 0.982, "ea10": 0.7}}}}}
    cov = rc.coverage(m)["findings"]
    assert [(x["check"], x["spw"]) for x in cov] == [("spw_absent", 4), ("spw_low_coverage", 6)]
    amp = [x for x in rc.calibration(m)["findings"] if x["check"] == "calibrator_antenna_amp"]
    assert [x["antenna"] for x in amp] == ["ea10"]           # a 2% difference is not a finding


def _iter_tree(root):
    """calibrated/products/<EB>/iter_<n>/ for 2 EBs x 2 iterations; EB b's iter_2 is still running."""
    eb_a, eb_b = "26A-247.sb1.eb11.61266.1", "26A-247.sb2.eb22.61267.2"
    for eb, n, done in [(eb_a, 1, True), (eb_a, 2, True), (eb_b, 1, True), (eb_b, 2, False)]:
        d = root / eb / f"iter_{n}"
        d.mkdir(parents=True)
        (d / "spw_definitions.npy").write_bytes(b"x")
        if done:
            (d / "pipeline_aquareport.xml").write_text("<x/>")
    return eb_a, eb_b


def test_iteration_folders(tmp_path):
    from trackmanager.qa_review import reference as ref
    eb_a, eb_b = _iter_tree(tmp_path)
    found = ref.product_sources([tmp_path])
    assert {pm.source_name(x) for x in found} == {f"{eb_a}__iter_1", f"{eb_a}__iter_2", f"{eb_b}__iter_1"}
    stats = {}
    latest = ref.latest_iterations(found, stats=stats)
    assert {pm.source_name(x) for x in latest} == {f"{eb_a}__iter_2", f"{eb_b}__iter_1"}
    assert stats["superseded"] == 1
    assert ref.iteration_groups(found)[str(tmp_path / eb_a)][1].name == "iter_1"
    # one EB folder given directly, and one iteration folder
    assert len(ref.product_sources([tmp_path / eb_a])) == 2
    assert ref.product_sources([tmp_path / eb_a / "iter_1"]) == [tmp_path / eb_a / "iter_1"]
    m = pm.compute(tmp_path / eb_a / "iter_2", sections=["spw"])
    assert m["sdm"] == eb_a and m["dtype"] == "combined"


def test_cache_keys_ignore_mtime(tmp_path):
    import os
    from trackmanager.qa_review import reference as ref
    tar = tmp_path / "x_speclines_products.tar"
    tar.write_bytes(b"abc")
    k = ref._key(tar)
    os.utime(tar, (1, 1))
    assert ref._key(tar) == k and k.endswith(f"-v{pm.METRICS_VERSION}")
    assert ref._key(tar, version=99) != k
    wb = tmp_path / "flags.xlsx"
    wb.write_bytes(b"one")
    k = ref._key(wb, "workbooks")
    os.utime(wb, (1, 1))
    assert ref._key(wb, "workbooks") == k
    wb.write_bytes(b"two")                         # same size, new content
    assert ref._key(wb, "workbooks") != k
    eb_a, _ = _iter_tree(tmp_path / "p")
    d = tmp_path / "p" / eb_a / "iter_1"
    k = ref._key(d)
    assert k.startswith(f"{eb_a}__iter_1-")
    (d / "new.txt").write_text("more")              # a folder changes member by member
    assert ref._key(d) != k


def test_build_falls_back_to_readable_iteration(products, tmp_path):
    """Only the metrics step of build(): the latest tar is truncated, the one before reads."""
    import tarfile
    from trackmanager.qa_review import reference as ref
    old = tmp_path / "in" / f"M31_A_{SDM}_speclines_products.tar"
    old.parent.mkdir()
    with tarfile.open(old, "w") as t:
        t.add(products / "products", arcname="products")
    new = tmp_path / "in" / f"M31_A_{SDM}_speclines_products-1.tar"
    new.write_bytes(old.read_bytes()[:700])
    found = ref.product_sources([old.parent])
    assert ref.latest_iterations(found) == [new]
    assert ref.iteration_groups(found)[f"M31_A_{SDM}_speclines_products"] == [new, old]


def test_weblog_qa_scores_only_from_qa_table(tmp_path):
    """The statwt page (stage 16) has numeric tables after the QA summary: not scores."""
    import io
    import tarfile
    html = ("<h1>Statwt</h1><table summary='Pipeline QA summary'><tr><td>0.90</td><td>High weights.</td></tr>"
            "<tr><td>1.00</td><td>Flagging increase is within normal range.</td></tr></table>"
            "<table><tr><td>0.02</td><td>5164.2</td></tr></table>")
    d = tmp_path / "products"
    d.mkdir()
    with tarfile.open(d / "weblog.tgz", "w:gz") as t:
        b = html.encode()
        ti = tarfile.TarInfo("pipeline-x/html/stage16/t2-4m_details.html")
        ti.size = len(b)
        t.addfile(ti, io.BytesIO(b))
    w = pm.compute(tmp_path, sections=["weblog"])["weblog"]
    assert [q["score"] for q in w["stages"][0]["qa"]] == [0.9, 1.0]


def test_gap_clusters_and_regions():
    """Spikes, edge deviations and the pipeline's partial flags join into one region, the unit a
    reviewer flags; a cleanly flagged gap with nothing left at its edges is no region."""
    cr = [[6, 107], [116, 119], [129, 130], [146, 504]]
    gc = pm.gap_clusters(cr)
    assert gc == [{"lo": 108, "hi": 145, "islands": [[116, 119], [129, 130]]}]
    assert len(pm.gap_clusters([[0, 10], [40, 50]], island_max=5)) == 1
    fields = {"3C286": {"role": "calibrator", "spikes": [{"spw": 3, "chan": [117, 118], "z": 9.0, "kind": "spike"}],
                        "gap_clusters": {3: gc, 5: [{"lo": 20, "hi": 30, "islands": []}]},
                        "edges": [{"spw": 3, "chan": 146, "z": -8.0, "corr": "RR"}], "coverage": {}},
              "NGC1": {"role": "target", "spikes": [{"spw": 3, "chan": [300, 300], "z": 7.0, "kind": "possible_line",
                                                     "lines": ["OH1720"]}], "coverage": {}}}
    regions = pm.rfi_regions(fields, [], None, {3: {"NGC1"}})
    assert [(r["spw"], r["chan"], r["kind"]) for r in regions] == [(3, [108, 146], "rfi"), (3, [300, 300], "possible_line")]
    r = regions[0]
    assert r["has_gap"] and r["n_spikes"] == 1 and r["n_edges"] == 1 and r["roles"] == ["calibrator"]


def test_baselines_low_in_one_correlation(tmp_path):
    """A baseline at half amplitude in RR on two calibrators is a bad baseline (a row); high
    amplitude on one calibrator is reported only."""
    from trackmanager.qa_review import residual_check as rc
    ants = [f"ea{i:02d}" for i in range(1, 11)]
    d = tmp_path / "products" / "scan_plots_txt"
    d.mkdir(parents=True)
    for field in ("3C286", "J1254+1141"):
        for scan in (2, 5):
            rows = []
            for i, a in enumerate(ants):
                for j, b in enumerate(ants[i + 1:], i + 1):
                    for corr in ("RR", "LL"):
                        amp = 10 + 0.05 * ((i * 7 + j * 3) % 5)
                        if (a, b) == ("ea03", "ea07") and corr == "RR":
                            amp *= 0.5
                        if field == "3C286" and (a, b) == ("ea01", "ea02"):
                            amp *= 2
                        rows.append((0, scan, i, j, a, b, 100.0, corr, round(amp, 4)))
            (d / f"field_{field}_amp_ant1.scan_{scan}.ecsv").write_text(
                _ecsv(["spw", "scan", "ant1", "ant2", "ant1name", "ant2name", "uvdist", "corr", "amp"], rows))
    m = pm.compute(tmp_path, sections=["baselines"])
    assert m["baselines"]["status"] == "COMPLETE"
    got = {(f["check"], f["baseline"], tuple(f["corrs"])) for f in rc.calibration(m)["findings"]}
    assert ("baseline_outlier", "ea03&ea07", ("RR",)) in got
    assert ("baseline_high_amp", "ea01&ea02", ("LL", "RR")) in got
    assert not any(c == "baseline_outlier" and b != "ea03&ea07" for c, b, _ in got)


def test_time_to_scan():
    scans = [(2, 100.0, 200.0), (3, 400.0, 500.0)]
    assert pm.time_to_scan(150, scans) == 2 and pm.time_to_scan(450, scans) == 3
    assert pm.time_to_scan(300, scans) is None and pm.time_to_scan(230, scans) == 2


def test_scan_variability(tmp_path):
    """A scan whose amplitude varies 4x more than the field's quiet scans is found, in both
    correlations; a noise-dominated field is not judged."""
    from trackmanager.qa_review import residual_check as rc
    d = tmp_path / "products" / "scan_plots_txt"
    d.mkdir(parents=True)
    rng = np.random.default_rng(1)
    for field, level, noisy in (("NGC1", 1.0, 0.05), ("NGC2", 0.01, 0.6)):
        for scan in (2, 4, 6, 8, 10):
            rows = []
            for i in range(30):
                for corr in ("RR", "LL"):
                    s_ = noisy * (4 if (field == "NGC1" and scan == 8) else 1)
                    rows.append((0, scan, 5e9 + scan * 1000 + i * 5, corr, round(level * (1 + s_ * rng.standard_normal()), 5)))
            (d / f"field_{field}_amp_time.scan_{scan}.ecsv").write_text(_ecsv(["spw", "scan", "time", "corr", "amp"], rows))
    m = pm.compute(tmp_path, sections=["time"])
    f = [x for x in rc.time_checks(m)["findings"] if x["check"] == "scan_variability"]
    assert [(x["field"], x["scans"], x["spws"]) for x in f] == [("NGC1", [8], [0])]
