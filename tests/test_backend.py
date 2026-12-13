"""CanfarBackend.create without the network: an HTTP refusal becomes CreateRejected, while answers
that leave the session's existence open (gateway errors, timeouts) still raise as they are."""
import types

import pytest

httpx2 = pytest.importorskip("httpx2")        # canfar 1.6.0's HTTP library
pytest.importorskip("canfar")

from canfar.sessions import Session  # noqa: E402

from trackmanager.backend import CanfarBackend, CreateRejected  # noqa: E402
from trackmanager.stages import workers  # noqa: E402

URL = "https://ws-uv.canfar.net/skaha/v1/session"


def backend_with(post):
    """The real Session.create over a stand-in for its HTTP client."""
    class Stub(Session):
        client = property(lambda self: types.SimpleNamespace(post=post))
    b = object.__new__(CanfarBackend)
    b._s = Stub.model_construct()
    return b


def refuse(code, text=""):
    def post(url, params, headers=None):
        req = httpx2.Request("POST", URL)
        raise httpx2.HTTPStatusError(f"HTTP {code}", request=req,
                                     response=httpx2.Response(code, text=text, request=req))
    return post


def create(b):
    return b.create("tmrun-eb-1-stage-a1", "images.canfar.net/skaha/base-notebook:latest", "python3",
                    "/x/fetch_worker.py", {"EB": "eb-1"})


def test_an_accepted_create_returns_the_session_id_and_sends_one_headless_request():
    sent = []

    def post(url, params, headers=None):
        sent.append((url, params))
        return httpx2.Response(200, text="abc123\n", request=httpx2.Request("POST", URL))
    assert create(backend_with(post)) == ["abc123"]
    (url, params), = sent
    assert url == "session"
    assert ("name", "tmrun-eb-1-stage-a1") in params and ("type", "headless") in params
    assert ("env", "EB=eb-1") in params


@pytest.mark.parametrize("code", [400, 403, 500])
def test_an_http_refusal_raises_create_rejected_with_skahas_message(code):
    with pytest.raises(CreateRejected) as e:
        create(backend_with(refuse(code, "  invalid session name:\n  bad-name-  ")))
    assert e.value.status == code and e.value.message == "invalid session name: bad-name-"


@pytest.mark.parametrize("code", [502, 503, 504])
def test_a_gateway_error_is_not_a_refusal(code):
    with pytest.raises(httpx2.HTTPStatusError):
        create(backend_with(refuse(code)))


def test_a_timeout_is_not_a_refusal():
    def post(url, params, headers=None):
        raise httpx2.ConnectTimeout("timed out")
    with pytest.raises(httpx2.ConnectTimeout):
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
