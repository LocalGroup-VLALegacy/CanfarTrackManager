"""A stand-in for NRAO's download server in tests: serves a folder with directory listings (what
wget -r follows), byte ranges (what wget --continue resumes with), an optional rate limit (so a
test can kill a download half way) and forced error codes (an expired link)."""
from __future__ import annotations

import os
import re
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, server_state=None, **kw):
        self.state = server_state
        super().__init__(*a, **kw)

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.state.requests.append((self.path, self.headers.get("Range")))
        if self.state.status:
            self.send_error(self.state.status)
            return
        path = self.translate_path(self.path)
        rng = self.headers.get("Range")
        if not (rng and os.path.isfile(path)):
            return super().do_GET()
        size = os.path.getsize(path)
        m = re.fullmatch(r"bytes=(\d+)-", rng.strip())
        start = int(m.group(1)) if m else 0
        if start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
        self.send_header("Content-Length", str(size - start))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            self.copyfile(f, self.wfile)

    def do_HEAD(self):
        self.state.requests.append((self.path, "HEAD"))
        if self.state.status:
            self.send_error(self.state.status)
            return
        return super().do_HEAD()

    def copyfile(self, src, dst):
        rate = self.state.rate   # bytes per second, None = as fast as possible
        while True:
            buf = src.read(16384 if rate else 1 << 20)
            if not buf:
                return
            dst.write(buf)
            if rate:
                time.sleep(len(buf) / rate)


class FakeNrao:
    """with FakeNrao(folder) as srv: srv.url("anonymous/123/<SDM>/")"""

    def __init__(self, folder, rate=None, status=None):
        self.folder, self.rate, self.status, self.requests = str(folder), rate, status, []
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         partial(Handler, server_state=self, directory=self.folder))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self, rel=""):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/{rel}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
