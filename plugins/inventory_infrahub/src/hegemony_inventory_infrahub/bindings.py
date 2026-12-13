# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Projection bindings for one provider, built from that provider's own config.

Infrahub has no fixed data model: which kind holds devices and which hold sites is the
operator's to say, by kind. A kind's family id follows from the kind alone (see
:mod:`.naming`), so the bindings are rebuilt from the current config on every sync and
a changed status map or attribute name takes effect without discovering again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from hegemony_inventory_sdk import ObjectTypeSpec, ProjectionBinding

from .config import InfrahubProviderConfig, InfrahubSiteBinding
from .naming import attribute_key, family_id

__all__ = ["BindingPlan", "check_names", "plan_bindings"]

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
    """The bindings, and why a kind the config names got none."""

    bindings: tuple[ProjectionBinding, ...]
    warnings: tuple[str, ...]
    #: The ``sites`` entry each bound site family came from.
    sites: Mapping[str, InfrahubSiteBinding] = field(default_factory=dict)


def _key(name: str | None) -> str | None:
    return attribute_key(name) if name else None


def _device_binding(config: InfrahubProviderConfig, family: str) -> ProjectionBinding:
    device = config.device
    hostname = _key(device.management_address)
    fallbacks = tuple(attribute_key(name) for name in device.management_address_fallbacks)
    status = _key(device.status)
    role = _key(device.role)
    transforms: dict[str, list[str]] = {}
    if status:
        transforms["maintenance_state"] = ["lower"]
    if hostname or fallbacks:
        # An IPHost attribute, or an address object's label, carries its prefix length.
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
        descriptive={"kind": "kind"},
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


def _site_binding(site: InfrahubSiteBinding, family: str) -> ProjectionBinding:
    return ProjectionBinding(
        target="site",
        object_type=family,
        parent_edge=_key(site.parent),
        location=_key(site.address),
        descriptive={"kind": "kind"},
        # Infrahub ids are unique across kinds, but every site family needs a prefix of
        # its own; the family id is one that cannot clash.
        external_id_prefix=f"{family}:",
    )


def plan_bindings(config: InfrahubProviderConfig, *, object_types: Iterable[str]) -> BindingPlan:
    """The bindings for the families in ``object_types``, in a stable order."""
    families = set(object_types)
    bindings: list[ProjectionBinding] = []
    warnings: list[str] = []
    device_family: str | None = None
    if config.device.kinds:
        for kind in config.device.kinds:
            family = family_id(kind)
            if family in families:
                device_family = family
                bindings.append(_device_binding(config, family))
                break
        else:
            warnings.append(
                f"none of the device kinds {', '.join(config.device.kinds)} was discovered; "
                "no devices are projected."
            )
    bound = {device_family} if device_family else set()
    sites: dict[str, InfrahubSiteBinding] = {}
    for site in config.sites:
        family = family_id(site.kind)
        if family not in families:
            if config.sites_configured:
                warnings.append(f"site kind {site.kind} was not discovered.")
            continue
        if family in bound:
            continue
        bound.add(family)
        sites[family] = site
        bindings.append(_site_binding(site, family))
    if config.sites_configured and config.sites and not sites:
        warnings.append("no site kind was discovered; no sites are projected.")
    return BindingPlan(tuple(bindings), tuple(warnings), sites)


def check_names(
    config: InfrahubProviderConfig,
    plan: BindingPlan,
    specs: Mapping[str, ObjectTypeSpec],
) -> tuple[str, ...]:
    """Warnings for configured names a bound kind does not have, and for parents and
    sites that point at a family no site binding projects."""
    warnings: list[str] = []
    site_families = {b.object_type for b in plan.bindings if b.target == "site"}
    for binding in plan.bindings:
        spec = specs.get(binding.object_type)
        if spec is None:
            continue
        properties = spec.field_schema.get("properties") or {}
        targets = {rel.rel: rel.target_object_type for rel in spec.relationships}
        if binding.target == "device":
            device = config.device
            names = [
                device.management_address,
                *device.management_address_fallbacks,
                device.hostname,
                device.status,
                device.platform,
                device.serial,
                device.role,
                *config.field_map.values(),
            ]
            edges = [device.site]
        else:
            site = plan.sites.get(binding.object_type)
            names = [site.address] if site else []
            edges = [site.parent] if site else []
        for name in dict.fromkeys(n for n in names if n):
            if attribute_key(name) not in properties:
                warnings.append(f"{binding.object_type} has no attribute {name!r}")
        for name in (n for n in edges if n):
            key = attribute_key(name)
            if key not in targets and key not in properties and name == "parent":
                continue  # the root of a hierarchy: a kind with no parent above it
            if key not in targets:
                warnings.append(
                    f"{binding.object_type}.{name} is not a relationship to a discovered kind"
                    if key in properties
                    else f"{binding.object_type} has no relationship {name!r}"
                )
            elif targets[key] not in site_families:
                warnings.append(
                    f"{binding.object_type}.{name} points at {targets[key]}, which no site "
                    "binding projects; bind its kind as a site too"
                )
    return tuple(warnings)
