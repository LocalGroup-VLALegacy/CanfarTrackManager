"""qa_review: reading flag workbooks into the corpus (dedup, data types, anonymization, parsing)."""
import datetime as dt

import pytest

pytest.importorskip("pandas")
openpyxl = pytest.importorskip("openpyxl")

from trackmanager.qa_review import flag_corpus as fc  # noqa: E402
from trackmanager.qa_review import taxonomy  # noqa: E402

SDM = "20A-346.sb38096442.eb38209668.58991.5012732176"
HEADER = ["", "SB Name", "Obs. Date", "Apply Row", "Issue Description", "Field Name", "Scan", "SPW",
          "Antenna Name", "Start Date/Time", "End Date/Time", "UVrange", "Correlation", "Name of QA person"]


def _tab(wb, title, sb, dtype, rows, cfg="C"):
    ws = wb.create_sheet(title)
    ws.append(["Scheduling Block", None, None, None, sb, None, None, None, "Data type", dtype])
    ws.append(["Observation Date", None, None, None, dt.datetime(2020, 5, 26)])
    ws.append(["Target", None, None, None, "M31"])
    ws.append(["Configuration", None, None, None, cfg])
    ws.append(HEADER)
    ws.append(["MJD", None, None, True, "This is an example issue"])
    for r in rows:
        ws.append(["58991", sb, None, *r])


def _rows():
    # apply, desc, field, scan, spw, ant, start, end, uv, corr, who
    return [
        (True, "RFI OH1612 Template", None, None, "7:400~511", None, None, None, None, " ", "TEMPLATE"),
        (True, "RFI", "M31*", 13.0, "7", None, "2022/06/07/12:58:00.0", None, None, None, "Alex Example"),
        (True, "Low amp baseline, ask Alex", None, None, "5", "ea13&&ea28", None, None, None, None, "Alex Example"),
        (False, "RFI", None, None, "0:30", None, None, None, None, None, "Alex Example"),
        (True, "Bad spw", None, None, "1:5-9", None, None, None, None, None, "Alex Example"),
    ]


@pytest.fixture
def books(tmp_path):
    a = openpyxl.Workbook()
    a.remove(a.active)
    _tab(a, "M31_C_20A-346_58991_38209668_sp", SDM, "SPECLINES", _rows())
    _tab(a, "Lines M31_C_20A-346_58991_38209", SDM, None, _rows()[:2])       # older round, no data type
    _tab(a, "M31_C_20A-346_58991_38209668", SDM, None, [(True, "Phase jump", "J0319+4130", 62, None, "ea27",
                                                         None, None, None, None, "Sam Sample")])
    _tab(a, "14A-235_3", SDM, None, [(True, "RFI", None, None, "20", None, None, None, None, None, "Sam Sample")])
    a.save(tmp_path / "M31_SB_Issue_Tracking.xlsx")
    b = openpyxl.Workbook()
    b.remove(b.active)
    _tab(b, "M31_C_20A-346_58991_38209668_sp", SDM, "SPECLINES", _rows())      # the same sheet, copied
    b.save(tmp_path / "SB_Issue_Tracking.xlsx")
    return tmp_path


def test_corpus_dedup_dtypes_and_labels(books):
    rows, tabs = fc.build(fc.collect([books]))
    kept = tabs[tabs.dup_of == ""]
    assert len(tabs) == 5 and len(kept) == 4                  # the copy in the combined book is dropped
    dup = tabs[tabs.dup_of != ""].iloc[0]
    assert dup.book == "SB_Issue_Tracking.xlsx"                # per-target books win
    d = {t.tab: t.dtype for t in kept.itertuples()}
    assert d["Lines M31_C_20A-346_58991_38209"] == "speclines"
    assert d["M31_C_20A-346_58991_38209668"] == "continuum"     # sibling of a 'Lines' tab
    lab = kept[kept.tab == "14A-235_3"].iloc[0]
    assert lab.track_id == "14A-235_3" and lab.project == "14A-235" and not lab.is_sdm   # stale E1 ignored
    assert lab["dtype"] == "continuum"


def test_no_names_leave_the_reader(books):
    rows, tabs = fc.build(fc.collect([books]))
    text = " ".join(rows.astype(str).values.ravel()) + " ".join(tabs.astype(str).values.ravel())
    for name in ("Alex", "Example", "Sam", "Sample"):
        assert name not in text
    assert "reviewer" not in rows.columns and "notes" not in rows.columns
    assert "ask [reviewer]" in " ".join(rows.desc)
    assert rows.by_template.sum() == 2 and rows.is_template.sum() == 2


def test_row_normalization(books):
    rows, _ = fc.build(fc.collect([books]))
    r = rows[(rows.desc == "RFI") & (rows.scan != "")].iloc[0]
    assert r.scan == "13" and r.start == "2022/06/07/12:58:00" and r.kind == "spw+scan+time+field"
    bad = rows[rows.spw == "1:5-9"].iloc[0]
    assert not bad.spw_parse_ok and bad.sheet_problems
    single = rows[rows.spw == "0:30"].iloc[0]
    assert single.spw_parse_ok and fc.decode_spw_sel(single.spw_sel) == [(0, 30, 30)]
    assert rows[rows.antenna == "ea13&&ea28"].iloc[0].antennas == "ea13,ea28"


def test_parse_spw():
    assert fc.parse_spw("0:27~33;38~44,5") == [(0, 27, 33), (0, 38, 44), (5, None, None)]
    assert fc.parse_spw("5, 7, 10.0") == [(5, None, None), (7, None, None), (10, None, None)]
    assert fc.parse_spw("1~3") == [(1, None, None), (2, None, None), (3, None, None)]
    assert fc.parse_spw("3:10~5") is None and fc.parse_spw("x") is None and fc.parse_spw("") == []


def test_manual_flagging_text_drops_names():
    rows = fc.parse_manual_flagging(
        "# header\nmode='manual' field='' spw='7:400~511' correlation=' ' reason='[MANUAL] Issue: RFI OH1612 Template. Flagged by TEMPLATE'\n"
        "mode='manual' field='M31*' scan='13' spw='7' timerange='>2022/06/07/12:58:00' reason='[MANUAL] Issue: RFI. Flagged by Alex Example '\n")
    assert [r["reviewer"] for r in rows] == ["TEMPLATE", ""]
    assert rows[1]["start"] == "2022/06/07/12:58:00" and rows[1]["scan"] == "13"


@pytest.mark.parametrize("text,cat", [
    ("RFI Template", "template"), ("Lower BB noise Template", "template"), ("RFI on BP", "rfi"),
    ("Low amps on baseline", "bad_baseline"), ("phase (short) gain 2", "gain_phase"), ("Not on source", "not_on_source"),
    ("beginning", "scan_start"), ("ending", "scan_end"), ("Failed BP", "bandpass"), ("correlator issue", "hardware"),
    ("bad spw", "bad_channels"), ("RFI? elevated amps + imaging striping", "rfi"), ("", "blank"), ("xyzzy", "other")])
def test_taxonomy(text, cat):
    assert taxonomy.categorize(text) == cat
