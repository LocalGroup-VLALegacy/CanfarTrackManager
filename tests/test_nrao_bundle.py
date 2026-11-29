"""M6: what an NRAO download link holds (trackmanager/nrao_bundle.py), against the local stand-in
for NRAO's server (tests/fake_nrao.py)."""
import pytest

from fake_nrao import FakeNrao, make_bundle
from helpers import make_fake_sdm
from trackmanager import nrao_bundle as B

A, C = "20A-346.sb1.eb11.59436.4", "20A-346.sb2.eb22.59480.1"


def test_a_bundle_is_read_from_its_sha1sums(tmp_path):
    rels = make_bundle(tmp_path / "anonymous" / "tok1", [A, C])
    with FakeNrao(tmp_path) as srv:
        c = B.contents(srv.url("anonymous/tok1/"))
        assert c == {"sdms": rels, "sums": True, "source": "SHA1SUMS"}
        assert rels[A] == f"20A-346/observation.60000.1/{A}/"
        assert B.contents(srv.url("anonymous/tok1")) == c          # without the trailing slash
        sums = B.parse_sha1sums(B.get(srv.url("anonymous/tok1/SHA1SUMS")).decode())
        mine = B.sums_for(sums, rels[A])
        assert "ASDM.xml" in mine and all(not k.startswith("/") for k in mine)
        assert not set(mine) & {k for k in B.sums_for(sums, rels[C]) if k.startswith("20A")}
        assert all(B.sha1(tmp_path / "anonymous" / "tok1" / rels[A] / k) == h for k, h in mine.items())


@pytest.mark.parametrize("rel,expect", [("anonymous/tok2/", f"{A}/"), (f"anonymous/tok2/{A}/", "")])
def test_without_sha1sums_the_listings_are_walked(tmp_path, rel, expect):
    """A single-EB link: the SDM folder itself, or a folder holding it."""
    make_fake_sdm(tmp_path / "anonymous" / "tok2", A)
    with FakeNrao(tmp_path) as srv:
        c = B.contents(srv.url(rel))
    assert c == {"sdms": {A: expect}, "sums": False, "source": "listing"}


def test_a_walk_finds_sdms_below_folders(tmp_path):
    make_bundle(tmp_path / "anonymous" / "tok3", [A, C])
    (tmp_path / "anonymous" / "tok3" / "SHA1SUMS").unlink()
    with FakeNrao(tmp_path) as srv:
        c = B.contents(srv.url("anonymous/tok3/"))
    assert c["source"] == "listing" and set(c["sdms"]) == {A, C}
    assert c["sdms"][C] == f"20A-346/observation.60001.2/{C}/"


def test_refused_and_unanswered_links(tmp_path):
    make_fake_sdm(tmp_path / "anonymous" / "tok4", A)
    with FakeNrao(tmp_path, status=404) as srv:
        with pytest.raises(B.LinkError) as e:
            B.contents(srv.url("anonymous/tok4/"))
        url = srv.url("anonymous/tok4/")
    assert e.value.refused and e.value.status == 404 and "tok4" not in str(e.value)
    with pytest.raises(B.LinkError) as e:          # nothing listens there now
        B.contents(url, timeout=5)
    assert not e.value.refused and e.value.status is None and "tok4" not in str(e.value)


def test_parse_sha1sums_and_parts():
    text = "a" * 40 + "  x/obs//S/ASDM.xml\n" + "b" * 40 + " *x/obs//S/ASDMBinary/u1\njunk\n"
    sums = B.parse_sha1sums(text)
    assert sums == {("x", "obs", "S", "ASDM.xml"): "a" * 40, ("x", "obs", "S", "ASDMBinary", "u1"): "b" * 40}
    assert B.sdms_from_sums(sums) == {"S": ("x", "obs", "S")}
    assert B.sums_for(sums, "x/obs/S/") == {"ASDM.xml": "a" * 40, "ASDMBinary/u1": "b" * 40}
