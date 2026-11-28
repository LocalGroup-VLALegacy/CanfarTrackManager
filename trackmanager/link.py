"""Paste an NRAO download link (M6; the dashboard does the same):

    python -m trackmanager.link --root <root> [--eb <EB>]

The link is read from a hidden prompt (or one line on stdin), so it stays out of shell history
and the process list. One NRAO link can hold several EBs: the controller reads what it holds and
starts the download of every EB in it that is waiting for data. With --eb, the link must hold that
EB's SDM. The controller starts the downloads on its next cycle."""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from . import config as projconfig
from .links import DEFAULT_HOSTS, write_link


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", required=True)
    ap.add_argument("--eb", default=None, help="the track it was requested for (optional)")
    a = ap.parse_args(argv)
    root = Path(a.root)
    hosts = DEFAULT_HOSTS
    try:  # the root's own project.yaml knows the allowed hosts
        hosts = projconfig.load(root / "project.yaml", root=root, check_paths=False).inputs.fetch.link_hosts
    except Exception:
        pass
    url = getpass.getpass("NRAO download link: ") if sys.stdin.isatty() else sys.stdin.readline()
    try:
        path = write_link(root, a.eb, url, hosts=hosts)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    print(f"wrote {path.name}; on its next cycle the controller starts the download of every EB "
          "in the link that is waiting for data")
    return 0


if __name__ == "__main__":
    sys.exit(main())
