# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Nautobot provider over a Nautobot with thousands of devices.

The contract module proves the provider right on a handful of records. This one fills
Nautobot with ``NAUTOBOT_LARGE_DEVICES`` devices (2,000 by default; CI uses 500 on a
pull request and 2,000 on ``main`` and nightly), each with an interface and a primary
address assigned to it, and checks what only volume shows: every page is read and
nothing is read twice (Nautobot pages by offset over random UUIDs, so this is where a
bad sort order shows), the platform's page limit stops a read instead of truncating
it, a delta read after a few edits returns those edits and not the whole family, and
streaming keeps memory to a page rather than the family.

Each test prints its timing, so a slow Nautobot release or a provider regression shows
in the CI log before it trips a budget.
"""

from __future__ import annotations

import os
import time
import tracemalloc
from collections.abc import Iterator
from typing import Any

import pytest

from hegemony_inventory_nautobot import NautobotInventoryProvider
from hegemony_inventory_sdk import InventoryProviderError, ProviderCallContext, ProviderErrorCode
from tests.contract.inventory_contract import platform_sync, read_family
from tests.integration import nautobot_seed
from tests.integration.conftest import nautobot_provider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (nautobot_seed.URL and nautobot_seed.TOKEN),
        reason="needs NAUTOBOT_URL and NAUTOBOT_TOKEN; see run_nautobot_integration.py",
    ),
]

PROVIDER_ID = "nautobot:large"
DEVICE = "nautobot.device"
DEVICES = int(os.environ.get("NAUTOBOT_LARGE_DEVICES", "2000"))
# Below this the paging checks stop meaning anything: the page-limit test needs more
# than two pages of 100, and the streaming test eight pages of 50.
MIN_DEVICES = 400
CHUNK = 250
# Generous: the budget is there to catch a read that went quadratic, not to benchmark.
SYNC_BUDGET_SECONDS = float(os.environ.get("NAUTOBOT_LARGE_BUDGET_SECONDS", "180"))


def _address(index: int) -> str:
    # 10.100.0.0/16 holds 65,534 hosts; index 0 maps to 10.100.0.1.
    return f"10.100.{(index + 1) // 256}.{(index + 1) % 256}"


@pytest.fixture(scope="module")
def bulk() -> Iterator[dict[str, list[str]]]:
    """``DEVICES`` devices at one location, created in bulk through the REST API."""
    if DEVICES < MIN_DEVICES:
        pytest.fail(
            f"NAUTOBOT_LARGE_DEVICES={DEVICES} is below {MIN_DEVICES}: too few pages for "
            "the paging and streaming checks",
            pytrace=False,
        )
    started = time.monotonic()
    made: dict[str, list[str]] = {"devices": [], "ips": []}
    with nautobot_seed.client() as api:
        active = nautobot_seed.find(api, "extras/statuses/", name="Active")["id"]
        namespace = nautobot_seed.find(api, "ipam/namespaces/", name="Global")["id"]
        location_type = nautobot_seed.create(
            api, "dcim/location-types/", {"name": "Bulk Site", "content_types": ["dcim.device"]}
        )
        location = nautobot_seed.create(
            api,
            "dcim/locations/",
            {"name": "Bulk DC", "location_type": location_type["id"], "status": active},
        )
        manufacturer = nautobot_seed.create(api, "dcim/manufacturers/", {"name": "Bulk"})
        device_type = nautobot_seed.create(
            api, "dcim/device-types/", {"manufacturer": manufacturer["id"], "model": "Leaf 48"}
        )
        role = nautobot_seed.create(
            api, "extras/roles/", {"name": "Leaf", "content_types": ["dcim.device"]}
        )
        prefix = nautobot_seed.create(
            api,
            "ipam/prefixes/",
            {"prefix": "10.100.0.0/16", "namespace": namespace, "status": active},
        )
        for start in range(0, DEVICES, CHUNK):
            indexes = range(start, min(start + CHUNK, DEVICES))
            devices = nautobot_seed.create(
                api,
                "dcim/devices/",
                [
                    {
                        "name": f"leaf-{i:05d}",
                        "device_type": device_type["id"],
                        "role": role["id"],
                        "location": location["id"],
                        "status": active,
                    }
                    for i in indexes
                ],
            )
            interfaces = nautobot_seed.create(
                api,
                "dcim/interfaces/",
                [
                    {"device": d["id"], "name": "mgmt0", "type": "1000base-t", "status": active}
                    for d in devices
                ],
            )
            ips = nautobot_seed.create(
                api,
                "ipam/ip-addresses/",
                [
                    {"address": f"{_address(i)}/32", "namespace": namespace, "status": active}
                    for i in indexes
                ],
            )
            nautobot_seed.create(
                api,
                "ipam/ip-address-to-interface/",
                [
                    {"ip_address": ip["id"], "interface": interface["id"]}
                    for ip, interface in zip(ips, interfaces, strict=True)
                ],
            )
            response = api.patch(
                "dcim/devices/",
                json=[
                    {"id": d["id"], "primary_ip4": ip["id"]}
                    for d, ip in zip(devices, ips, strict=True)
                ],
            )
            response.raise_for_status()
            made["devices"].extend(d["id"] for d in devices)
            made["ips"].extend(ip["id"] for ip in ips)
        made["location"] = [location["id"]]
    print(f"\nseeded {DEVICES} devices in {time.monotonic() - started:.1f}s")
    yield made
    with nautobot_seed.client() as api:
        nautobot_seed.delete_all(api, "dcim/devices/", made["devices"])
        nautobot_seed.delete_all(api, "ipam/ip-addresses/", made["ips"])
        nautobot_seed.delete_all(api, "ipam/prefixes/", [prefix["id"]])
        nautobot_seed.delete_all(api, "dcim/device-types/", [device_type["id"]])
        nautobot_seed.delete_all(api, "dcim/manufacturers/", [manufacturer["id"]])
        nautobot_seed.delete_all(api, "extras/roles/", [role["id"]])
        nautobot_seed.delete_all(api, "dcim/locations/", [location["id"]])
        nautobot_seed.delete_all(api, "dcim/location-types/", [location_type["id"]])


def _provider(*, max_provider_pages: int = 100, **config: Any) -> NautobotInventoryProvider:
    """The provider under test, allowed the slowest page a CI runner serves.

    Nautobot renders a page of 1,000 devices at depth 1 in several seconds, more than
    the default 10 s timeout on a busy runner; these tests are about paging, not speed.
    """
    config.setdefault("timeout_seconds", 120)
    return nautobot_provider(PROVIDER_ID, max_provider_pages=max_provider_pages, **config)


def _ctx(operation: str, **extra) -> ProviderCallContext:
    return ProviderCallContext(provider_id=PROVIDER_ID, operation=operation, **extra)


@pytest.mark.parametrize("page_size", [100, 1000])
async def test_every_device_is_read_once(bulk, page_size):
    provider = _provider(page_size=page_size)
    started = time.monotonic()
    devices = await read_family(provider, DEVICE)
    elapsed = time.monotonic() - started
    print(f"\nread {len(devices)} devices at page_size={page_size} in {elapsed:.1f}s")

    ids = {d.external_id for d in devices}
    assert set(bulk["devices"]) <= ids
    assert len(ids) == len(devices)
    assert elapsed < SYNC_BUDGET_SECONDS


async def test_every_address_links_to_its_interface(bulk):
    """The address-to-interface edges hold at volume, one per address."""
    addresses = await read_family(_provider(page_size=1000), "nautobot.ip_address")
    edges = {
        obj.external_id: [edge for edge in obj.relationships if edge.rel == "interface"]
        for obj in addresses
    }
    for pk in bulk["ips"]:
        assert len(edges[pk]) == 1, pk


async def test_a_full_sync_projects_every_device(bulk):
    started = time.monotonic()
    synced = await platform_sync(lambda: _provider(page_size=1000))
    elapsed = time.monotonic() - started
    print(f"\nfull sync: {len(synced.devices)} devices in {elapsed:.1f}s")

    projected = {d.external_id: d for d in synced.devices}
    for pk in bulk["devices"]:
        assert pk in projected
    assert projected[bulk["devices"][0]].mgmt_host == _address(0)
    assert projected[bulk["devices"][-1]].mgmt_host == _address(DEVICES - 1)
    bulk_ids = set(bulk["devices"])
    bulk_sites = {
        d.site.external_id if d.site else None for d in synced.devices if d.external_id in bulk_ids
    }
    assert bulk_sites == set(bulk["location"])
    assert elapsed < SYNC_BUDGET_SECONDS


async def test_the_page_limit_stops_the_read_instead_of_truncating_it(bulk):
    """Fewer pages allowed than the family needs: an error, never a partial family."""
    provider = _provider(page_size=100, max_provider_pages=2)
    with pytest.raises(InventoryProviderError) as raised:
        await read_family(provider, DEVICE)
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_delta_read_returns_the_edits_not_the_family(bulk):
    # No grace window: the bulk devices are seconds old, and the default window
    # (300 s) re-reads that tail on purpose, which would return the whole family.
    provider = _provider(page_size=1000, delta_grace_seconds=0)
    before = await read_family(provider, DEVICE)
    marker = max(str(d.source_version["marker"]) for d in before)

    edited = bulk["devices"][:5]
    time.sleep(0.01)
    with nautobot_seed.client() as api:
        response = api.patch(
            "dcim/devices/", json=[{"id": pk, "comments": "edited"} for pk in edited]
        )
        response.raise_for_status()

    started = time.monotonic()
    delta = await read_family(
        _provider(page_size=1000, delta_grace_seconds=0),
        DEVICE,
        since=marker,
    )
    elapsed = time.monotonic() - started
    print(f"\ndelta read: {len(delta)} of {len(before)} devices in {elapsed:.2f}s")

    got = {d.external_id for d in delta}
    assert set(edited) <= got
    assert len(delta) < len(before) // 10, "a delta read returned most of the family"


async def _streaming_peak(page_size: int, max_pages: int | None = None) -> tuple[int, int, int]:
    """Peak traced memory while streaming ``max_pages`` pages (all when ``None``)."""
    tracemalloc.start()
    try:
        pages = largest_page = 0
        async for page in _provider(page_size=page_size).iter_object_pages(
            DEVICE, context=_ctx(f"auto_sync_objects:{DEVICE}")
        ):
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
    """Streaming memory stops growing after the first pages; buffering grows with the family.

    The peak after two pages already holds the fixed costs (client setup, one page being
    parsed while the last is handed over), so streaming the rest must add little to it.
    """
    page_size = 50
    two_pages_peak, _, _ = await _streaming_peak(page_size, max_pages=2)
    streaming_peak, pages, largest_page = await _streaming_peak(page_size)

    tracemalloc.start()
    try:
        everything = await read_family(_provider(page_size=page_size), DEVICE)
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
