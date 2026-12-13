# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The GLPI provider through the shared contract, against a real GLPI.

``scripts/run_glpi_integration.py`` starts GLPI; this module fills it through the REST
API once per run and replays the platform's flows against it. A GLPI release that
changes what the provider reads fails here, not in an operator's sync.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta

import pytest

from hegemony_inventory_glpi import GlpiInventoryProvider
from hegemony_inventory_sdk import InventoryProviderError, ProviderErrorCode
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
    context,
    read_family,
)
from tests.integration import glpi_seed
from tests.integration.conftest import glpi_provider

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (glpi_seed.URL and glpi_seed.USER_TOKEN and glpi_seed.APP_TOKEN),
        reason="needs GLPI_URL, GLPI_USER_TOKEN and GLPI_APP_TOKEN; see run_glpi_integration.py",
    ),
]

PROVIDER_ID = "glpi:contract"
# Tokens GLPI never issued, shaped like real ones.
WRONG_TOKEN = "2" * 40
WRONG_APP_TOKEN = "3" * 40


@pytest.fixture(scope="module")
def seeded() -> Iterator[glpi_seed.Seeded]:
    seeded = glpi_seed.Seeded()
    try:
        with glpi_seed.client() as api:
            glpi_seed.seed_contract_data(api, seeded)
    except BaseException:
        # Purge what was made before the failure; the failure stays the error.
        with suppress(Exception), glpi_seed.client() as api:
            glpi_seed.delete_seeded(api, seeded)
        raise
    yield seeded
    with glpi_seed.client() as api:
        glpi_seed.delete_seeded(api, seeded)


def expected_inventory(seeded: glpi_seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    Every GLPI location becomes a site, keyed by its id, with its parent as the site's
    parent; devices are keyed by their id and reached at their first address.
    """
    loc = seeded.locations
    device_sites = {
        "edge-router-1": "ams01",
        "core-switch-1": "ams01",
        "edge-router-2": "lon01",
        "branch-switch-1": "lon01",
    }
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
            "glpi.vlan": frozenset(seeded.vlans.values()),
            "glpi.ip_network": frozenset(seeded.networks.values()),
            "glpi.computer": frozenset(seeded.computers.values()),
            "glpi.state": frozenset({seeded.state, seeded.retired}),
            "glpi.entity": frozenset({"0", seeded.branch}),
            "glpi.phone": frozenset(seeded.phones.values()),
            "glpi.printer": frozenset(seeded.printers.values()),
            "glpi.rack": frozenset(seeded.racks.values()),
            "glpi.rack_item": frozenset(seeded.rack_items.values()),
        },
    )


class TestGlpiProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        return lambda: glpi_provider(PROVIDER_ID)

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def device_object_type(self) -> str:
        return "glpi.network_equipment"

    @pytest.fixture
    def broken_provider(self) -> GlpiInventoryProvider:
        return glpi_provider(PROVIDER_ID, token=WRONG_TOKEN)

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        # Every token: an error must not echo the one it rejected either.
        return (glpi_seed.USER_TOKEN, glpi_seed.APP_TOKEN, WRONG_TOKEN)

    @pytest.mark.parametrize(("token", "app_token"), [(WRONG_TOKEN, None), (None, WRONG_APP_TOKEN)])
    async def test_a_wrong_token_is_refused_by_glpi(self, seeded, token, app_token):
        """GLPI refuses a wrong user token with 401 and a wrong app token with 400."""
        provider = glpi_provider(PROVIDER_ID, token=token, app_token=app_token)
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects(
                "glpi.network_equipment",
                limit=1,
                context=context(provider, "auto_sync_objects:glpi.network_equipment"),
            )
        envelope = raised.value.envelope
        assert envelope.code == ProviderErrorCode.AUTH_FAILED
        assert envelope.safe_details["source_detail"].startswith("ERROR_")
        for secret in (WRONG_TOKEN, WRONG_APP_TOKEN, glpi_seed.APP_TOKEN):
            assert secret not in str(envelope.to_dict())

    async def test_filters_narrow_the_device_family(self, seeded):
        """A configured rule reaches GLPI as a searchText GLPI itself applies."""
        provider = glpi_provider(
            PROVIDER_ID,
            inventory_filter={
                "queries": {
                    "glpi.network_equipment": [
                        {"field": "name", "lookup": "starts_with", "value": "edge-"}
                    ]
                }
            },
        )
        objects = await provider.list_objects(
            "glpi.network_equipment", context=context(provider, "preview")
        )
        assert {o.name for o in objects} == {"edge-router-1", "edge-router-2"}
        # A device the rules leave out is not found by id either.
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(
                "glpi.network_equipment",
                seeded.devices["core-switch-1"],
                context=context(provider, "get_object"),
            )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_an_unknown_filter_field_fails_the_read(self, seeded):
        provider = glpi_provider(
            PROVIDER_ID,
            inventory_filter={
                "queries": {"glpi.network_equipment": [{"field": "no_such_column", "value": "x"}]}
            },
        )
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects(
                "glpi.network_equipment", context=context(provider, "preview")
            )
        assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY

    async def test_templates_and_the_trash_are_not_read(self, seeded):
        provider = glpi_provider(PROVIDER_ID)
        objects = await provider.list_objects(
            "glpi.network_equipment", context=context(provider, "preview")
        )
        assert {o.external_id for o in objects} == set(seeded.devices.values())
        for hidden in (seeded.template, seeded.trashed):
            with pytest.raises(InventoryProviderError) as raised:
                await provider.get_object(
                    "glpi.network_equipment", hidden, context=context(provider, "get_object")
                )
            assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_device_attributes_carry_names_and_addresses(self, seeded):
        provider = glpi_provider(PROVIDER_ID)
        obj = await provider.get_object(
            "glpi.network_equipment",
            seeded.devices["edge-router-1"],
            context=context(provider, "get_object"),
        )
        attributes = obj.attributes
        assert attributes["status"] == "Production"
        assert attributes["location"] == "Amsterdam DC"
        assert attributes["manufacturer"] == "Example"
        assert attributes["model"] == "Router 1000"
        assert attributes["type"] == "Router"
        assert attributes["serial"] == "SN-edge-router-1"
        assert attributes["asset_tag"] == "AT-edge-router-1"
        assert attributes["primary_ip4"] == "192.0.2.1"
        assert attributes["primary_ip6"] == f"2001:db8::{seeded.devices['edge-router-1']}"
        assert attributes["ip_addresses"] == [
            "192.0.2.1",
            f"2001:db8::{seeded.devices['edge-router-1']}",
        ]
        edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
        assert edges["location"] == seeded.locations["ams01"]
        assert edges["status"] == seeded.state
        assert edges["model"] == seeded.model
        assert obj.descriptive["provider_url"].endswith(
            f"/front/networkequipment.form.php?id={seeded.devices['edge-router-1']}"
        )

    async def test_addresses_and_ports_link_to_their_asset(self, seeded):
        provider = glpi_provider(PROVIDER_ID)
        addresses = await provider.list_objects(
            "glpi.ip_address", context=context(provider, "preview")
        )
        by_address = {
            o.attributes["address"]: {e.rel: e.target_external_id for e in o.relationships}
            for o in addresses
        }
        assert by_address["192.0.2.1"]["network_equipment"] == seeded.devices["edge-router-1"]
        assert by_address["192.0.2.50"]["computer"] == seeded.computers["app-server-1"]
        ports = await provider.list_objects(
            "glpi.network_port", context=context(provider, "preview")
        )
        owners = {
            e.target_external_id
            for o in ports
            for e in o.relationships
            if e.rel == "network_equipment"
        }
        assert set(seeded.devices.values()) <= owners

    async def test_pages_of_one_read_everything_once(self, seeded):
        """Offset paging with Content-Range, one row a page."""
        provider = glpi_provider(PROVIDER_ID, page_size=1)
        pages = [
            page
            async for page in provider.iter_object_pages(
                "glpi.location", context=context(provider, "auto_sync_objects:glpi.location")
            )
        ]
        assert [len(page) for page in pages] == [1] * len(seeded.locations)
        assert sorted(o.external_id for page in pages for o in page) == sorted(
            seeded.locations.values()
        )

    async def test_phones_printers_and_racks_link_to_what_they_are_in(self, seeded):
        provider = glpi_provider(PROVIDER_ID)
        ctx = context(provider, "preview")
        [phone] = await provider.list_objects("glpi.phone", context=ctx)
        [printer] = await provider.list_objects("glpi.printer", context=ctx)
        [rack] = await provider.list_objects("glpi.rack", context=ctx)
        [mounted] = await provider.list_objects("glpi.rack_item", context=ctx)
        location = seeded.locations["ams01"]
        for obj, model, kind in (
            (phone, "PhoneModel", "PhoneType"),
            (printer, "PrinterModel", "PrinterType"),
            (rack, "RackModel", "RackType"),
        ):
            edges = {e.rel: e.target_external_id for e in obj.relationships}
            assert edges["location"] == location
            assert edges["status"] == seeded.state
            assert edges["manufacturer"] == seeded.manufacturer
            assert edges["model"] == seeded.dropdowns[model]
            assert edges["type"] == seeded.dropdowns[kind]
            assert edges["entity"] == "0"
            assert obj.attributes["location"] == "Amsterdam DC"
            assert obj.attributes["status"] == "Production"
            assert obj.attributes["manufacturer"] == "Example"
            assert obj.attributes["serial"] == f"SN-{obj.name}"
        assert phone.attributes["model"] == "Desk 100"
        assert phone.attributes["primary_ip4"] == "192.0.2.60"
        assert printer.attributes["type"] == "Laser"
        assert printer.attributes["primary_ip4"] == "192.0.2.70"
        assert rack.attributes["number_units"] == 42
        assert {e.rel: e.target_external_id for e in mounted.relationships} == {
            "rack": seeded.racks["rack-a1"],
            "network_equipment": seeded.devices["edge-router-1"],
        }
        assert mounted.attributes["rack"] == "rack-a1"
        assert mounted.attributes["position"] == 40
        # An address on a phone or a printer links to it.
        addresses = await provider.list_objects("glpi.ip_address", context=ctx)
        owners = {
            o.attributes["address"]: {e.rel: e.target_external_id for e in o.relationships}
            for o in addresses
        }
        assert owners["192.0.2.60"]["phone"] == phone.external_id
        assert owners["192.0.2.70"]["printer"] == printer.external_id

    async def test_a_configured_entity_scopes_every_read(self, seeded):
        devices = {name: pk for name, pk in seeded.devices.items() if name != "branch-switch-1"}

        async def read(**config) -> set[str]:
            provider = glpi_provider(PROVIDER_ID, **config)
            objects = await provider.list_objects(
                "glpi.network_equipment", context=context(provider, "preview")
            )
            return {o.external_id for o in objects if o.external_id in seeded.devices.values()}

        assert await read() == set(seeded.devices.values())
        assert await read(entity_id=0) == set(seeded.devices.values())
        assert await read(entity_id=0, entity_recursive=False) == set(devices.values())
        assert await read(entity_id=int(seeded.branch)) == {seeded.devices["branch-switch-1"]}
        provider = glpi_provider(PROVIDER_ID)
        [branch] = [
            o
            for o in await provider.list_objects("glpi.entity", context=context(provider, "x"))
            if o.external_id == seeded.branch
        ]
        assert {e.rel: e.target_external_id for e in branch.relationships} == {"parent": "0"}
        switch = await provider.get_object(
            "glpi.network_equipment",
            seeded.devices["branch-switch-1"],
            context=context(provider, "get_object"),
        )
        assert {e.rel: e.target_external_id for e in switch.relationships}["entity"] == (
            seeded.branch
        )

    async def test_an_entity_glpi_has_not_got_fails_the_read(self, seeded):
        provider = glpi_provider(PROVIDER_ID, entity_id=999_999)
        with pytest.raises(InventoryProviderError) as raised:
            await provider.list_objects("glpi.location", context=context(provider, "preview"))
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_a_delta_read_returns_edits_and_leaves_old_rows_out(self, seeded):
        """Markers are UTC from GLPI's own clock, whatever zone GLPI runs in.

        GLPI takes a ``date_mod`` on add, so one manufacturer is made a year old; the
        other is new. A delta read from the newest marker returns the new one and not
        the old one, until the old one is edited.
        """
        made: list[str] = []
        try:
            with glpi_seed.client() as api:
                old = glpi_seed.create(
                    api, "Manufacturer", {"name": "Old vendor", "date_mod": "2025-01-01 00:00:00"}
                )
                made.append(old)
                new = glpi_seed.create(api, "Manufacturer", {"name": "New vendor"})
                made.append(new)
            provider = glpi_provider(PROVIDER_ID)
            before = await read_family(provider, "glpi.manufacturer")
            markers = {o.external_id: o.source_version.get("marker") for o in before}
            # The new row's marker is now, in UTC, by the test's own clock too.
            stamp = datetime.strptime(str(markers[new]), "%Y-%m-%dT%H:%M:%SZ")
            assert abs(stamp - datetime.now(UTC).replace(tzinfo=None)) < timedelta(minutes=10)
            since = max(str(m) for m in markers.values() if m)

            delta = await read_family(glpi_provider(PROVIDER_ID), "glpi.manufacturer", since=since)
            got = {o.external_id for o in delta}
            assert new in got
            assert old not in got

            with glpi_seed.client() as api:
                api.put(f"Manufacturer/{old}", json={"input": {"comment": "edited"}})
            delta = await read_family(glpi_provider(PROVIDER_ID), "glpi.manufacturer", since=since)
            assert {new, old} <= {o.external_id for o in delta}
        finally:
            with glpi_seed.client() as api:
                glpi_seed.purge(api, "Manufacturer", made)
