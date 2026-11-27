"""NRAO download links (M6, docs/ingest.md). The operator pastes the link from NRAO's email into
the dashboard or `python -m trackmanager.link`; it lands in inbox/links/ (mode 640, operators
only). Each cycle the controller moves it to secrets/links/<EB>.json (mode 600) and starts the
download (stages/fetch_raw.py). The link is a secret: anyone holding it can download the data
while NRAO keeps it staged, so it never goes into state/, tracks/, events, the job log or a log;
those carry only its host and a short hash."""
from __future__ import annotations

import getpass
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from . import states as S
from .inbox import EB_RE, file_owner
from .store import Root, iso, log, read_json, write_json

DEFAULT_HOSTS = ("nrao.edu",)


def check_url(url: str, hosts=DEFAULT_HOSTS) -> str | None:
    """None if `url` is acceptable as a download link, else why not. (TM_TEST_HTTP_LINKS=1 lets the
    tests' local server use plain http; the host check still applies.)"""
    url = url or ""
    if not url or any(c.isspace() for c in url) or any(c in url for c in "\"'<>`"):
        return "empty, or contains spaces or quotes"
    u = urlsplit(url)
    if u.scheme != "https" and not (u.scheme == "http" and os.environ.get("TM_TEST_HTTP_LINKS") == "1"):
        return "not an https link"
    host = (u.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in hosts):
        return f"host {host or '?'} is not one of {', '.join(hosts)}"
    if not u.path.strip("/"):
        return "no path (paste the download folder's link, not the site)"
    if u.username or u.password:
        return "contains a user name or password"
    return None


def describe(url: str) -> dict:
    """What may be recorded about a link: its host and a short hash, never the link itself."""
    return {"host": (urlsplit(url).hostname or "?").lower(), "sha12": hashlib.sha256(url.encode()).hexdigest()[:12]}


def write_link(root, eb: str, url: str, by: str | None = None, hosts=DEFAULT_HOSTS) -> Path:
    """Drop a pasted link into inbox/links/ (never overwrites). Mode 640: the controller's account
    reads another operator's file through the operators' group ACL; viewers have no entry."""
    if not EB_RE.fullmatch(eb or ""):
        raise ValueError(f"invalid EB name {eb!r}")
    url = (url or "").strip()
    why = check_url(url, hosts)
    if why:
        raise ValueError(f"not a usable download link: {why}")
    r = root if isinstance(root, Root) else Root(Path(root))
    d = {"eb": eb, "url": url, "by": by or os.environ.get("skaha_username") or getpass.getuser(), "ts": iso()}
    r.inbox_links.mkdir(parents=True, exist_ok=True)
    stem = f"{eb}.{d['ts'].replace(':', '')}"
    for n in range(100):
        path = r.inbox_links / f"{stem}{f'-{n}' if n else ''}.json"
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(d) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return path
    raise FileExistsError(f"could not name a new link file for {eb} in {r.inbox_links}")


def write_secret(path: Path, data: dict) -> None:
    """Owner-only JSON (mode 600; with ACLs the mask then grants no group anything)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(data) + "\n")
    os.replace(tmp, path)


def read_secret(root, eb: str) -> str | None:
    r = root if isinstance(root, Root) else Root(Path(root))
    return (read_json(r.secret_link(eb)) or {}).get("url")


def forget(ctl, st) -> None:
    """Drop a track's link (reopen, or a new link replacing it)."""
    try:
        ctl.r.secret_link(st["eb"]).unlink()
    except FileNotFoundError:
        pass
    st.pop("link", None)


def accepts(st: dict | None) -> bool:
    """A link is taken at AWAITING_DATA, and by a download that failed (an expired or wrong link:
    the new one replaces it and the download is retried)."""
    if not st:
        return False
    if st.get("stage") == S.AWAITING_DATA:
        return True
    return (st.get("stage") == S.AWAITING_DECISION and st.get("failed_from") == S.STAGING
            and bool(st.get("link")))


def apply(ctl) -> None:
    """Consume inbox/links/: each file is applied or ignored, archived without its URL, and removed."""
    d_in = ctl.r.inbox_links
    for f in sorted(d_in.glob("*.json")) if d_in.exists() else []:
        d = read_json(f, {}) or {}
        url, eb = (d.get("url") or "").strip(), d.get("eb")
        owner = file_owner(f)
        by = owner if owner != getattr(ctl, "owner", owner) else d.get("by", owner)
        valid = bool(eb) and EB_RE.fullmatch(eb) is not None
        st = read_json(ctl.r.state(eb)) if valid else None
        why = check_url(url, ctl.cfg.inputs.fetch.link_hosts)
        if why:
            result = f"ignored: {why}"
        elif not st:
            result = "ignored: unknown track"
        elif not accepts(st):
            result = f"ignored: a link is taken at AWAITING_DATA or after a failed download, not {st['stage']}"
        else:
            info = {**describe(url), "by": by, "at": iso(), "first_attempt": int(st.get("stage_attempt") or 0) + 1}
            write_secret(ctl.r.secret_link(eb), {"eb": eb, "url": url, **info})
            replaced = bool(st.get("link"))
            st["link"] = info
            note = f"download link {'replaced' if replaced else 'received'} from {by} ({info['host']} #{info['sha12']})"
            if st["stage"] == S.AWAITING_DATA:
                ctl.set_stage(st, S.STAGING, S.QUEUED, note)
            else:
                ctl.event(eb, st["stage"], st["stage"], note)
                ctl.retry(st, by, "new link")
            result = "applied"
        ctl.r.inbox_archive.mkdir(parents=True, exist_ok=True)
        rec = {k: v for k, v in d.items() if k != "url"}
        write_json(ctl.r.inbox_archive / f"link-{f.name}",
                   {**rec, **(describe(url) if url else {}), "action": "link", "by_owner": owner, "by": by,
                    "result": result, "processed": iso()})
        f.unlink()
        log(f"inbox link {f.name}: {eb} -> {result}")
