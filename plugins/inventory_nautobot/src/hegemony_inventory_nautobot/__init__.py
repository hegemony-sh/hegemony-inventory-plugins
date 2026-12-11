# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Nautobot inventory provider plugin."""

from typing import Any

from hegemony_inventory_sdk import (
    SDK_ABI_VERSION,
    Capability,
    InventoryPluginRegistry,
    PlatformServices,
    ResourceType,
)

from .catalogue import ALL_OBJECT_TYPE_IDS, object_type_specs
from .config import NautobotProviderConfig
from .provider import NautobotInventoryProvider


def build_nautobot_provider(
    *, provider_id: str, config: dict[str, Any], services: PlatformServices
) -> NautobotInventoryProvider:
    return NautobotInventoryProvider(provider_id=provider_id, config=config, services=services)


def register(registry: InventoryPluginRegistry) -> None:
    """Entry point for the ``hegemony.inventory_plugins`` group.

    Every family in the catalogue is registered and declared as a supported resource, so
    the platform's own object-type selection is the only say in what a provider reads.
    """
    if registry.api_version != SDK_ABI_VERSION:
        raise RuntimeError(
            f"Nautobot inventory plugin requires SDK ABI {SDK_ABI_VERSION}; "
            f"platform provides {registry.api_version}"
        )
    for spec in object_type_specs():
        registry.register_object_type(spec)
    registry.register_provider_type(
        provider_type="nautobot",
        display_name="Nautobot",
        description=(
            "Read devices, locations and Nautobot's IPAM, circuit, tenancy and "
            "virtualization families"
        ),
        capabilities=[
            Capability.READ.value,
            Capability.QUERY.value,
            Capability.DISCOVER.value,
            Capability.DELTA.value,
        ],
        supported_resources=[
            ResourceType.DEVICE.value,
            ResourceType.SITE.value,
            *ALL_OBJECT_TYPE_IDS,
        ],
        factory=build_nautobot_provider,
        config_model=NautobotProviderConfig,
        default_config={"verify_tls": True, "timeout_seconds": 10.0},
    )


__all__ = ["NautobotInventoryProvider", "register"]
