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
    assert rows == [{"field": "", "scan": "", "spw": "1:10~20", "antenna": "ea01&ea02", "desc": "RFI x", "source": "human"}]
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
    chk = {"residual_rfi": {"findings": [
        {"check": "residual_rfi", "spw": 6, "chan": [7, 9], "persistent": True, "known_sources": ["GPS"]},
        {"check": "residual_rfi", "spw": 2, "chan": [40, 40], "persistent": False, "example_fields": ["NGC1"]},
        {"check": "possible_line", "spw": 7, "chan": [42, 44]}]},
        "calibration": {"findings": [{"check": "bp_amp_outlier", "antenna": "ea14", "spw": 0},
                                     {"check": "gain_scatter_outlier", "antenna": "ea11"}]}}
    rows = pilot.candidate_rows(chk)
    assert [(r["spw"], r["field"], r["antenna"]) for r in rows] == [
        ("6:6~10", "", ""), ("2:39~41", "NGC1", ""), ("0", "", "ea14"), ("", "", "ea11")]
