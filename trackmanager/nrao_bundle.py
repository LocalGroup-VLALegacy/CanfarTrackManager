"""What an NRAO download link holds (M6, docs/ingest.md). Stdlib only: the controller, the dashboard
and fetch_worker.py (in the session image) all use it.

One request at NRAO can cover several EBs, and its emailed link then holds all of them:

    <link>/SHA1SUMS                       a sha1 for every file, with its path under <link>
    <link>/fetch-all.sh                   one wget line per file
    <link>/<project>/observation.<mjd>/<SDM>/ASDM.xml, ...

A link may also point at one SDM folder, or a folder holding it. `contents(url)` finds every SDM
(a folder with ASDM.xml) and its path under the link: from SHA1SUMS when there is one, else by
walking the directory listings. The link is a secret: nothing here logs it, and an error message
never contains it.
"""
from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

REFUSED = {401: "unauthorized", 403: "forbidden", 404: "not found", 410: "gone"}
MAX_DEPTH = 4   # folders below the link searched for SDMs when there is no SHA1SUMS


class LinkError(Exception):
    """The link could not be read. `status` is the HTTP code (None: no answer); `refused` means the
    server said the link is gone or not allowed (expired, or wrong), so asking again will not help."""

    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status

    @property
    def refused(self) -> bool:
        return self.status in REFUSED


def folder(url: str) -> str:
    return url if url.endswith("/") else url + "/"


def get(url: str, timeout: float = 30, limit: int = 20_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "trackmanager"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(limit)
    except urllib.error.HTTPError as e:
        raise LinkError(e.code, f"HTTP {e.code} {REFUSED.get(e.code, e.reason)}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        why = getattr(e, "reason", None) or type(e).__name__
        raise LinkError(None, f"no answer from the server ({why})") from None


def parts(path: str) -> tuple:
    """'20A-346/observation.1//SDM/x' -> ('20A-346', 'observation.1', 'SDM', 'x')"""
    return tuple(p for p in path.split("/") if p and p != ".")


def parse_sha1sums(text: str) -> dict:
    """{path parts: sha1} from `sha1sum` output (the '*' of binary mode is dropped)."""
    out = {}
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-fA-F]{40})\s+\*?(.+)", line.strip())
        if m:
            out[parts(m.group(2))] = m.group(1).lower()
    return out


def sdms_from_sums(sums: dict) -> dict:
    """{SDM name: its path parts under the link}: the folders holding an ASDM.xml."""
    return {p[-2]: p[:-1] for p in sums if len(p) >= 2 and p[-1] == "ASDM.xml"}


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.hrefs.append(href)


def listing(url: str, timeout: float = 30) -> tuple[list, list]:
    """(sub-folders, files) named in a directory listing (Apache's, or http.server's): relative
    links only, so sorting links, the parent folder and absolute links are left out."""
    p = _Links()
    p.feed(get(folder(url), timeout).decode("utf-8", "replace"))
    dirs, files = [], []
    for h in p.hrefs:
        if h.startswith(("/", "?", "#", "..")) or "://" in h or h.startswith("mailto:"):
            continue
        name = unquote(h.split("?")[0])
        if name.endswith("/") and name.strip("/") and "/" not in name.strip("/"):
            dirs.append(name.strip("/"))
        elif name and "/" not in name:
            files.append(name)
    return dirs, files


def walk(url: str, timeout: float = 30) -> dict:
    """{SDM name: path parts} by walking the listings (a link without SHA1SUMS)."""
    found, todo = {}, [()]
    while todo:
        rel = todo.pop(0)
        dirs, files = listing(urljoin(folder(url), "/".join(rel) + ("/" if rel else "")), timeout)
        if "ASDM.xml" in files:
            name = rel[-1] if rel else parts(urlsplit(url).path)[-1]
            found[name] = rel
            continue
        if len(rel) < MAX_DEPTH:
            todo += [rel + (d,) for d in dirs]
    return found


def contents(url: str, timeout: float = 30) -> dict:
    """What the link holds:
        {"sdms": {SDM name: "path/under/the/link/" ("" when the link is the SDM folder)},
         "sums": bool (a SHA1SUMS was found), "source": "SHA1SUMS" | "listing"}
    LinkError if the link cannot be read (refused: the link itself was refused)."""
    base = folder(url)
    try:
        sums = parse_sha1sums(get(base + "SHA1SUMS", timeout).decode("utf-8", "replace"))
    except LinkError as e:
        if e.status is None:
            raise
        sums = {}
    found = sdms_from_sums(sums)
    source = "SHA1SUMS"
    if not found:   # no SHA1SUMS (or no SDM in it): the listings, which also check the link itself
        found, source = walk(url, timeout), "listing"
    rels = {name: "/".join(p) + ("/" if p else "") for name, p in found.items()}
    return {"sdms": rels, "sums": bool(sums) and source == "SHA1SUMS", "source": source}


def sums_for(sums: dict, rel: str) -> dict:
    """{path inside the SDM: sha1} for the SDM at `rel` (as `contents` gives it)."""
    pre = parts(rel)
    return {"/".join(p[len(pre):]): h for p, h in sums.items() if p[:len(pre)] == pre and len(p) > len(pre)}


def sha1(path: Path, bufsize: int = 8 << 20) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                return h.hexdigest()
            h.update(b)
