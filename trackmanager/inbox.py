"""Operator and reviewer input: JSON files dropped into inbox/decisions/ (plan §3.2).
The controller is the only writer of state/, so every action goes through here."""
from __future__ import annotations
import getpass
import os
import pwd
import re
from pathlib import Path

from . import reopen, retention, review
from . import states
from .states import REVIEW_ACTIONS
from .store import Root, create_json, iso, log, read_json, write_json

EB_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def write_decision(root, eb: str, action: str, by: str | None = None, iteration: int | None = None,
                   notes: str = "", inputs: dict | None = None, raw: bool = False) -> Path:
    """Drop one operator/reviewer decision into inbox/decisions/ (never overwrites; the controller
    applies it on its next cycle). Used by trackmanager.decide and the dashboard."""
    if not EB_RE.fullmatch(eb or ""):
        raise ValueError(f"invalid EB name {eb!r} (letters, digits, '.', '_', '-')")
    if action not in states.ACTIONS:
        raise ValueError(f"unknown action {action!r} (one of {', '.join(states.ACTIONS)})")
    if inputs and action != "restart":
        raise ValueError("flag and refant inputs go with action restart")
    if raw and action != "purge":
        raise ValueError("raw goes with action purge")
    lists = [set(re.split(r"[\s,]+", (inputs or {}).get(f, ""))) - {""} for f in ("refant_ignore.txt", "refant_keep.txt")]
    if both := sorted(lists[0] & lists[1]):
        raise ValueError(f"{','.join(both)} both avoided and kept as refant")
    r = root if isinstance(root, Root) else Root(Path(root))
    d = {"eb": eb, "action": action, "by": by or os.environ.get("skaha_username") or getpass.getuser(),
         "ts": iso()}
    if action in REVIEW_ACTIONS:
        d["iteration"] = iteration or (read_json(r.state(eb)) or {}).get("iteration", 1)
    if notes or action in REVIEW_ACTIONS:
        d["notes"] = notes
    if action == "restart":
        d["inputs"] = dict(inputs or {})
    if raw:
        d["raw"] = True
    stem = f"{eb}.{d['ts'].replace(':', '')}"
    for n in range(100):
        path = r.inbox / f"{stem}{f'-{n}' if n else ''}.json"
        try:
            create_json(path, d)
            return path
        except FileExistsError:
            continue
    raise FileExistsError(f"could not name a new decision file for {eb} in {r.inbox}")


def file_owner(path) -> str:
    """The account that wrote an inbox file: the trustworthy actor once the inbox is group-writable."""
    uid = os.stat(path).st_uid
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid:{uid}"


def apply(ctl):
    for f in sorted(ctl.r.inbox.glob("*.json")) if ctl.r.inbox.exists() else []:
        d = read_json(f, {})
        owner = file_owner(f)
        d["by_owner"] = owner
        if owner != getattr(ctl, "owner", owner):
            # another operator's account wrote it: its own `by` is only a claim, the owner is the actor
            d["by_claimed"], d["by"] = d.get("by"), owner
        eb, action = d.get("eb"), d.get("action")
        valid = bool(eb) and EB_RE.fullmatch(eb) is not None
        st = read_json(ctl.r.state(eb)) if valid else None
        result = "ignored"
        if action == "request":
            if not valid:
                result = "ignored: invalid EB name"
            elif st:
                result = f"ignored: already tracked ({st['stage']})"
            else:
                spec = {k: v for k, v in (d.get("spec") or {}).items() if k != "eb"}
                st = {"eb": eb, "stage": "NEW", "attempt": 0, "hold": False, "spec": spec,
                      "requested_by": d.get("by", "?")}
                ctl.set_stage(st, *states.initial_stage(ctl.cfg, spec), f"requested by {d.get('by', '?')}")
                result = "applied"
        elif st and action in REVIEW_ACTIONS:
            result = review.apply(ctl, st, d)
        elif st and action in ("retry", "recheck") and st["stage"] == states.AWAITING_DECISION:
            allowed = ("failed", "preflight_failed") if action == "retry" else ("preflight_failed",)
            if st.get("reason") in allowed:
                ctl.retry(st, d.get("by", "?"), action)
                result = "applied"
            else:  # e.g. `retry` on a skip candidate would otherwise go to a stage it never reached
                result = f"ignored: {action} does not apply to reason {st.get('reason')!r}"
        elif st and action == "include" and st["stage"] == states.AWAITING_DECISION:
            if st.get("reason") == "skip_candidate":
                st["included"] = True
                for key in ("reason", "preflight"):
                    st.pop(key, None)
                ctl.set_stage(st, states.DISCOVERED, None, f"operator include ({d.get('by', '?')})")
                result = "applied"
            else:
                result = f"ignored: include applies only to skip candidates, not {st.get('reason')!r}"
        elif st and action == "skip" and st["stage"] in (states.AWAITING_DECISION, states.AWAITING_DATA):
            ctl.set_stage(st, states.SKIPPED, None, f"operator skip ({d.get('by', '?')})")
            if ctl.retention("purge_on_decision"):
                retention.purge(ctl, st, why=f"operator skip ({d.get('by', '?')})")
            result = "applied"
        elif st and action == "requested" and st["stage"] == states.AWAITING_DATA:
            again = st.get("request_state") == "requested"
            st.update(request_state="requested", requested_at=iso(), requested_by=d.get("by", "?"))
            write_json(ctl.r.state(eb), st)
            ctl.event(eb, st["stage"], st["stage"],
                      f"data {'re-' if again else ''}requested at NRAO ({d.get('by', '?')})")
            result = "applied"
        elif st and action == "needs_manual" and st["stage"] == states.AWAITING_DECISION:
            ctl.set_stage(st, states.NEEDS_MANUAL, None, f"operator: needs manual work ({d.get('by', '?')}"
                          + (f": {d['notes']})" if d.get("notes") else ")"))
            if ctl.retention("purge_on_decision"):
                retention.purge(ctl, st, why=f"operator needs_manual ({d.get('by', '?')})")
            result = "applied"
        elif st and action == "purge" and states.purgeable(st):
            if d.get("raw") and st["stage"] not in (states.NEEDS_MANUAL, states.SKIPPED):
                result = f"ignored: raw is purged only in NEEDS_MANUAL or SKIPPED, not {st['stage']}"
            else:
                result = retention.purge(ctl, st, raw=bool(d.get("raw")),
                                         why=f"operator purge ({d.get('by', '?')})")
        elif st and action == "reopen":
            result = reopen.apply(ctl, st, d)
        elif st and action in ("hold", "release"):
            st["hold"] = action == "hold"
            if action == "release":
                st["hold_reason"] = None  # an operator release also clears a reviewer's hold
            write_json(ctl.r.state(eb), st)
            ctl.event(eb, st["stage"], st["stage"], f"operator {action}")
            result = "applied"
        ctl.r.inbox_archive.mkdir(parents=True, exist_ok=True)
        write_json(ctl.r.inbox_archive / f.name, {**d, "result": result, "processed": iso()})
        f.unlink()
        log(f"inbox {f.name}: {action} for {eb} -> {result}")
