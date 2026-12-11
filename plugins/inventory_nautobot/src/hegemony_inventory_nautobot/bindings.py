# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Projection bindings for one provider, built from that provider's own config.

A binding says which stored family becomes the platform's devices or sites, and which
attribute fills which column. Which status means "in maintenance", which custom field
holds an SSH credential reference and how tags are prefixed are choices an operator
makes per provider, and the binding is the only thing that carries them to the
platform, so they are applied here rather than frozen into the catalogue.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace

from hegemony_inventory_sdk import ProjectionBinding

from .catalogue import DEVICE_BINDING, DEVICE_TYPE_ID, LOCATION_BINDING, LOCATION_TYPE_ID
from .config import NautobotProviderConfig

__all__ = ["bindings_for"]

#: ``field_map`` keys whose value is a path to a text attribute, and the binding key.
_SECRET_REF_KEYS: Mapping[str, str] = {
    "access_config.ssh.username_ref": "ssh.username_ref",
    "access_config.ssh.password_ref": "ssh.password_ref",
    "access_config.ssh.private_key_ref": "ssh.private_key_ref",
    "access_config.enable.password_ref": "enable.password_ref",
}
#: ``field_map`` keys whose value is the path of a boolean attribute, likewise.
_ACCESS_FLAG_KEYS: Mapping[str, str] = {
    "access_config.ssh.allow_legacy_ssh": "ssh.allow_legacy_ssh",
}


def _device_binding(config: NautobotProviderConfig) -> ProjectionBinding:
    field_map = config.field_map
    return replace(
        DEVICE_BINDING,
        # Statuses left out of the map stay active, which is what an empty map means.
        maintenance_state_map={"*": "active", **config.status_map},
        secret_refs={
            target: path for key, target in _SECRET_REF_KEYS.items() if (path := field_map.get(key))
        },
        access_flags={
            target: path
            for key, target in _ACCESS_FLAG_KEYS.items()
            if (path := field_map.get(key))
        },
        default_access_config=dict(config.default_access_config),
        tag_prefix=config.tag_key_prefix,
    )


def bindings_for(
    config: NautobotProviderConfig, *, object_types: Iterable[str]
) -> tuple[ProjectionBinding, ...]:
    """The bindings for the families in ``object_types``, in a stable order.

    A binding for a family the provider does not read would project from rows that
    never arrive, so only families named here are bound. Without locations, devices
    still project; they simply hang from no site.
    """
    wanted = set(object_types)
    bindings: list[ProjectionBinding] = []
    if DEVICE_TYPE_ID in wanted:
        bindings.append(_device_binding(config))
    if LOCATION_TYPE_ID in wanted:
        bindings.append(LOCATION_BINDING)
    return tuple(bindings)
