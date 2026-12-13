# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ServiceNow provider through the shared contract, against a real instance.

The data was put there by ``tests/integration/servicenow_seed.py``; this module only
looks it up and reads it. The instance holds ServiceNow's demo data too, so the
provider under test is scoped by filters to the seeded records and the demo locations
they sit in: the scoping is part of what is tested. Servers, companies and models are
not seeded and are read in full: the demo data has a few hundred of each.
"""

from __future__ import annotations

import pytest

from hegemony_inventory_sdk import (
    InventoryLimits,
    InventoryProviderError,
    ProviderErrorCode,
)
from hegemony_inventory_servicenow import ServiceNowInventoryProvider
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
    context,
    platform_discover,
)
from tests.integration import servicenow_seed as seed
from tests.inventory_fakes import FakePlatformServices

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (seed.URL and seed.USERNAME and seed.PASSWORD),
        reason=(
            "needs SERVICENOW_URL, SERVICENOW_USERNAME and SERVICENOW_PASSWORD; "
            "see tests/integration/servicenow_seed.py"
        ),
    ),
]

PROVIDER_ID = "servicenow:contract"
SECRET_REF = "{{ secret('vault://inventory/servicenow/password') }}"
# A user no instance has: a wrong password for a real one could lock it out.
NO_SUCH_USER = "hegemony.no-such-user"
WRONG_PASSWORD = "Wr0ng-" + "x" * 24
DEVICES = "servicenow.network_gear"
LOCATIONS = "servicenow.location"
ADAPTERS = "servicenow.network_adapter"
ADDRESSES = "servicenow.ip_address"
NETWORKS = "servicenow.ip_network"
RACKS = "servicenow.rack"


SYNTHETIC = [{"field": "name", "lookup": "starts_with", "value": seed.PREFIX}]


def _scope(seeded: seed.Seeded) -> dict[str, list[dict]]:
    """Filters that leave the seeded records and their demo locations.

    Servers, companies and models have no filter: nothing is seeded there, and the
    contract reads every family, so they are read in full.
    """
    return {
        DEVICES: SYNTHETIC,
        ADAPTERS: SYNTHETIC,
        NETWORKS: SYNTHETIC,
        RACKS: SYNTHETIC,
        ADDRESSES: [{"field": "ip_address", "lookup": "one_of", "value": sorted(seeded.addresses)}],
        LOCATIONS: [
            {"field": "sys_id", "lookup": "one_of", "value": sorted(seeded.locations.values())}
        ],
    }


def servicenow_provider(
    seeded: seed.Seeded | None,
    provider_id: str = PROVIDER_ID,
    *,
    username: str | None = None,
    password: str | None = None,
    **config,
) -> ServiceNowInventoryProvider:
    queries = config.pop("queries", None)
    if queries is None:
        assert seeded is not None, "without the seed, pass queries"
        queries = _scope(seeded)
    return ServiceNowInventoryProvider(
        provider_id=provider_id,
        config={
            "url": seed.URL,
            "username": username or seed.USERNAME,
            "secret_ref": SECRET_REF,
            "inventory_filter": {"queries": queries},
            **config,
        },
        services=FakePlatformServices(
            token=password or seed.PASSWORD,
            provider_id=provider_id,
            provider_type="servicenow",
            limits=InventoryLimits(
                max_provider_pages=1000, max_run_targets=100_000, max_preview_devices=500
            ),
        ),
    )


@pytest.fixture(scope="module")
def seeded() -> seed.Seeded:
    return seed.load()


def expected_inventory(seeded: seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    Devices are keyed by sys_id and reached at their IP address, else their FQDN; a
    device with neither is not projected. Every scoped location is a site, keyed by its
    sys_id.
    """
    loc = seeded.locations
    names = {code: full_name.rpartition("/")[2] for code, full_name in seed.LOCATIONS}
    # A site's parent is the location whose full name is its own, one level up.
    by_path = {full_name: loc[code] for code, full_name in seed.LOCATIONS}
    parents = {
        code: by_path.get(full_name.rpartition("/")[0]) for code, full_name in seed.LOCATIONS
    }
    return ExpectedInventory(
        devices={
            seeded.devices[d.name]: ExpectedDevice(d.name, str(d.mgmt_host), loc[d.site])
            for d in seed.DEVICES
            if d.mgmt_host
        },
        sites={loc[code]: ExpectedSite(names[code], parents[code]) for code, _ in seed.LOCATIONS},
        objects={
            ADAPTERS: frozenset(seeded.adapters.values()),
            ADDRESSES: frozenset(seeded.addresses.values()),
            NETWORKS: frozenset(seeded.networks.values()),
            RACKS: frozenset(seeded.racks.values()),
        },
    )


class TestServiceNowProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        return lambda: servicenow_provider(seeded)

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def device_object_type(self) -> str:
        return DEVICES

    @pytest.fixture
    def broken_provider(self) -> ServiceNowInventoryProvider:
        # Its login is refused before it reads a row, so it needs no scope from the seed.
        return servicenow_provider(
            None, username=NO_SUCH_USER, password=WRONG_PASSWORD, queries={DEVICES: SYNTHETIC}
        )

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        # Both passwords: an error must not echo the one it rejected either.
        return (seed.PASSWORD, WRONG_PASSWORD)

    async def test_discovery_binds_gear_and_locations(self, seeded):
        discovery = await platform_discover(servicenow_provider(seeded), cached=False)
        assert {(b.target, b.object_type) for b in discovery.bindings} == {
            ("device", DEVICES),
            ("site", LOCATIONS),
        }

    async def test_device_attributes_and_edges(self, seeded):
        provider = servicenow_provider(seeded)
        obj = await provider.get_object(
            DEVICES, seeded.devices["hgm-edge-rtr-1"], context=context(provider, "get_object")
        )
        attributes = obj.attributes
        assert attributes["ip_address"] == "192.0.2.1"
        assert attributes["fqdn"] == "hgm-edge-rtr-1.example.net"
        assert attributes["serial_number"] == "SN-hgm-edge-rtr-1"
        assert attributes["class"] == "IP Router"
        assert attributes["status"] == "Installed"
        assert attributes["manufacturer"] == seed.MANUFACTURER
        assert attributes["location"] == "2-10-1 Yurakucho, Chiyoda-ku, Tokyo"
        edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
        assert edges["location"] == seeded.locations["yurakucho"]
        assert edges["manufacturer"] == seeded.manufacturer
        assert edges["model"] == seeded.models["adtran"]
        assert obj.descriptive["provider_url"].endswith(
            f"/cmdb_ci_ip_router.do?sys_id={seeded.devices['hgm-edge-rtr-1']}"
        )
        assert obj.source_version["marker"]

    async def test_a_status_maps_to_a_maintenance_state(self, seeded):
        provider = servicenow_provider(seeded)
        retired = await provider.get_object(
            DEVICES, seeded.devices["hgm-fw-1"], context=context(provider, "get_object")
        )
        assert retired.attributes["status"] == "Retired"

    async def test_a_query_matches_stored_values(self, seeded):
        provider = servicenow_provider(seeded)
        objects = await provider.list_objects(
            DEVICES,
            {"status": [seed.IN_MAINTENANCE, seed.RETIRED]},
            context=context(provider, "preview"),
        )
        assert {o.name for o in objects} == {"hgm-edge-rtr-2", "hgm-fw-1"}

    async def test_a_record_outside_the_filters_is_not_found(self, seeded):
        provider = servicenow_provider(
            seeded,
            queries={
                **_scope(seeded),
                DEVICES: [{"field": "name", "lookup": "exact", "value": "hgm-core-sw-1"}],
            },
        )
        found = await provider.list_objects(DEVICES, context=context(provider, "preview"))
        assert [o.name for o in found] == ["hgm-core-sw-1"]
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                DEVICES, seeded.devices["hgm-fw-1"], context=context(provider, "get_object")
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_edges_reach_adapters_and_routers(self, seeded):
        provider = servicenow_provider(seeded)
        address = await provider.get_object(
            ADDRESSES, seeded.addresses["192.0.2.1"], context=context(provider, "get_object")
        )
        assert {e.rel: e.target_external_id for e in address.relationships}["nic"] == (
            seeded.adapters["hgm-edge-rtr-1-ge0"]
        )
        network = await provider.get_object(
            NETWORKS,
            seeded.networks["hgm-net-yurakucho"],
            context=context(provider, "get_object"),
        )
        assert {e.rel: e.target_external_id for e in network.relationships}["router"] == (
            seeded.devices["hgm-edge-rtr-1"]
        )

    async def test_an_adapter_has_an_edge_to_its_device(self, seeded):
        """cmdb_ci names a CI of any class; a router's and a switch's land on network gear."""
        provider = servicenow_provider(seeded)
        adapters = await provider.list_objects(ADAPTERS, context=context(provider, "preview"))
        owners = {name: owner for name, owner, _, _ in seed.ADAPTERS}
        assert {o.name for o in adapters} == set(owners)
        for adapter in adapters:
            edges = {(e.rel, e.target_object_type) for e in adapter.relationships}
            assert ("server", "servicenow.server") not in edges
            [edge] = [e for e in adapter.relationships if e.rel == "network_gear"]
            assert edge.target_object_type == DEVICES
            assert edge.target_external_id == seeded.devices[owners[adapter.name]]

    async def test_ci_relationships_are_edges_on_the_parent(self, seeded):
        provider = servicenow_provider(seeded, ci_relationships=True)
        devices = await provider.list_objects(DEVICES, context=context(provider, "preview"))
        edges = {
            (o.name, e.rel, e.target_object_type, e.target_external_id)
            for o in devices
            for e in o.relationships
        }
        cis = {**seeded.devices, **seeded.racks}
        for parent, kind, child in seed.RELATIONSHIPS:
            rel = kind.split("::")[0].lower().replace(" ", "_")
            target = RACKS if child in seeded.racks else DEVICES
            assert (parent, rel, target, cis[child]) in edges
        router = await provider.get_object(
            DEVICES, seeded.devices["hgm-edge-rtr-1"], context=context(provider, "get_object")
        )
        assert ("connects_to", seeded.devices["hgm-core-sw-1"]) in {
            (e.rel, e.target_external_id) for e in router.relationships
        }
        # Off unless asked for.
        plain = await servicenow_provider(seeded).get_object(
            DEVICES, seeded.devices["hgm-edge-rtr-1"], context=context(provider, "get_object")
        )
        assert "connects_to" not in {e.rel for e in plain.relationships}

    async def test_a_delta_read_returns_a_ci_whose_relationship_changed(self, seeded):
        """A relationship's save does not touch its parent: the read asks cmdb_rel_ci."""
        with seed.client() as api:
            rows = api.get(
                "cmdb_rel_ci",
                params={
                    "sysparm_query": "sys_idIN" + ",".join(seeded.relationships.values()),
                    "sysparm_fields": "sys_id,sys_updated_on",
                },
            ).json()["result"]
        stamps = {row["sys_id"]: row["sys_updated_on"] for row in rows}
        (parent, kind, child), newest = max(
            seeded.relationships.items(), key=lambda item: stamps[item[1]]
        )
        provider = servicenow_provider(seeded, ci_relationships=True, delta_grace_seconds=0)
        delta = await provider.list_objects(
            DEVICES, context=context(provider, "sync", since=stamps[newest])
        )
        [found] = [o for o in delta if o.name == parent]
        rel = kind.split("::")[0].lower().replace(" ", "_")
        assert (rel, {**seeded.devices, **seeded.racks}[child]) in {
            (e.rel, e.target_external_id) for e in found.relationships
        }

    async def test_a_rack_and_what_it_holds(self, seeded):
        provider = servicenow_provider(seeded, ci_relationships=True)
        rack = await provider.get_object(
            RACKS, seeded.racks["hgm-rack-1"], context=context(provider, "get_object")
        )
        assert rack.attributes["rack_units"] == "42"
        assert rack.attributes["class"] == "Rack"
        assert rack.attributes["status"] == "Installed"
        assert {e.rel: e.target_external_id for e in rack.relationships}["location"] == (
            seeded.locations["yurakucho"]
        )
        switch = await provider.get_object(
            DEVICES, seeded.devices["hgm-core-sw-1"], context=context(provider, "get_object")
        )
        assert ("in_rack", RACKS, seeded.racks["hgm-rack-1"]) in {
            (e.rel, e.target_object_type, e.target_external_id) for e in switch.relationships
        }

    async def test_pages_read_everything_once(self, seeded):
        """Keyed paging, seven at a time."""
        provider = servicenow_provider(seeded, page_size=7)
        pages = [
            page
            async for page in provider.iter_object_pages(
                DEVICES, context=context(provider, "auto_sync_objects")
            )
        ]
        ids = [o.external_id for page in pages for o in page]
        assert len(pages) == 4
        assert sorted(ids) == sorted(seeded.devices.values())

    async def test_a_delta_read_leaves_out_what_is_older(self, seeded):
        """With no grace window, records stamped before the marker stay out."""
        provider = servicenow_provider(seeded, delta_grace_seconds=0)
        everything = await provider.list_objects(DEVICES, context=context(provider, "sync"))
        markers = sorted({o.source_version["marker"] for o in everything})
        newest = markers[-1]
        delta = await provider.list_objects(
            DEVICES, context=context(provider, "sync", since=newest)
        )
        assert {o.source_version["marker"] for o in delta} == {newest}
        assert {o.external_id for o in delta} == {
            o.external_id for o in everything if o.source_version["marker"] == newest
        }
