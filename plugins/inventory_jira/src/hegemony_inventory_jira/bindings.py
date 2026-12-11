# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Projection bindings for one provider, built from that provider's own config.

Assets has no fixed data model, so which object type holds devices and which hold sites
is the operator's to say, by name. A name is matched against the discovered families by
its key (see :mod:`.naming`): ``Network Device`` matches ``jira.<any schema>.network_device``,
and ``HNET/Network Device`` matches only ``jira.hnet.network_device``.

Everything here is rebuilt from the current config on every sync, so a changed status
map or attribute name takes effect without discovering again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from hegemony_inventory_sdk import ProjectionBinding

from .config import JiraDeviceBinding, JiraProviderConfig, JiraSiteBinding
from .naming import family_id, slug

__all__ = ["BindingPlan", "plan_bindings"]

#: ``field_map`` keys whose value is the name of a text attribute, and the binding key.
_SECRET_REF_KEYS: Mapping[str, str] = {
    "access_config.ssh.username_ref": "ssh.username_ref",
    "access_config.ssh.password_ref": "ssh.password_ref",
    "access_config.ssh.private_key_ref": "ssh.private_key_ref",
    "access_config.enable.password_ref": "enable.password_ref",
}
#: ``field_map`` keys whose value is the name of a boolean attribute, likewise.
_ACCESS_FLAG_KEYS: Mapping[str, str] = {
    "access_config.ssh.allow_legacy_ssh": "ssh.allow_legacy_ssh",
}


@dataclass(frozen=True, slots=True)
class BindingPlan:
    """The bindings, and why an object type the config names got none."""

    bindings: tuple[ProjectionBinding, ...]
    warnings: tuple[str, ...]


def _matches(name: str, families: Iterable[str]) -> list[str]:
    """The families an object-type name in the config refers to."""
    schema, sep, type_name = name.strip().rpartition("/")
    if sep:
        wanted = family_id(schema.strip(), slug(type_name))
        return [family for family in families if family == wanted]
    key = slug(type_name)
    return sorted(family for family in families if family.split(".", 2)[2] == key)


def _key(name: str | None) -> str | None:
    if name is None or not name.strip():
        return None
    return slug(name) or None


def _device_binding(config: JiraProviderConfig, family: str) -> ProjectionBinding:
    device: JiraDeviceBinding = config.device
    hostname = _key(device.management_address)
    fallbacks = tuple(key for name in device.management_address_fallbacks if (key := _key(name)))
    status = _key(device.status)
    role = _key(device.role)
    transforms: dict[str, list[str]] = {}
    if status:
        # Status names are an operator's free text, so they are compared lower-cased.
        transforms["maintenance_state"] = ["lower"]
    if hostname or fallbacks:
        # An IP Address attribute is plain, but a text one often carries a prefix.
        transforms["hostname"] = ["strip", "host"]
    field_map = config.field_map
    return ProjectionBinding(
        target="device",
        object_type=family,
        hostname=hostname,
        hostname_fallbacks=fallbacks,
        device_hostname=_key(device.hostname),
        platform=_key(device.platform),
        serial=_key(device.serial),
        site_edge=_key(device.site),
        maintenance_state=status,
        # Statuses left out of the map stay active, which is what an empty map means.
        maintenance_state_map={"*": "active", **config.status_map} if status else {},
        tags={"role": role} if role else {},
        descriptive={"object_key": "object_key"},
        secret_refs={
            target: key
            for config_key, target in _SECRET_REF_KEYS.items()
            if (key := _key(field_map.get(config_key)))
        },
        access_flags={
            target: key
            for config_key, target in _ACCESS_FLAG_KEYS.items()
            if (key := _key(field_map.get(config_key)))
        },
        default_access_config=dict(config.default_access_config),
        transforms=transforms,
    )


def _site_binding(site: JiraSiteBinding, family: str) -> ProjectionBinding:
    return ProjectionBinding(
        target="site",
        object_type=family,
        parent_edge=_key(site.parent),
        location=_key(site.address),
        descriptive={"object_key": "object_key"},
        # Assets ids are unique across a workspace, but every site family needs a prefix
        # of its own; the family id is one that cannot clash.
        external_id_prefix=f"{family}:",
    )


def plan_bindings(config: JiraProviderConfig, *, object_types: Iterable[str]) -> BindingPlan:
    """The bindings for the families in ``object_types``, in a stable order."""
    families = sorted(set(object_types))
    bindings: list[ProjectionBinding] = []
    warnings: list[str] = []
    device_family: str | None = None
    if config.device.object_type and config.device.object_type.strip():
        found = _matches(config.device.object_type, families)
        if len(found) == 1:
            device_family = found[0]
            bindings.append(_device_binding(config, device_family))
        elif found:
            warnings.append(
                f"device object type {config.device.object_type!r} matches "
                f"{', '.join(found)}; write it as SCHEMAKEY/Type to pick one. No devices "
                "are projected until it does."
            )
        else:
            warnings.append(
                f"device object type {config.device.object_type!r} is not in the "
                "configured schemas; no devices are projected."
            )
    bound = {device_family} if device_family else set()
    for site in config.sites:
        found = [family for family in _matches(site.object_type, families) if family not in bound]
        if not found:
            warnings.append(
                f"site object type {site.object_type!r} is not in the configured schemas."
            )
        for family in found:
            bound.add(family)
            bindings.append(_site_binding(site, family))
    return BindingPlan(tuple(bindings), tuple(warnings))
