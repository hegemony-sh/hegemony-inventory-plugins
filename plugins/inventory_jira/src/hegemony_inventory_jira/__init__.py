# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Jira Assets inventory provider plugin."""

from typing import Any

from hegemony_inventory_sdk import (
    SDK_ABI_VERSION,
    Capability,
    InventoryPluginRegistry,
    PlatformServices,
    ResourceType,
)

from .config import JiraProviderConfig
from .provider import JiraInventoryProvider


def build_jira_provider(
    *, provider_id: str, config: dict[str, Any], services: PlatformServices
) -> JiraInventoryProvider:
    return JiraInventoryProvider(provider_id=provider_id, config=config, services=services)


def register(registry: InventoryPluginRegistry) -> None:
    """Entry point for the ``hegemony.inventory_plugins`` group.

    Assets has no fixed data model, so no object type is registered here: every family
    comes from discovering a configured provider, and the platform keeps what it found.
    """
    if registry.api_version != SDK_ABI_VERSION:
        raise RuntimeError(
            f"Jira inventory plugin requires SDK ABI {SDK_ABI_VERSION}; "
            f"platform provides {registry.api_version}"
        )
    registry.register_provider_type(
        provider_type="jira",
        display_name="Jira Assets",
        description=(
            "Read the object types of Jira Assets schemas as object families, with "
            "devices and sites projected from the types you name"
        ),
        capabilities=[
            Capability.READ.value,
            Capability.QUERY.value,
            Capability.DISCOVER.value,
            Capability.DELTA.value,
        ],
        supported_resources=[ResourceType.DEVICE.value, ResourceType.SITE.value],
        factory=build_jira_provider,
        config_model=JiraProviderConfig,
        default_config={"verify_tls": True, "timeout_seconds": 10.0, "auth_type": "basic"},
    )


__all__ = ["JiraInventoryProvider", "register"]
