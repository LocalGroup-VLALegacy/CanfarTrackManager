"""M5: the two-tier ACL plan (trackmanager/access.py), applied and checked on a real filesystem with
two of the test account's own groups standing in for the operators and viewers groups."""
import grp
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trackmanager import access, config as projconfig  # noqa: E402

from helpers import make_project  # noqa: E402


def two_groups():
    names = []
    for gid in os.getgroups():
        try:
            names.append(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue
    names = sorted(set(names) - {grp.getgrgid(os.getgid()).gr_name})
    if len(names) < 2:
        pytest.skip("needs an account in two named groups besides its own")
    return names[0], names[1]


def load(tmp_path, ops, view, **extra):
    path, root = make_project(tmp_path, [], project={"name": "t", "root": str(tmp_path / "run"), "group": ops},
                              dashboard={"viewers_group": view}, **extra)
    return projconfig.load(path, check_paths=False)


def test_plan_shape(tmp_path):
    cfg = load(tmp_path, "ops", "view")
    g = {(str(x.path.relative_to(cfg.root)) if x.path.is_relative_to(cfg.root) else str(x.path), x.group): x
         for x in access.grants(cfg)}
    assert g[(".", "ops")].perms == "rwX" and g[(".", "ops")].default
    assert g[(".", "view")].perms == "r-X" and not g[(".", "view")].default  # deny new folders by default
    assert g[("state", "view")].default and g[("tracks", "view")].recursive
    assert g[("inbox", "view")].perms == ""  # viewers: removed
    assert g[("secrets", "ops")].perms == "" and g[("secrets", "view")].perms == ""
    assert g[("inbox/decisions", "ops")].perms == "rwX"  # also inherited from the root; checked on its own
    assert g[("inbox/links", "ops")].perms == "rwX" and ("inbox/links", "view") not in g  # M6: links never to viewers


def test_viewers_can_traverse_to_output_folders_inside_the_root(tmp_path):
    """The default <root>/calibrated/{products,science}: viewers have no default entry on the root,
    so the folder in between needs its own traverse grant."""
    cfg = load(tmp_path, "ops", "view")
    assert cfg.products_dir == cfg.root / "calibrated" / "products"
    assert cfg.science_dir == cfg.root / "calibrated" / "science"
    between = [x for x in access.grants(cfg) if x.path == cfg.root.resolve() / "calibrated"]
    assert [(x.group, x.perms, x.recursive) for x in between] == [("view", "--x", False)]


def test_viewers_group_must_differ_from_qa_and_operators(tmp_path):
    with pytest.raises(projconfig.ConfigError, match="viewers_group must differ from qa.group"):
        load(tmp_path, "ops", "rev", qa={"group": "rev"})
    with pytest.raises(projconfig.ConfigError, match="differ from project.group"):
        load(tmp_path, "ops", "ops")


@pytest.mark.skipif(not shutil.which("setfacl"), reason="no setfacl")
def test_apply_then_check_has_no_drift_and_new_files_inherit(tmp_path):
    ops, view = two_groups()
    cfg = load(tmp_path, ops, view)
    cfg.root.mkdir()
    (cfg.root / "secrets").mkdir()
    (cfg.root / "events.jsonl").write_text("")
    (cfg.root / "tracks" / "eb1" / "iter_1").mkdir(parents=True)
    outside = tmp_path / "sdm_input"  # operator data behind a raw/ symlink: never touched
    outside.mkdir()
    (cfg.root / "tracks" / "eb1" / "raw").symlink_to(outside)
    assert access.apply(cfg) == []
    assert access.check(cfg) == []
    # files made later inherit: a decision written by an operator, a state file written by the controller
    (cfg.root / "inbox" / "decisions" / "x.json").write_text("{}")
    (cfg.root / "state" / "eb1.json").write_text("{}")
    (cfg.root / "newdir").mkdir()
    a_dec = access.acl(cfg.root / "inbox" / "decisions" / "x.json")["access"]
    a_st = access.acl(cfg.root / "state" / "eb1.json")["access"]
    assert a_dec.get(ops, "").startswith("rw") and view not in a_dec
    assert a_st.get(view) == "r--" and a_st.get(ops, "").startswith("rw")
    assert view not in access.acl(cfg.root / "newdir")["access"]          # deny by default for viewers
    assert ops not in access.acl(cfg.root / "secrets")["access"]
    assert ops not in access.acl(outside)["access"] and view not in access.acl(outside)["access"]


@pytest.mark.skipif(not shutil.which("setfacl"), reason="no setfacl")
def test_check_reports_drift(tmp_path):
    ops, view = two_groups()
    cfg = load(tmp_path, ops, view)
    cfg.root.mkdir()
    assert access.apply(cfg) == []
    os.system(f"setfacl -m g:{view}:rwx '{cfg.root / 'inbox'}'")  # someone gave viewers the inbox
    os.system(f"setfacl -x g:{ops} '{cfg.root / 'inbox' / 'decisions'}'")
    drift = access.check(cfg)
    assert any(d.startswith("inbox:") and view in d for d in drift)
    assert any(d.startswith("inbox/decisions:") and ops in d for d in drift)


@pytest.mark.skipif(not shutil.which("setfacl"), reason="no setfacl")
def test_controller_reports_drift_without_changing_acls(tmp_path):
    from trackmanager.controller import Controller
    from trackmanager.store import read_jsonl
    ops, view = two_groups()
    cfg = load(tmp_path, ops, view)
    cfg.root.mkdir()
    c = Controller(cfg, cfg.root, backend=None, me="t-local1")
    c.r.events.write_text("")  # else the first drift event creates a new path for the second check
    c.check_access()
    assert c.access_status["drift"]  # nothing applied yet
    before = access.acl(cfg.root)
    c.check_access()
    assert access.acl(cfg.root) == before  # the controller only reports
    assert sum(e["to"] == "drift" for e in read_jsonl(c.r.events)) == 1  # logged once, not every check
    assert access.apply(cfg) == []
    c.check_access()
    assert c.access_status["drift"] == []


def test_traverse_grants_are_deduplicated_and_never_reduce_access(tmp_path, monkeypatch):
    """M7, VVINGS: root, products_dir and science_dir share the project space as a traverse parent.
    It is planned once, and apply keeps the operators' existing rwx there (it only adds x)."""
    ops, view = two_groups()
    space = tmp_path / "space"
    monkeypatch.setattr(access, "_space", lambda root: space)
    path, _ = make_project(tmp_path, [], project={"name": "t", "root": str(space / "proc" / "run"), "group": ops},
                           dashboard={"viewers_group": view},
                           qa={"products_dir": str(space / "cal" / "products")},
                           retention={"science_dir": str(space / "cal" / "science")})
    cfg = projconfig.load(path, check_paths=False)
    for d in (cfg.root, cfg.products_dir, cfg.science_dir):
        d.mkdir(parents=True, exist_ok=True)
    gs = access.grants(cfg)
    keys = [(g.path, g.group, g.perms) for g in gs]
    assert len(keys) == len(set(keys))
    assert sum(1 for g in gs if g.path == space and g.group == ops) == 1
    os.system(f"setfacl -m g:{ops}:rwx '{space}'")          # the space belongs to the operators' group
    assert access.apply(cfg) == []
    assert access.acl(space)["access"][ops] == "rwx"         # not reduced to --x
    assert access.acl(space)["access"][view] == "--x"
    assert access.check(cfg) == []
