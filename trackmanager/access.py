"""Who may read and act on a run root (M5): POSIX ACLs for two CADC groups.

    python -m trackmanager.access --project project.yaml [--root R]            # print the plan and any drift
    python -m trackmanager.access --project project.yaml [--root R] --apply    # set it (run by the owner)

  operators  project.group           read the whole root and write inbox/decisions/ (dashboard actions)
  viewers    dashboard.viewers_group read the monitoring files (state/, jobs/, controller/, tracks/,
                                     events.jsonl, status.html, QA pages) and nothing under inbox/
                                     or the secrets folder

Each member then runs the dashboard in their own session (sessions cannot be shared on CANFAR;
files can). ARC treats an ACL set from a session as Storage Management's group grant (§5).
A session sees only the groups its owner had when it started: start a new one after joining.

Deny by default for viewers: the root has no default entry for them, so a top-level folder made
later is not readable until it is added here. Operators have a default entry on the root, so
anything new is theirs to read, except the secrets folder, whose entries are stripped.
The controller never changes ACLs; it only checks (check()) and reports drift in summary.json.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config as projconfig

MONITOR_DIRS = ("state", "jobs", "controller", "tracks", "archive", "reports")
MONITOR_FILES = ("events.jsonl", "status.html", "project.yaml")
STANDARD_DIRS = MONITOR_DIRS + ("inbox/decisions", "inbox/archive", "inbox/links")


@dataclass(frozen=True)
class Grant:
    path: Path
    group: str
    perms: str            # "rwX", "r-X", "r--" (files), "--x" (traverse), or "" (remove the group's entries)
    default: bool = False  # also a default entry, so files made later inherit it (directories only)
    recursive: bool = False
    why: str = ""


def _is_within(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def grants(cfg: projconfig.ProjectConfig) -> list[Grant]:
    root = cfg.root
    ops, view = cfg.project.group, cfg.dashboard.viewers_group
    out: list[Grant] = []
    space = _space(root)
    data_dirs = [d for d in (cfg.products_dir, cfg.science_dir)]
    for g in filter(None, (ops, view)):
        for parent in _parents(root, space) + [p for d in data_dirs if not _is_within(d, root) for p in _parents(d, space)]:
            out.append(Grant(parent, g, "--x", why="traverse only, to reach the run root / data folders"))
    between = [p for d in data_dirs if _is_within(d, root) for p in _parents(d, root)
               if p != root.resolve()]        # e.g. <root>/calibrated, which viewers have no entry on
    if ops:
        out.append(Grant(root, ops, "rwX", default=True, recursive=True,
                         why="operators: read everything, write inbox/decisions (and run the controller)"))
        out.append(Grant(root / "inbox" / "decisions", ops, "rwX", default=True,
                         why="operators: dashboard actions (also inherited from the root; checked on its own)"))
        out.append(Grant(root / "inbox" / "links", ops, "rwX", default=True,
                         why="operators: pasted NRAO download links (M6; never viewers, never other)"))
        for d in data_dirs:
            if not _is_within(d, root):
                out.append(Grant(d, ops, "rwX", default=True, recursive=True, why="operators: QA and science data"))
    if view:
        out.append(Grant(root, view, "r-X", why="viewers: list the root (no default: deny new folders)"))
        for name in MONITOR_DIRS:
            out.append(Grant(root / name, view, "r-X", default=True, recursive=True, why="viewers: monitoring files"))
        for name in MONITOR_FILES:
            out.append(Grant(root / name, view, "r--", why="viewers: monitoring files"))
        out.append(Grant(root / "config", view, "r-X", default=True, recursive=True, why="viewers: pipeline cfgs"))
        for p in between:
            out.append(Grant(p, view, "--x", why="viewers: traverse only, to reach the data folders"))
        for d in data_dirs:
            out.append(Grant(d, view, "r-X", default=True, recursive=True, why="viewers: QA pages and science splits"))
        out.append(Grant(root / "inbox", view, "", recursive=True, why="viewers never see decisions or links"))
    for g in filter(None, (ops, view)):
        for s in _secret_dirs(cfg):
            out.append(Grant(s, g, "", recursive=True, why="secrets: owner only"))
    seen, unique = set(), []   # the root and the data folders share parents (the project space)
    for g in out:
        if (g.path, g.group, g.perms) not in seen:
            seen.add((g.path, g.group, g.perms))
            unique.append(g)
    return unique


TRAVERSE = "--x"   # a minimum: x is added to the group's entry, and nothing it already has is removed


def _space(root: Path) -> Path | None:
    """/arc/projects/<space> (or /arc/home/<user>) above the root, where traverse grants stop."""
    parts = root.resolve().parts
    if len(parts) >= 4 and parts[1] == "arc" and parts[2] in ("projects", "home"):
        return Path(*parts[:4])
    return None


def _parents(path: Path, space: Path | None) -> list[Path]:
    """Folders from the project space down to (not including) path."""
    if space is None:
        return []
    path = path.resolve()
    out = [p for p in path.parents if _is_within(p, space)]
    return sorted(out, key=lambda p: len(p.parts))


def _secret_dirs(cfg) -> list[Path]:
    dirs = {cfg.root / "secrets"}
    if cfg.sheets_key:
        dirs.add(Path(cfg.sheets_key).parent)
    return sorted(dirs)


def commands(g: Grant) -> list[list[str]]:
    flags = ["-R", "-P"] if g.recursive and g.path.is_dir() else []  # -P: never follow raw/ symlinks
    if not g.perms:
        return [["setfacl", *flags, "-x", f"g:{g.group}", str(g.path)]] + \
            ([["setfacl", *flags, "-x", f"d:g:{g.group}", str(g.path)]] if g.path.is_dir() else [])
    perms = g.perms if g.path.is_dir() or "X" not in g.perms else g.perms.replace("X", "-")
    cmds = [["setfacl", *flags, "-m", f"g:{g.group}:{perms}", str(g.path)]]
    if g.default and g.path.is_dir():
        cmds.append(["setfacl", *flags, "-d", "-m", f"g:{g.group}:{perms}", str(g.path)])
    return cmds


def acl(path: Path) -> dict:
    """{"access": {group: effective perms}, "default": {group: perms}} for named groups."""
    out = subprocess.run(["getfacl", "-p", "-E", str(path)], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise OSError(out.stderr.strip() or f"getfacl failed on {path}")
    res = {"access": {}, "default": {}}
    for line in out.stdout.splitlines():
        line = line.split("#")[0].strip()
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == "default" and parts[1] == "group" and parts[2]:
            res["default"][parts[2]] = parts[3]
        elif len(parts) == 3 and parts[0] == "group" and parts[1]:
            res["access"][parts[1]] = parts[2]
    # getfacl -E prints no effective column; compute it with the mask
    mask = next((l.split(":")[-1] for l in out.stdout.splitlines() if l.startswith("mask::")), None)
    if mask:
        res["access"] = {g: "".join(c if m != "-" else "-" for c, m in zip(p, mask)) for g, p in res["access"].items()}
    return res


def _want(g: Grant) -> str:
    if not g.perms:
        return ""
    return g.perms.replace("X", "x") if g.path.is_dir() else g.perms.replace("X", "-")


def check(cfg) -> list[str]:
    """Drift between the plan and the ACLs on each planned path (top level only; cheap)."""
    drift = []
    for g in grants(cfg):
        if not g.path.exists():
            continue
        try:
            a = acl(g.path)
        except (OSError, subprocess.SubprocessError) as e:
            drift.append(f"{g.path}: cannot read ACL ({e})")
            continue
        have = a["access"].get(g.group, "")
        want = _want(g)
        rel = _rel(cfg, g.path)
        if not want:
            if have or a["default"].get(g.group):
                drift.append(f"{rel}: g:{g.group} should have no access, has {have or 'a default entry'}")
            continue
        if not _covers(have, want):
            drift.append(f"{rel}: g:{g.group} has {have or 'nothing'}, needs {want}")
        if g.default and g.path.is_dir() and not _covers(a["default"].get(g.group, ""), want):
            drift.append(f"{rel}: g:{g.group} default entry {a['default'].get(g.group) or 'missing'}, needs {want}")
        if want in ("r--", "r-x") and "w" in have:   # traverse grants are a minimum, not a limit
            drift.append(f"{rel}: g:{g.group} can write ({have}), should be read-only")
    return drift


def _covers(have: str, want: str) -> bool:
    return bool(have) and all(w == "-" or h == w for h, w in zip(have, want))


def _rel(cfg, p: Path) -> str:
    try:
        return str(p.resolve().relative_to(cfg.root.resolve())) or "."
    except ValueError:
        return str(p)


def apply(cfg, run=subprocess.run) -> list[str]:
    """Create the standard folders, then set every grant. Returns the commands that failed."""
    for name in STANDARD_DIRS:
        (cfg.root / name).mkdir(parents=True, exist_ok=True)
    failed = []
    for g in grants(cfg):
        if not g.path.exists():
            continue
        if g.perms == TRAVERSE:   # e.g. the project space, where the operators' group may already have rwx
            have = acl(g.path)["access"].get(g.group, "")
            if _covers(have, TRAVERSE):
                continue
            g = Grant(g.path, g.group, (have or "---")[:2] + "x", why=g.why)
        for cmd in commands(g):
            r = run(cmd, capture_output=True, text=True)
            if r.returncode:
                failed.append(f"{' '.join(cmd)}: {r.stderr.strip()}")
    return failed


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", required=True)
    p.add_argument("--root", help="run root; overrides project.root")
    p.add_argument("--apply", action="store_true", help="set the ACLs (otherwise only print the plan and drift)")
    a = p.parse_args(argv)
    cfg = projconfig.load(a.project, root=a.root, check_paths=False)
    if not (cfg.project.group or cfg.dashboard.viewers_group):
        sys.exit("neither project.group (operators) nor dashboard.viewers_group is set: nothing to do")
    for g in grants(cfg):
        print(f"{'remove' if not g.perms else g.perms:>6} g:{g.group:<16} {'default ' if g.default else ''}"
              f"{'recursive ' if g.recursive else ''}{g.path}  ({g.why})")
    if a.apply:
        failed = apply(cfg)
        for f in failed:
            print(f"FAILED {f}")
    drift = check(cfg)
    print("\nno drift" if not drift else "\ndrift:\n  " + "\n  ".join(drift))
    print("\nMembers must start a new session after being added to a group (memberships are read at session start).")
    sys.exit(1 if drift else 0)


if __name__ == "__main__":
    main()
