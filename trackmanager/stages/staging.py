"""STAGING dispatch (M6): a track with a pasted NRAO link downloads (stages/fetch_raw.py); any other
track stages a local SDM or tar (stages/stage_local.py). A running attempt is watched by the
module that submitted it (its attempt file records `source`), so a config change mid-run cannot
send it to the wrong one."""
from __future__ import annotations

from ..store import read_json
from . import fetch_raw, stage_local


def module_for(ctl, st):
    """The module of the current attempt when one is running, else the one the next attempt uses."""
    if st.get("activity") == "running":
        att = read_json(stage_local.attempt_ref(ctl, st).path) or {}
        if att:
            return fetch_raw if att.get("source") == "nrao_link" else stage_local
    return fetch_raw if st.get("link") else stage_local


def submit(ctl, st):
    return module_for(ctl, st).submit(ctl, st)


def reconcile(ctl, st):
    return module_for(ctl, st).reconcile(ctl, st)
