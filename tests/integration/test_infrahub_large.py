# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Infrahub provider over an Infrahub with thousands of devices.

The contract module proves the provider right on a handful of objects. This one fills
Infrahub with ``INFRAHUB_LARGE_DEVICES`` devices (2,000 by default; CI uses 500 on a
pull request and 2,000 on ``main`` and nightly), each reached at its ``management_ip``
attribute, created in bulk through GraphQL (one request of aliased mutations per 100
devices). It checks what only volume shows: every page is read and nothing is read
twice, the platform's page limit stops a read instead of truncating it, a delta read
after a few edits returns those edits and not the whole family, objects deleted in the
middle of a read hide no other object, and streaming keeps memory to a page rather than
the family.

Each test prints its timing, so a slow Infrahub release or a provider regression shows
in the CI log before it trips a budget.
"""

from __future__ import annotations

import os
import time
import tracemalloc
from collections.abc import Iterator

import pytest

from hegemony_inventory_sdk import (
    DiscoveryResult,
    InventoryProviderError,
    ProviderCallContext,
    ProviderErrorCode,
)
from tests.contract.inventory_contract import family_context, platform_sync, read_family
from tests.integration import infrahub_seed
from tests.integration.conftest import infrahub_provider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (infrahub_seed.URL and infrahub_seed.TOKEN),
        reason="needs INFRAHUB_URL and INFRAHUB_TOKEN; see run_infrahub_integration.py",
    ),
]

PROVIDER_ID = "infrahub:large"
FAMILY = "infrahub.infra.device"
DEVICES = int(os.environ.get("INFRAHUB_LARGE_DEVICES", "2000"))
# Below this the paging checks stop meaning anything: the page-limit test needs more
# than two pages of 100, and the streaming test eight pages of 50.
MIN_DEVICES = 400
CHUNK = 100
# Generous: the budget is there to catch a read that went quadratic, not to benchmark.
SYNC_BUDGET_SECONDS = float(os.environ.get("INFRAHUB_LARGE_BUDGET_SECONDS", "300"))
#: Devices are reached at an attribute: one address object each would take minutes.
DEVICE_BINDING = {"management_address": "management_ip"}


def _budget(page_size: int) -> int:
    """A page budget for reading the whole family, whatever ``INFRAHUB_LARGE_DEVICES`` is.

    The slack covers the pages a read steps back.
    """
    return DEVICES // page_size + 10


def _address(index: int) -> str:
    # 10.100.0.0/16 holds 65,534 hosts; index 0 maps to 10.100.0.1.
    return f"10.100.{(index + 1) // 256}.{(index + 1) % 256}"


def _provider(**config):
    return infrahub_provider(PROVIDER_ID, device=DEVICE_BINDING, **config)


@pytest.fixture(scope="module")
def bulk() -> Iterator[list[str]]:
    """``DEVICES`` devices at one site, each reached at its own address."""
    if DEVICES < MIN_DEVICES:
        pytest.fail(
            f"INFRAHUB_LARGE_DEVICES={DEVICES} is below {MIN_DEVICES}: too few pages for "
            "the paging and streaming checks",
            pytrace=False,
        )
    started = time.monotonic()
    devices: list[str] = []
    made: dict[str, str] = {}
    try:
        with infrahub_seed.client() as api:
            infrahub_seed.load_schema(api)
            made["country"] = infrahub_seed.create(api, "LocationCountry", {"name": "Bulkland"})
            made["site"] = infrahub_seed.create(
                api,
                "LocationSite",
                {"name": "Bulk DC", "parent": infrahub_seed.Ref(made["country"])},
            )
            for start in range(0, DEVICES, CHUNK):
                devices.extend(
                    infrahub_seed.create_many(
                        api,
                        "InfraDevice",
                        [
                            {
                                "name": f"leaf-{i:05d}",
                                "status": "active",
                                "management_ip": _address(i),
                                "site": infrahub_seed.Ref(made["site"]),
                            }
                            for i in range(start, min(start + CHUNK, DEVICES))
                        ],
                    )
                )
        print(f"\nseeded {DEVICES} devices in {time.monotonic() - started:.1f}s")
        yield devices
    finally:
        with infrahub_seed.client() as api:
            infrahub_seed.delete(api, "InfraDevice", devices)
            infrahub_seed.delete(api, "LocationSite", [made.get("site", "")])
            infrahub_seed.delete(api, "LocationCountry", [made.get("country", "")])


def _ctx(operation: str, **extra) -> ProviderCallContext:
    return ProviderCallContext(provider_id=PROVIDER_ID, operation=operation, **extra)


@pytest.mark.parametrize("page_size", [100, 1000])
async def test_every_device_is_read_once(bulk, page_size):
    provider = _provider(page_size=page_size, max_provider_pages=_budget(page_size))
    started = time.monotonic()
    devices = await read_family(provider, FAMILY)
    elapsed = time.monotonic() - started
    print(f"\nread {len(devices)} devices at page_size={page_size} in {elapsed:.1f}s")

    ids = {d.external_id for d in devices}
    assert set(bulk) <= ids
    assert len(ids) == len(devices)
    assert elapsed < SYNC_BUDGET_SECONDS


async def test_a_full_sync_projects_every_device(bulk):
    started = time.monotonic()
    synced = await platform_sync(lambda: _provider(page_size=1000, max_provider_pages=1000))
    elapsed = time.monotonic() - started
    print(f"\nfull sync: {len(synced.devices)} devices in {elapsed:.1f}s")

    projected = {d.external_id: d for d in synced.devices}
    for pk in bulk:
        assert pk in projected
    assert projected[bulk[0]].mgmt_host == _address(0)
    assert projected[bulk[-1]].mgmt_host == _address(DEVICES - 1)
    sites = {
        d.site.external_id if d.site else None for d in synced.devices if d.external_id in bulk
    }
    assert len(sites) == 1 and None not in sites
    assert elapsed < SYNC_BUDGET_SECONDS


async def test_the_page_limit_stops_the_read_instead_of_truncating_it(bulk):
    """Fewer pages allowed than the family needs: an error, never a partial family."""
    provider = _provider(page_size=100, max_provider_pages=2)
    with pytest.raises(InventoryProviderError) as raised:
        await read_family(provider, FAMILY)
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_delta_read_returns_the_edits_not_the_family(bulk):
    """A first round of edits sets the marker, as a sync after them would; a second
    round comes after it. The delta read returns both rounds (the first is within the
    read's look-back: no marker is later than a second before the read began) and none
    of the untouched devices."""

    def edit(ids: list[str], description: str) -> None:
        with infrahub_seed.client() as api:
            infrahub_seed.update_many(
                api, "InfraDevice", [(ident, {"description": description}) for ident in ids]
            )

    edit(bulk[:5], "first")
    before = await read_family(_provider(page_size=1000, max_provider_pages=_budget(1000)), FAMILY)
    marker = max(str(d.source_version["marker"]) for d in before)
    edit(bulk[5:10], "second")

    started = time.monotonic()
    delta = await read_family(
        _provider(page_size=1000, delta_grace_seconds=0), FAMILY, since=marker
    )
    elapsed = time.monotonic() - started
    print(f"\ndelta read: {len(delta)} of {len(before)} devices in {elapsed:.2f}s")

    got = {d.external_id for d in delta}
    assert set(bulk[5:10]) <= got
    assert len(delta) < len(before) // 10, "a delta read returned most of the family"


async def _streaming_peak(
    page_size: int, discovery: DiscoveryResult, max_pages: int | None = None
) -> tuple[int, int, int]:
    """Peak traced memory while streaming ``max_pages`` pages (all when ``None``).

    The family's stored discovery is passed, as the platform passes it: without it the
    provider reads the branch's whole schema first, and that one answer outweighs the
    pages being measured.
    """
    provider = _provider(page_size=page_size, max_provider_pages=_budget(page_size))
    ctx = family_context(provider, f"sync:{FAMILY}", FAMILY, discovery)
    tracemalloc.start()
    try:
        pages = largest_page = 0
        async for page in provider.iter_object_pages(FAMILY, context=ctx):
            pages += 1
            largest_page = max(largest_page, len(page))
            del page
            if max_pages is not None and pages >= max_pages:
                break
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak, pages, largest_page


async def test_streaming_holds_a_page_not_the_family(bulk):
    """Streaming memory stops growing after the first pages; buffering grows with them."""
    page_size = 50
    discovery = await _provider().discover(context=_ctx("discover"))
    two_pages_peak, _, _ = await _streaming_peak(page_size, discovery, max_pages=2)
    streaming_peak, pages, largest_page = await _streaming_peak(page_size, discovery)

    provider = _provider(page_size=page_size, max_provider_pages=_budget(page_size))
    tracemalloc.start()
    try:
        everything = await read_family(provider, FAMILY, discovery=discovery)
        _, buffered_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    print(
        f"\ntwo pages peak {two_pages_peak / 1e6:.1f} MB, streaming peak "
        f"{streaming_peak / 1e6:.1f} MB over {pages} pages, buffered peak "
        f"{buffered_peak / 1e6:.1f} MB for {len(everything)} devices"
    )

    assert largest_page <= page_size
    assert pages >= 8, "seed too small to tell streaming from buffering"
    assert streaming_peak < two_pages_peak * 1.5
    assert buffered_peak > streaming_peak * 1.5


async def test_objects_deleted_during_a_read_hide_no_other_object(bulk):
    """After the first page, 50 devices on it and the next are deleted.

    The provider reads in id order, so every later device moves 50 places up. Paged by
    plain offsets, the 50 that move across the page boundary would not be read; the
    provider must read them all. Runs last: it deletes devices the other tests read.
    """
    gone = sorted(bulk)[20:70]
    provider = _provider(page_size=100, max_provider_pages=_budget(100))
    read: list[str] = []
    pages = provider.iter_object_pages(FAMILY, context=_ctx(f"sync:{FAMILY}"))
    async for page in pages:
        if not read:
            with infrahub_seed.client() as api:
                infrahub_seed.delete(api, "InfraDevice", gone)
        read.extend(d.external_id or "" for d in page)
    assert len(read) == len(set(read))
    missing = set(bulk) - set(gone) - set(read)
    assert not missing, f"{len(missing)} devices were not read"
