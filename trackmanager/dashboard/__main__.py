"""python -m trackmanager.dashboard --root <run root> [--serve [--port 5006] [--prefix /x]] [--html out.html]

--serve   run the panel app as a web server (needs a proxy to reach it from a browser: e.g. the
          Jupyter server proxy in skaha/base-notebook, or a contributed session on port 5000)
--html    write the read-only status page once (the controller also writes <root>/status.html
          every cycle)
Without either, print the alarms and the needs-you list (what `python -m trackmanager.status` shows).
In a notebook, use `from trackmanager.dashboard import app; app.show(root)` instead.
"""
import argparse
from pathlib import Path


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", required=True)
    p.add_argument("--serve", action="store_true")
    p.add_argument("--port", type=int, default=5006)
    p.add_argument("--address", default="0.0.0.0")
    p.add_argument("--prefix", default="", help="URL prefix the proxy serves the app under")
    p.add_argument("--refresh-s", type=int, default=60)
    p.add_argument("--html", type=Path)
    a = p.parse_args(argv)
    root = Path(a.root).resolve()
    if a.html:
        from . import static
        print(f"wrote {static.write(root, a.html)}")
    if a.serve:
        from . import app
        app.serve(root, port=a.port, address=a.address, refresh_s=a.refresh_s, prefix=a.prefix)
    elif not a.html:
        from .model import RunView
        v = RunView(root)
        for al in v.alarms():
            print(f"{al['level'].upper():<6} {al['kind']}: {al['message']}")
        for i in v.needs_you():
            print(f"needs you  {i['eb']} ({i['stage']}): {i['item']}: {i['detail']}")


if __name__ == "__main__":
    main()
