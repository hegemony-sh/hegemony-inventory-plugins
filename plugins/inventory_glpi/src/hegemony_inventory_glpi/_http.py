# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A hardened JSON-over-HTTP reader for one inventory source.

This is the NetBox provider's HTTP layer with the NetBox left out, so that every
HTTP-backed provider reads its source under the same protections:

- a response is read under a byte cap, not only a timeout (:meth:`HttpSource._read_capped`);
- every URL that is sent, pagination links included, must stay on the configured origin;
- a refusal's reason is read from a small prefix of its body, with the token masked;
- each attempt has a total deadline, not only a timeout for each wait;
- 429 and 5xx answers, timeouts and transport failures are retried with backoff, or
  after the wait a ``Retry-After`` header asks for, then reported under the SDK's
  error codes;
- the token is resolved once per provider rather than once per request.

A source that answers a list with a bare JSON array, or pages through a header rather
than a ``next`` link, reads through :meth:`HttpSource.request`, which hands back the
parsed body whatever its shape and the response headers; :meth:`HttpSource.request_json`
is that call for a source that answers every request with one JSON object.

Each provider carries its own copy of this module rather than importing a shared one:
the repository's providers depend on the SDK and on nothing else of each other, and
the SDK is a contract rather than an HTTP client. ``tests/api/test_http_sources.py``
runs one set of hardening tests against every copy, so a fix made in one copy and not
the others fails there.
"""

from __future__ import annotations

import asyncio
import builtins
import email.utils
import json
import math
import zlib
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any, cast
from urllib.parse import ParseResult, urljoin, urlparse

import httpx

from hegemony_inventory_sdk import (
    InventoryProviderError,
    PlatformServices,
    ProviderErrorCode,
    ProviderErrorEnvelope,
)

__all__ = ["HttpResponse", "HttpSettings", "HttpSource", "origin_of", "token_forms"]

#: The longest a resolved token is reused before it is looked up again.
TOKEN_REUSE_SECONDS = 300.0
#: How much of a refused request's body is read for the source's reason, and how much
#: of that reason is kept. Sources answer a refusal with one short sentence.
REFUSAL_BODY_MAX_BYTES = 4096
#: Raw bytes a refusal may send before its body is given up on.
REFUSAL_WIRE_MAX_BYTES = 4 * REFUSAL_BODY_MAX_BYTES
REFUSAL_DETAIL_MAX_CHARS = 300
#: Attempts for one request: the first try and three retries.
RETRY_ATTEMPTS = 4
#: The longest ``Retry-After`` that is waited out. A source that asks for longer is
#: reported as unavailable at once: a retry before then would only be refused again.
MAX_RETRY_AFTER_SECONDS = 30.0
#: How many times ``timeout_seconds`` one attempt may take in all, from connecting to
#: the last byte of the answer.
ATTEMPT_DEADLINE_FACTOR = 4
#: Authorization schemes recognised at the start of a stored token, so a token stored
#: with its scheme is sent as it is rather than prefixed a second time.
KNOWN_AUTH_SCHEMES = frozenset({"bearer", "token", "basic", "user_token"})


def origin_of(parsed_url: ParseResult) -> tuple[str, str, int | None]:
    """Scheme, host and port of ``parsed_url``, with the scheme's default port filled in."""
    port = parsed_url.port
    if port is None and parsed_url.scheme == "https":
        port = 443
    elif port is None and parsed_url.scheme == "http":
        port = 80
    return (parsed_url.scheme, parsed_url.hostname or "", port)


def _httpx_origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, host and port as httpx reads them when it sends ``url``."""
    parsed = httpx.URL(url)
    port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    return (parsed.scheme, parsed.host, port)


def token_forms(token: str | None) -> builtins.list[str]:
    """Each form of ``token`` an echo could carry, longest first.

    The token as stored, without the scheme it may be stored with, and the part after
    its last dot, which is the secret half of a ``<key>.<secret>`` token and grants
    access even when echoed on its own. The whole token is masked however short it is;
    a part of it too short to be a secret is left alone rather than masked out of
    ordinary words.
    """
    stripped = (token or "").strip()
    parts = {stripped.partition(" ")[2].strip(), stripped.rpartition(".")[2]}
    forms = {part for part in parts if len(part) >= 8} | ({stripped} if stripped else set())
    return sorted(forms, key=len, reverse=True)


def _retry_after(response: httpx.Response) -> float:
    """Seconds the ``Retry-After`` header (seconds or an HTTP date) asks for, else 0."""
    value = response.headers.get("retry-after", "").strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (OverflowError, TypeError, ValueError):
            return 0.0
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return max(seconds, 0.0) if math.isfinite(seconds) else 0.0


async def _read_refusal_body(response: httpx.Response) -> bytes:
    """At most :data:`REFUSAL_BODY_MAX_BYTES` of a refused response's body, decoded.

    Read raw and inflated here rather than through ``aiter_bytes``, which decodes each
    network chunk whole before handing it over, so a compressed chunk can expand to far
    more than the cap before the cap is looked at. ``zlib`` is told how much it may
    produce instead. An encoding other than gzip or deflate is not unpacked at all:
    nothing in an error body is worth a decoder without that bound.
    """
    if response.is_stream_consumed:
        try:
            return response.content[:REFUSAL_BODY_MAX_BYTES]
        except httpx.ResponseNotRead:
            return b""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in {"", "identity"}:
        inflater = None
    elif encoding in {"gzip", "x-gzip", "deflate"}:
        # 32 + MAX_WBITS takes the gzip and the zlib wrapper alike.
        inflater = zlib.decompressobj(32 + zlib.MAX_WBITS)
    else:
        return b""
    body = bytearray()
    wire = 0
    try:
        async for raw in response.aiter_raw():
            # Counted as sent too: compressed blocks that inflate to nothing would
            # otherwise keep this loop reading for as long as the source sends them.
            wire += len(raw)
            if wire > REFUSAL_WIRE_MAX_BYTES:
                return b""
            # Never zero: the loop stops once the body is full, and zlib reads a
            # max_length of zero as no limit at all.
            room = REFUSAL_BODY_MAX_BYTES - len(body)
            body += raw[:room] if inflater is None else inflater.decompress(raw, room)
            # At the end of the compressed stream zlib keeps whatever follows, uncounted.
            if len(body) >= REFUSAL_BODY_MAX_BYTES or (inflater is not None and inflater.eof):
                break
    except (httpx.HTTPError, zlib.error):
        return b""
    return bytes(body)


def _drf_detail(payload: Any) -> str | None:
    """The reason Django REST framework gives for a refusal: ``{"detail": "..."}``."""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail if isinstance(detail, str) else None


def _refusal_detail(
    body: bytes,
    secrets: Sequence[str | None],
    reader: Callable[[Any], str | None] | None = None,
) -> str | None:
    """The source's reason from a refused response's body, fit to show.

    ``reader`` picks the reason out of the parsed body; without one it is Django REST
    framework's ``detail``. The reason lands in logs and in the sync history, so it is
    flattened to one line and cut short, and every secret sent with the request is
    masked in case something in front of the source echoes a header back. Masking comes
    first, on the text as it arrived: cut first, and a secret straddling the cut leaves
    its front half behind, which no longer matches.
    """
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    try:
        detail = (reader or _drf_detail)(payload)
    except (TypeError, ValueError, KeyError, IndexError, AttributeError):
        return None
    if not isinstance(detail, str):
        return None
    forms = sorted(
        {form for secret in secrets for form in token_forms(secret)}, key=len, reverse=True
    )
    for secret in forms:
        detail = detail.replace(secret, "***")
    flattened = " ".join("".join(ch if ch.isprintable() else " " for ch in detail).split())
    if len(flattened) > REFUSAL_DETAIL_MAX_CHARS:
        flattened = flattened[: REFUSAL_DETAIL_MAX_CHARS - 1].rstrip() + "…"
    return flattened or None


class _Inflater:
    """gzip or deflate, inflated a bounded amount at a time.

    ``deflate`` is meant to carry the zlib wrapper, but some servers send the bare
    stream; as httpx does, the bare form is tried when the wrapped one fails at once.
    """

    def __init__(self, encoding: str) -> None:
        self._deflate = encoding == "deflate"
        # 32 + MAX_WBITS takes the gzip and the zlib wrapper alike.
        self._decoder = zlib.decompressobj(32 + zlib.MAX_WBITS)
        self._started = False

    def feed(self, data: bytes, room: int) -> builtins.list[bytes]:
        """Inflate ``data``, never producing more than ``room`` bytes in one step.

        Output past ``room`` is left for the next step rather than produced, so a
        caller that stops once its total passes the cap never holds more than the cap
        and one step.
        """
        out: builtins.list[bytes] = []
        while data:
            if self._decoder.eof:
                # zlib would keep every byte after the end of the stream, outside the
                # cap. A second gzip member is legal but no source sends one.
                raise zlib.error("data after the end of the compressed stream")
            try:
                piece = self._decoder.decompress(data, max(room, 1))
            except zlib.error:
                if not (self._deflate and not self._started):
                    raise
                self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                self._deflate = False
                continue
            self._started = True
            if self._decoder.unused_data:
                raise zlib.error("data after the end of the compressed stream")
            if piece:
                # Not an empty piece: empty blocks are cheap to send and would otherwise
                # grow the caller's list without counting toward the cap.
                out.append(piece)
                room -= len(piece)
            if room <= 0:
                break
            data = self._decoder.unconsumed_tail
        return out

    def finish(self) -> bytes:
        """What the decoder still holds once every input byte went through :meth:`feed`.

        That is at most the window of output the last bounded step left behind, so it is
        small; the caller still counts it against the cap.

        A stream that stops before its end marker and checksum is refused: the JSON in
        it may parse, but nothing says it is the whole answer.
        """
        tail = self._decoder.flush()
        if not self._decoder.eof:
            raise zlib.error("the compressed stream ended before its end")
        return tail


@dataclass(frozen=True, slots=True)
class HttpSettings:
    """What one provider's config says about how its source is reached."""

    #: The product's name, as error messages show it: ``"Nautobot"``.
    product: str
    base_url: str
    token_ref: str
    #: Authorization schemes to try, in order, for a token stored without one. A 401 or
    #: 403 under one scheme moves to the next before the refusal is reported.
    auth_schemes: Sequence[str]
    verify_tls: bool
    timeout_seconds: float
    max_response_bytes: int
    #: Browser-facing base URL for source links; ``None`` means ``base_url``.
    public_url: str | None = None
    #: Headers sent with every request, after the Authorization header.
    extra_headers: tuple[tuple[str, str], ...] = ()
    #: Picks the source's reason out of a refusal's parsed JSON body; ``None`` reads
    #: Django REST framework's ``{"detail": "..."}``.
    detail_reader: Callable[[Any], str | None] | None = None
    #: Starts of a 400's reason that mean the credentials were refused, for a source
    #: that answers a bad credential with 400 rather than 401: reported as
    #: AUTH_FAILED rather than as a malformed query.
    auth_refusal_details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """One parsed response: its JSON body, whatever its shape, and its headers."""

    data: Any
    headers: httpx.Headers


class HttpSource:
    """Read JSON from one configured source under the protections above."""

    def __init__(
        self,
        settings: HttpSettings,
        *,
        provider_id: str,
        provider_type: str,
        services: PlatformServices,
    ) -> None:
        self.settings = settings
        self.provider_id = provider_id
        self.provider_type = provider_type
        self._services = services
        # (token_ref, when it was resolved, the token) -- see token().
        self._resolved_token: tuple[str, float, str | None] | None = None

    # -- errors ---------------------------------------------------------------------

    def error(
        self,
        code: ProviderErrorCode,
        message: str,
        operation: str,
        *,
        retryable: bool = False,
        safe_details: dict[str, Any] | None = None,
    ) -> InventoryProviderError:
        return InventoryProviderError(
            ProviderErrorEnvelope(
                provider_id=self.provider_id,
                provider_type=self.provider_type,
                operation=operation,
                code=code,
                message=message,
                retryable=retryable,
                safe_details=safe_details or {},
            )
        )

    def _from_exception(
        self,
        code: ProviderErrorCode,
        message: str,
        operation: str,
        exc: BaseException,
        *,
        retryable: bool = False,
    ) -> InventoryProviderError:
        return InventoryProviderError.from_exception(
            provider_id=self.provider_id,
            provider_type=self.provider_type,
            operation=operation,
            code=code,
            message=message,
            exc=exc,
            retryable=retryable,
        )

    # -- credentials ----------------------------------------------------------------

    async def token(self, operation: str) -> str | None:
        """The API token, resolved once for this provider rather than once per request.

        The platform builds a provider for each sync, and a sync reads every family, one
        request or more each. Resolving per request costs a secret-backend round trip per
        request, so the token is kept for the provider's life, but for no longer than
        :data:`TOKEN_REUSE_SECONDS` in case a provider outlives one sync, and it is
        dropped when the source refuses it.
        """
        ref = self.settings.token_ref
        now = monotonic()
        cached = self._resolved_token
        if cached is not None and cached[0] == ref and now - cached[1] < TOKEN_REUSE_SECONDS:
            return cached[2]
        token = await self._services.resolve_secret_ref(ref, operation=operation)
        # Only a token is kept: a secret not there yet, or only blanks, is asked for
        # again next time.
        if token and token.strip():
            self._resolved_token = (ref, now, token)
        return token

    def authorization_values(self, token: str | None) -> builtins.list[str | None]:
        """Authorization header values to try, in order."""
        if token is None:
            return [None]
        stripped = token.strip()
        if not stripped:
            return [None]
        prefix, _, remainder = stripped.partition(" ")
        if remainder and prefix.lower() in KNOWN_AUTH_SCHEMES:
            return [stripped]
        seen: set[str] = set()
        headers: builtins.list[str | None] = []
        for scheme in self.settings.auth_schemes:
            normalized = scheme.strip()
            if not normalized or normalized.lower() in seen:
                continue
            seen.add(normalized.lower())
            headers.append(f"{normalized} {stripped}")
        return headers or [stripped]

    # -- URLs -----------------------------------------------------------------------

    def request_url(self, path_or_url: str, operation: str, *, base_url: str | None = None) -> str:
        """The absolute URL for ``path_or_url``, refused unless it stays on the origin.

        The origin is checked on the URL that is sent, never on the link as written:
        ``/https://other.host/`` has no host of its own but joins to one. httpx parses
        the URL again to send it, so its reading has to agree as well.
        """
        base_url = base_url or self.settings.base_url
        product = self.settings.product
        try:
            link = urlparse(path_or_url)
            url = path_or_url
            if not (link.scheme or link.netloc):
                url = urljoin(base_url.rstrip("/") + "/", path_or_url.lstrip("/"))
            target = urlparse(url)
            malformed = target.scheme not in {"http", "https"} or not target.hostname
            same_origin = not malformed and (
                origin_of(target) == origin_of(urlparse(base_url))
                and _httpx_origin(url) == _httpx_origin(base_url)
            )
        except (ValueError, httpx.InvalidURL) as exc:
            raise self.error(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{product} pagination URL is malformed",
                operation,
            ) from exc
        if malformed:
            raise self.error(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{product} pagination URL is malformed",
                operation,
            )
        if not same_origin:
            raise self.error(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{product} pagination URL must stay on the configured provider origin",
                operation,
                # No host detail: the source chose it, and it can carry the token
                # (https://<token>.example/), which this check runs before reading.
            )
        return url

    def provider_url(self, candidates: Sequence[tuple[str | None, bool]]) -> str | None:
        """A browser link to one object, pinned to the configured origin.

        ``candidates`` are ``(url, is_api_url)`` pairs tried in order. An API URL has its
        ``/api`` prefix dropped to reach the UI page. A source echoing another host
        cannot turn the link into an off-site redirect: such a candidate is skipped.
        """
        base = urlparse(self.settings.base_url)
        for candidate, is_api in candidates:
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            try:
                parsed = urlparse(candidate.strip())
                same_origin = origin_of(parsed) == origin_of(base)
            except ValueError:
                # A port out of range or a broken IPv6 literal: no link rather than no read.
                continue
            if not same_origin:
                continue
            path = parsed.path.replace("/api/", "/", 1) if is_api else parsed.path
            public = urlparse(self.settings.public_url or self.settings.base_url)
            prefix = base.path.rstrip("/")
            if prefix and path.startswith(prefix + "/"):
                path = path[len(prefix) :]
            return f"{public.scheme}://{public.netloc}{public.path.rstrip('/')}/{path.lstrip('/')}"
        return None

    # -- requests -------------------------------------------------------------------

    def client(self) -> httpx.AsyncClient:
        """A client configured for this source. Redirects are never followed."""
        return httpx.AsyncClient(
            timeout=self.settings.timeout_seconds,
            verify=self.settings.verify_tls,
            follow_redirects=False,
        )

    async def request_json(
        self,
        path_or_url: str,
        operation: str,
        *,
        client: httpx.AsyncClient | None = None,
        method: str = "GET",
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        send_token: bool = True,
        secrets: Sequence[str | None] = (),
        json_body: Any = None,
    ) -> dict[str, Any]:
        """One JSON object from the source, or the provider error that says why not."""
        response = await self.request(
            path_or_url,
            operation,
            client=client,
            method=method,
            base_url=base_url,
            headers=headers,
            send_token=send_token,
            secrets=secrets,
            json_body=json_body,
        )
        if not isinstance(response.data, dict):
            raise self.error(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{self.settings.product} response was not a JSON object",
                operation,
            )
        return response.data

    async def request(
        self,
        path_or_url: str,
        operation: str,
        *,
        client: httpx.AsyncClient | None = None,
        method: str = "GET",
        base_url: str | None = None,
        headers: Mapping[str, str] | None = None,
        send_token: bool = True,
        secrets: Sequence[str | None] = (),
        json_body: Any = None,
    ) -> HttpResponse:
        """One JSON body from the source, any shape, with the response's headers.

        ``headers`` are sent with this request after every other header. ``send_token``
        false neither resolves nor sends the stored token, for a source that trades the
        token for a session once and is then asked under that session; a header the
        caller or ``extra_headers`` names is still sent. ``secrets`` are the
        credentials in ``headers``, masked like the token in any reason the source gives.
        ``json_body``, when not ``None``, is sent as the request's JSON body, for a
        source that takes a search as a POST; it must be safe to send again on a retry.
        """
        product = self.settings.product
        base_url = base_url or self.settings.base_url
        await self._services.validate_url(base_url, operation=operation)
        url = self.request_url(path_or_url, operation, base_url=base_url)
        token = await self.token(operation) if send_token else None
        authorization_values = self.authorization_values(token)
        masked = (token, *secrets)
        content = None if json_body is None else json.dumps(json_body).encode()
        deadline = self.settings.timeout_seconds * ATTEMPT_DEADLINE_FACTOR
        async with AsyncExitStack() as stack:
            if client is None:
                client = await stack.enter_async_context(self.client())
            for attempt in range(RETRY_ATTEMPTS):
                last_attempt = attempt == RETRY_ATTEMPTS - 1
                # One deadline for the attempt, shared by every authorization it tries.
                attempt_deadline = asyncio.get_running_loop().time() + deadline
                busy_wait = 0.0
                for auth_index, authorization in enumerate(authorization_values):
                    # Case-blind, so a later header replaces an earlier one however
                    # either is spelled.
                    sent = httpx.Headers({"Authorization": authorization} if authorization else {})
                    # Only encodings _read_capped can inflate under the cap.
                    sent["Accept-Encoding"] = "gzip, deflate"
                    if content is not None:
                        sent["Content-Type"] = "application/json"
                    sent.update(dict(self.settings.extra_headers))
                    sent.update(headers or {})
                    try:
                        # Streamed: the status arrives before the body does, so an error
                        # response is read only as far as needed, and a success is read
                        # under the cap. The deadline bounds the whole attempt: httpx's
                        # timeout bounds each wait, and a source that sends a little
                        # before each wait runs out never trips it.
                        async with (
                            asyncio.timeout_at(attempt_deadline),
                            client.stream(method, url, headers=sent, content=content) as resp,
                        ):
                            status = resp.status_code
                            if status in {401, 403}:
                                if auth_index < len(authorization_values) - 1:
                                    continue
                                # Forgotten, so a secret rotated since it was read is
                                # read again next time.
                                self._resolved_token = None
                                raise await self._auth_failed(resp, masked, operation)
                            if status == 404:
                                raise self.error(
                                    ProviderErrorCode.NOT_FOUND,
                                    f"{product} resource not found",
                                    operation,
                                )
                            if status == 429 or status >= 500:
                                asked = _retry_after(resp)
                                if not last_attempt and asked <= MAX_RETRY_AFTER_SECONDS:
                                    # Waited out below, once the response is closed and
                                    # past the attempt's deadline.
                                    busy_wait = max(0.2 * (2**attempt), asked)
                                    break
                                raise self.error(
                                    ProviderErrorCode.UNAVAILABLE,
                                    f"{product} provider is unavailable",
                                    operation,
                                    retryable=True,
                                    safe_details={"status_code": status},
                                )
                            if not 200 <= status < 300:
                                # 4xx, and 3xx: a redirect is never followed, and its
                                # body is not the source's answer even when it is JSON.
                                raise await self._client_error(resp, masked, operation)
                            body = await self._read_capped(resp, operation)
                            response_headers = resp.headers
                        return HttpResponse(self._parse(body, operation), response_headers)
                    except (httpx.TimeoutException, TimeoutError) as exc:
                        if not last_attempt:
                            await asyncio.sleep(0.2 * (2**attempt))
                            break
                        raise self._from_exception(
                            ProviderErrorCode.TIMEOUT,
                            f"{product} request timed out",
                            operation,
                            exc,
                            retryable=True,
                        ) from exc
                    except httpx.TransportError as exc:
                        if not last_attempt:
                            await asyncio.sleep(0.2 * (2**attempt))
                            break
                        raise self._from_exception(
                            ProviderErrorCode.UNAVAILABLE,
                            f"{product} transport failed",
                            operation,
                            exc,
                            retryable=True,
                        ) from exc
                if busy_wait:
                    await asyncio.sleep(busy_wait)
        raise self.error(
            ProviderErrorCode.UNAVAILABLE,
            f"{product} provider request failed",
            operation,
            retryable=True,
        )

    def _parse(self, body: bytes, operation: str) -> Any:
        product = self.settings.product
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as exc:
            # RecursionError: json gives up on deep nesting.
            raise self._from_exception(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{product} response was not valid JSON",
                operation,
                exc,
            ) from exc

    async def _read_capped(self, response: httpx.Response, operation: str) -> bytes:
        """Read a streamed body, refusing one that grows past the configured cap.

        A timeout bounds how long a read may take; nothing else bounds how much it may
        return, and a source that answers steadily and forever never trips a timeout.
        ``Content-Length`` is checked first where there is one, so an oversized response
        costs nothing to refuse, but it is the sender's claim about itself: the running
        total is what decides.

        The body is read raw and inflated here rather than through ``aiter_bytes``, which
        inflates each network chunk whole before handing it over: a small compressed
        chunk could expand far past the cap before the cap was looked at. ``zlib`` is
        told how much it may produce instead, and a body that will not inflate is a
        provider error rather than an httpx one.
        """
        cap = self.settings.max_response_bytes
        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > cap:
                    raise self._too_large(operation, cap)
            except ValueError:
                # A malformed Content-Length proves nothing either way; the running
                # total below is what enforces the cap.
                pass
        if response.is_stream_consumed:
            # Only a response built in memory arrives read (a test double); a network
            # response is always streamed.
            if len(response.content) > cap:
                raise self._too_large(operation, cap)
            return response.content
        encoding = response.headers.get("content-encoding", "").strip().lower()
        if encoding not in {"", "identity", "gzip", "x-gzip", "deflate"}:
            raise self.error(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{self.settings.product} response used a content encoding this provider "
                "does not read",
                operation,
                # No header value: it is the source's text, and can echo the token.
            )
        inflater = _Inflater(encoding) if encoding not in {"", "identity"} else None
        chunks: builtins.list[bytes] = []
        total = 0
        wire = 0
        try:
            async for raw in response.aiter_raw():
                # The cap binds what is read off the wire as well as what it inflates to:
                # without a Content-Length, a compressed body is bounded only here.
                wire += len(raw)
                if wire > cap:
                    raise self._too_large(operation, cap)
                pieces = [raw] if inflater is None else inflater.feed(raw, cap - total + 1)
                for piece in pieces:
                    total += len(piece)
                    if total > cap:
                        # Abandoned unparsed; the stream's context closes the connection
                        # rather than draining what is left of the body.
                        raise self._too_large(operation, cap)
                    chunks.append(piece)
            if inflater is not None:
                tail = inflater.finish()
                total += len(tail)
                if total > cap:
                    raise self._too_large(operation, cap)
                chunks.append(tail)
        except zlib.error as exc:
            raise self._from_exception(
                ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                f"{self.settings.product} response could not be decompressed",
                operation,
                exc,
            ) from exc
        return b"".join(chunks)

    def _too_large(self, operation: str, cap: int) -> InventoryProviderError:
        """Not retryable: a retry reads the same body again."""
        return self.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            f"{self.settings.product} response exceeded the {cap}-byte limit for this provider",
            operation,
            safe_details={"max_response_bytes": cap},
        )

    async def _auth_failed(
        self, response: httpx.Response, secrets: Sequence[str | None], operation: str
    ) -> InventoryProviderError:
        """The error for a refused token, with the source's own reason where it gave one."""
        detail = _refusal_detail(
            await _read_refusal_body(response), secrets, self.settings.detail_reader
        )
        safe_details: dict[str, Any] = {"status_code": response.status_code}
        message = f"{self.settings.product} authentication failed"
        if detail:
            safe_details["source_detail"] = detail
            message = f"{message}: {detail}"
        return self.error(
            ProviderErrorCode.AUTH_FAILED, message, operation, safe_details=safe_details
        )

    async def _client_error(
        self, response: httpx.Response, secrets: Sequence[str | None], operation: str
    ) -> InventoryProviderError:
        status_code = response.status_code
        safe_details: dict[str, Any] = {"status_code": status_code}
        if status_code in {400, 422}:
            # A query's refusal can quote the query back, so its reason stays private.
            # It is read only to tell a refused credential from a refused query, for a
            # source that says the first with a 400, and shown only then.
            if status_code == 400 and self.settings.auth_refusal_details:
                detail = _refusal_detail(
                    await _read_refusal_body(response), secrets, self.settings.detail_reader
                )
                if detail and detail.startswith(self.settings.auth_refusal_details):
                    self._resolved_token = None
                    safe_details["source_detail"] = detail
                    return self.error(
                        ProviderErrorCode.AUTH_FAILED,
                        f"{self.settings.product} authentication failed: {detail}",
                        operation,
                        safe_details=safe_details,
                    )
            return self.error(
                ProviderErrorCode.MALFORMED_QUERY,
                f"{self.settings.product} rejected the query or request",
                operation,
                safe_details=safe_details,
            )
        message = f"{self.settings.product} provider returned HTTP {status_code}"
        if 300 <= status_code < 400:
            message += "; redirects are not followed, so set url to the address it is served at"
        return self.error(
            ProviderErrorCode.UNAVAILABLE, message, operation, safe_details=safe_details
        )

    # -- pagination (Django REST framework: results + next) ------------------------

    async def iter_pages(
        self, first_page: str, operation: str, *, page_limit: int
    ) -> AsyncIterator[builtins.list[dict[str, Any]]]:
        """Each page of records behind ``first_page``, following ``next`` links.

        ``page_limit`` raises rather than returning a short answer that looks complete.
        """
        product = self.settings.product
        next_url: str | None = first_page
        pages = 0
        async with self.client() as client:
            while next_url:
                pages += 1
                if pages > page_limit:
                    raise self.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        f"{product} pagination limit exceeded",
                        operation,
                        safe_details={"page": pages},
                    )
                page = await self.request_json(next_url, operation, client=client)
                raw_results = page.get("results")
                if not isinstance(raw_results, list):
                    raise self.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        f"{product} pagination response is malformed",
                        operation,
                        safe_details={"page": pages},
                    )
                records: builtins.list[dict[str, Any]] = []
                for index, item in enumerate(raw_results):
                    if not isinstance(item, dict):
                        raise self.error(
                            ProviderErrorCode.PAGINATION_FAILED,
                            f"{product} pagination result is not an object",
                            operation,
                            safe_details={"page": pages, "result_index": index},
                        )
                    records.append(cast(dict[str, Any], item))
                yield records
                next_raw = page.get("next")
                if next_raw is not None and not isinstance(next_raw, str):
                    raise self.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        f"{product} pagination next link is malformed",
                        operation,
                        safe_details={"page": pages},
                    )
                next_url = next_raw or None

    async def paginated(
        self, first_page: str, operation: str, *, page_limit: int, result_limit: int | None
    ) -> builtins.list[dict[str, Any]]:
        """Every record behind ``first_page``; ``result_limit`` truncates a preview.

        ``None`` means the caller needs the complete listing; such a read is still bounded
        by ``page_limit``, which raises.
        """
        items: builtins.list[dict[str, Any]] = []
        async for records in self.iter_pages(first_page, operation, page_limit=page_limit):
            items.extend(records)
            if result_limit is not None and len(items) >= result_limit:
                return items[:result_limit]
        return items
