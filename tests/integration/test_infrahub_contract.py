# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Infrahub provider through the shared contract, against a real Infrahub.

``scripts/run_infrahub_integration.py`` starts Infrahub; this module loads a small
schema into it, fills it through GraphQL once per run and replays the platform's flows
against it. An Infrahub release that changes what the provider reads fails here, not in
an operator's sync.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Iterator
from contextlib import suppress

import pytest

from hegemony_inventory_infrahub import InfrahubInventoryProvider
from hegemony_inventory_sdk import InventoryProviderError, ProviderErrorCode
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
    context,
    platform_discover,
    read_family,
)
from tests.integration import infrahub_seed
from tests.integration.conftest import infrahub_provider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (infrahub_seed.URL and infrahub_seed.TOKEN),
        reason="needs INFRAHUB_URL and INFRAHUB_TOKEN; see run_infrahub_integration.py",
    ),
]

PROVIDER_ID = "infrahub:contract"
# A token Infrahub never issued, shaped like the ones it does.
WRONG_TOKEN = "18f0ac60-0000-4000-8000-000000000000"
DEVICES = "infrahub.infra.device"
COUNTRIES = "infrahub.location.country"
SITES = "infrahub.location.site"
VLANS = "infrahub.infra.vlan"
ADDRESSES = "infrahub.ipam.ipaddress"
INTERFACES = "infrahub.infra.interfacel3"
MANUFACTURERS = "infrahub.organization.manufacturer"


@pytest.fixture(scope="module")
def seeded() -> Iterator[infrahub_seed.Seeded]:
    seeded = infrahub_seed.Seeded()
    try:
        with infrahub_seed.client() as api:
            infrahub_seed.load_schema(api)
            infrahub_seed.seed_contract_data(api, seeded)
    except BaseException:
        # Delete what was made before the failure; the failure stays the error.
        with suppress(Exception), infrahub_seed.client() as api:
            infrahub_seed.delete_seeded(api, seeded)
        raise
    yield seeded
    with infrahub_seed.client() as api:
        infrahub_seed.delete_seeded(api, seeded)


def expected_inventory(seeded: infrahub_seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    Countries and sites are both bound as sites, each keyed by its family and id, a site
    under its country; devices are keyed by their id and reached at their primary
    address. branch-switch-1 has none, so it is read as an object, not a device.
    """
    country = {code: f"{COUNTRIES}:{pk}" for code, pk in seeded.countries.items()}
    site = {code: f"{SITES}:{pk}" for code, pk in seeded.sites.items()}
    devices = {}
    for name, site_code, address, *_ in infrahub_seed.DEVICES:
        if address:
            host = address.partition("/")[0]
            devices[seeded.devices[name]] = ExpectedDevice(name, host, site[site_code])
    return ExpectedInventory(
        devices=devices,
        sites={
            **{country[code]: ExpectedSite(name) for code, name in infrahub_seed.COUNTRIES},
            **{
                site[code]: ExpectedSite(name, country[parent])
                for code, name, parent in infrahub_seed.SITES
            },
        },
        objects={
            DEVICES: frozenset(seeded.devices.values()),
            VLANS: frozenset(seeded.vlans.values()),
            ADDRESSES: frozenset(seeded.addresses.values()),
            INTERFACES: frozenset(seeded.interfaces.values()),
            MANUFACTURERS: frozenset(seeded.manufacturers.values()),
            "infrahub.infra.platform": frozenset(seeded.platforms.values()),
        },
    )


class TestInfrahubProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        # No grace window: a delta read must leave out what is older than its marker.
        return lambda: infrahub_provider(PROVIDER_ID, delta_grace_seconds=0)

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def device_object_type(self) -> str:
        return DEVICES

    @pytest.fixture
    def broken_provider(self) -> InfrahubInventoryProvider:
        return infrahub_provider(PROVIDER_ID, token=WRONG_TOKEN)

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        # Both tokens: an error must not echo the one it rejected either.
        return (infrahub_seed.TOKEN, WRONG_TOKEN)

    @pytest.fixture
    def delta_exact(self) -> bool:
        return True

    async def test_discovery_binds_devices_and_both_site_levels(self, seeded):
        provider = infrahub_provider(PROVIDER_ID)
        discovery = await platform_discover(provider, cached=False)
        families = {spec.id for spec in discovery.object_types}
        assert {DEVICES, COUNTRIES, SITES, VLANS, ADDRESSES, INTERFACES} <= families
        # A generic is no family of its own; the schema's builtins are not read.
        assert "infrahub.infra.interface" not in families
        assert not any(
            family.startswith(("infrahub.core.", "infrahub.builtin.")) for family in families
        )
        bindings = {(b.target, b.object_type) for b in discovery.bindings}
        assert bindings == {("device", DEVICES), ("site", COUNTRIES), ("site", SITES)}
        assert discovery.warnings == ()
        assert (discovery.source_version or "").startswith(f"{infrahub_seed.VERSION}:main:")

    async def test_a_wrong_token_is_refused_by_infrahub(self, seeded):
        provider = infrahub_provider(PROVIDER_ID, token=WRONG_TOKEN)
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects(DEVICES, limit=1, context=context(provider, "preview"))
        envelope = raised.value.envelope
        assert envelope.code == ProviderErrorCode.AUTH_FAILED
        assert WRONG_TOKEN not in str(envelope.to_dict())

    async def test_device_attributes_and_edges(self, seeded):
        provider = infrahub_provider(PROVIDER_ID)
        obj = await provider.get_object(
            DEVICES, seeded.devices["edge-router-1"], context=context(provider, "get_object")
        )
        attributes = obj.attributes
        assert attributes["kind"] == "InfraDevice"
        assert attributes["name"] == "edge-router-1"
        assert attributes["status"] == "active"
        assert attributes["role"] == "edge"
        assert attributes["serial_number"] == "SN-edge-router-1"
        assert attributes["rack_units"] == 1
        assert attributes["monitored"] is True
        assert attributes["site"] == "Amsterdam DC"
        assert attributes["platform"] == "eos"
        assert attributes["primary_address"] == "192.0.2.1/24"
        assert sorted(attributes["tags"]) == ["hgm-blue", "hgm-red"]
        # A password attribute is never read, not even its name.
        assert "enable_password" not in attributes
        assert "not-for-inventory" not in repr(obj)
        edges = {
            edge.rel: (edge.target_object_type, edge.target_external_id)
            for edge in obj.relationships
        }
        assert edges == {
            "site": (SITES, seeded.sites["ams01"]),
            "platform": ("infrahub.infra.platform", seeded.platforms["eos"]),
            "primary_address": (ADDRESSES, seeded.addresses["edge-router-1"]),
        }
        assert obj.descriptive["provider_url"].endswith(
            f"/objects/InfraDevice/{seeded.devices['edge-router-1']}"
        )
        assert str(obj.source_version["marker"]).endswith("Z")

    async def test_an_edge_to_a_generic_names_the_peer_family(self, seeded):
        """IpamIPAddress.interface points at the InfraInterface generic; the peer's own
        kind (InfraInterfaceL3) names the family the edge leads to."""
        provider = infrahub_provider(PROVIDER_ID)
        obj = await provider.get_object(
            ADDRESSES, seeded.addresses["edge-router-1"], context=context(provider, "get_object")
        )
        edges = {
            edge.rel: (edge.target_object_type, edge.target_external_id)
            for edge in obj.relationships
        }
        assert edges["interface"] == (INTERFACES, seeded.interfaces["edge-router-1"])
        interface = await provider.get_object(
            INTERFACES, seeded.interfaces["edge-router-1"], context=context(provider, "get_object")
        )
        assert {e.rel: e.target_external_id for e in interface.relationships}["device"] == (
            seeded.devices["edge-router-1"]
        )
        assert interface.attributes["ip_addresses"] == ["192.0.2.1/24"]

    async def test_a_query_narrows_the_family_in_infrahub(self, seeded):
        provider = infrahub_provider(PROVIDER_ID)
        ctx = context(provider, "preview")
        edge = await provider.list_objects(DEVICES, {"role": "edge"}, context=ctx)
        assert {o.name for o in edge} == {"edge-router-1", "edge-router-2"}
        either = await provider.list_objects(
            DEVICES, {"status": ["maintenance", "drained"]}, context=ctx
        )
        assert {o.name for o in either} == {"core-switch-1", "edge-router-2"}
        numbered = await provider.list_objects(VLANS, {"vlan_id": "20"}, context=ctx)
        assert {o.name for o in numbered} == {"voice"}

    async def test_an_object_of_another_kind_is_not_found(self, seeded):
        provider = infrahub_provider(PROVIDER_ID)
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                DEVICES, seeded.sites["ams01"], context=context(provider, "get_object")
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_pages_of_one_read_everything_once(self, seeded):
        provider = infrahub_provider(PROVIDER_ID, page_size=1)
        pages = [
            page
            async for page in provider.iter_object_pages(
                DEVICES, context=context(provider, f"auto_sync_objects:{DEVICES}")
            )
        ]
        assert [len(page) for page in pages] == [1] * len(seeded.devices)
        assert sorted(o.external_id for page in pages for o in page) == sorted(
            seeded.devices.values()
        )

    async def test_a_delta_read_returns_edits_and_leaves_old_rows_out(self, seeded):
        """Infrahub stamps every change; a delta read from the newest marker returns the
        newest VLAN and not the older one, until the older one is edited."""
        old, new = seeded.vlans["users"], seeded.vlans["voice"]
        # A paged read caps each marker at when it reached Infrahub, which ``Date`` gives
        # to the second: changes made in the last few seconds can share that cap. Read
        # until both are older than the cap, so their own markers tell them apart.
        deadline = time.monotonic() + 15
        while True:
            before = await read_family(infrahub_provider(PROVIDER_ID), VLANS)
            markers = {o.external_id: str(o.source_version["marker"]) for o in before}
            if markers[old] != markers[new] or time.monotonic() > deadline:
                break
            await asyncio.sleep(1)
        since = max(markers.values())
        assert markers[old] < markers[new] == since

        exact = infrahub_provider(PROVIDER_ID, delta_grace_seconds=0)
        assert {o.external_id for o in await read_family(exact, VLANS, since=since)} == {new}

        with infrahub_seed.client() as api:
            infrahub_seed.update(api, "InfraVLAN", old, {"vlan_id": 11})
        exact = infrahub_provider(PROVIDER_ID, delta_grace_seconds=0)
        assert {o.external_id for o in await read_family(exact, VLANS, since=since)} == {new, old}

    async def test_a_branch_is_read_on_its_own(self, seeded):
        """An object made on a branch is read there, and not on ``main``."""
        branch = f"hgm-it-{secrets.token_hex(3)}"
        with infrahub_seed.client() as api:
            infrahub_seed.gql(
                api,
                "mutation { BranchCreate(wait_until_completion: true, "
                f'data: {{name: "{branch}", sync_with_git: false}}) {{ ok }} }}',
            )
            try:
                made = infrahub_seed.create(
                    api, "OrganizationManufacturer", {"name": "Branch vendor"}, branch=branch
                )
                on_branch = infrahub_provider(PROVIDER_ID, branch=branch)
                tested = await on_branch.test_connection(
                    context=context(on_branch, "test_connection")
                )
                assert tested.ok, tested
                objects = await on_branch.list_objects(
                    MANUFACTURERS, context=context(on_branch, "preview")
                )
                [vendor] = [o for o in objects if o.external_id == made]
                assert vendor.descriptive["provider_url"].endswith(f"?branch={branch}")
                on_main = infrahub_provider(PROVIDER_ID)
                objects = await on_main.list_objects(
                    MANUFACTURERS, context=context(on_main, "preview")
                )
                assert made not in {o.external_id for o in objects}
            finally:
                infrahub_seed.gql(
                    api, f'mutation {{ BranchDelete(data: {{name: "{branch}"}}) {{ ok }} }}'
                )

    async def test_a_branch_infrahub_has_not_got(self, seeded):
        provider = infrahub_provider(PROVIDER_ID, branch="hgm-no-such-branch")
        tested = await provider.test_connection(context=context(provider, "test_connection"))
        assert not tested.ok
        assert "main" in tested.safe_details["branches"]
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects(DEVICES, context=context(provider, "preview"))
        assert raised.value.envelope.code in {
            ProviderErrorCode.NOT_FOUND,
            ProviderErrorCode.MALFORMED_QUERY,
        }
