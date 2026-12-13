# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The ServiceNow tables this provider reads, and how each becomes an object.

Each :class:`ServiceNowObjectType` yields both halves of the wiring, so they cannot
drift apart: the provider reads the table through the Table API and maps each record
with :attr:`ServiceNowObjectType.mapping`, and ``register()`` hands the platform
:attr:`ServiceNowObjectType.spec` to list, search and render it with.

**Ids are prefixed ``servicenow.``.** The platform keeps one registry of object types
for every installed plugin and refuses a second registration of an id.

**Records are read with their values and their labels.** The Table API's
``sysparm_display_value=all`` answers each column with both. The provider keeps the
value under the column's name and the label under ``_display``, so a path below reads
``location`` for a location's sys_id (an edge) and ``_display.location`` for its name.
ServiceNow writes "" for "none"; the provider reads that as no value.

**A table holds its child classes too.** ``cmdb_ci_netgear`` answers with routers,
switches and firewalls as well; ``class`` names each record's own class.

**Edges cite sys_ids**, which are also the external ids.

**A reference to "any CI" is split by the CI's class.** A network adapter's ``cmdb_ci``
can name a router, a server or anything else, and an edge names one family. The read
asks for the referenced CI's class too (``cmdb_ci.sys_class_name``, a dot-walk), the
provider asks ServiceNow which family's table holds that class, and the sys_id lands
under ``_ci.<family>``, so each edge names one family. A CI of a class no family reads
has no edge.

**CI relationships** (``cmdb_rel_ci``) are not a column of any record: the provider
reads them for each page of CIs when ``ci_relationships`` is set (see provider.py).
:data:`RELATIONSHIPS` is how that table is read; it is not a family of its own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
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
ID_PREFIX = "servicenow."
#: The label of a record's columns, under each record.
DISPLAY = "_display"
#: The column every record is stamped with when saved, and the delta marker.
UPDATED = "sys_updated_on"
#: The column naming a record's own class (a table name).
CLASS = "sys_class_name"
#: Where the provider puts a CI reference split by class: ``_ci.<family name>``.
CI_LINKS = "_ci"


@dataclass(frozen=True, slots=True)
class Attr:
    """One stored attribute: the column it comes from, and whether as value or label."""

    column: str
    label: bool = False

    @property
    def path(self) -> str:
        return f"{DISPLAY}.{self.column}" if self.label else self.column

    @property
    def schema(self) -> dict[str, Any]:
        # The Table API answers every column as text, numbers and booleans included.
        return {"type": ["string", "null"]}


def _value(column: str) -> Attr:
    return Attr(column)


def _label(column: str) -> Attr:
    """The label ServiceNow shows for ``column``: a reference's name, a choice's text."""
    return Attr(column, label=True)


def _rel(rel: str, target: str, column: str) -> RelationshipMapping:
    return RelationshipMapping(rel=rel, target_object_type=ID_PREFIX + target, source=column)


@dataclass(frozen=True, slots=True)
class ServiceNowObjectType:
    """One table: where to read it and how the platform should present it."""

    #: The id without :data:`ID_PREFIX`; :attr:`id` adds it.
    name: str
    table: str
    group: str
    display_name: str
    plural: str
    description: str
    attributes: Mapping[str, Attr]
    name_field: str = "name"
    display_name_field: str | None = None
    columns: tuple[str, ...] = ("name",)
    search_fields: tuple[str, ...] = ("name",)
    relationships: tuple[RelationshipMapping, ...] = ()
    #: How this family becomes a platform device or site, when it is one.
    binding: ProjectionBinding | None = None
    #: Encoded-query conditions always applied to this family's reads.
    base_query: tuple[str, ...] = ()
    #: Whether the table is a CI class (cmdb_ci or below): CI relationships join these.
    ci: bool = False
    #: A reference column naming a CI of any class, split by class into ``_ci``.
    ci_reference: str | None = None
    #: The families (names without the prefix) such a reference may become an edge to.
    ci_targets: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return ID_PREFIX + self.name

    @property
    def columns_read(self) -> frozenset[str]:
        """Every column a read asks for: the ones filters may name."""
        return frozenset({"sys_id", UPDATED}) | {attr.column for attr in self.attributes.values()}

    @property
    def fields_read(self) -> frozenset[str]:
        """Every field a read asks for: the columns, and the referenced CI's class."""
        if self.ci_reference is None:
            return self.columns_read
        return self.columns_read | {f"{self.ci_reference}.{CLASS}"}

    @property
    def mapping(self) -> ObjectFieldMapping:
        return ObjectFieldMapping(
            object_type=self.id,
            identity="sys_id",
            name_field=self.name_field,
            display_name_field=self.display_name_field,
            field_map={name: attr.path for name, attr in self.attributes.items()},
            relationships=self.relationships,
            source={"table": self.table, "base_query": "^".join(self.base_query)},
        )

    @property
    def spec(self) -> ObjectTypeSpec:
        return ObjectTypeSpec(
            id=self.id,
            display_name=self.display_name,
            plural=self.plural,
            description=self.description,
            group=f"ServiceNow {self.group}",
            field_schema={
                "type": "object",
                "properties": {name: attr.schema for name, attr in self.attributes.items()},
            },
            identity_keys=("sys_id",),
            relationships=tuple(
                ObjectTypeRelationshipSpec(
                    rel=relationship.rel, target_object_type=relationship.target_object_type
                )
                for relationship in self.relationships
            ),
            ui=ObjectTypeUIHints(columns=self.columns, search_fields=self.search_fields),
        )


#: The device binding before a provider's own choices are applied (see bindings.py).
#: A device is reached at its IP address, else its fully qualified name.
DEVICE_BINDING = ProjectionBinding(
    target="device",
    object_type=ID_PREFIX + "network_gear",
    name="name",
    hostname="ip_address",
    hostname_fallbacks=("fqdn",),
    device_hostname="name",
    serial="serial_number",
    site_edge="location",
    maintenance_state="status",
    maintenance_state_map={"*": "active", **DEFAULT_STATUS_MAP},
    tags={
        "manufacturer": "manufacturer",
        "model": "model",
        "class": "class",
        "company": "company",
    },
    descriptive={
        "asset_tag": "asset_tag",
        "location": "location",
        "fqdn": "fqdn",
        "operational_status": "operational_status",
        "description": "short_description",
    },
    # Status labels are compared lower-cased, as status_map's keys are.
    transforms={"maintenance_state": ["lower"]},
)

#: Every location becomes a site, nested by its own parent: cmn_location is one tree.
LOCATION_BINDING = ProjectionBinding(
    target="site",
    object_type=ID_PREFIX + "location",
    name="name",
    parent_edge="parent",
    location="street",
    tags={"company": "company"},
    descriptive={
        "full_name": "full_name",
        "city": "city",
        "state": "state",
        "zip": "zip",
        "country": "country",
    },
)

#: Columns every configuration item (cmdb_ci and its children) carries.
_CI: Mapping[str, Attr] = MappingProxyType(
    {
        "name": _value("name"),
        "class": _label(CLASS),
        "status": _label("install_status"),
        "operational_status": _label("operational_status"),
        "location": _label("location"),
        "company": _label("company"),
        "short_description": _value("short_description"),
        "updated": _value(UPDATED),
    }
)
_HARDWARE: Mapping[str, Attr] = MappingProxyType(
    {
        **_CI,
        "ip_address": _value("ip_address"),
        "fqdn": _value("fqdn"),
        "dns_domain": _value("dns_domain"),
        "serial_number": _value("serial_number"),
        "asset_tag": _value("asset_tag"),
        "manufacturer": _label("manufacturer"),
        "model": _label("model_id"),
        "model_number": _value("model_number"),
    }
)
_HARDWARE_COLUMNS = ("name", "class", "status", "location", "ip_address", "model")
_HARDWARE_SEARCH = ("name", "ip_address", "fqdn", "serial_number", "asset_tag")
_HARDWARE_RELATIONSHIPS = (
    _rel("location", "location", "location"),
    _rel("company", "company", "company"),
    _rel("manufacturer", "company", "manufacturer"),
    _rel("model", "model", "model_id"),
)


OBJECT_TYPES: tuple[ServiceNowObjectType, ...] = (
    ServiceNowObjectType(
        name="network_gear",
        ci=True,
        table="cmdb_ci_netgear",
        group="CMDB",
        display_name="Network Gear",
        plural="Network Gear",
        description=(
            "Network gear CIs (cmdb_ci_netgear), routers, switches and firewalls included. "
            "Each becomes a platform device, managed at its IP address."
        ),
        columns=_HARDWARE_COLUMNS,
        search_fields=_HARDWARE_SEARCH,
        attributes={**_HARDWARE, "firmware_version": _value("firmware_version")},
        relationships=_HARDWARE_RELATIONSHIPS,
        binding=DEVICE_BINDING,
    ),
    ServiceNowObjectType(
        name="server",
        ci=True,
        table="cmdb_ci_server",
        group="CMDB",
        display_name="Server",
        plural="Servers",
        description="Server CIs (cmdb_ci_server), Linux, Windows and other servers included.",
        columns=(*_HARDWARE_COLUMNS[:5], "os"),
        search_fields=_HARDWARE_SEARCH,
        attributes={**_HARDWARE, "os": _value("os"), "os_version": _value("os_version")},
        relationships=_HARDWARE_RELATIONSHIPS,
    ),
    ServiceNowObjectType(
        name="location",
        table="cmn_location",
        group="Foundation",
        display_name="Location",
        plural="Locations",
        description="Locations: one tree. Every location becomes a platform site.",
        display_name_field="full_name",
        columns=("name", "full_name", "city", "country"),
        search_fields=("name", "full_name", "street", "city"),
        attributes={
            "name": _value("name"),
            "full_name": _value("full_name"),
            "parent": _label("parent"),
            "street": _value("street"),
            "city": _value("city"),
            "state": _value("state"),
            "zip": _value("zip"),
            "country": _value("country"),
            "latitude": _value("latitude"),
            "longitude": _value("longitude"),
            "company": _label("company"),
            "updated": _value(UPDATED),
        },
        relationships=(
            _rel("parent", "location", "parent"),
            _rel("company", "company", "company"),
        ),
        binding=LOCATION_BINDING,
    ),
    ServiceNowObjectType(
        name="network_adapter",
        ci=True,
        table="cmdb_ci_network_adapter",
        group="CMDB",
        display_name="Network Adapter",
        plural="Network Adapters",
        description=(
            "Network adapters, with the CI each belongs to (ci) and its sys_id (ci_sys_id), "
            "and an edge to that CI when it is network gear or a server."
        ),
        columns=("name", "ci", "mac_address", "ip_address"),
        search_fields=("name", "mac_address", "ip_address"),
        attributes={
            **_CI,
            "ci": _label("cmdb_ci"),
            "ci_sys_id": _value("cmdb_ci"),
            "mac_address": _value("mac_address"),
            "ip_address": _value("ip_address"),
            "netmask": _value("netmask"),
            "ip_default_gateway": _value("ip_default_gateway"),
            "dhcp_enabled": _value("dhcp_enabled"),
        },
        relationships=(
            _rel("location", "location", "location"),
            # cmdb_ci names a CI of any class: one edge per family it can be.
            _rel("network_gear", "network_gear", f"{CI_LINKS}.network_gear"),
            _rel("server", "server", f"{CI_LINKS}.server"),
        ),
        ci_reference="cmdb_ci",
        ci_targets=("network_gear", "server"),
    ),
    ServiceNowObjectType(
        name="ip_address",
        ci=True,
        table="cmdb_ci_ip_address",
        group="CMDB",
        display_name="IP Address",
        plural="IP Addresses",
        description="IP addresses, with the network adapter each is on.",
        name_field="ip_address",
        columns=("ip_address", "ip_version", "nic", "netmask"),
        search_fields=("ip_address", "name", "dns_domain"),
        attributes={
            **_CI,
            "ip_address": _value("ip_address"),
            "ip_version": _value("ip_version"),
            "netmask": _value("netmask"),
            "dns_domain": _value("dns_domain"),
            "nic": _label("nic"),
        },
        relationships=(
            _rel("nic", "network_adapter", "nic"),
            _rel("location", "location", "location"),
        ),
    ),
    ServiceNowObjectType(
        name="ip_network",
        ci=True,
        table="cmdb_ci_ip_network",
        group="CMDB",
        display_name="IP Network",
        plural="IP Networks",
        description="IP networks, with the router that serves each.",
        columns=("name", "subnet", "router", "location"),
        search_fields=("name", "subnet", "ip_address"),
        attributes={
            **_CI,
            "subnet": _value("subnet"),
            "ip_address": _value("ip_address"),
            "router": _label("router"),
        },
        relationships=(
            # router references cmdb_ci_ip_router, a child class of cmdb_ci_netgear.
            _rel("router", "network_gear", "router"),
            _rel("location", "location", "location"),
        ),
    ),
    ServiceNowObjectType(
        name="rack",
        table="cmdb_ci_rack",
        ci=True,
        group="CMDB",
        display_name="Rack",
        plural="Racks",
        description=(
            "Racks (cmdb_ci_rack). What a rack holds is a CI relationship (In Rack): "
            "with ci_relationships, the CI gets an in_rack edge to the rack."
        ),
        columns=("name", "location", "rack_units", "status"),
        search_fields=("name", "serial_number", "asset_tag"),
        attributes={
            **_CI,
            "serial_number": _value("serial_number"),
            "asset_tag": _value("asset_tag"),
            "manufacturer": _label("manufacturer"),
            "model": _label("model_id"),
            "rack_units": _value("rack_units"),
            "rack_units_in_use": _value("rack_units_in_use"),
        },
        relationships=_HARDWARE_RELATIONSHIPS,
    ),
    ServiceNowObjectType(
        name="company",
        table="core_company",
        group="Foundation",
        display_name="Company",
        plural="Companies",
        description="Companies: manufacturers, vendors and customers.",
        columns=("name", "manufacturer", "vendor", "city", "country"),
        search_fields=("name", "city"),
        attributes={
            "name": _value("name"),
            "manufacturer": _value("manufacturer"),
            "vendor": _value("vendor"),
            "customer": _value("customer"),
            "street": _value("street"),
            "city": _value("city"),
            "country": _value("country"),
            "website": _value("website"),
            "updated": _value(UPDATED),
        },
    ),
    ServiceNowObjectType(
        name="model",
        table="cmdb_model",
        group="Product Catalog",
        display_name="Model",
        plural="Models",
        description="Product models (cmdb_model), hardware models included.",
        display_name_field="display_name",
        columns=("name", "manufacturer", "model_number", "class"),
        search_fields=("name", "display_name", "model_number"),
        attributes={
            "name": _value("name"),
            "display_name": _value("display_name"),
            "class": _label(CLASS),
            "manufacturer": _label("manufacturer"),
            "model_number": _value("model_number"),
            "status": _label("status"),
            "short_description": _value("short_description"),
            "updated": _value(UPDATED),
        },
        relationships=(_rel("manufacturer", "company", "manufacturer"),),
    ),
)

#: How CI relationships are read: one row per relationship, the parent CI, the child
#: CI and the child's class, and the type (``Depends on::Used by``): its stored name, which
#: no user's language changes, and its label for a type whose name cannot be read.
RELATIONSHIPS = ServiceNowObjectType(
    name="ci_relationship",
    table="cmdb_rel_ci",
    group="CMDB",
    display_name="CI Relationship",
    plural="CI Relationships",
    description="CI relationships (cmdb_rel_ci); read for the CIs' edges, not a family.",
    attributes={
        "parent": _value("parent"),
        "child": _value("child"),
        "child_class": _value(f"child.{CLASS}"),
        "type": _label("type"),
        "type_name": _value("type.name"),
    },
)

BY_ID: Mapping[str, ServiceNowObjectType] = MappingProxyType(
    {entry.id: entry for entry in OBJECT_TYPES}
)
ALL_OBJECT_TYPE_IDS: tuple[str, ...] = tuple(sorted(BY_ID))
DEVICE_TYPE_ID = DEVICE_BINDING.object_type
LOCATION_TYPE_ID = LOCATION_BINDING.object_type
#: The CI families. No class is below two of their tables, so their records never mix.
CI_TYPES: tuple[ServiceNowObjectType, ...] = tuple(entry for entry in OBJECT_TYPES if entry.ci)


def object_type_specs() -> tuple[ObjectTypeSpec, ...]:
    return tuple(entry.spec for entry in OBJECT_TYPES)
