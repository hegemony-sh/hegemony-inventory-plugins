# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Jira Assets provider through the shared contract, against a real Jira site.

The data was put there once by ``tests/integration/jira_seed.py`` and stays; this module
only looks it up and reads it, so a run never writes to the site. An Assets change that
breaks what the provider reads fails here, not in an operator's sync.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from hegemony_inventory_jira import JiraInventoryProvider
from hegemony_inventory_sdk import InventoryLimits, InventoryProviderError, ProviderErrorCode
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
    context,
    platform_discover,
)
from tests.integration import jira_seed
from tests.inventory_fakes import FakePlatformServices

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (jira_seed.URL and jira_seed.EMAIL and jira_seed.TOKEN),
        reason="needs JIRA_URL, JIRA_EMAIL and JIRA_API_TOKEN; see tests/integration/jira_seed.py",
    ),
]

PROVIDER_ID = "jira:contract"
TOKEN_REF = "{{ secret('vault://inventory/jira/api-token') }}"
# A token Atlassian never issued, shaped like a real one.
WRONG_TOKEN = "ATATT3x" + "0" * 50
SCHEMA = jira_seed.SCHEMA_KEY.lower()
DEVICES = f"jira.{SCHEMA}.network_device"
LOCATIONS = f"jira.{SCHEMA}.location"
FACILITIES = f"jira.{SCHEMA}.facility"
CAGES = f"jira.{SCHEMA}.cage"
PATCH_PANELS = f"jira.{SCHEMA}.patch_panel"


def jira_provider(provider_id: str, *, token: str | None = None, **config) -> JiraInventoryProvider:
    return JiraInventoryProvider(
        provider_id=provider_id,
        config={
            "url": jira_seed.URL,
            "username": jira_seed.EMAIL,
            "api_token_ref": TOKEN_REF,
            "schemas": [jira_seed.SCHEMA_KEY],
            **({"workspace_id": jira_seed.WORKSPACE_ID} if jira_seed.WORKSPACE_ID else {}),
            **config,
        },
        services=FakePlatformServices(
            token=jira_seed.TOKEN if token is None else token,
            provider_id=provider_id,
            provider_type="jira",
            limits=InventoryLimits(
                max_provider_pages=100, max_run_targets=100_000, max_preview_devices=500
            ),
        ),
    )


@pytest.fixture(scope="module")
def seeded() -> jira_seed.Seeded:
    return jira_seed.load()


def expected_inventory(seeded: jira_seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    Devices are keyed by their Assets id and reached at their IPv4 address, else their
    IPv6 one; a device with neither is not projected. Every location is a site, keyed by
    the family id and its Assets id.
    """
    loc = seeded.locations
    prefix = f"{LOCATIONS}:"
    return ExpectedInventory(
        devices={
            seeded.devices[d.name]: ExpectedDevice(
                d.name, str(d.ipv4 or d.ipv6), prefix + loc[d.site]
            )
            for d in jira_seed.DEVICES
            if d.ipv4 or d.ipv6
        },
        sites={
            prefix + loc[code]: ExpectedSite(name, prefix + loc[parent] if parent else None)
            for code, name, parent, _ in jira_seed.LOCATIONS
        },
        objects={
            f"jira.{SCHEMA}.vlan": frozenset(seeded.vlans.values()),
            f"jira.{SCHEMA}.ip_network": frozenset(seeded.networks.values()),
            f"jira.{SCHEMA}.manufacturer": frozenset(seeded.manufacturers.values()),
            f"jira.{SCHEMA}.device_model": frozenset(seeded.models.values()),
            # A parent type's family holds its own objects only, not its child type's.
            FACILITIES: frozenset({seeded.facilities[jira_seed.FACILITY]}),
            CAGES: frozenset({seeded.facilities[jira_seed.CAGE]}),
            PATCH_PANELS: frozenset(seeded.patch_panels.values()),
        },
    )


class TestJiraProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        # No grace window: the seed's objects were saved seconds apart, so the default
        # 300 s would put most of them inside a delta read and hide a wrong boundary.
        return lambda: jira_provider(PROVIDER_ID, delta_grace_seconds=0)

    @pytest.fixture
    def delta_exact(self) -> bool:
        return True  # make_provider has no grace window

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def device_object_type(self) -> str:
        return DEVICES

    @pytest.fixture
    def broken_provider(self) -> JiraInventoryProvider:
        return jira_provider(PROVIDER_ID, token=WRONG_TOKEN)

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        # Both tokens: an error must not echo the one it rejected either.
        return (jira_seed.TOKEN, WRONG_TOKEN)

    async def test_discovery_finds_every_type_and_binds_two(self, seeded):
        discovery = await platform_discover(jira_provider(PROVIDER_ID), cached=False)
        assert {spec.id for spec in discovery.object_types} == {
            DEVICES,
            LOCATIONS,
            f"jira.{SCHEMA}.manufacturer",
            f"jira.{SCHEMA}.device_model",
            f"jira.{SCHEMA}.vlan",
            f"jira.{SCHEMA}.ip_network",
            FACILITIES,
            CAGES,
            PATCH_PANELS,
        }
        assert {(b.target, b.object_type) for b in discovery.bindings} == {
            ("device", DEVICES),
            ("site", LOCATIONS),
        }
        assert discovery.warnings == ()

    async def test_filters_narrow_the_device_family(self, seeded):
        """A configured AQL filter reaches Assets, which applies it itself."""
        provider = jira_provider(
            PROVIDER_ID, inventory_filter={"queries": {DEVICES: 'Status = "Active"'}}
        )
        objects = await provider.list_objects(DEVICES, context=context(provider, "preview"))
        assert {o.name for o in objects} == {"edge-router-1", "core-switch-1"}
        # A device the filter leaves out is not found by id either.
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                DEVICES, seeded.devices["fw-1"], context=context(provider, "get_object")
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_an_unknown_filter_attribute_fails_the_read(self, seeded):
        provider = jira_provider(
            PROVIDER_ID, inventory_filter={"queries": {DEVICES: 'NoSuchAttribute = "x"'}}
        )
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects(DEVICES, context=context(provider, "preview"))
        assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY

    async def test_a_query_matches_on_an_attribute(self, seeded):
        provider = jira_provider(PROVIDER_ID)
        objects = await provider.list_objects(
            DEVICES,
            {"status": ["Stopped", "Action Needed"]},
            context=context(provider, "preview"),
        )
        assert {o.name for o in objects} == {"edge-router-2", "fw-1"}

    async def test_an_object_of_another_type_is_not_found(self, seeded):
        provider = jira_provider(PROVIDER_ID)
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                DEVICES, seeded.locations["ams01"], context=context(provider, "get_object")
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_device_attributes_and_edges(self, seeded):
        provider = jira_provider(PROVIDER_ID)
        obj = await provider.get_object(
            DEVICES, seeded.devices["edge-router-1"], context=context(provider, "get_object")
        )
        attributes = obj.attributes
        assert attributes["hostname"] == "edge-router-1.example.net"
        assert attributes["management_ipv4"] == "192.0.2.1"
        assert attributes["management_ipv6"] == "2001:db8::1"
        assert attributes["serial_number"] == "SN-edge-router-1"
        assert attributes["platform"] == "ios-xe"
        assert attributes["role"] == "router"
        assert attributes["status"] == "Active"
        assert attributes["location"] == "Amsterdam DC"
        assert attributes["model"] == "Router 1000"
        assert attributes["object_key"].startswith(f"{jira_seed.SCHEMA_KEY}-")
        edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
        assert edges == {
            "location": seeded.locations["ams01"],
            "model": seeded.models["Router 1000"],
        }
        assert obj.descriptive["provider_url"].endswith(
            f"/jira/assets/object/{seeded.devices['edge-router-1']}"
        )

    async def test_pages_read_everything_once(self, seeded):
        """Offset paging until Assets says it sent the last page, seven at a time."""
        provider = jira_provider(PROVIDER_ID, page_size=7)
        pages = [
            page
            async for page in provider.iter_object_pages(
                DEVICES, context=context(provider, "auto_sync_objects")
            )
        ]
        ids = [o.external_id for page in pages for o in page]
        assert len(pages) == 10
        assert sorted(ids) == sorted(seeded.devices.values())

    async def test_a_delta_read_names_its_time_in_utc_whatever_the_marker_zone(self, seeded):
        """Assets reads a zone-less time in a zone of its own; the provider sends UTC.

        The account's profile and the site run on Europe/Prague. A marker written an hour
        ahead in +01:00 is the same instant, so it must read the same objects, and only
        the ones at or after it.
        """
        provider = jira_provider(PROVIDER_ID, delta_grace_seconds=0)
        everything = await provider.list_objects(DEVICES, context=context(provider, "sync"))
        markers = sorted(o.source_version["marker"] for o in everything)
        assert all(m.endswith("Z") and len(m) == 24 for m in markers), markers[:3]
        # The fifth newest, so the read has some objects to leave out and some to keep.
        marker = markers[-5]
        utc = datetime.fromisoformat(marker)
        prague = utc.astimezone(timezone(timedelta(hours=1))).isoformat(timespec="milliseconds")
        want = {o.external_id for o in everything if o.source_version["marker"] >= marker}
        for since in (marker, prague):
            delta = await provider.list_objects(
                DEVICES, context=context(provider, "sync", since=since)
            )
            assert {o.external_id for o in delta} == want, since

    async def test_an_edge_to_an_object_of_a_child_type_names_its_family(self, seeded):
        """Patch Panel's Facility attribute names Facility, and pp-1 holds a Cage."""
        provider = jira_provider(PROVIDER_ID)
        found = {
            o.name: o
            for o in await provider.list_objects(PATCH_PANELS, context=context(provider, "preview"))
        }
        edges = {
            name: [(e.rel, e.target_object_type, e.target_external_id) for e in o.relationships]
            for name, o in found.items()
        }
        assert edges == {
            "pp-1": [("facility", CAGES, seeded.facilities[jira_seed.CAGE])],
            "pp-2": [("facility", FACILITIES, seeded.facilities[jira_seed.FACILITY])],
        }
