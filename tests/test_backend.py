"""CanfarBackend.create without the network: an HTTP refusal becomes CreateRejected, while answers
that leave the session's existence open (gateway errors, timeouts) still raise as they are."""
import types

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("canfar")

from trackmanager.backend import CanfarBackend, CreateRejected  # noqa: E402
from trackmanager.stages import workers  # noqa: E402

URL = "https://ws-uv.canfar.net/skaha/v1/session"


def backend_with(post):
    b = object.__new__(CanfarBackend)
    b._s = types.SimpleNamespace(client=types.SimpleNamespace(post=post))
    return b


def refuse(code, text=""):
    def post(url, params):
        req = httpx.Request("POST", URL)
        raise httpx.HTTPStatusError(f"HTTP {code}", request=req,
                                    response=httpx.Response(code, text=text, request=req))
    return post


def create(b):
    return b.create("tmrun-eb-1-stage-a1", "images.canfar.net/skaha/base-notebook:latest", "python3",
                    "/x/fetch_worker.py", {"EB": "eb-1"})


def test_an_accepted_create_returns_the_session_id_and_sends_one_headless_request():
    sent = []

    def post(url, params):
        sent.append((url, params))
        return httpx.Response(200, text="abc123\n", request=httpx.Request("POST", URL))
    assert create(backend_with(post)) == ["abc123"]
    (url, params), = sent
    assert url == "session"
    assert ("name", "tmrun-eb-1-stage-a1") in params and ("type", "headless") in params


@pytest.mark.parametrize("code", [400, 403, 500])
def test_an_http_refusal_raises_create_rejected_with_skahas_message(code):
    with pytest.raises(CreateRejected) as e:
        create(backend_with(refuse(code, "  invalid session name:\n  bad-name-  ")))
    assert e.value.status == code and e.value.message == "invalid session name: bad-name-"


@pytest.mark.parametrize("code", [502, 503, 504])
def test_a_gateway_error_is_not_a_refusal(code):
    with pytest.raises(httpx.HTTPStatusError):
        create(backend_with(refuse(code)))


def test_a_timeout_is_not_a_refusal():
    def post(url, params):
        raise httpx.ConnectTimeout("timed out")
    with pytest.raises(httpx.ConnectTimeout):
        create(backend_with(post))


def test_rejection_helpers():
    att = {"rejected": True, "create_error": {"status": 500, "message": "bad name"}}
    assert workers.classify("rejected", {}, "") == "rejected"
    assert workers.rejection(att) == (500, "bad name")
    assert workers.rejection({"create_error": "ConnectTimeout()"}) is None      # unconfirmed, not refused
    assert workers.rejection_detail(att) == "rejected by CANFAR (HTTP 500: bad name)"
    assert not workers.rejection_is_final(att, None)                           # a first 5xx is retried
    assert workers.rejection_is_final(att, att)                                # the same refusal twice
    assert not workers.rejection_is_final(att, {**att, "create_error": {"status": 500, "message": "busy"}})
    assert workers.rejection_is_final({**att, "create_error": {"status": 403, "message": ""}}, None)
