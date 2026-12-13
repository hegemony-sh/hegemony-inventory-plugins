#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A NetBox provider reads object listings from a NetBox that answers with fuzzed pages.

Seeds are lines. The first names an object type of the shipped catalogue, optionally
followed by a space and the delta marker of a previous sync. Each further line is one
HTTP response, served to successive requests: ``<status>[gz] <body>``, or just a body
for a 200. ``$TOKEN`` in a body stands for the API token, as a server or a proxy in
front of it might echo it. Requests past the last line get an empty final page.

Everything a NetBox answers is untrusted here: the pages and their ``next`` links, the
records and the delta markers they carry, and the refusal bodies. The oracle: the token
only ever goes to the configured origin, never to a withheld credential plugin, and
never into an error message; a read either returns one descriptor per record served
or raises the provider's documented error; links back to NetBox stay on the public
origin; and every request is bounded.
"""

import asyncio
import gzip
import json
import sys
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlparse

import atheris
import httpx

with atheris.instrument_imports(include=["hegemony_inventory_netbox", "hegemony_inventory_sdk"]):
    from hegemony_inventory_netbox import _http as netbox_http, provider as netbox_provider
    from hegemony_inventory_netbox.object_types import ALL_OBJECT_TYPE_IDS
    from hegemony_inventory_netbox.overlay import SKIP_PLUGINS
    from hegemony_inventory_sdk import (
        InventoryLimits,
        InventoryProviderError,
        ObjectDescriptor,
        ProviderCallContext,
    )

# A NetBox v1 token: 40 lowercase hex digits, as NetBox generates them.
TOKEN = "f00dfacecafebeef0123456789abcdef01234567"  # gitleaks:allow (made-up)
TOKEN_FORMS = (TOKEN, "Bearer " + TOKEN, "Token " + TOKEN)
API_ORIGIN = ("https", "netbox.example")
PUBLIC_NETLOC, PUBLIC_PATH = "ui.example", "/nb/"
MAX_PAGES = 6
# Each page may be retried four times, under each of the two auth schemes.
MAX_REQUESTS = MAX_PAGES * 4 * 2
OBJECT_TYPES = sorted(ALL_OBJECT_TYPE_IDS)
EMPTY_PAGE = b'{"results": [], "next": null}'


class _Services:
    """The platform as the provider sees it, with a fixed token and no lookups."""

    limits = InventoryLimits(
        max_provider_pages=MAX_PAGES, max_run_targets=50, max_preview_devices=50
    )
    git = None

    async def resolve_secret_ref(self, ref: Any, *, operation: str) -> str | None:
        return TOKEN

    async def validate_url(self, url: str, *, operation: str) -> str:
        return urlparse(url).hostname or ""

    def validate_access_config(self, access_config: Any, *, operation: str, **_: Any) -> dict:
        return dict(access_config or {})


class _NetBox:
    """Serves the fuzzed responses in order and checks every request it receives."""

    def __init__(self, responses: list[tuple[int, bool, bytes]]) -> None:
        self.responses = responses
        self.requests = 0
        self.served_records = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        assert self.requests <= MAX_REQUESTS, "unbounded requests"
        url = request.url
        # The token goes with every request, so every request must stay on the origin.
        assert (url.scheme, url.host, url.port) in {(*API_ORIGIN, None), (*API_ORIGIN, 443)}, url
        assert request.headers.get("authorization", "").endswith(TOKEN)
        path = unquote(urlparse(str(url)).path).lower()
        assert not any(f"/api/plugins/{plugin}/" in path for plugin in SKIP_PLUGINS), url
        if self.requests > len(self.responses):
            return httpx.Response(200, stream=httpx.ByteStream(EMPTY_PAGE))
        status, compressed, body = self.responses[self.requests - 1]
        if status < 400:
            try:
                page = json.loads(body)
            except (ValueError, RecursionError):
                page = None
            if isinstance(page, dict) and isinstance(page.get("results"), list):
                self.served_records += len(page["results"])
        # A stream rather than content, so the provider reads it as it would a socket.
        if compressed:
            stream = httpx.ByteStream(gzip.compress(body))
            return httpx.Response(status, stream=stream, headers={"content-encoding": "gzip"})
        return httpx.Response(status, stream=httpx.ByteStream(body))


_server = _NetBox([])
_real_async_client = httpx.AsyncClient


def _client(**kwargs: Any) -> httpx.AsyncClient:
    return _real_async_client(transport=httpx.MockTransport(_server), trust_env=False, **kwargs)


async def _no_sleep(_seconds: float) -> None:
    return None


# The provider makes its own clients and backs off between retries; serve and skip both.
# Only the backoff is skipped: each attempt's deadline is asyncio's own.
netbox_http.httpx.AsyncClient = _client
netbox_http.asyncio = SimpleNamespace(
    sleep=_no_sleep, timeout_at=asyncio.timeout_at, get_running_loop=asyncio.get_running_loop
)


def _parse(data: bytes) -> tuple[str, str | None, list[tuple[int, bool, bytes]]]:
    lines = data[:16384].decode("utf-8", errors="replace").split("\n")
    header, _, since = lines[0].partition(" ")
    if header not in ALL_OBJECT_TYPE_IDS:
        header = OBJECT_TYPES[sum(header.encode()) % len(OBJECT_TYPES)]
    responses = []
    for line in lines[1:]:
        head, _, body = line.partition(" ")
        compressed = head.endswith("gz")
        code = head.removesuffix("gz")
        if len(code) == 3 and code.isascii() and code.isdigit() and 200 <= int(code) <= 599:
            status = int(code)
        else:
            status, compressed, body = 200, False, line
        responses.append((status, compressed, body.replace("$TOKEN", TOKEN).encode()))
    return header, since or None, responses


def _check_error(exc: InventoryProviderError) -> None:
    envelope = exc.envelope
    detail = envelope.safe_details.get("source_detail")
    shown = repr(envelope.to_dict())
    assert not any(form in shown for form in TOKEN_FORMS), "token in a provider error"
    assert len(envelope.message) <= 1024
    if detail is not None:
        assert isinstance(detail, str) and 0 < len(detail) <= 300
        assert detail.isprintable(), "NetBox's reason is shown as one printable line"


def _check_descriptor(descriptor: ObjectDescriptor, object_type: str) -> None:
    assert descriptor.provider_id == "netbox:fuzz" and descriptor.object_type == object_type
    for text in (descriptor.external_id, descriptor.display_name):
        assert text is None or (text and text == text.strip())
    for relationship in descriptor.relationships:
        target = relationship.target_external_id
        assert target and target == target.strip()
    # A name NetBox could not have named anything gives way to a display that it could.
    shown = descriptor.display_name
    if len(descriptor.name) > 255 or len(descriptor.name.splitlines()) > 1:
        assert not shown or len(shown) > 255 or len(shown.splitlines()) > 1
    marker = descriptor.source_version.get("marker")
    assert marker is None or (isinstance(marker, str) and marker)
    link = descriptor.descriptive.get("provider_url")
    if link is not None:
        parsed = urlparse(link)
        assert (parsed.scheme, parsed.netloc) == ("https", PUBLIC_NETLOC), link
        assert parsed.path.startswith(PUBLIC_PATH), link


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    global _server
    object_type, since, responses = _parse(data)
    _server = _NetBox(responses)
    provider = netbox_provider.NetBoxInventoryProvider(
        provider_id="netbox:fuzz",
        config={
            "url": "https://netbox.example/netbox/",
            "public_url": f"https://{PUBLIC_NETLOC}{PUBLIC_PATH}",
            "token_ref": "{{ secret('vault://inventory/netbox/token') }}",
        },
        services=_Services(),
    )
    context = ProviderCallContext(
        provider_id="netbox:fuzz", operation="read_objects", query_hash="fuzz", since=since
    )
    try:
        descriptors = asyncio.run(provider.list_objects(object_type, context=context))
    except InventoryProviderError as exc:
        _check_error(exc)
        return
    assert len(descriptors) == _server.served_records
    for descriptor in descriptors:
        _check_descriptor(descriptor, object_type)


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
