# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ServiceNow CMDB inventory provider plugin."""

from typing import Any

from hegemony_inventory_sdk import (
    SDK_ABI_VERSION,
    Capability,
    InventoryPluginRegistry,
    PlatformServices,
    ResourceType,
)

from .catalogue import ALL_OBJECT_TYPE_IDS, object_type_specs
from .config import ServiceNowProviderConfig
from .provider import ServiceNowInventoryProvider


def build_servicenow_provider(
    *, provider_id: str, config: dict[str, Any], services: PlatformServices
) -> ServiceNowInventoryProvider:
    return ServiceNowInventoryProvider(provider_id=provider_id, config=config, services=services)


def register(registry: InventoryPluginRegistry) -> None:
    """Entry point for the ``hegemony.inventory_plugins`` group.

    Every family in the catalogue is registered and declared as a supported resource, so
    the platform's own object-type selection is the only say in what a provider reads.
    """
    if registry.api_version != SDK_ABI_VERSION:
        raise RuntimeError(
            f"ServiceNow inventory plugin requires SDK ABI {SDK_ABI_VERSION}; "
            f"platform provides {registry.api_version}"
        )
    for spec in object_type_specs():
        registry.register_object_type(spec)
    registry.register_provider_type(
        provider_type="servicenow",
        display_name="ServiceNow",
        description=(
            "Read network gear, servers, locations and other CMDB tables over the "
            "ServiceNow Table API"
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
        factory=build_servicenow_provider,
        config_model=ServiceNowProviderConfig,
        default_config={"verify_tls": True, "timeout_seconds": 10.0},
    )


__all__ = ["ServiceNowInventoryProvider", "register"]
