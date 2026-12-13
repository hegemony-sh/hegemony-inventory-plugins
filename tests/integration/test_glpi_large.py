# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The GLPI provider over a GLPI with thousands of network devices.

The contract module proves the provider right on a handful of records. This one fills
GLPI with ``GLPI_LARGE_DEVICES`` network devices (2,000 by default; CI uses 500 on a
pull request and 2,000 on ``main`` and nightly), each with a port holding its management
address, created in bulk through the REST API (one request per 250 devices, and one for
their ports). It checks what only volume shows: every page is read and nothing is read
twice, the platform's page limit stops a read instead of truncating it, a delta read
after a few edits returns those edits and not the whole family, rows deleted in the
middle of a read hide no other row, and streaming keeps memory to a page rather than
the family.

Each test prints its timing, so a slow GLPI release or a provider regression shows in
the CI log before it trips a budget.
"""

from __future__ import annotations

import os
import time
import tracemalloc
from collections.abc import Iterator

import pytest

from hegemony_inventory_sdk import InventoryProviderError, ProviderCallContext, ProviderErrorCode
from tests.contract.inventory_contract import platform_sync, read_family
from tests.integration import glpi_seed
from tests.integration.conftest import glpi_provider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (glpi_seed.URL and glpi_seed.USER_TOKEN and glpi_seed.APP_TOKEN),
        reason="needs GLPI_URL, GLPI_USER_TOKEN and GLPI_APP_TOKEN; see run_glpi_integration.py",
    ),
]

PROVIDER_ID = "glpi:large"
FAMILY = "glpi.network_equipment"
DEVICES = int(os.environ.get("GLPI_LARGE_DEVICES", "2000"))
# Below this the paging checks stop meaning anything: the page-limit test needs more
# than two pages of 100, and the streaming test eight pages of 50.
MIN_DEVICES = 400
CHUNK = 250
# Generous: GLPI reads each device's ports with it, a few queries a device. The budget
# is there to catch a read that went quadratic, not to benchmark.
SYNC_BUDGET_SECONDS = float(os.environ.get("GLPI_LARGE_BUDGET_SECONDS", "300"))
#: The bulk devices are stamped this old, so a delta read can tell an edit from them.
OLD = "2025-01-01 00:00:00"


def _budget(page_size: int) -> int:
    """A page budget for reading the whole family, whatever ``GLPI_LARGE_DEVICES`` is.

    The default of 100 pages stops a read of more than 5,000 devices at 50 a page. The
    slack covers the seeded rows and the pages a read steps back.
    """
    return DEVICES // page_size + 10


def _address(index: int) -> str:
    # 10.100.0.0/16 holds 65,534 hosts; index 0 maps to 10.100.0.1.
    return f"10.100.{(index + 1) // 256}.{(index + 1) % 256}"


def _bulk(api, itemtype: str, payloads: list[dict]) -> list[str]:
    """Create many items in one request; GLPI answers with one entry per item.

    A partial success (207) wraps the entries in an error envelope and names a failed
    item with ``id: false``. The items that were made are purged before failing, so
    nothing is left behind for the teardown to miss.
    """
    response = api.post(itemtype, json={"input": payloads})
    if response.status_code >= 400:
        raise AssertionError(f"POST {itemtype}: {response.status_code} {response.text[:2000]}")
    made = glpi_seed.bulk_entries(response.json())
    ids = [
        str(entry["id"])
        for entry in made
        if isinstance(entry, dict)
        and isinstance(entry.get("id"), int)
        and not isinstance(entry["id"], bool)
        and entry["id"] > 0
    ]
    if len(made) != len(payloads) or len(ids) != len(payloads):
        _purge_all(api, itemtype, ids)
        failed = [entry for entry in made if not (isinstance(entry, dict) and entry.get("id"))]
        raise AssertionError(
            f"POST {itemtype}: {len(ids)} of {len(payloads)} made ({response.status_code}); "
            f"failed: {failed[:3]}"
        )
    return ids


def _purge_all(api, itemtype: str, ids: list[str]) -> None:
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        response = api.request(
            "DELETE",
            itemtype,
            json={"input": [{"id": int(i)} for i in chunk], "force_purge": True},
        )
        if response.status_code >= 400 and response.status_code != 404:
            raise AssertionError(f"DELETE {itemtype}: {response.status_code}")


@pytest.fixture(scope="module")
def bulk() -> Iterator[list[str]]:
    """``DEVICES`` network devices in one location, each reached at its own address."""
    if DEVICES < MIN_DEVICES:
        pytest.fail(
            f"GLPI_LARGE_DEVICES={DEVICES} is below {MIN_DEVICES}: too few pages for the "
            "paging and streaming checks",
            pytrace=False,
        )
    started = time.monotonic()
    devices: list[str] = []
    made: dict[str, str] = {}
    try:
        with glpi_seed.client() as api:
            made["location"] = glpi_seed.create(api, "Location", {"name": "Bulk DC"})
            made["manufacturer"] = glpi_seed.create(api, "Manufacturer", {"name": "Bulk"})
            made["model"] = glpi_seed.create(api, "NetworkEquipmentModel", {"name": "Leaf 48"})
            for start in range(0, DEVICES, CHUNK):
                indexes = range(start, min(start + CHUNK, DEVICES))
                chunk = _bulk(
                    api,
                    "NetworkEquipment",
                    [
                        {
                            "name": f"leaf-{i:05d}",
                            "locations_id": int(made["location"]),
                            "manufacturers_id": int(made["manufacturer"]),
                            "networkequipmentmodels_id": int(made["model"]),
                            # GLPI takes a date_mod on add: the devices are old news.
                            "date_mod": OLD,
                        }
                        for i in indexes
                    ],
                )
                devices.extend(chunk)
                _bulk(
                    api,
                    "NetworkPort",
                    [
                        {
                            "itemtype": "NetworkEquipment",
                            "items_id": int(device),
                            "instantiation_type": "NetworkPortEthernet",
                            "name": "mgmt0",
                            "logical_number": 0,
                            "NetworkName_name": f"leaf-{i:05d}",
                            "NetworkName__ipaddresses": {"-1": _address(i)},
                            "_create_children": 1,
                        }
                        for i, device in zip(indexes, chunk, strict=True)
                    ],
                )
        print(f"\nseeded {DEVICES} devices in {time.monotonic() - started:.1f}s")
        yield devices
    finally:
        with glpi_seed.client() as api:
            _purge_all(api, "NetworkEquipment", devices)
            glpi_seed.purge(api, "NetworkEquipmentModel", [made.get("model", "")])
            glpi_seed.purge(api, "Manufacturer", [made.get("manufacturer", "")])
            glpi_seed.purge(api, "Location", [made.get("location", "")])


def _ctx(operation: str, **extra) -> ProviderCallContext:
    return ProviderCallContext(provider_id=PROVIDER_ID, operation=operation, **extra)


@pytest.mark.parametrize("page_size", [100, 1000])
async def test_every_device_is_read_once(bulk, page_size):
    provider = glpi_provider(
        PROVIDER_ID, page_size=page_size, max_provider_pages=_budget(page_size)
    )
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
    synced = await platform_sync(
        lambda: glpi_provider(PROVIDER_ID, page_size=1000, max_provider_pages=1000)
    )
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
    provider = glpi_provider(PROVIDER_ID, page_size=100, max_provider_pages=2)
    with pytest.raises(InventoryProviderError) as raised:
        await read_family(provider, FAMILY)
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_delta_read_returns_the_edits_not_the_family(bulk):
    """The bulk devices are stamped a year back; a delta read leaves them out.

    A first round of edits sets the marker, as a sync after them would; a second round
    comes after it. The delta read returns both rounds (the first is within the
    read's look-back) and none of the untouched devices.
    """

    def edit(ids: list[str], comment: str) -> None:
        with glpi_seed.client() as api:
            response = api.put(
                "NetworkEquipment",
                json={"input": [{"id": int(i), "comment": comment} for i in ids]},
            )
            response.raise_for_status()

    edit(bulk[:5], "first")
    before = await read_family(
        glpi_provider(PROVIDER_ID, page_size=1000, max_provider_pages=_budget(1000)), FAMILY
    )
    marker = max(str(d.source_version["marker"]) for d in before)
    edit(bulk[5:10], "second")

    started = time.monotonic()
    delta = await read_family(
        glpi_provider(PROVIDER_ID, page_size=1000, delta_grace_seconds=0), FAMILY, since=marker
    )
    elapsed = time.monotonic() - started
    print(f"\ndelta read: {len(delta)} of {len(before)} devices in {elapsed:.2f}s")

    got = {d.external_id for d in delta}
    assert set(bulk[5:10]) <= got
    assert len(delta) < len(before) // 10, "a delta read returned most of the family"


async def _streaming_peak(page_size: int, max_pages: int | None = None) -> tuple[int, int, int]:
    """Peak traced memory while streaming ``max_pages`` pages (all when ``None``)."""
    tracemalloc.start()
    try:
        pages = largest_page = 0
        provider = glpi_provider(
            PROVIDER_ID, page_size=page_size, max_provider_pages=_budget(page_size)
        )
        async for page in provider.iter_object_pages(FAMILY, context=_ctx(f"sync:{FAMILY}")):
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
    two_pages_peak, _, _ = await _streaming_peak(page_size, max_pages=2)
    streaming_peak, pages, largest_page = await _streaming_peak(page_size)

    tracemalloc.start()
    try:
        everything = await read_family(
            glpi_provider(PROVIDER_ID, page_size=page_size, max_provider_pages=_budget(page_size)),
            FAMILY,
        )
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


async def test_rows_deleted_during_a_read_hide_no_other_row(bulk):
    """After the first page, 50 devices on it and the next are purged.

    Every later device moves 50 places up. Paged by plain offsets, the 50 that move
    across the page boundary would not be read; the provider must read them all. Runs
    last: it purges devices the other tests read.
    """
    gone = bulk[20:70]
    provider = glpi_provider(PROVIDER_ID, page_size=100, max_provider_pages=_budget(100))
    read: list[str] = []
    pages = provider.iter_object_pages(FAMILY, context=_ctx(f"sync:{FAMILY}"))
    async for page in pages:
        if not read:
            with glpi_seed.client() as api:
                _purge_all(api, "NetworkEquipment", gone)
        read.extend(d.external_id or "" for d in page)
    assert len(read) == len(set(read))
    missing = set(bulk) - set(gone) - set(read)
    assert not missing, f"{len(missing)} devices were not read"
