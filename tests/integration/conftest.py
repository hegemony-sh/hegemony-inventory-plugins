# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared setup for the tests that need a live NetBox or Nautobot.

``scripts/run_netbox_integration.py`` starts one and sets ``NETBOX_URL`` and
``NETBOX_TOKEN``; without them every NetBox test here is skipped, so a plain
``pytest`` stays offline. The Nautobot tests skip themselves the same way on
``NAUTOBOT_URL`` and ``NAUTOBOT_TOKEN``. Each source's provider is built here, for its
contract and large-data modules alike.
"""

from __future__ import annotations

import pytest

from hegemony_inventory_nautobot import NautobotInventoryProvider
from hegemony_inventory_netbox import NetBoxInventoryProvider
from hegemony_inventory_sdk import InventoryLimits
from tests.integration import nautobot_seed, netbox_seed
from tests.inventory_fakes import FakePlatformServices

TOKEN_REF = "{{ secret('vault://inventory/netbox/token') }}"
NAUTOBOT_TOKEN_REF = "{{ secret('vault://inventory/nautobot/token') }}"


def pytest_collection_modifyitems(config, items):
    if netbox_seed.URL and netbox_seed.TOKEN:
        return
    skip = pytest.mark.skip(
        reason="needs NETBOX_URL and NETBOX_TOKEN; see run_netbox_integration.py"
    )
    for item in items:
        # Other sources' modules skip themselves on their own variables.
        if "integration" in item.keywords and item.path.name.startswith("test_netbox"):
            item.add_marker(skip)


def netbox_provider(
    provider_id: str,
    *,
    token: str | None = None,
    max_provider_pages: int = 100,
    **config,
) -> NetBoxInventoryProvider:
    return NetBoxInventoryProvider(
        provider_id=provider_id,
        config={"url": netbox_seed.URL, "token_ref": TOKEN_REF, **config},
        services=FakePlatformServices(
            token=netbox_seed.TOKEN if token is None else token,
            provider_id=provider_id,
            provider_type="netbox",
            limits=InventoryLimits(
                max_provider_pages=max_provider_pages,
                max_run_targets=100_000,
                max_preview_devices=500,
            ),
        ),
    )


def nautobot_provider(
    provider_id: str,
    *,
    token: str | None = None,
    max_provider_pages: int = 100,
    **config,
) -> NautobotInventoryProvider:
    return NautobotInventoryProvider(
        provider_id=provider_id,
        config={"url": nautobot_seed.URL, "token_ref": NAUTOBOT_TOKEN_REF, **config},
        services=FakePlatformServices(
            token=nautobot_seed.TOKEN if token is None else token,
            provider_id=provider_id,
            provider_type="nautobot",
            limits=InventoryLimits(
                max_provider_pages=max_provider_pages,
                max_run_targets=100_000,
                max_preview_devices=500,
            ),
        ),
    )
