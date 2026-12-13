# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Shared setup for the tests that need a live NetBox, Nautobot, GLPI or Infrahub.

``scripts/run_netbox_integration.py`` starts one and sets ``NETBOX_URL`` and
``NETBOX_TOKEN``; without them every NetBox test here is skipped, so a plain
``pytest`` stays offline. The Nautobot tests skip themselves the same way on
``NAUTOBOT_URL`` and ``NAUTOBOT_TOKEN``, and the GLPI tests on ``GLPI_URL``,
``GLPI_USER_TOKEN`` and ``GLPI_APP_TOKEN``, and the Infrahub tests on ``INFRAHUB_URL``
and ``INFRAHUB_TOKEN``. Each source's provider is built here, for
its contract and large-data modules alike.
"""

from __future__ import annotations

import pytest

from hegemony_inventory_glpi import GlpiInventoryProvider
from hegemony_inventory_infrahub import InfrahubInventoryProvider
from hegemony_inventory_nautobot import NautobotInventoryProvider
from hegemony_inventory_netbox import NetBoxInventoryProvider
from hegemony_inventory_sdk import InventoryLimits
from tests.integration import glpi_seed, infrahub_seed, nautobot_seed, netbox_seed
from tests.inventory_fakes import FakePlatformServices

TOKEN_REF = "{{ secret('vault://inventory/netbox/token') }}"
NAUTOBOT_TOKEN_REF = "{{ secret('vault://inventory/nautobot/token') }}"
GLPI_TOKEN_REF = "{{ secret('vault://inventory/glpi/user-token') }}"
GLPI_APP_TOKEN_REF = "{{ secret('vault://inventory/glpi/app-token') }}"
INFRAHUB_TOKEN_REF = "{{ secret('vault://inventory/infrahub/token') }}"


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


def glpi_provider(
    provider_id: str,
    *,
    token: str | None = None,
    app_token: str | None = None,
    max_provider_pages: int = 100,
    **config,
) -> GlpiInventoryProvider:
    return GlpiInventoryProvider(
        provider_id=provider_id,
        config={
            "url": glpi_seed.URL,
            "token_ref": GLPI_TOKEN_REF,
            "app_token_ref": GLPI_APP_TOKEN_REF,
            **config,
        },
        services=FakePlatformServices(
            token=glpi_seed.USER_TOKEN if token is None else token,
            secrets={GLPI_APP_TOKEN_REF: glpi_seed.APP_TOKEN if app_token is None else app_token},
            provider_id=provider_id,
            provider_type="glpi",
            limits=InventoryLimits(
                max_provider_pages=max_provider_pages,
                max_run_targets=100_000,
                max_preview_devices=500,
            ),
        ),
    )


def infrahub_provider(
    provider_id: str,
    *,
    token: str | None = None,
    max_provider_pages: int = 100,
    **config,
) -> InfrahubInventoryProvider:
    return InfrahubInventoryProvider(
        provider_id=provider_id,
        config={
            "url": infrahub_seed.URL,
            "token_ref": INFRAHUB_TOKEN_REF,
            # The runner publishes Infrahub on the loopback address over plain HTTP.
            "allow_insecure_auth": infrahub_seed.URL.startswith("http://"),
            **config,
        },
        services=FakePlatformServices(
            token=infrahub_seed.TOKEN if token is None else token,
            provider_id=provider_id,
            provider_type="infrahub",
            limits=InventoryLimits(
                max_provider_pages=max_provider_pages,
                max_run_targets=100_000,
                max_preview_devices=500,
            ),
        ),
    )
