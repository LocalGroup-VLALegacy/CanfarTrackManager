"""Code snapshots by version (plan §9 M7). Stdlib + git.

    python -m trackmanager.code <project.yaml> [--root R] controller   print the CanfarTrackManager dir to run
    python -m trackmanager.code <project.yaml> [--root R] pipeline     print the ReductionPipeline dir

`project.code` and `pipeline.code` are {repo, version}. A `repo` that is a local directory is used
as it is (a live checkout, for development). A git URL is resolved to a commit (`version`:
`latest` = the remote's default branch, or a tag, branch or commit) and checked out once into
<project.snapshots_dir>/<repo name>/<sha12>/, which is made read-only and never changed again.
If the remote can't be reached, the newest snapshot already made for that version is used, with a
warning. Running code therefore never changes under a worker: each attempt records the snapshot
it was given.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
HEX = re.compile(r"[0-9a-f]{7,40}")
GIT_TIMEOUT_S = 300


class CodeError(RuntimeError):
    pass


def is_remote(repo: str) -> bool:
    return bool(re.match(r"^[a-z][a-z0-9+.-]*://", repo or "")) or (repo or "").startswith("git@")


def repo_name(repo: str) -> str:
    return re.sub(r"\.git$", "", repo.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]) or "repo"


def _git(*args, cwd=None, timeout=GIT_TIMEOUT_S) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as e:
        raise CodeError(f"git {args[0]} failed: {e!r}") from e
    if out.returncode:
        raise CodeError(f"git {' '.join(args[:2])} failed: {out.stderr.strip()[:300]}")
    return out.stdout


def resolve(repo: str, version: str = "latest") -> str | None:
    """The full commit `version` names on the remote, or None for an abbreviated commit (it is
    resolved after cloning). Raises CodeError if the remote can't be read or has no such ref."""
    version = (version or "latest").strip()
    if SHA.fullmatch(version):
        return version
    if version == "latest":
        refs = _parse(_git("ls-remote", repo, "HEAD"))
        if "HEAD" in refs:
            return refs["HEAD"]
        raise CodeError(f"{repo} has no default branch (HEAD)")
    refs = _parse(_git("ls-remote", repo, f"refs/tags/{version}", f"refs/tags/{version}^{{}}",
                       f"refs/heads/{version}"))
    for ref in (f"refs/tags/{version}^{{}}", f"refs/tags/{version}", f"refs/heads/{version}"):
        if ref in refs:
            return refs[ref]
    if HEX.fullmatch(version):
        return None
    raise CodeError(f"{repo} has no tag, branch or commit {version!r}")


def _parse(out: str) -> dict:
    refs = {}
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref:
            refs[ref.strip()] = sha.strip()
    return refs


def _snapshots(base: Path, repo: str):
    """Existing snapshots of `repo` under base, newest first."""
    found = []
    d = base / repo_name(repo)
    for p in d.glob("*/SNAPSHOT.json") if d.is_dir() else []:
        try:
            meta = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if meta.get("repo") == repo:
            found.append((meta.get("made", ""), p.parent, meta))
    return [(path, meta) for _, path, meta in sorted(found, key=lambda t: t[0], reverse=True)]


def snapshot(repo: str, version: str, base: Path, log=print) -> Path:
    """The read-only checkout of `repo` at `version` under `base`, made if needed."""
    base = Path(base)
    try:
        sha = resolve(repo, version)
    except CodeError as e:
        for path, meta in _snapshots(base, repo):
            if meta.get("version") == version or (HEX.fullmatch(version) and meta["sha"].startswith(version)):
                log(f"warning: {e}; using the newest existing snapshot for {version!r}: {path}")
                return path
        raise
    if sha:
        dest = base / repo_name(repo) / sha[:12]
        if (dest / "SNAPSHOT.json").exists():
            return dest
    else:  # an abbreviated commit: reuse a snapshot that starts with it
        for path, meta in _snapshots(base, repo):
            if meta["sha"].startswith(version):
                return path
    parent = base / repo_name(repo)
    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".partial-{(sha or version)[:12]}-{os.getpid()}"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        _git("clone", "--quiet", "--filter=blob:none", "--no-checkout", repo, str(tmp))
        _git("-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", sha or version, cwd=tmp)
        full = _git("rev-parse", "HEAD", cwd=tmp).strip()
        dest = parent / full[:12]
        meta = {"repo": repo, "version": version, "sha": full,
                "describe": _git("describe", "--tags", "--always", cwd=tmp).strip(),
                "made": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        (tmp / "SNAPSHOT.json").write_text(json.dumps(meta, indent=1) + "\n")
        _read_only(tmp)
        if (dest / "SNAPSHOT.json").exists():  # made meanwhile by someone else
            _remove(tmp)
            return dest
        os.rename(tmp, dest)
    except BaseException:
        _remove(tmp)
        raise
    log(f"code snapshot {repo} {version!r} -> {dest}")
    return dest


def _read_only(path: Path):
    """No write bit for anyone, so nothing can change a snapshot by accident."""
    mask = ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    for dirpath, dirnames, filenames in os.walk(path, topdown=False):
        for n in filenames:
            p = os.path.join(dirpath, n)
            if not os.path.islink(p):
                os.chmod(p, os.stat(p).st_mode & mask)
        os.chmod(dirpath, os.stat(dirpath).st_mode & mask)


def _remove(path: Path):
    """Delete a (possibly read-only) tree."""
    if not path.exists():
        return
    for dirpath, _, _ in os.walk(path):
        os.chmod(dirpath, os.stat(dirpath).st_mode | stat.S_IWUSR)
    shutil.rmtree(path, ignore_errors=True)


def describe(path) -> dict:
    """What a code directory is: a snapshot (SNAPSHOT.json) or a live checkout (commit + dirty)."""
    path = Path(path)
    snap = path / "SNAPSHOT.json"
    if snap.exists():
        try:
            m = json.loads(snap.read_text())
            return {"path": str(path), "sha": m.get("sha"), "version": m.get("version"),
                    "describe": m.get("describe"), "snapshot": True}
        except (OSError, ValueError):
            pass
    try:
        sha = _git("rev-parse", "HEAD", cwd=path, timeout=30).strip()
        dirty = bool(_git("status", "--porcelain", "--untracked-files=no", cwd=path, timeout=60).strip())
        return {"path": str(path), "sha": sha, "dirty": dirty, "snapshot": False}
    except CodeError:
        return {"path": str(path), "sha": None, "snapshot": False}


def pick(cfg, which: str, log=print) -> Path | None:
    """The directory to run for `which` (controller | pipeline), or None when not configured.
    controller: project.code; pipeline: pipeline.code, else pipeline.repo (a local checkout)."""
    c = cfg.project.code if which == "controller" else cfg.pipeline.code
    if c and c.repo:
        if not is_remote(c.repo):
            p = cfg.resolve(c.repo)
            if not p.is_dir():
                raise CodeError(f"{which} code: {c.repo} is not a directory")
            return p
        return snapshot(c.repo, c.version, cfg.snapshots_dir, log=log)
    if which == "pipeline" and cfg.pipeline.repo:
        return cfg.resolve(cfg.pipeline.repo)
    return None


def main(argv=None):
    from . import config as projconfig
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("project")
    p.add_argument("which", choices=["controller", "pipeline"])
    p.add_argument("--root", help="override project.root")
    a = p.parse_args(argv)
    try:
        cfg = projconfig.load(a.project, root=a.root, check_paths=False)
        path = pick(cfg, a.which, log=lambda m: print(m, file=sys.stderr))
    except (projconfig.ConfigError, CodeError) as e:
        sys.exit(str(e))
    print(path or "")


if __name__ == "__main__":
    main()
