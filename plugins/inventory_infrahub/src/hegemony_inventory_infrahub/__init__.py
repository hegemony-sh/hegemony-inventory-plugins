# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Infrahub inventory provider plugin."""

from typing import Any

from hegemony_inventory_sdk import (
    SDK_ABI_VERSION,
    Capability,
    InventoryPluginRegistry,
    PlatformServices,
    ResourceType,
)

from .config import InfrahubProviderConfig
from .provider import InfrahubInventoryProvider


def build_infrahub_provider(
    *, provider_id: str, config: dict[str, Any], services: PlatformServices
) -> InfrahubInventoryProvider:
    return InfrahubInventoryProvider(provider_id=provider_id, config=config, services=services)


def register(registry: InventoryPluginRegistry) -> None:
    """Entry point for the ``hegemony.inventory_plugins`` group.

    Infrahub's data model is the operator's own schema, so no object type is registered
    here: every family comes from discovering a configured provider, and the platform
    keeps what it found.
    """
    if registry.api_version != SDK_ABI_VERSION:
        raise RuntimeError(
            f"Infrahub inventory plugin requires SDK ABI {SDK_ABI_VERSION}; "
            f"platform provides {registry.api_version}"
        )
    registry.register_provider_type(
        provider_type="infrahub",
        display_name="Infrahub",
        description=(
            "Read the node kinds of an Infrahub schema as object families, with devices "
            "and sites projected from the kinds you name"
        ),
        capabilities=[
            Capability.READ.value,
            Capability.QUERY.value,
            Capability.DISCOVER.value,
            Capability.DELTA.value,
        ],
        supported_resources=[ResourceType.DEVICE.value, ResourceType.SITE.value],
        factory=build_infrahub_provider,
        config_model=InfrahubProviderConfig,
        default_config={"verify_tls": True, "timeout_seconds": 30.0, "branch": "main"},
    )


__all__ = ["InfrahubInventoryProvider", "build_infrahub_provider", "register"]
