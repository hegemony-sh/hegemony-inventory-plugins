# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The NetBox provider through the shared contract, against a real NetBox.

``scripts/run_netbox_integration.py`` starts NetBox; this module fills it through the
REST API once per run and replays the platform's flows against it. A NetBox release
that changes what the provider reads fails here, not in an operator's sync.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from hegemony_inventory_netbox import NetBoxInventoryProvider
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
)
from tests.integration import netbox_seed
from tests.integration.conftest import netbox_provider

pytestmark = pytest.mark.integration

PROVIDER_ID = "netbox:contract"


@pytest.fixture(scope="module")
def seeded() -> Iterator[netbox_seed.Seeded]:
    with netbox_seed.client() as api:
        seeded = netbox_seed.seed_contract_data(api)
    yield seeded
    with netbox_seed.client() as api:
        netbox_seed.delete_seeded(api, seeded)


def expected_inventory(seeded: netbox_seed.Seeded) -> ExpectedInventory:
    """What the seed holds, keyed as the provider reports it.

    NetBox's regions become the site tree (``region:<id>``) and its sites keep their
    slugs; devices are keyed by their NetBox id and reached at their primary address.
    """
    region = {slug: f"region:{pk}" for slug, pk in seeded.regions.items()}
    device_sites = {"edge-router-1": "ams01", "core-switch-1": "ams01", "edge-router-2": "lon01"}
    return ExpectedInventory(
        devices={
            str(pk): ExpectedDevice(name, seeded.device_ips[name], device_sites[name])
            for name, pk in seeded.devices.items()
        },
        sites={
            region["emea"]: ExpectedSite("EMEA"),
            region["nl"]: ExpectedSite("Netherlands", region["emea"]),
            "ams01": ExpectedSite("Amsterdam DC", region["nl"]),
            "lon01": ExpectedSite("London DC", region["emea"]),
        },
        objects={
            "vlan": frozenset(str(pk) for pk in seeded.vlans.values()),
            "ip_prefix": frozenset(str(pk) for pk in seeded.prefixes.values()),
            "tenant": frozenset({str(seeded.tenant)}),
        },
    )


class TestNetBoxProviderContract(InventoryProviderContract):
    @pytest.fixture
    def make_provider(self, seeded):
        return lambda: netbox_provider(PROVIDER_ID)

    @pytest.fixture
    def expected(self, seeded) -> ExpectedInventory:
        return expected_inventory(seeded)

    @pytest.fixture
    def broken_provider(self, seeded) -> NetBoxInventoryProvider:
        # A token NetBox never issued, shaped like the real one so the same auth
        # scheme is tried.
        wrong = (
            "nbt_" + "0" * 12 + "." + "1" * 40 if netbox_seed.TOKEN.startswith("nbt_") else "2" * 40
        )
        return netbox_provider(PROVIDER_ID, token=wrong)

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        token = netbox_seed.TOKEN
        return (token, token.rsplit(".", 1)[-1]) if "." in token else (token,)
