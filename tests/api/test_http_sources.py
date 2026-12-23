# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""One set of hardening tests over every provider's copy of ``_http.py``.

HTTP-backed providers each carry their own copy of the generic reader rather than
importing a shared one (see that module's docstring). These tests run against every
copy, and the copies must be identical, so a fix made in one and not the others fails
here.
"""

from __future__ import annotations

import asyncio
import gzip
import importlib
import json
import os
import tracemalloc
import zlib
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from hegemony_inventory_sdk import InventoryProviderError, ProviderErrorCode
from tests.inventory_fakes import FakePlatformServices

ROOT = Path(__file__).resolve().parents[2]
COPIES = sorted(ROOT.glob("plugins/*/src/*/_http.py"))
TOKEN = "s3cr3t-token-value-0123456789"
BASE = "https://source.example"


def _module(path: Path) -> ModuleType:
    return importlib.import_module(f"{path.parent.name}._http")


@pytest.fixture(params=COPIES, ids=lambda path: path.parent.name)
def http(request) -> ModuleType:
    return _module(request.param)


def test_there_is_a_copy_to_test():
    assert COPIES, "no plugin carries _http.py; this suite would test nothing"


def test_every_copy_is_identical():
    texts = {path: path.read_text(encoding="utf-8") for path in COPIES}
    first = next(iter(texts.values()))
    differing = [str(path.relative_to(ROOT)) for path, text in texts.items() if text != first]
    assert not differing, f"_http.py copies differ; apply the change to all: {differing}"


def _source(http: ModuleType, *, max_bytes: int = 1 << 20, **settings: Any):
    services = FakePlatformServices(token=TOKEN, provider_id="p:1", provider_type="test")
    calls = {"resolve": 0}
    resolve = services.resolve_secret_ref

    async def counting(ref, *, operation):
        calls["resolve"] += 1
        return await resolve(ref, operation=operation)

    services.resolve_secret_ref = counting  # ty: ignore[invalid-assignment]
    source = http.HttpSource(
        http.HttpSettings(
            product="Source",
            base_url=settings.pop("base_url", BASE),
            token_ref="{{ secret('vault://x/token') }}",
            auth_schemes=settings.pop("auth_schemes", ("Token",)),
            verify_tls=True,
            timeout_seconds=settings.pop("timeout_seconds", 5),
            max_response_bytes=max_bytes,
            **settings,
        ),
        provider_id="p:1",
        provider_type="test",
        services=services,
    )
    return source, calls


def _raw(body: bytes, *, chunk: int = 16384):
    """A response body streamed as it arrives off the network: undecoded, in chunks."""

    async def stream():
        for start in range(0, len(body), chunk):
            yield body[start : start + chunk]

    return stream()


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def instant(_seconds):
        return None

    for path in COPIES:
        monkeypatch.setattr(_module(path).asyncio, "sleep", instant)


async def _get(source, handler, path: str = "/api/x/") -> dict[str, Any]:
    async with _client(handler) as client:
        return await source.request_json(path, "op", client=client)


async def _code(source, handler, path: str = "/api/x/") -> InventoryProviderError:
    with pytest.raises(InventoryProviderError) as raised:
        await _get(source, handler, path)
    return raised.value


async def _pause(seconds: float) -> None:
    """A real wait: ``asyncio.sleep`` is patched to return at once for the backoff."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    handle = loop.call_later(seconds, done.set_result, None)
    try:
        await done
    finally:
        handle.cancel()


async def test_an_answer_that_drips_in_fails_at_the_attempt_deadline(http, monkeypatch):
    # Each chunk arrives well inside the per-wait timeout, so only a total deadline ends
    # the attempt; every retry drips the same way, and the read fails as a timeout.
    attempts = {"n": 0}

    async def drip():
        attempts["n"] += 1
        while True:
            await _pause(0.01)
            yield b" "

    def handler(request):
        return httpx.Response(200, content=drip())

    monkeypatch.setattr(http, "ATTEMPT_DEADLINE_FACTOR", 4)
    source, _ = _source(http, timeout_seconds=0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.TIMEOUT
    assert error.envelope.retryable
    assert attempts["n"] == http.RETRY_ATTEMPTS
    assert loop.time() - started < 5


async def test_an_authorization_fallback_shares_the_attempt_deadline(http):
    # Each request alone fits the deadline (0.2 s); the refusal and the answer under the
    # next scheme together do not, so every attempt times out.
    async def refuse_slowly(request):
        if request.headers["Authorization"].startswith("Token "):
            await _pause(0.15)
            return httpx.Response(401, json={"detail": "no"})

        async def slow():
            await _pause(0.15)
            yield b'{"ok": true}'

        return httpx.Response(200, content=slow())

    source, _ = _source(http, timeout_seconds=0.05, auth_schemes=("Token", "Bearer"))
    error = await _code(source, refuse_slowly)
    assert error.envelope.code == ProviderErrorCode.TIMEOUT


async def test_an_answer_inside_the_deadline_is_read(http):
    async def slow():
        await _pause(0.02)
        yield b'{"ok": '
        await _pause(0.02)
        yield b"true}"

    def handler(request):
        return httpx.Response(200, content=slow())

    source, _ = _source(http, timeout_seconds=0.05)
    assert await _get(source, handler) == {"ok": True}


async def test_a_blank_token_is_not_kept(http):
    source, calls = _source(http)
    answers = iter(["   ", TOKEN])

    async def resolve(ref, *, operation):
        calls["resolve"] += 1
        return next(answers)

    source._services.resolve_secret_ref = resolve
    assert await source.token("op") == "   "
    assert await source.token("op") == TOKEN
    assert await source.token("op") == TOKEN
    assert calls["resolve"] == 2


async def test_reads_json_with_token_and_extra_headers(http):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    source, _ = _source(http, extra_headers=(("Accept", "application/json"),))
    assert await _get(source, handler) == {"ok": True}
    assert seen[0].headers["Authorization"] == f"Token {TOKEN}"
    assert seen[0].headers["Accept"] == "application/json"
    assert str(seen[0].url) == f"{BASE}/api/x/"


async def test_request_reads_any_json_shape_with_its_headers(http):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"id": 1}], headers={"Content-Range": "0-0/1"})

    source, _ = _source(http, extra_headers=(("Accept", "application/json"),))
    async with _client(handler) as client:
        response = await source.request(
            "/api/x/", "op", client=client, headers={"Session-Token": "abc", "accept": "*/*"}
        )
    assert response.data == [{"id": 1}]
    assert response.headers["content-range"] == "0-0/1"
    assert seen[0].headers["Session-Token"] == "abc"
    # A request's own headers come last, so they win over the provider's, whatever
    # the case of either name.
    assert seen[0].headers.get_list("Accept") == ["*/*"]


async def test_request_json_still_wants_an_object(http):
    source, _ = _source(http)
    error = await _code(source, lambda request: httpx.Response(200, json=[1]))
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert error.envelope.message == "Source response was not a JSON object"


async def test_a_json_body_is_sent_and_sent_again_on_a_retry(http):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(503 if len(seen) == 1 else 200, json={"ok": True})

    source, _ = _source(http)
    async with _client(handler) as client:
        answer = await source.request_json(
            "/api/search", "op", client=client, method="POST", json_body={"q": "x"}
        )
    assert answer == {"ok": True}
    assert [request.method for request in seen] == ["POST", "POST"]
    assert all(json.loads(request.content) == {"q": "x"} for request in seen)
    assert all(request.headers["Content-Type"] == "application/json" for request in seen)


async def test_a_request_without_a_body_sends_none(http):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    source, _ = _source(http)
    await _get(source, handler)
    assert seen[0].content == b""
    assert "Content-Type" not in seen[0].headers


async def test_a_request_can_go_without_the_token(http):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={})

    source, calls = _source(http)
    async with _client(handler) as client:
        await source.request("/api/x/", "op", client=client, send_token=False)
    assert "Authorization" not in seen[0].headers
    assert calls["resolve"] == 0


async def test_secrets_sent_in_headers_are_masked_like_the_token(http):
    session = "session-secret-0123456789"

    def handler(request):
        return httpx.Response(401, json={"detail": f"bad {session} and {TOKEN}"})

    source, _ = _source(http)
    with pytest.raises(InventoryProviderError) as raised:
        async with _client(handler) as client:
            await source.request(
                "/api/x/",
                "op",
                client=client,
                headers={"Session-Token": session},
                secrets=(session,),
            )
    assert raised.value.envelope.safe_details["source_detail"] == "bad *** and ***"


async def test_a_detail_reader_picks_the_reason_out_of_the_body(http):
    def handler(request):
        return httpx.Response(401, json=["ERROR_LOGIN", "user token seems invalid"])

    source, _ = _source(http, detail_reader=lambda body: ": ".join(body))
    error = await _code(source, handler)
    assert error.envelope.safe_details["source_detail"] == ("ERROR_LOGIN: user token seems invalid")
    # A reader that cannot read this body gives no reason rather than an error.
    source, _ = _source(http, detail_reader=lambda body: body["detail"])
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert "source_detail" not in error.envelope.safe_details


async def test_a_400_that_names_a_refused_credential_is_an_auth_failure(http):
    def handler(request):
        code = request.url.params["code"]
        return httpx.Response(400, json=[code, f"echo {TOKEN}"])

    source, calls = _source(
        http,
        detail_reader=lambda body: " ".join(body),
        auth_refusal_details=("ERROR_WRONG_APP_TOKEN",),
    )
    error = await _code(source, handler, "/api/x/?code=ERROR_WRONG_APP_TOKEN_PARAMETER")
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert error.envelope.safe_details == {
        "status_code": 400,
        "source_detail": "ERROR_WRONG_APP_TOKEN_PARAMETER echo ***",
    }
    # Any other 400 is a refused query, and its reason stays private.
    error = await _code(source, handler, "/api/x/?code=ERROR_FIELD_NOT_FOUND")
    assert error.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert error.envelope.safe_details == {"status_code": 400}
    assert "ERROR_FIELD" not in error.envelope.message
    # The refused credential was forgotten, so the next request resolved it again.
    assert calls["resolve"] == 2


async def test_a_400_is_private_when_no_credential_refusal_is_configured(http):
    def handler(request):
        return httpx.Response(400, json={"detail": "ERROR_WRONG_APP_TOKEN"})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert error.envelope.safe_details == {"status_code": 400}


def test_a_token_stored_with_its_scheme_is_sent_as_it_is(http):
    source, _ = _source(http, auth_schemes=("Bearer", "Token"))
    assert source.authorization_values("Token abcdef") == ["Token abcdef"]
    assert source.authorization_values("user_token abcdef") == ["user_token abcdef"]
    assert source.authorization_values("abc") == ["Bearer abc", "Token abc"]
    assert source.authorization_values(None) == [None]
    assert source.authorization_values("  ") == [None]


async def test_each_scheme_is_tried_before_auth_fails(http):
    schemes: list[str] = []

    def handler(request):
        schemes.append(request.headers["Authorization"].split()[0])
        return httpx.Response(401, json={"detail": f"Invalid token {TOKEN}"})

    source, calls = _source(http, auth_schemes=("Bearer", "Token"))
    error = await _code(source, handler)
    assert schemes == ["Bearer", "Token"]
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert TOKEN not in str(error.envelope.to_dict())
    assert error.envelope.safe_details["source_detail"] == "Invalid token ***"
    # The refused token is forgotten, so a rotated secret is read again.
    await _code(source, handler)
    assert calls["resolve"] == 2


async def test_the_token_is_resolved_once_while_it_works(http):
    source, calls = _source(http)
    for _ in range(3):
        await _get(source, lambda request: httpx.Response(200, json={}))
    assert calls["resolve"] == 1


async def test_a_compressed_refusal_is_read_under_its_cap(http):
    body = gzip.compress(json.dumps({"detail": "x" * 20_000_000}).encode())

    def handler(request):
        return httpx.Response(403, content=_raw(body), headers={"Content-Encoding": "gzip"})

    source, _ = _source(http)
    tracemalloc.start()
    try:
        error = await _code(source, handler)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert "source_detail" not in error.envelope.safe_details  # cut-off JSON is no reason
    assert peak < 2_000_000, peak


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
async def test_a_compressed_answer_is_inflated(http, encoding):
    payload = json.dumps({"results": ["a" * 1000] * 50}).encode()
    if encoding == "gzip":
        body = gzip.compress(payload)
    elif encoding == "deflate":
        body = zlib.compress(payload)
    else:
        packer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        body = packer.compress(payload) + packer.flush()
    header = "deflate" if encoding == "raw-deflate" else encoding
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200, content=_raw(body, chunk=64), headers={"Content-Encoding": header}
        )

    source, _ = _source(http)
    assert await _get(source, handler) == json.loads(payload)
    assert seen[0].headers["Accept-Encoding"] == "gzip, deflate"


async def test_a_compressed_answer_is_capped_while_it_inflates(http):
    """A small gzip body must not inflate past the cap before the cap is checked."""
    body = gzip.compress(b"[" + b" " * 200_000_000 + b"]")

    def handler(request):
        return httpx.Response(200, content=_raw(body), headers={"Content-Encoding": "gzip"})

    source, _ = _source(http, max_bytes=1 << 20)
    tracemalloc.start()
    try:
        error = await _code(source, handler)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert error.envelope.safe_details == {"max_response_bytes": 1 << 20}
    assert peak < 8_000_000, peak


async def test_the_cap_binds_the_compressed_bytes_too(http):
    """Without a Content-Length, a body larger on the wire than inflated is still capped."""
    payload = json.dumps({"detail": os.urandom(4000).hex()}).encode()
    body = gzip.compress(payload, compresslevel=0)
    cap = len(payload) + 5
    assert len(payload) < cap < len(body)

    def handler(request):
        return httpx.Response(
            200, content=_raw(body, chunk=512), headers={"Content-Encoding": "gzip"}
        )

    source, _ = _source(http, max_bytes=cap)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert error.envelope.safe_details == {"max_response_bytes": cap}
    # Below both limits, it is read.
    roomy, _ = _source(http, max_bytes=len(body))
    assert await _get(roomy, handler) == json.loads(payload)


async def test_empty_compressed_blocks_are_not_kept(http):
    """Input that inflates to nothing must cost nothing to hold, chunk after chunk."""
    packer = zlib.compressobj()
    # The zlib header and one byte-aligned empty block, then more empty stored blocks
    # (not final, type stored, length 0), then the real answer.
    body = packer.flush(zlib.Z_SYNC_FLUSH) + b"\x00\x00\x00\xff\xff" * 200_000
    body += packer.compress(b"{}") + packer.flush()

    def handler(request):
        return httpx.Response(
            200, content=_raw(body, chunk=5), headers={"Content-Encoding": "deflate"}
        )

    source, _ = _source(http)
    tracemalloc.start()
    try:
        assert await _get(source, handler) == {}
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000, peak


async def test_data_after_the_compressed_stream_is_refused(http):
    """Bytes past a gzip member's end are held by zlib, outside the cap: refuse them."""
    body = gzip.compress(b"{}") + b"\x00" * 20_000_000

    def handler(request):
        return httpx.Response(200, content=_raw(body), headers={"Content-Encoding": "gzip"})

    source, _ = _source(http)
    tracemalloc.start()
    try:
        error = await _code(source, handler)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert "could not be decompressed" in error.envelope.message
    assert peak < 2_000_000, peak


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_a_compressed_answer_cut_short_is_refused(http, encoding):
    """All of the JSON arrived, but not the end of the stream: the answer is incomplete."""
    whole = gzip.compress(b"{}") if encoding == "gzip" else zlib.compress(b"{}")
    body = whole[:-8] if encoding == "gzip" else whole[:-4]  # drop the checksum trailer

    def handler(request):
        return httpx.Response(200, content=_raw(body), headers={"Content-Encoding": encoding})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert "could not be decompressed" in error.envelope.message


async def test_a_refusal_stops_reading_at_the_end_of_its_compressed_stream(http):
    detail = gzip.compress(json.dumps({"detail": "Invalid token"}).encode())
    body = detail + b"\x00" * 20_000_000

    def handler(request):
        return httpx.Response(403, content=_raw(body), headers={"Content-Encoding": "gzip"})

    source, _ = _source(http)
    tracemalloc.start()
    try:
        error = await _code(source, handler)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert error.envelope.safe_details["source_detail"] == "Invalid token"
    assert peak < 2_000_000, peak


async def test_a_refusal_of_empty_compressed_blocks_stops_at_its_wire_budget(http):
    """Blocks that inflate to nothing never fill the body; the bytes sent still count."""
    packer = zlib.compressobj()
    body = packer.flush(zlib.Z_SYNC_FLUSH) + b"\x00\x00\x00\xff\xff" * 200_000
    sent = {"bytes": 0}

    async def stream():
        for start in range(0, len(body), 500):
            sent["bytes"] += 500
            yield body[start : start + 500]

    def handler(request):
        return httpx.Response(403, content=stream(), headers={"Content-Encoding": "deflate"})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert "source_detail" not in error.envelope.safe_details
    assert sent["bytes"] <= http.REFUSAL_WIRE_MAX_BYTES + 500


async def test_a_secret_that_resolves_to_nothing_is_asked_for_again(http):
    source, _ = _source(http)
    answers = iter([None, TOKEN])

    async def resolve(ref, *, operation):
        return next(answers)

    source._services.resolve_secret_ref = resolve
    assert await source.token("op") is None
    assert await source.token("op") == TOKEN


async def test_an_unread_encoding_is_not_echoed(http):
    """The header is the source's text, and it can carry the token it was sent."""

    def handler(request):
        return httpx.Response(200, content=_raw(b"{}"), headers={"Content-Encoding": TOKEN})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert TOKEN not in repr(error.envelope.to_dict())
    assert TOKEN not in str(error)


@pytest.mark.parametrize(
    ("encoding", "body"),
    [("gzip", b"not gzip at all"), ("br", b"\x00\x01"), ("deflate", b"\xff" * 10)],
)
async def test_a_body_that_will_not_inflate_is_a_provider_error(http, encoding, body):
    def handler(request):
        return httpx.Response(200, content=_raw(body), headers={"Content-Encoding": encoding})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (404, ProviderErrorCode.NOT_FOUND),
        (400, ProviderErrorCode.MALFORMED_QUERY),
        (422, ProviderErrorCode.MALFORMED_QUERY),
        (409, ProviderErrorCode.UNAVAILABLE),
        (302, ProviderErrorCode.UNAVAILABLE),
        (304, ProviderErrorCode.UNAVAILABLE),
    ],
)
async def test_statuses_map_to_error_codes(http, status, code):
    def handler(request):
        # A JSON object body, so a status let through would read as a success.
        headers = {"Location": "https://elsewhere.example/"} if 300 <= status < 400 else {}
        return httpx.Response(status, headers=headers, json={"nautobot-version": "3.3.0"})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == code
    if 300 <= status < 400:
        assert "redirects are not followed" in error.envelope.message
        assert "elsewhere" not in str(error.envelope.to_dict())


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_busy_answers_are_retried_then_unavailable(http, status):
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(status)

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.UNAVAILABLE
    assert error.envelope.retryable
    assert len(attempts) == http.RETRY_ATTEMPTS


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    ("retry_after", "wait"),
    [
        ("7", 7.0),
        ("0", 0.2),
        ("soon", 0.2),
        ("nan", 0.2),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0.2),
        ("Wed, 21 Oct 9999999999 07:28:00 GMT", 0.2),
    ],
)
async def test_a_busy_source_is_asked_again_after_retry_after(
    http, monkeypatch, status, retry_after, wait
):
    waits = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(http.asyncio, "sleep", record)
    answers = iter(
        [
            httpx.Response(status, headers={"Retry-After": retry_after}),
            httpx.Response(200, json={"n": 1}),
        ]
    )
    source, _ = _source(http)
    assert await _get(source, lambda request: next(answers)) == {"n": 1}
    assert waits == [wait]


async def test_retry_after_may_be_a_date(http, monkeypatch):
    waits = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(http.asyncio, "sleep", record)
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=20), usegmt=True)
    answers = iter(
        [httpx.Response(429, headers={"Retry-After": when}), httpx.Response(200, json={"n": 1})]
    )
    source, _ = _source(http)
    assert await _get(source, lambda request: next(answers)) == {"n": 1}
    assert len(waits) == 1 and 15 < waits[0] <= 20


async def test_the_wait_does_not_count_against_the_attempt_deadline(http, monkeypatch):
    finished = []

    async def wait_past_the_deadline(seconds):
        await _pause(0.1)
        finished.append(seconds)  # not reached when the deadline cuts the wait short

    monkeypatch.setattr(http.asyncio, "sleep", wait_past_the_deadline)
    answers = iter(
        [httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json={"n": 1})]
    )
    source, _ = _source(http, timeout_seconds=0.01)
    requests = []

    def handler(request):
        requests.append(request)
        return next(answers)

    assert await _get(source, handler) == {"n": 1}
    assert len(requests) == 2
    assert finished == [1.0]


@pytest.mark.parametrize("retry_after", ["3600", "9" * 400], ids=["an-hour", "beyond-a-float"])
async def test_too_long_a_retry_after_is_unavailable_at_once(http, retry_after):
    attempts = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(429, headers={"Retry-After": retry_after})

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.UNAVAILABLE
    assert error.envelope.retryable
    assert len(attempts) == 1


async def test_a_retry_that_succeeds_returns_the_answer(http):
    answers = iter([httpx.Response(503), httpx.Response(200, json={"n": 1})])
    source, _ = _source(http)
    assert await _get(source, lambda request: next(answers)) == {"n": 1}


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (httpx.ReadTimeout("slow"), ProviderErrorCode.TIMEOUT),
        (httpx.ConnectError("refused"), ProviderErrorCode.UNAVAILABLE),
    ],
)
async def test_transport_failures_are_retried_then_reported(http, exc, code):
    attempts = []

    def handler(request):
        attempts.append(request)
        raise exc

    source, _ = _source(http)
    error = await _code(source, handler)
    assert error.envelope.code == code
    assert len(attempts) == http.RETRY_ATTEMPTS


@pytest.mark.parametrize("declared", [True, False])
async def test_a_body_past_the_cap_is_refused(http, declared):
    body = b'{"x": "' + b"a" * 4096 + b'"}'

    def handler(request):
        if declared:
            return httpx.Response(200, content=body)

        # No Content-Length: only the running total can catch it.
        async def chunks():
            yield body[:2000]
            yield body[2000:]

        return httpx.Response(200, content=chunks())

    source, _ = _source(http, max_bytes=1024)
    error = await _code(source, handler)
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert error.envelope.safe_details == {"max_response_bytes": 1024}


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b"[" * 100_000])
async def test_a_body_that_is_not_an_object_is_refused(http, body):
    source, _ = _source(http)
    error = await _code(source, lambda request: httpx.Response(200, content=body))
    assert error.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


@pytest.mark.parametrize(
    "link",
    [
        "https://elsewhere.example/api/x/",
        "http://source.example/api/x/",
        "https://source.example:8443/api/x/",
        "//elsewhere.example/api/x/",
        "ftp://source.example/x",
        "https://source.example\\@elsewhere.example/",
        "https://[::1/",
    ],
)
def test_urls_off_the_origin_are_refused(http, link):
    source, _ = _source(http)
    with pytest.raises(InventoryProviderError) as raised:
        source.request_url(link, "op")
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert "elsewhere" not in str(raised.value.envelope.to_dict())


def test_urls_on_the_origin_are_kept(http):
    source, _ = _source(http, base_url=f"{BASE}/nb")
    assert source.request_url("/api/x/?a=1", "op") == f"{BASE}/nb/api/x/?a=1"
    assert source.request_url(f"{BASE}:443/nb/api/y/", "op") == f"{BASE}:443/nb/api/y/"


def test_provider_links_stay_on_the_origin(http):
    source, _ = _source(http, base_url=f"{BASE}/nb", public_url="https://ui.example")
    assert source.provider_url([("https://evil.example/api/dcim/devices/1/", True)]) is None
    assert source.provider_url([("https://source.example:99999/", False)]) is None
    assert (
        source.provider_url([(None, True), (f"{BASE}/nb/api/dcim/devices/1/", True)])
        == "https://ui.example/dcim/devices/1/"
    )


async def test_pages_are_followed_and_bounded(http, monkeypatch):
    pages = {
        "/api/x/": {"results": [{"id": 1}], "next": f"{BASE}/api/x/?offset=1"},
        "/api/x/?offset=1": {"results": [{"id": 2}], "next": None},
    }

    def handler(request):
        key = request.url.raw_path.decode()
        return httpx.Response(200, json=pages[key])

    source, _ = _source(http)
    monkeypatch.setattr(source, "client", lambda: _client(handler))
    assert await source.paginated("/api/x/", "op", page_limit=5, result_limit=None) == [
        {"id": 1},
        {"id": 2},
    ]
    assert await source.paginated("/api/x/", "op", page_limit=5, result_limit=1) == [{"id": 1}]
    with pytest.raises(InventoryProviderError) as raised:
        await source.paginated("/api/x/", "op", page_limit=1, result_limit=None)
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


@pytest.mark.parametrize(
    "page",
    [
        {"results": "nope"},
        {"results": [1]},
        {"results": [], "next": 5},
        {"results": [], "next": "https://elsewhere.example/api/x/"},
    ],
)
async def test_malformed_pages_are_refused(http, monkeypatch, page):
    def handler(request):
        if request.url.host != "source.example":
            raise AssertionError("followed a link off the origin")
        return httpx.Response(200, json=page)

    source, _ = _source(http)
    monkeypatch.setattr(source, "client", lambda: _client(handler))
    with pytest.raises(InventoryProviderError) as raised:
        await source.paginated("/api/x/", "op", page_limit=5, result_limit=None)
    assert raised.value.envelope.code in {
        ProviderErrorCode.PAGINATION_FAILED,
        ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
    }


def test_token_forms_cover_the_secret_half(http):
    assert http.token_forms("Bearer nbt_abcdefgh.0123456789abcdef") == [
        "Bearer nbt_abcdefgh.0123456789abcdef",
        "nbt_abcdefgh.0123456789abcdef",
        "0123456789abcdef",
    ]
    # A short secret is still masked whole; only its parts must look like a secret.
    assert http.token_forms("abc.123") == ["abc.123"]
    assert http.token_forms("  ") == []
