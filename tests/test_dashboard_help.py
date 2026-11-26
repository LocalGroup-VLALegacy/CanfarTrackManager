"""M5: the dashboard's built-in help (trackmanager/dashboard/help.py) covers everything it shows,
and docs/dashboard.md carries the same reference."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import states as S  # noqa: E402
from trackmanager.dashboard import help as H  # noqa: E402
from trackmanager.dashboard import model  # noqa: E402

from test_dashboard_model import EBS, NOW, make_root  # noqa: E402


def test_docs_reference_is_current():
    text = H.DOCS.read_text()
    assert text == H.docs_with_reference(text), \
        "docs/dashboard.md is out of date: run python -m trackmanager.dashboard.help --write-docs"


def test_every_action_has_help():
    assert set(S.ACTIONS) <= set(H.ACTIONS)


def test_every_alarm_kind_and_needs_item_has_help(tmp_path):
    v = model.RunView(make_root(tmp_path, ebs=EBS, hb_age_s=500, cert="Nov 26 00:00:00 2026 GMT",
                                sheets={"alarm": "x", "drift": ["d"], "needs_you": [
                                    {"eb": e, "item": i, "detail": ""} for e, i in (
                                        ("a", "signup_without_email"), ("b", "ready_without_reviewer"),
                                        ("c", "stale_review"), ("d", "flag_rows_have_problems"),
                                        ("e", "flag_sheet_missing"))]},
                                archive={"alarm": {"error": "x"}}, workers={"orphans": ["o"]},
                                access={"drift": ["x"]}), now=NOW)
    kinds = {a["kind"] for a in v.alarms()}
    assert kinds <= set(H.ALARMS), kinds - set(H.ALARMS)
    items = {i["item"] for i in v.needs_you()}
    assert items <= set(H.NEEDS), items - set(H.NEEDS)
    # kinds raised only in other states
    assert {"controller", "cert", "disk", "summary", "protection"} <= set(H.ALARMS)
    assert {"preflight_failed", "skip_candidate"} <= set(H.NEEDS)


def test_every_table_column_has_help():
    app = pytest.importorskip("trackmanager.dashboard.app")
    cols = set(app.TRACK_COLS + app.JOB_COLS + app.STAT_COLS + app.PENDING_COLS + app.RECENT_COLS
               + ["eb", "stage", "item", "who", "detail", "target", "config", "total",
                  "ts", "actor", "from", "to", "reason"])
    assert cols <= set(H.COLUMNS), cols - set(H.COLUMNS)


def test_every_part_is_in_the_reference():
    ref = H.reference()
    for title, keys in H.TABS:
        assert f"### {title}" in ref
    assert set(H.PARTS) == {k for _, keys in H.TABS for k in keys} | {"help_tab"}
