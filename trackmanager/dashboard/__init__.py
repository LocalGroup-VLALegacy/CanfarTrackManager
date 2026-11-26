"""Operator dashboard (plan §3.6, M5).

    model.py   what the dashboard shows, computed from a run root's files (stdlib only, so the
               controller can import it for the static status page)
    static.py  status.html, written by the controller each cycle (read-only; no session needed)
    app.py     the panel app, run by each operator in their own notebook session

The dashboard never writes state/: actions go to inbox/decisions/ (inbox.write_decision), and
the controller applies them. Who may act is set by the filesystem (trackmanager/access.py): a
member who cannot write inbox/decisions/ gets a read-only dashboard.
"""
