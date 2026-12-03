"""Code snapshots by version (trackmanager/code.py, plan §9 M7 step 1), against a local bare repo."""
import json
import os
import subprocess

import pytest

from trackmanager import code


def git(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    """A bare repo with two commits on main, tag v1 (annotated) on the first; returns (url, sha1, sha2)."""
    work, bare = tmp_path / "work", tmp_path / "remote.git"
    work.mkdir()
    git("init", "-q", "-b", "main", cwd=work)
    git("config", "user.email", "t@example.org", cwd=work)
    git("config", "user.name", "t", cwd=work)
    (work / "a.txt").write_text("one\n")
    git("add", ".", cwd=work)
    git("commit", "-qm", "one", cwd=work)
    sha1 = git("rev-parse", "HEAD", cwd=work)
    git("tag", "-a", "v1", "-m", "v1", cwd=work)
    (work / "a.txt").write_text("two\n")
    git("commit", "-qam", "two", cwd=work)
    sha2 = git("rev-parse", "HEAD", cwd=work)
    git("clone", "-q", "--bare", str(work), str(bare))
    return f"file://{bare}", sha1, sha2, work, bare


def test_resolve_latest_tag_branch_and_sha(remote):
    url, sha1, sha2, *_ = remote
    assert code.resolve(url, "latest") == sha2
    assert code.resolve(url, "v1") == sha1          # annotated tag: the commit, not the tag object
    assert code.resolve(url, "main") == sha2
    assert code.resolve(url, sha1) == sha1
    assert code.resolve(url, sha1[:9]) is None      # abbreviated: resolved after cloning
    with pytest.raises(code.CodeError):
        code.resolve(url, "no-such-tag")


def test_snapshot_is_made_once_read_only_and_reused(remote, tmp_path):
    url, sha1, sha2, *_ = remote
    base = tmp_path / "snaps"
    d = code.snapshot(url, "latest", base, log=lambda m: None)
    assert d == base / "remote" / sha2[:12]
    assert (d / "a.txt").read_text() == "two\n"
    meta = json.loads((d / "SNAPSHOT.json").read_text())
    assert meta["sha"] == sha2 and meta["version"] == "latest" and meta["repo"] == url
    assert not os.access(d / "a.txt", os.W_OK) or os.geteuid() == 0
    assert code.snapshot(url, "latest", base, log=lambda m: None) == d       # reused
    old = code.snapshot(url, "v1", base, log=lambda m: None)
    assert (old / "a.txt").read_text() == "one\n" and old != d
    assert code.snapshot(url, sha1[:9], base, log=lambda m: None) == old     # abbreviated commit
    assert not list((base / "remote").glob(".partial-*"))
    assert code.describe(d)["sha"] == sha2 and code.describe(d)["snapshot"]


def test_unreachable_remote_falls_back_to_newest_snapshot(remote, tmp_path):
    url, sha1, sha2, work, bare = remote
    base = tmp_path / "snaps"
    d = code.snapshot(url, "latest", base, log=lambda m: None)
    code._remove(bare)
    msgs = []
    assert code.snapshot(url, "latest", base, log=msgs.append) == d
    assert "newest existing snapshot" in msgs[0]
    with pytest.raises(code.CodeError):                 # no snapshot for this version yet
        code.snapshot(url, "v1", base, log=msgs.append)


def test_describe_live_checkout_reports_dirty(remote):
    *_, work, _ = remote
    assert code.describe(work)["dirty"] is False
    (work / "a.txt").write_text("edited\n")
    assert code.describe(work)["dirty"] is True


def test_pick_local_directory_and_default(tmp_path):
    from trackmanager import config as projconfig
    pipe = tmp_path / "rp"
    pipe.mkdir()
    y = tmp_path / "p.yaml"
    y.write_text(f"project: {{name: t, root: {tmp_path / 'root'}}}\n"
                 f"pipeline: {{code: {{repo: {pipe}}}}}\n")
    cfg = projconfig.load(y)
    assert code.pick(cfg, "pipeline") == pipe
    assert code.pick(cfg, "controller") is None          # no project.code: run this checkout


def test_config_rejects_bad_version(tmp_path):
    from trackmanager import config as projconfig
    y = tmp_path / "p.yaml"
    y.write_text(f"project: {{name: t, root: {tmp_path}, code: {{repo: https://x/y.git, version: 'a b'}}}}\n")
    with pytest.raises(projconfig.ConfigError, match="project.code.version"):
        projconfig.load(y)


def test_attempts_freeze_the_pipeline_snapshot(remote, tmp_path):
    """The controller resolves pipeline.code once; each attempt carries that path and the commits."""
    from trackmanager import config as projconfig
    from trackmanager.controller import Controller
    url, sha1, sha2, *_ = remote
    y = tmp_path / "p.yaml"
    y.write_text(f"project: {{name: t, root: {tmp_path / 'root'}, snapshots_dir: {tmp_path / 'snaps'}}}\n"
                 f"pipeline: {{code: {{repo: '{url}', version: v1}}}}\n")
    cfg = projconfig.load(y, check_paths=False)
    ctl = Controller(cfg, cfg.root, backend=None, me="t")
    ctl.prepare_code()
    assert cfg.pipeline_dir == tmp_path / "snaps" / "remote" / sha1[:12]
    revs = ctl.code_revs()
    assert revs["pipeline_rev"] == sha1[:12] and revs["trackmanager_rev"]
    cfg.pipeline.casa_home = "/opt/casa"                 # only real workers get PIPELINE
    assert cfg.worker_env({})["PIPELINE"] == str(cfg.pipeline_dir)


# ---- the cfg readers come from the same ReductionPipeline the workers run (trackmanager/cfgs.py) ----
def add_readers(checkout, target):
    """A stub lband_pipeline/read_config_files.py whose one target names the checkout it is in."""
    d = checkout / "lband_pipeline"
    d.mkdir(parents=True)
    (d / "read_config_files.py").write_text(
        f"def read_target_vsys_cfg(): return {{'{target}': 1.0}}\n"
        "def read_targets_vrange_cfg(): return {}\n"
        "def read_calibrator_absorption_cfg(): return {}\n"
        "def get_config_dir(): return 'stub'\n")


def reader_cfg(tmp_path, pipeline):
    from trackmanager import config as projconfig
    y = tmp_path / "p.yaml"
    y.write_text(f"project: {{name: t, root: {tmp_path / 'root'}, snapshots_dir: {tmp_path / 'snaps'}}}\n"
                 f"pipeline: {pipeline}\n")
    return projconfig.load(y, check_paths=False)


def test_cfgs_use_the_controllers_pipeline_dir(tmp_path):
    from trackmanager import cfgs
    add_readers(tmp_path / "chosen", "chosen")
    add_readers(tmp_path / "other", "other")
    cfg = reader_cfg(tmp_path, f"{{repo: {tmp_path / 'other'}}}")
    cfg.pipeline_dir = tmp_path / "chosen"
    assert list(cfgs.load(cfg).vsys) == ["chosen"]


def test_cfgs_use_a_local_pipeline_code_checkout(tmp_path):
    from trackmanager import cfgs
    add_readers(tmp_path / "rp", "local")
    cfg = reader_cfg(tmp_path, f"{{repo: {tmp_path / 'missing'}, code: {{repo: {tmp_path / 'rp'}}}}}")
    assert list(cfgs.load(cfg).vsys) == ["local"]


def test_cfgs_use_the_pipeline_snapshot(remote, tmp_path):
    """Remote pipeline.code, with and without a controller having resolved it (`init` has not)."""
    from trackmanager import cfgs
    from trackmanager.controller import Controller
    url, _, _, work, bare = remote
    add_readers(work, "snapshot")
    git("add", ".", cwd=work)
    git("commit", "-qm", "readers", cwd=work)
    git("push", "-q", str(bare), "main", cwd=work)
    pipeline = f"{{repo: {tmp_path / 'missing'}, code: {{repo: '{url}'}}}}"
    cfg = reader_cfg(tmp_path, pipeline)
    assert list(cfgs.load(cfg).vsys) == ["snapshot"]
    cfg = reader_cfg(tmp_path, pipeline)
    Controller(cfg, cfg.root, backend=None, me="t").prepare_code()
    assert list(cfgs.load(cfg).vsys) == ["snapshot"]
