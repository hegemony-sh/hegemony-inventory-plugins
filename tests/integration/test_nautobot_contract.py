# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Nautobot provider through the shared contract, against a real Nautobot.

``scripts/run_nautobot_integration.py`` starts Nautobot; this module fills it through
the REST API once per run and replays the platform's flows against it. A Nautobot
release that changes what the provider reads fails here, not in an operator's sync.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hegemony_inventory_nautobot import NautobotInventoryProvider
from hegemony_inventory_nautobot.catalogue import BY_ID
from hegemony_inventory_sdk import InventoryLimits, InventoryProviderError, ProviderErrorCode
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
    context,
    read_family,
)
from tests.integration import nautobot_seed
from tests.inventory_fakes import FakePlatformServices

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (nautobot_seed.URL and nautobot_seed.TOKEN),
        reason="needs NAUTOBOT_URL and NAUTOBOT_TOKEN; see run_nautobot_integration.py",
    ),
]

PROVIDER_ID = "nautobot:contract"
APP = "nautobot.app."
TOKEN_REF = "{{ secret('vault://inventory/nautobot/token') }}"
# A token Nautobot never issued, shaped like a real one.
WRONG_TOKEN = "2" * 40


def nautobot_provider(provider_id: str, *, token: str | None = None, **config):
    return NautobotInventoryProvider(
        provider_id=provider_id,
        config={"url": nautobot_seed.URL, "token_ref": TOKEN_REF, **config},
        services=FakePlatformServices(
            token=nautobot_seed.TOKEN if token is None else token,
            provider_id=provider_id,
            provider_type="nautobot",
            limits=InventoryLimits(
                max_provider_pages=100, max_run_targets=100_000, max_preview_devices=500
            ),
        ),
    )


@pytest.fixture(scope="module")
def seeded() -> Iterator[nautobot_seed.Seeded]:
    with nautobot_seed.client() as api:
        seeded = nautobot_seed.seed_contract_data(api)
    yield seeded
    with nautobot_seed.client() as api:
        nautobot_seed.delete_seeded(api, seeded)


def expected_inventory(seeded: nautobot_seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    Every Nautobot location becomes a site, keyed by its UUID, with its parent as the
    site's parent; devices are keyed by their UUID and reached at their primary address.
    """
    loc = seeded.locations
    device_sites = {"edge-router-1": "ams01", "core-switch-1": "ams01", "edge-router-2": "lon01"}
    return ExpectedInventory(
        devices={
            pk: ExpectedDevice(name, seeded.device_ips[name], loc[device_sites[name]])
            for name, pk in seeded.devices.items()
        },
        sites={
            loc["emea"]: ExpectedSite("EMEA"),
            loc["nl"]: ExpectedSite("Netherlands", loc["emea"]),
            loc["ams01"]: ExpectedSite("Amsterdam DC", loc["nl"]),
            loc["lon01"]: ExpectedSite("London DC", loc["emea"]),
        },
        objects={
            "nautobot.vlan": frozenset(seeded.vlans.values()),
            "nautobot.prefix": frozenset(seeded.prefixes.values()),
            "nautobot.tenant": frozenset({seeded.tenant}),
            "nautobot.location_type": frozenset(seeded.location_types.values()),
        },
    )


class TestNautobotProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        # No grace window: the seed is seconds old, so the default 300 s would put every
        # record inside a delta read and hide a `__gt` where `__gte` belongs.
        return lambda: nautobot_provider(PROVIDER_ID, delta_grace_seconds=0)

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def delta_exact(self) -> bool:
        return True  # make_provider has no grace window

    @pytest.fixture
    def device_object_type(self) -> str:
        return "nautobot.device"

    @pytest.fixture
    def broken_provider(self) -> NautobotInventoryProvider:
        return nautobot_provider(PROVIDER_ID, token=WRONG_TOKEN)

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        # Both tokens: an error must not echo the one it rejected either.
        return (nautobot_seed.TOKEN, WRONG_TOKEN)

    async def test_wrong_token_is_refused_by_nautobot(self, broken_provider):
        """The broken provider reaches Nautobot, which refuses its token."""
        with pytest.raises(InventoryProviderError) as raised:
            await broken_provider.list_objects(
                "nautobot.device",
                limit=1,
                context=context(broken_provider, "auto_sync_objects:nautobot.device"),
            )
        assert raised.value.envelope.code == ProviderErrorCode.AUTH_FAILED

    async def test_filters_narrow_the_device_family(self, seeded):
        """A configured rule reaches Nautobot as a filter Nautobot itself applies."""
        provider = nautobot_provider(
            PROVIDER_ID,
            inventory_filter={
                "queries": {
                    "nautobot.device": [
                        {"field": "name", "lookup": "starts_with", "value": "edge-"}
                    ]
                }
            },
        )
        objects = await provider.list_objects(
            "nautobot.device", context=context(provider, "preview")
        )
        assert {o.name for o in objects} == {"edge-router-1", "edge-router-2"}
        # A device the rules leave out is not found by id either.
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                "nautobot.device",
                seeded.devices["core-switch-1"],
                context=context(provider, "get_object"),
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_device_attributes_read_through_one_level(self, seeded):
        """depth=1 gives the related names the bindings and the UI read."""
        provider = nautobot_provider(PROVIDER_ID)
        obj = await provider.get_object(
            "nautobot.device",
            seeded.devices["edge-router-1"],
            context=context(provider, "get_object"),
        )
        attributes = obj.attributes
        assert attributes["status"] == "Active"
        assert attributes["role"] == "Edge"
        assert attributes["platform"] == "cisco_xe"
        assert attributes["platform_name"] == "IOS XE"
        assert attributes["device_type"] == "Router 1000"
        assert attributes["location"] == "Amsterdam DC"
        assert attributes["tenant"] == "Contract"
        assert attributes["primary_ip4"] == "10.0.0.1/32"

    async def test_addresses_link_to_their_namespace(self, seeded):
        """Read through the parent prefix, the one shape 2.4 and 3.x both serve."""
        provider = nautobot_provider(PROVIDER_ID)
        objects = await provider.list_objects(
            "nautobot.ip_address", context=context(provider, "preview")
        )
        assert {o.external_id for o in objects} == set(seeded.ip_ids)
        for obj in objects:
            edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
            assert edges["namespace"] == seeded.namespace, obj.name
            assert edges["parent"] == seeded.prefixes["10.0.0.0/16"], obj.name

    async def test_addresses_link_to_the_interfaces_they_are_assigned_to(self, seeded):
        """Read inline from the address on 2.4 and 3.x alike (3.x needs exclude_m2m=false)."""
        provider = nautobot_provider(PROVIDER_ID)
        objects = await provider.list_objects(
            "nautobot.ip_address", context=context(provider, "preview")
        )
        edges = {
            obj.external_id: sorted(
                (edge.rel, edge.target_external_id)
                for edge in obj.relationships
                if edge.rel in {"interface", "vm_interface"}
            )
            for obj in objects
        }
        for interface, address in seeded.interface_ips.items():
            assert edges[address] == [("interface", interface)]
        assert edges[seeded.vm_ip] == [("vm_interface", seeded.vm_interface)]
        # The single-object read renders the same edges.
        one = await provider.get_object(
            "nautobot.ip_address", seeded.vm_ip, context=context(provider, "get_object")
        )
        assert ("vm_interface", seeded.vm_interface) in {
            (edge.rel, edge.target_external_id) for edge in one.relationships
        }

    async def test_custom_fields_arrive_as_attributes_of_their_own(self, seeded):
        """Discovery offers each custom field; a read with that mapping fills it."""
        provider = nautobot_provider(PROVIDER_ID)
        discovery = await provider.discover(context=context(provider, "discover"))
        mapping = discovery.mappings["nautobot.device"]
        assert mapping.field_map["custom_field_owner_team"] == "custom_fields.owner_team"
        assert "custom_field_owner_team" not in discovery.mappings["nautobot.rack"].field_map
        objects = await provider.list_objects(
            "nautobot.device",
            context=context(provider, "preview", object_mapping=mapping),
        )
        by_name = {obj.name: obj.attributes for obj in objects}
        assert by_name["edge-router-1"]["custom_field_owner_team"] == "team-ams01"
        assert by_name["edge-router-2"]["custom_field_owner_team"] == "team-lon01"
        assert by_name["edge-router-1"]["custom_fields"]["owner_team"] == "team-ams01"

    async def test_a_tenant_scopes_what_is_read(self, seeded):
        """Every family marked as tenant-filtered takes the filter on this release."""
        provider = nautobot_provider(PROVIDER_ID, inventory_filter={"tenant": "Contract"})
        for family in BY_ID.values():
            # A family Nautobot cannot filter by tenant reads as empty, without a request;
            # one that can must not be refused with "Unknown filter field".
            await provider.list_objects(family.id, limit=1, context=context(provider, "preview"))
        devices = await provider.list_objects(
            "nautobot.device", context=context(provider, "preview")
        )
        assert {obj.external_id for obj in devices} == set(seeded.devices.values())
        # The seeded addresses have no tenant, so none of them is read.
        assert not await provider.list_objects(
            "nautobot.ip_address", context=context(provider, "preview")
        )
        tenants = await provider.list_objects(
            "nautobot.tenant", context=context(provider, "preview")
        )
        assert [obj.external_id for obj in tenants] == [seeded.tenant]
        by_id = nautobot_provider(PROVIDER_ID, inventory_filter={"tenant": seeded.tenant})
        tenants = await by_id.list_objects("nautobot.tenant", context=context(by_id, "preview"))
        assert [obj.external_id for obj in tenants] == [seeded.tenant]
        devices = await by_id.list_objects("nautobot.device", context=context(by_id, "preview"))
        assert len(devices) == len(seeded.devices)

    @pytest.mark.skipif(
        "nautobot_floor_plan" not in nautobot_seed.APPS,
        reason="needs the nautobot_floor_plan app; see run_nautobot_integration.py --app",
    )
    async def test_an_installed_apps_models_are_offered_when_asked_for(self, seeded):
        """App families come from Nautobot's own schema and read like any other family."""
        plain = nautobot_provider(PROVIDER_ID)
        discovery = await plain.discover(context=context(plain, "discover"))
        assert not [type_id for type_id in discovery.mappings if type_id.startswith(APP)]

        with nautobot_seed.client() as api:
            floor_plan = nautobot_seed.create(
                api,
                "plugins/floor-plan/floor-plans/",
                {
                    "location": seeded.locations["ams01"],
                    "x_size": 4,
                    "y_size": 3,
                    "tile_width": 100,
                    "tile_depth": 100,
                },
            )
        try:
            provider = nautobot_provider(PROVIDER_ID, discover_app_models=True)
            discovery = await provider.discover(context=context(provider, "discover"))
            family = APP + "floor-plan.floor-plans"
            assert family in discovery.mappings, sorted(discovery.mappings)
            assert APP + "floor-plan.floor-plan-tiles" in discovery.mappings
            mapping = discovery.mappings[family]
            objects = await read_family(provider, family, discovery=discovery)
            [obj] = [o for o in objects if o.external_id == floor_plan["id"]]
            assert obj.attributes["x_size"] == 4
            assert obj.attributes["is_tile_movable"] in {True, False}
            assert "Amsterdam DC" in obj.attributes["location"]
            one = await provider.get_object(
                family,
                floor_plan["id"],
                context=context(provider, "get_object", object_mapping=mapping),
            )
            assert one.attributes == obj.attributes
        finally:
            with nautobot_seed.client() as api:
                nautobot_seed.delete_all(api, "plugins/floor-plan/floor-plans/", [floor_plan["id"]])
