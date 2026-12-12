# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Nautobot families this provider reads, and how each becomes an object.

Each :class:`NautobotObjectType` yields both halves of the wiring, so they cannot drift
apart: the provider reads the family's endpoint and maps each record with
:attr:`NautobotObjectType.mapping`, and ``register()`` hands the platform
:attr:`NautobotObjectType.spec` to list, search and render it with.

**Ids are prefixed ``nautobot.``.** The platform keeps one registry of object types for
every installed plugin and refuses a second registration of an id, so a Nautobot
``device`` and a NetBox ``device`` cannot share a name -- installing both would fail.

**Records are read at depth 1.** At depth 0 Nautobot serves a related object as its id
and nothing else, so a device's status, role, platform and location would arrive as
UUIDs. Depth 1 nests each related object once, which is what a stored row needs: the
name an operator reads, and the id an edge cites. Paths below are written for that shape
(``status.name``, ``location.id``).

**Edges cite UUIDs.** Every Nautobot object is keyed by a UUID, which is also its
external id here, so an edge and the row it reaches can never disagree about the key.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from hegemony_inventory_sdk import (
    ObjectFieldMapping,
    ObjectTypeRelationshipSpec,
    ObjectTypeSpec,
    ObjectTypeUIHints,
    ProjectionBinding,
    RelationshipMapping,
)

from .config import DEFAULT_STATUS_MAP

#: Every object-type id this plugin registers starts with this.
ID_PREFIX = "nautobot."


@dataclass(frozen=True, slots=True)
class Attr:
    """One stored attribute: where to read it, and what JSON type it has."""

    path: str
    json_type: str = "string"
    nullable: bool = True

    @property
    def schema(self) -> dict[str, Any]:
        return {"type": [self.json_type, "null"] if self.nullable else self.json_type}


def _text(path: str) -> Attr:
    return Attr(path, "string")


def _int(path: str) -> Attr:
    return Attr(path, "integer")


def _bool(path: str) -> Attr:
    return Attr(path, "boolean")


def _list(path: str) -> Attr:
    return Attr(path, "array")


def _json(path: str) -> Attr:
    return Attr(path, "object")


def _rel(rel: str, target: str, source: str) -> RelationshipMapping:
    return RelationshipMapping(rel=rel, target_object_type=ID_PREFIX + target, source=source)


#: Nautobot app label -> the group an operator sees it under in the type picker.
APP_GROUPS: Mapping[str, str] = MappingProxyType(
    {
        "circuits": "Circuits",
        "dcim": "DCIM",
        "ipam": "IPAM",
        "tenancy": "Tenancy",
        "virtualization": "Virtualization",
    }
)

#: Attributes every Nautobot object carries, read the same way on every family.
_COMMON: Mapping[str, Attr] = MappingProxyType(
    {
        "custom_fields": _json("custom_fields"),
        "last_updated": _text("last_updated"),
    }
)
_TAGGED: Mapping[str, Attr] = MappingProxyType({**_COMMON, "tags": _list("tags")})


@dataclass(frozen=True, slots=True)
class NautobotObjectType:
    """One Nautobot family: where to read it and how the platform should present it."""

    #: The id without :data:`ID_PREFIX`; :attr:`id` adds it.
    name: str
    endpoint: str
    app: str
    display_name: str
    plural: str
    description: str
    attributes: Mapping[str, Attr]
    name_field: str = "name"
    columns: tuple[str, ...] = ("name",)
    search_fields: tuple[str, ...] = ("name", "description")
    relationships: tuple[RelationshipMapping, ...] = ()
    #: How this family becomes a platform device or site, when it is one.
    binding: ProjectionBinding | None = None
    #: Filters always applied to this family's reads.
    base_query: str = ""
    query_schema: Mapping[str, Any] = field(default_factory=dict)
    #: Whether the endpoint filters on ``last_updated``. Component endpoints
    #: (interfaces) answer such a filter with 400 "Unknown filter field", so those
    #: families carry no delta marker and are always read in full.
    delta: bool = True
    #: Edges read from a list of related objects, one edge per element: ``source`` is
    #: the list's path and each element's ``id`` is the target. The SDK's mapping reads
    #: one target per edge, so these are applied by the provider after it.
    list_relationships: tuple[RelationshipMapping, ...] = ()
    #: Query parameters every read of this family sends, beside the filters: how the
    #: record is rendered, not which records are returned.
    read_params: tuple[tuple[str, str], ...] = ()
    #: The Django model name, where it is not :attr:`name` without underscores.
    model: str = ""
    #: Whether the endpoint filters on ``tenant`` (a tenant name or UUID), which is how
    #: a tenant scope reaches it. Set only where every supported release accepts it:
    #: a namespace has a tenant, but Nautobot 2.4 refuses the filter on namespaces.
    tenant_filter: bool = False
    #: The heading in the type picker, where it is not the app's catalogue group.
    group: str = ""

    @property
    def content_type(self) -> str:
        """The Django label Nautobot names this family by, e.g. ``dcim.devicetype``.

        Custom fields list the content types they apply to in this spelling.
        """
        return f"{self.app}.{self.model or self.name.replace('_', '')}"

    def with_attributes(self, extra: Mapping[str, Attr]) -> NautobotObjectType:
        """This family with ``extra`` attributes added; its own win where names meet."""
        if not extra:
            return self
        return replace(self, attributes={**extra, **self.attributes})

    @property
    def id(self) -> str:
        return ID_PREFIX + self.name

    @property
    def mapping(self) -> ObjectFieldMapping:
        return ObjectFieldMapping(
            object_type=self.id,
            identity="id",
            name_field=self.name_field,
            display_name_field="display",
            field_map={name: attr.path for name, attr in self.attributes.items()},
            relationships=self.relationships,
            # Everything a read needs, for a family that exists only in a discovery: an
            # app family is rebuilt from this mapping (see apps.py).
            source={
                "endpoint": self.endpoint,
                "base_query": self.base_query,
                "delta": "true" if self.delta else "false",
                "tenant_filter": "true" if self.tenant_filter else "false",
            },
        )

    @property
    def spec(self) -> ObjectTypeSpec:
        return ObjectTypeSpec(
            id=self.id,
            display_name=self.display_name,
            plural=self.plural,
            description=self.description,
            group=self.group or f"Nautobot {APP_GROUPS.get(self.app, self.app.upper())}",
            field_schema={
                "type": "object",
                "properties": {name: attr.schema for name, attr in self.attributes.items()},
            },
            query_schema=self.query_schema,
            identity_keys=("id",),
            relationships=tuple(
                ObjectTypeRelationshipSpec(
                    rel=relationship.rel, target_object_type=relationship.target_object_type
                )
                for relationship in (*self.relationships, *self.list_relationships)
            ),
            ui=ObjectTypeUIHints(columns=self.columns, search_fields=self.search_fields),
        )


#: The device binding before a provider's own choices are applied (see bindings.py).
#: Paths read the *stored* attributes, which the device mapping has already resolved:
#: ``primary_ip4`` is the address, not the nested object.
DEVICE_BINDING = ProjectionBinding(
    target="device",
    object_type=ID_PREFIX + "device",
    name="name",
    hostname="primary_ip4",
    hostname_fallbacks=("primary_ip6",),
    display_name="display",
    device_hostname="name",
    platform="platform",
    serial="serial",
    site_edge="location",
    maintenance_state="status",
    maintenance_state_map={"*": "active", **DEFAULT_STATUS_MAP},
    tags={"role": "role"},
    tag_list="tags",
    native_tags="tags",
    tag_prefix="tag:",
    descriptive={
        "asset_tag": "asset_tag",
        "rack": "rack",
        "position": "position",
        "tenant": "tenant",
        "device_type": "device_type",
        "mgmt_host_v6": "primary_ip6",
    },
    # Nautobot states a primary address as 10.0.0.1/24, which is the truth about the
    # interface and useless to a transport; the device column gets the host. Status
    # names are records with free-form capitalisation, so they are compared lower-cased.
    transforms={"hostname": ["host"], "maintenance_state": ["lower"]},
)

#: Every location becomes a site, nested by its own parent. Nautobot has one location
#: tree with operator-defined types (region, site, building, room...) where NetBox has
#: regions, site groups, sites and locations, so the whole tree is the site tree and a
#: device hangs from the location it is in.
LOCATION_BINDING = ProjectionBinding(
    target="site",
    object_type=ID_PREFIX + "location",
    name="name",
    parent_edge="parent",
    location="physical_address",
    tags={"location_type": "location_type"},
    descriptive={"facility": "facility", "description": "description"},
)


OBJECT_TYPES: tuple[NautobotObjectType, ...] = (
    NautobotObjectType(
        name="device",
        tenant_filter=True,
        endpoint="/api/dcim/devices/",
        app="dcim",
        display_name="Device",
        plural="Devices",
        description="Nautobot devices, as served by /api/dcim/devices/.",
        columns=("name", "status", "role", "device_type", "location", "platform"),
        search_fields=("name", "serial", "asset_tag"),
        attributes={
            "name": _text("name"),
            "display": _text("display"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "device_type": _text("device_type.model"),
            "device_type_display": _text("device_type.display"),
            "platform": _text("platform.network_driver"),
            "platform_name": _text("platform.name"),
            "serial": _text("serial"),
            "asset_tag": _text("asset_tag"),
            "location": _text("location.name"),
            "rack": _text("rack.name"),
            "position": _int("position"),
            "tenant": _text("tenant.name"),
            "primary_ip4": _text("primary_ip4.address"),
            "primary_ip6": _text("primary_ip6.address"),
            "software_version": _text("software_version.version"),
            "comments": _text("comments"),
            **_TAGGED,
        },
        relationships=(
            _rel("location", "location", "location.id"),
            _rel("device_type", "device_type", "device_type.id"),
            _rel("platform", "platform", "platform.id"),
            _rel("rack", "rack", "rack.id"),
            _rel("tenant", "tenant", "tenant.id"),
            _rel("primary_ip4", "ip_address", "primary_ip4.id"),
            _rel("primary_ip6", "ip_address", "primary_ip6.id"),
            _rel("virtual_chassis", "virtual_chassis", "virtual_chassis.id"),
        ),
        binding=DEVICE_BINDING,
    ),
    NautobotObjectType(
        name="location",
        tenant_filter=True,
        endpoint="/api/dcim/locations/",
        app="dcim",
        display_name="Location",
        plural="Locations",
        description=(
            "Nautobot locations: one tree of operator-defined types such as region, "
            "site, building and room. Every location becomes a platform site."
        ),
        columns=("name", "location_type", "status", "parent", "facility"),
        search_fields=("name", "facility", "description", "physical_address"),
        attributes={
            "name": _text("name"),
            "location_type": _text("location_type.name"),
            "status": _text("status.name"),
            "parent": _text("parent.name"),
            "tenant": _text("tenant.name"),
            "facility": _text("facility"),
            "asn": _int("asn"),
            "time_zone": _text("time_zone"),
            "physical_address": _text("physical_address"),
            "shipping_address": _text("shipping_address"),
            "latitude": _text("latitude"),
            "longitude": _text("longitude"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("parent", "location", "parent.id"),
            _rel("location_type", "location_type", "location_type.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
        binding=LOCATION_BINDING,
    ),
    NautobotObjectType(
        name="location_type",
        endpoint="/api/dcim/location-types/",
        app="dcim",
        display_name="Location Type",
        plural="Location Types",
        description="The levels of the location tree, such as region, site or room.",
        columns=("name", "parent", "nestable"),
        attributes={
            "name": _text("name"),
            "parent": _text("parent.name"),
            "nestable": _bool("nestable"),
            "content_types": _list("content_types"),
            "description": _text("description"),
            **_COMMON,
        },
        relationships=(_rel("parent", "location_type", "parent.id"),),
    ),
    NautobotObjectType(
        name="interface",
        delta=False,
        endpoint="/api/dcim/interfaces/",
        app="dcim",
        display_name="Interface",
        plural="Interfaces",
        description="Device interfaces.",
        columns=("device", "name", "type", "enabled", "mac_address", "status"),
        search_fields=("name", "label", "description", "mac_address"),
        attributes={
            "name": _text("name"),
            "device": _text("device.name"),
            "label": _text("label"),
            "type": _text("type.value"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "enabled": _bool("enabled"),
            "mgmt_only": _bool("mgmt_only"),
            "mac_address": _text("mac_address"),
            "mtu": _int("mtu"),
            "speed": _int("speed"),
            "mode": _text("mode.value"),
            "lag": _text("lag.name"),
            "untagged_vlan": _int("untagged_vlan.vid"),
            "vrf": _text("vrf.name"),
            "ip_address_count": _int("ip_address_count"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("device", "device", "device.id"),
            _rel("lag", "interface", "lag.id"),
            _rel("parent_interface", "interface", "parent_interface.id"),
            _rel("untagged_vlan", "vlan", "untagged_vlan.id"),
            _rel("vrf", "vrf", "vrf.id"),
        ),
    ),
    NautobotObjectType(
        name="platform",
        endpoint="/api/dcim/platforms/",
        app="dcim",
        display_name="Platform",
        plural="Platforms",
        description="Software platforms, with their network driver.",
        columns=("name", "network_driver", "manufacturer"),
        attributes={
            "name": _text("name"),
            "network_driver": _text("network_driver"),
            "napalm_driver": _text("napalm_driver"),
            "manufacturer": _text("manufacturer.name"),
            "description": _text("description"),
            **_COMMON,
        },
        relationships=(_rel("manufacturer", "manufacturer", "manufacturer.id"),),
    ),
    NautobotObjectType(
        name="device_type",
        endpoint="/api/dcim/device-types/",
        app="dcim",
        display_name="Device Type",
        plural="Device Types",
        description="Hardware models.",
        name_field="model",
        columns=("model", "manufacturer", "part_number", "u_height"),
        search_fields=("model", "part_number"),
        attributes={
            "model": _text("model"),
            "manufacturer": _text("manufacturer.name"),
            "part_number": _text("part_number"),
            "u_height": _int("u_height"),
            "is_full_depth": _bool("is_full_depth"),
            **_TAGGED,
        },
        relationships=(_rel("manufacturer", "manufacturer", "manufacturer.id"),),
    ),
    NautobotObjectType(
        name="manufacturer",
        endpoint="/api/dcim/manufacturers/",
        app="dcim",
        display_name="Manufacturer",
        plural="Manufacturers",
        description="Hardware and software vendors.",
        columns=("name", "description"),
        attributes={"name": _text("name"), "description": _text("description"), **_COMMON},
    ),
    NautobotObjectType(
        name="rack",
        tenant_filter=True,
        endpoint="/api/dcim/racks/",
        app="dcim",
        display_name="Rack",
        plural="Racks",
        description="Equipment racks.",
        columns=("name", "location", "status", "role", "u_height"),
        search_fields=("name", "facility_id", "serial", "asset_tag"),
        attributes={
            "name": _text("name"),
            "location": _text("location.name"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "tenant": _text("tenant.name"),
            "facility_id": _text("facility_id"),
            "serial": _text("serial"),
            "asset_tag": _text("asset_tag"),
            "u_height": _int("u_height"),
            "type": _text("type.value"),
            **_TAGGED,
        },
        relationships=(
            _rel("location", "location", "location.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="virtual_chassis",
        endpoint="/api/dcim/virtual-chassis/",
        app="dcim",
        display_name="Virtual Chassis",
        plural="Virtual Chassis",
        description="Stacks of devices managed as one.",
        columns=("name", "domain", "master", "member_count"),
        attributes={
            "name": _text("name"),
            "domain": _text("domain"),
            "master": _text("master.name"),
            "member_count": _int("member_count"),
            **_TAGGED,
        },
        relationships=(_rel("master", "device", "master.id"),),
    ),
    NautobotObjectType(
        name="ip_address",
        tenant_filter=True,
        endpoint="/api/ipam/ip-addresses/",
        app="ipam",
        display_name="IP Address",
        plural="IP Addresses",
        description="IP addresses, in their namespace.",
        name_field="address",
        columns=("address", "status", "parent", "dns_name", "tenant"),
        search_fields=("address", "dns_name", "description"),
        attributes={
            "address": _text("address"),
            "host": _text("host"),
            "mask_length": _int("mask_length"),
            "ip_version": _int("ip_version"),
            "type": _text("type"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "parent": _text("parent.prefix"),
            "tenant": _text("tenant.name"),
            "dns_name": _text("dns_name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            # Through the parent prefix: on Nautobot 2.4 an address's own `namespace`
            # is write-only, and on 3.x it is a bare reference without a name.
            _rel("namespace", "namespace", "parent.namespace.id"),
            _rel("parent", "prefix", "parent.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
        # Nautobot assigns an address to interfaces through a many-to-many table
        # (/api/ipam/ip-address-to-interface/), and serves both sides inline on the
        # address: 2.4 by default, 3.x only when asked with exclude_m2m=false. Reading
        # them here costs nothing extra; reading the table would be a second family.
        list_relationships=(
            _rel("interface", "interface", "interfaces"),
            _rel("vm_interface", "vm_interface", "vm_interfaces"),
        ),
        read_params=(("exclude_m2m", "false"),),
    ),
    NautobotObjectType(
        name="prefix",
        tenant_filter=True,
        endpoint="/api/ipam/prefixes/",
        app="ipam",
        display_name="Prefix",
        plural="Prefixes",
        description="IP prefixes, in their namespace.",
        name_field="prefix",
        columns=("prefix", "type", "status", "namespace", "vlan", "tenant"),
        search_fields=("prefix", "description"),
        attributes={
            "prefix": _text("prefix"),
            "type": _text("type.value"),
            "ip_version": _int("ip_version"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "namespace": _text("namespace.name"),
            "parent": _text("parent.prefix"),
            "vlan": _int("vlan.vid"),
            "tenant": _text("tenant.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("namespace", "namespace", "namespace.id"),
            _rel("parent", "prefix", "parent.id"),
            _rel("vlan", "vlan", "vlan.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="vlan",
        tenant_filter=True,
        endpoint="/api/ipam/vlans/",
        app="ipam",
        display_name="VLAN",
        plural="VLANs",
        description="VLANs.",
        columns=("vid", "name", "status", "vlan_group", "tenant"),
        search_fields=("name", "vid", "description"),
        attributes={
            "vid": _int("vid"),
            "name": _text("name"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "vlan_group": _text("vlan_group.name"),
            "tenant": _text("tenant.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("vlan_group", "vlan_group", "vlan_group.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="vlan_group",
        endpoint="/api/ipam/vlan-groups/",
        app="ipam",
        display_name="VLAN Group",
        plural="VLAN Groups",
        description="Groups of VLANs.",
        columns=("name", "location", "range"),
        attributes={
            "name": _text("name"),
            "location": _text("location.name"),
            "range": _text("range"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(_rel("location", "location", "location.id"),),
    ),
    NautobotObjectType(
        name="vrf",
        tenant_filter=True,
        endpoint="/api/ipam/vrfs/",
        app="ipam",
        display_name="VRF",
        plural="VRFs",
        description="Virtual routing and forwarding instances.",
        columns=("name", "rd", "namespace", "tenant"),
        search_fields=("name", "rd", "description"),
        attributes={
            "name": _text("name"),
            "rd": _text("rd"),
            "status": _text("status.name"),
            "namespace": _text("namespace.name"),
            "tenant": _text("tenant.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("namespace", "namespace", "namespace.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="namespace",
        endpoint="/api/ipam/namespaces/",
        app="ipam",
        display_name="Namespace",
        plural="Namespaces",
        description="IPAM namespaces: separate address spaces that may overlap.",
        columns=("name", "location", "tenant"),
        attributes={
            "name": _text("name"),
            "location": _text("location.name"),
            "tenant": _text("tenant.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("location", "location", "location.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="tenant",
        endpoint="/api/tenancy/tenants/",
        app="tenancy",
        display_name="Tenant",
        plural="Tenants",
        description="Tenants: who owns or uses an object.",
        columns=("name", "tenant_group", "description"),
        attributes={
            "name": _text("name"),
            "tenant_group": _text("tenant_group.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(_rel("tenant_group", "tenant_group", "tenant_group.id"),),
    ),
    NautobotObjectType(
        name="tenant_group",
        endpoint="/api/tenancy/tenant-groups/",
        app="tenancy",
        display_name="Tenant Group",
        plural="Tenant Groups",
        description="Nested groups of tenants.",
        columns=("name", "parent", "description"),
        attributes={
            "name": _text("name"),
            "parent": _text("parent.name"),
            "description": _text("description"),
            **_COMMON,
        },
        relationships=(_rel("parent", "tenant_group", "parent.id"),),
    ),
    NautobotObjectType(
        name="virtual_machine",
        tenant_filter=True,
        endpoint="/api/virtualization/virtual-machines/",
        app="virtualization",
        display_name="Virtual Machine",
        plural="Virtual Machines",
        description="Virtual machines.",
        columns=("name", "status", "cluster", "platform", "primary_ip4"),
        attributes={
            "name": _text("name"),
            "status": _text("status.name"),
            "role": _text("role.name"),
            "cluster": _text("cluster.name"),
            "platform": _text("platform.network_driver"),
            "tenant": _text("tenant.name"),
            "primary_ip4": _text("primary_ip4.address"),
            "primary_ip6": _text("primary_ip6.address"),
            "vcpus": _int("vcpus"),
            "memory": _int("memory"),
            "disk": _int("disk"),
            **_TAGGED,
        },
        relationships=(
            _rel("cluster", "cluster", "cluster.id"),
            _rel("platform", "platform", "platform.id"),
            _rel("tenant", "tenant", "tenant.id"),
            _rel("primary_ip4", "ip_address", "primary_ip4.id"),
            _rel("primary_ip6", "ip_address", "primary_ip6.id"),
        ),
    ),
    NautobotObjectType(
        name="cluster",
        tenant_filter=True,
        endpoint="/api/virtualization/clusters/",
        app="virtualization",
        display_name="Cluster",
        plural="Clusters",
        description="Virtualization clusters.",
        columns=("name", "cluster_type", "location", "tenant"),
        attributes={
            "name": _text("name"),
            "cluster_type": _text("cluster_type.name"),
            "cluster_group": _text("cluster_group.name"),
            "location": _text("location.name"),
            "tenant": _text("tenant.name"),
            **_TAGGED,
        },
        relationships=(
            _rel("location", "location", "location.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="vm_interface",
        delta=False,
        endpoint="/api/virtualization/interfaces/",
        app="virtualization",
        display_name="VM Interface",
        plural="VM Interfaces",
        description="Virtual machine interfaces.",
        columns=("virtual_machine", "name", "enabled", "mac_address", "status"),
        search_fields=("name", "description", "mac_address"),
        attributes={
            "name": _text("name"),
            "virtual_machine": _text("virtual_machine.name"),
            "status": _text("status.name"),
            "enabled": _bool("enabled"),
            "mac_address": _text("mac_address"),
            "mtu": _int("mtu"),
            "mode": _text("mode.value"),
            "untagged_vlan": _int("untagged_vlan.vid"),
            "vrf": _text("vrf.name"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("virtual_machine", "virtual_machine", "virtual_machine.id"),
            _rel("untagged_vlan", "vlan", "untagged_vlan.id"),
            _rel("vrf", "vrf", "vrf.id"),
        ),
    ),
    NautobotObjectType(
        name="circuit",
        tenant_filter=True,
        endpoint="/api/circuits/circuits/",
        app="circuits",
        display_name="Circuit",
        plural="Circuits",
        description="Carrier circuits.",
        name_field="cid",
        columns=("cid", "provider", "circuit_type", "status", "tenant"),
        search_fields=("cid", "description"),
        attributes={
            "cid": _text("cid"),
            "provider": _text("provider.name"),
            "circuit_type": _text("circuit_type.name"),
            "status": _text("status.name"),
            "tenant": _text("tenant.name"),
            "install_date": _text("install_date"),
            "commit_rate": _int("commit_rate"),
            "description": _text("description"),
            **_TAGGED,
        },
        relationships=(
            _rel("provider", "circuit_provider", "provider.id"),
            _rel("circuit_type", "circuit_type", "circuit_type.id"),
            _rel("tenant", "tenant", "tenant.id"),
        ),
    ),
    NautobotObjectType(
        name="circuit_provider",
        endpoint="/api/circuits/providers/",
        app="circuits",
        display_name="Circuit Provider",
        plural="Circuit Providers",
        description="Carriers. Nautobot calls this model Provider.",
        model="provider",
        columns=("name", "asn", "account"),
        attributes={
            "name": _text("name"),
            "asn": _int("asn"),
            "account": _text("account"),
            "portal_url": _text("portal_url"),
            **_TAGGED,
        },
    ),
    NautobotObjectType(
        name="circuit_type",
        endpoint="/api/circuits/circuit-types/",
        app="circuits",
        display_name="Circuit Type",
        plural="Circuit Types",
        description="Kinds of circuit.",
        columns=("name", "description"),
        attributes={"name": _text("name"), "description": _text("description"), **_COMMON},
    ),
)

BY_ID: Mapping[str, NautobotObjectType] = MappingProxyType(
    {entry.id: entry for entry in OBJECT_TYPES}
)
ALL_OBJECT_TYPE_IDS: tuple[str, ...] = tuple(sorted(BY_ID))
DEVICE_TYPE_ID = DEVICE_BINDING.object_type
LOCATION_TYPE_ID = LOCATION_BINDING.object_type
TENANT_TYPE_ID = ID_PREFIX + "tenant"


#: Nautobot custom-field type -> JSON Schema type. A JSON field keeps its whole value.
CUSTOM_FIELD_TYPES: Mapping[str, str] = MappingProxyType(
    {
        "text": "string",
        "markdown": "string",
        "url": "string",
        "date": "string",
        "datetime": "string",
        "select": "string",
        "integer": "integer",
        "boolean": "boolean",
        "multi-select": "array",
        "json": "object",
    }
)

#: The attribute a custom field is stored under: ``custom_field_<key>``, as the NetBox
#: provider names it, so a flow reads a custom field the same way from either source.
CUSTOM_FIELD_PREFIX = "custom_field_"


def custom_field_attributes(
    custom_fields: Iterable[Mapping[str, Any]], *, content_type: str
) -> dict[str, Attr]:
    """The custom fields in an ``/api/extras/custom-fields/`` listing for ``content_type``.

    Nautobot serves every custom field of an object packed in its ``custom_fields``
    object, keyed by the field's ``key``; each one becomes an attribute of its own,
    read from there. The packed ``custom_fields`` attribute stays as it was.
    """
    derived: dict[str, Attr] = {}
    for definition in custom_fields:
        key = definition.get("key")
        if not isinstance(key, str) or not key.strip():
            continue
        applies_to = definition.get("content_types") or ()
        if isinstance(applies_to, str) or content_type not in applies_to:
            continue
        raw_type = definition.get("type")
        type_value = raw_type.get("value") if isinstance(raw_type, Mapping) else raw_type
        key = key.strip()
        derived[CUSTOM_FIELD_PREFIX + key] = Attr(
            f"custom_fields.{key}", CUSTOM_FIELD_TYPES.get(str(type_value), "string")
        )
    return derived


def object_type_specs() -> tuple[ObjectTypeSpec, ...]:
    return tuple(entry.spec for entry in OBJECT_TYPES)
