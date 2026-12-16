"""qa_review.pilot: the reviewer's rows between iterations, candidate rows, and graded scoring."""
from trackmanager.qa_review import pilot

UNI = {"field": {"3C286", "NGC1", "NGC2"}, "scan": set(range(1, 11)),
       "chan": {(s, c) for s in (0, 1) for c in range(100)},
       "baseline": {frozenset(b) for b in [("ea01", "ea02"), ("ea01", "ea03"), ("ea02", "ea03")]}}
ROW = dict(field="", scan="", spw="", antenna="", desc="")


def test_human_rows_are_the_additions_without_names():
    prev = "# head\nmode='manual' spw='0:1~2' reason='[MANUAL] Issue: RFI. Flagged by TEMPLATE'\n"
    nxt = prev + ("mode='manual' spw='1:10~20' antenna='ea01&&ea02' reason='[MANUAL] Issue: RFI x. Flagged by Some One'\n"
                  "mode='manual' spw='0:5~6' reason='[MANUAL] Issue: tmpl. Flagged by TEMPLATE'\n")
    rows = pilot.human_rows(prev, nxt)
    assert rows == [{"field": "", "scan": "", "spw": "1:10~20", "antenna": "ea01&ea02", "corr": "", "start": "",
                     "end": "", "desc": "RFI x", "source": "human"}]
    assert "Some" not in str(rows)


def test_match_is_graded_per_axis():
    h = {**ROW, "spw": "0:10~19"}
    assert pilot.match(h, h, UNI)[0] == 1.0
    wide = {**ROW, "spw": "0:0~39"}                       # 4x too wide in channels
    assert pilot.match(h, wide, UNI)[0] == 0.25
    assert pilot.match(h, {**ROW, "spw": "1:10~19"}, UNI)[0] == 0.0
    ant = {**ROW, "antenna": "ea01"}                       # 2 of 3 baselines
    assert pilot.match({**ROW, "antenna": "ea01&ea02"}, ant, UNI)[1]["baseline"] == 0.5
    assert pilot.selection({**ROW, "spw": "0~1"}, UNI)["chan"] == UNI["chan"]


def test_correlation_and_time_are_axes():
    t0 = pilot.casa_to_mjds("2026/08/15/22:00:00")
    uni = {**UNI, "times": {1: [t0 + 5 * i for i in range(10)], 2: [t0 + 100 + 5 * i for i in range(10)]},
           "scan": {1, 2}}
    scan = {**ROW, "scan": "1"}
    assert pilot.match(scan, {**scan, "corr": "RR"}, uni)[1]["corr"] == 0.5
    short = {**scan, "start": "2026/08/15/22:00:00", "end": "2026/08/15/22:00:05"}       # 2 of 10
    assert pilot.match(scan, short, uni)[0] == 0.2
    assert pilot.match(short, short, uni)[0] == 1.0
    later = {**scan, "start": "2026/08/15/22:00:30", "end": "2026/08/15/22:00:35"}
    assert pilot.match(short, later, uni)[0] == 0.0
    # a time range alone selects the scans it reaches
    noscan = {**ROW, "start": "2026/08/15/22:00:00", "end": "2026/08/15/22:00:05"}
    assert pilot.selection(noscan, uni)["scan"] == {1}
    assert pilot.match(short, noscan, uni)[0] == 1.0
    assert pilot.casa_to_mjds("2026/08/15") is None


def test_set_f1():
    human = [{**ROW, "spw": "0:10~19"}, {**ROW, "field": "NGC1", "scan": "3,4", "spw": "1"}]
    cands = [{**ROW, "spw": "0:9~20", "check": "residual_rfi"}, {**ROW, "antenna": "ea03", "check": "delay_outlier"}]
    s = pilot.set_f1(cands, human, UNI)
    # the second human row overlaps the antenna-wide candidate only slightly: fields 1/3, scans 2/10,
    # channels 1/2, baselines 2/3
    assert s["per_human"][1]["best"] == round(1 / 3 * 2 / 10 * 1 / 2 * 2 / 3, 3)
    assert abs(s["recall"] - (10 / 12 + 1 / 45) / 2) < 2e-3
    assert s["per_human"][0]["candidate"]["check"] == "residual_rfi"
    assert 0 < s["f1"] < 1
    assert pilot.set_f1([], human, UNI)["recall"] == 0.0


def test_candidate_rows_follow_the_guidelines():
    rfi = dict(mhz=[1176.0, 1177.0], roles=["target"], n_target_fields_hit=3, n_target_fields_observed=4, max_z=40.0)
    chk = {"residual_rfi": {"findings": [
        {**rfi, "check": "residual_rfi", "spw": 6, "chan": [7, 9], "persistent": True, "known_sources": ["GPS"],
         "confidence": "high"},
        {**rfi, "check": "residual_rfi", "spw": 2, "chan": [40, 40], "persistent": False, "example_fields": ["NGC1"],
         "confidence": "low"},
        {**rfi, "check": "residual_rfi", "spw": 2, "chan": [60, 60], "persistent": False, "confidence": None},
        {"check": "spw_rfi_dominated", "spw": 3, "frac_pipeline_flagged": 0.3, "frac_rfi_regions": 0.2, "confidence": "medium"},
        {"check": "possible_line", "spw": 7, "chan": [42, 44]}]},
        "calibration": {"findings": [{"check": "bp_amp_outlier", "antenna": "ea14", "spw": 0, "z": 6.0},
                                     {"check": "bp_channel_spike", "spw": 1, "chan": [5, 6], "z": 9.0},
                                     {"check": "gain_scatter_outlier", "antenna": "ea11", "z": 7.0, "confidence": "medium"}]}}
    rows = pilot.candidate_rows(chk)
    assert [(r["spw"], r["field"], r["antenna"], r["confidence"]) for r in rows] == [
        ("6:6~10", "", "", "high"), ("2:39~41", "NGC1", "", "low"), ("3", "", "", "medium"),
        ("", "", "ea11", "medium")]
    assert rows[0]["desc"] == "rfi: 1176.0-1177.0 MHz (GPS), z 40, 3/4 targets (confidence: high)"


def test_confidence_tiers():
    from trackmanager.qa_review import residual_check as rc
    th = rc.DEFAULT_THRESHOLDS
    reg = lambda z, pers, frac, roles=("target",): {"check": "residual_rfi", "spw": 0, "chan": [1, 2], "max_z": z,
                                                    "persistent": pers, "frac_target_fields": frac, "roles": list(roles)}
    fs = [reg(50, True, 0.8), reg(50, True, 0.1, ("calibrator",)), reg(50, True, 0.1), reg(20, True, 0.9),
          reg(10, False, 0.1), reg(12, False, 0.1), reg(9, False, 0.1), {"check": "possible_line"}]
    rc._rfi_confidence(fs, th)
    assert [f.get("confidence") for f in fs] == ["high", "high", "medium", "medium", None, "low", None, None]
    spike = lambda z: {"check": "bp_channel_spike", "spw": 0, "chan": [3, 3], "z": z}
    weak, strong = spike(9.0), spike(40.0)
    rc._bp_spike_support(fs, [weak, strong], th)
    assert fs[4]["confidence"] == "high" and fs[4]["bp_spike_z"] == 40.0 and "supports_region" not in weak
    cal = [{"check": "delay_outlier", "antenna": "ea01"}, {"check": "gain_scatter_outlier", "antenna": "ea01"},
           {"check": "gain_scatter_outlier", "antenna": "ea02"}, {"check": "bp_amp_outlier", "antenna": "ea02"},
           {"check": "bp_amp_outlier", "antenna": "ea03"}, {"check": "baseline_outlier", "baseline": "ea01&ea02"}]
    rc._calibration_confidence(cal)
    assert [f.get("confidence") for f in cal] == ["medium", "medium", "medium", None, None, "high"]


def test_a_broken_gain_solution_is_high_confidence():
    from trackmanager.qa_review import residual_check as rc
    step = lambda ant, value, scans, table="finalphasegaincal_time_phase": {
        "check": "gain_max_step_outlier", "antenna": ant, "table": table, "value": value,
        "bad_solutions": {"scans": scans}}
    cal = [step("ea01", 170.0, [27, 29]), {"check": "gain_scatter_outlier", "antenna": "ea01"},
           step("ea02", 170.0, [27]), step("ea03", 60.0, [27, 29]),
           step("ea04", 170.0, [27, 29], "finalampgaincal_time_amp")]
    rc._calibration_confidence(cal)
    assert [f["confidence"] for f in cal] == ["high", "high", "low", "low", "low"]


def test_spw_lost_gives_a_low_whole_spw_row():
    from trackmanager.qa_review import residual_check as rc
    cov = lambda present: {"0": {"nchan": 100, "chan_present": present}, "1": {"nchan": 100, "chan_present": 95}}
    m = {"spectra": {"fields": {"A": {"role": "target", "coverage": cov(70)}, "B": {"role": "target", "coverage": cov(80)},
                                "C": {"role": "calibrator", "coverage": cov(10)}}}}
    regions = [{"check": "residual_rfi", "spw": 0, "chan": [10, 24]}, {"check": "residual_rfi", "spw": 1, "chan": [3, 4]}]
    out = rc._spw_lost(m, regions, rc.DEFAULT_THRESHOLDS)
    assert [(f["spw"], f["frac_pipeline_flagged"], f["frac_rfi_regions"], f["confidence"]) for f in out] == [(0, 0.25, 0.15, "medium")]
