# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The GLPI item types this provider reads, and how each becomes an object.

Each :class:`GlpiObjectType` yields both halves of the wiring, so they cannot drift
apart: the provider reads the item type through GLPI's REST API and maps each record
with :attr:`GlpiObjectType.mapping`, and ``register()`` hands the platform
:attr:`GlpiObjectType.spec` to list, search and render it with.

**Ids are prefixed ``glpi.``.** The platform keeps one registry of object types for
every installed plugin and refuses a second registration of an id.

**Records are read with their ids and with names beside them.** GLPI serves a
dropdown (a location, a status, a model) as its numeric id; ``add_keys_names`` adds a
``_keys_names`` map with the name of each one asked for. Edges cite the id, attributes
show the name, so paths below read ``_keys_names.locations_id`` for the location's name
and ``locations_id`` for the edge. GLPI writes 0 for "none" in every such column; the
provider reads that as no value before mapping, except in ``entities_id``, where 0 is
the root entity.

**Edges cite GLPI's numeric ids**, written as text, which are also the external ids.
A network port or an IP address belongs to an item of one of several types (a
``itemtype`` and an ``items_id`` column); the provider splits that into one key per
type it serves, under ``_item``, so each edge names one family.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from urllib.parse import urlencode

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
ID_PREFIX = "glpi."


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


def _list(path: str) -> Attr:
    return Attr(path, "array")


def _name(key: str) -> Attr:
    """The name GLPI gives the dropdown in column ``key``."""
    return _text(f"_keys_names.{key}")


def _rel(rel: str, target: str, source: str) -> RelationshipMapping:
    return RelationshipMapping(rel=rel, target_object_type=ID_PREFIX + target, source=source)


#: The GLPI item types an ``itemtype`` column can name that this plugin serves, by the
#: family each becomes. A port or an address on any other type keeps its raw columns
#: and has no edge.
ITEM_FAMILIES: Mapping[str, str] = MappingProxyType(
    {
        "NetworkEquipment": "network_equipment",
        "Computer": "computer",
        "Phone": "phone",
        "Printer": "printer",
    }
)

#: Attributes every dated GLPI item carries.
_DATED: Mapping[str, Attr] = MappingProxyType(
    {"date_mod": _text("date_mod"), "date_creation": _text("date_creation")}
)
_ENTITY: Mapping[str, Attr] = MappingProxyType(
    {"entity": _name("entities_id"), "is_recursive": _int("is_recursive")}
)


@dataclass(frozen=True, slots=True)
class GlpiObjectType:
    """One GLPI item type: where to read it and how the platform should present it."""

    #: The id without :data:`ID_PREFIX`; :attr:`id` adds it.
    name: str
    #: GLPI's item type, as the REST API spells it: ``NetworkEquipment``.
    itemtype: str
    group: str
    display_name: str
    plural: str
    description: str
    attributes: Mapping[str, Attr]
    name_field: str = "name"
    display_name_field: str | None = None
    columns: tuple[str, ...] = ("name",)
    search_fields: tuple[str, ...] = ("name", "comment")
    relationships: tuple[RelationshipMapping, ...] = ()
    #: How this family becomes a platform device or site, when it is one.
    binding: ProjectionBinding | None = None
    #: Dropdown columns whose names GLPI is asked for (``add_keys_names``).
    keys_names: tuple[str, ...] = ()
    #: ``searchText`` filters always applied to this family's reads, by column.
    base_search: Mapping[str, str] = field(default_factory=dict)
    #: Whether records are read with their network ports, for their addresses.
    with_networkports: bool = False
    #: ``(itemtype column, id column)`` pairs naming the item a record belongs to.
    item_links: tuple[tuple[str, str], ...] = ()
    #: The UI form under ``front/``, without ``.form.php``.
    form: str = ""

    @property
    def id(self) -> str:
        return ID_PREFIX + self.name

    @property
    def dated(self) -> bool:
        """Whether GLPI stamps this family's rows with ``date_mod``, which delta reads use."""
        return any(attr.path == "date_mod" for attr in self.attributes.values())

    @property
    def endpoint(self) -> str:
        return f"apirest.php/{self.itemtype}"

    @property
    def mapping(self) -> ObjectFieldMapping:
        return ObjectFieldMapping(
            object_type=self.id,
            identity="id",
            name_field=self.name_field,
            display_name_field=self.display_name_field,
            field_map={name: attr.path for name, attr in self.attributes.items()},
            relationships=self.relationships,
            source={
                "itemtype": self.itemtype,
                "base_search": urlencode(sorted(self.base_search.items())),
            },
        )

    @property
    def spec(self) -> ObjectTypeSpec:
        return ObjectTypeSpec(
            id=self.id,
            display_name=self.display_name,
            plural=self.plural,
            description=self.description,
            group=f"GLPI {self.group}",
            field_schema={
                "type": "object",
                "properties": {name: attr.schema for name, attr in self.attributes.items()},
            },
            identity_keys=("id",),
            relationships=tuple(
                ObjectTypeRelationshipSpec(
                    rel=relationship.rel, target_object_type=relationship.target_object_type
                )
                for relationship in self.relationships
            ),
            ui=ObjectTypeUIHints(columns=self.columns, search_fields=self.search_fields),
        )


#: The device binding before a provider's own choices are applied (see bindings.py).
#: GLPI keeps a device's addresses on its network ports, not on the device; the
#: provider reads them with the device and stores the first IPv4 and IPv6 address it
#: finds (ports in their logical order) as ``primary_ip4`` and ``primary_ip6``.
DEVICE_BINDING = ProjectionBinding(
    target="device",
    object_type=ID_PREFIX + "network_equipment",
    name="name",
    hostname="primary_ip4",
    hostname_fallbacks=("primary_ip6",),
    device_hostname="name",
    serial="serial",
    site_edge="location",
    maintenance_state="status",
    maintenance_state_map={"*": "active", **DEFAULT_STATUS_MAP},
    tags={
        "manufacturer": "manufacturer",
        "model": "model",
        "type": "type",
        "entity": "entity",
    },
    descriptive={
        "asset_tag": "asset_tag",
        "location": "location",
        "comment": "comment",
        "mgmt_host_v6": "primary_ip6",
    },
    # Status names are an operator's free text, so they are compared lower-cased.
    transforms={"maintenance_state": ["lower"]},
)

#: Every location becomes a site, nested by its own parent: GLPI has one location tree.
LOCATION_BINDING = ProjectionBinding(
    target="site",
    object_type=ID_PREFIX + "location",
    name="name",
    parent_edge="parent",
    location="address",
    tags={"entity": "entity"},
    descriptive={
        "full_name": "completename",
        "building": "building",
        "room": "room",
        "town": "town",
        "country": "country",
        "comment": "comment",
    },
)

_HARDWARE_COLUMNS = ("name", "status", "location", "manufacturer", "model", "serial")
_ADDRESSES: Mapping[str, Attr] = MappingProxyType(
    {
        "primary_ip4": _text("_addresses.primary_ip4"),
        "primary_ip6": _text("_addresses.primary_ip6"),
        "ip_addresses": _list("_addresses.all"),
    }
)
_HARDWARE_RELATIONSHIPS = (
    _rel("entity", "entity", "entities_id"),
    _rel("location", "location", "locations_id"),
    _rel("status", "state", "states_id"),
    _rel("manufacturer", "manufacturer", "manufacturers_id"),
)
_NOT_TEMPLATES: Mapping[str, str] = MappingProxyType({"is_template": "^0$"})
#: An edge to the asset a row belongs to, one per family an ``itemtype`` can name.
_ITEM_EDGES = tuple(_rel(target, target, f"_item.{target}") for target in ITEM_FAMILIES.values())


def _hardware(
    *, model: str, kind: str | None, extra: Mapping[str, Attr] | None = None
) -> dict[str, Attr]:
    """The attributes an asset with a model (and a type, when it has one) carries."""
    attributes = {
        "name": _text("name"),
        "serial": _text("serial"),
        "asset_tag": _text("otherserial"),
        "status": _name("states_id"),
        "location": _name("locations_id"),
        "manufacturer": _name("manufacturers_id"),
        "model": _name(model),
    }
    if kind:
        attributes["type"] = _name(kind)
    return {**attributes, **(extra or {}), **_ENTITY, **_DATED}


def _hardware_keys(model: str, kind: str | None) -> tuple[str, ...]:
    keys = ("entities_id", "states_id", "locations_id", "manufacturers_id", model)
    return (*keys, kind) if kind else keys


def _dropdown(
    name: str, itemtype: str, display_name: str, plural: str, description: str, form: str
) -> GlpiObjectType:
    """A model or type dropdown: a name, a comment, and a product number on a model."""
    attributes: dict[str, Attr] = {"name": _text("name"), "comment": _text("comment")}
    columns: tuple[str, ...] = ("name", "comment")
    search: tuple[str, ...] = ("name", "comment")
    if itemtype.endswith("Model"):
        attributes["product_number"] = _text("product_number")
        columns = ("name", "product_number")
        search = ("name", "product_number", "comment")
    return GlpiObjectType(
        name=name,
        itemtype=itemtype,
        group="Setup",
        display_name=display_name,
        plural=plural,
        description=description,
        columns=columns,
        search_fields=search,
        attributes={**attributes, **_DATED},
        form=form,
    )


OBJECT_TYPES: tuple[GlpiObjectType, ...] = (
    GlpiObjectType(
        name="network_equipment",
        itemtype="NetworkEquipment",
        group="Assets",
        display_name="Network Device",
        plural="Network Devices",
        description=(
            "GLPI network devices (Assets > Network devices). Each becomes a platform "
            "device, managed at its first IP address."
        ),
        columns=(*_HARDWARE_COLUMNS, "primary_ip4"),
        search_fields=("name", "serial", "asset_tag", "comment"),
        attributes={
            "name": _text("name"),
            "serial": _text("serial"),
            "asset_tag": _text("otherserial"),
            "status": _name("states_id"),
            "location": _name("locations_id"),
            "manufacturer": _name("manufacturers_id"),
            "model": _name("networkequipmentmodels_id"),
            "type": _name("networkequipmenttypes_id"),
            "contact": _text("contact"),
            "uuid": _text("uuid"),
            "sysdescr": _text("sysdescr"),
            "ram": _int("ram"),
            "comment": _text("comment"),
            "is_dynamic": _int("is_dynamic"),
            **_ADDRESSES,
            **_ENTITY,
            **_DATED,
        },
        relationships=(
            *_HARDWARE_RELATIONSHIPS,
            _rel("model", "network_equipment_model", "networkequipmentmodels_id"),
            _rel("type", "network_equipment_type", "networkequipmenttypes_id"),
        ),
        binding=DEVICE_BINDING,
        keys_names=(
            "entities_id",
            "states_id",
            "locations_id",
            "manufacturers_id",
            "networkequipmentmodels_id",
            "networkequipmenttypes_id",
        ),
        base_search=_NOT_TEMPLATES,
        with_networkports=True,
        form="networkequipment",
    ),
    GlpiObjectType(
        name="computer",
        itemtype="Computer",
        group="Assets",
        display_name="Computer",
        plural="Computers",
        description="GLPI computers (Assets > Computers), servers included.",
        columns=(*_HARDWARE_COLUMNS, "primary_ip4"),
        search_fields=("name", "serial", "asset_tag", "comment"),
        attributes={
            "name": _text("name"),
            "serial": _text("serial"),
            "asset_tag": _text("otherserial"),
            "status": _name("states_id"),
            "location": _name("locations_id"),
            "manufacturer": _name("manufacturers_id"),
            "model": _name("computermodels_id"),
            "type": _name("computertypes_id"),
            "contact": _text("contact"),
            "uuid": _text("uuid"),
            "comment": _text("comment"),
            "is_dynamic": _int("is_dynamic"),
            **_ADDRESSES,
            **_ENTITY,
            **_DATED,
        },
        relationships=(
            *_HARDWARE_RELATIONSHIPS,
            _rel("model", "computer_model", "computermodels_id"),
            _rel("type", "computer_type", "computertypes_id"),
        ),
        keys_names=(
            "entities_id",
            "states_id",
            "locations_id",
            "manufacturers_id",
            "computermodels_id",
            "computertypes_id",
        ),
        base_search=_NOT_TEMPLATES,
        with_networkports=True,
        form="computer",
    ),
    GlpiObjectType(
        name="phone",
        itemtype="Phone",
        group="Assets",
        display_name="Phone",
        plural="Phones",
        description="GLPI phones (Assets > Phones), IP phones included.",
        columns=(*_HARDWARE_COLUMNS, "primary_ip4"),
        search_fields=("name", "serial", "asset_tag", "comment"),
        attributes=_hardware(
            model="phonemodels_id",
            kind="phonetypes_id",
            extra={
                "contact": _text("contact"),
                "brand": _text("brand"),
                "number_line": _text("number_line"),
                "uuid": _text("uuid"),
                "comment": _text("comment"),
                "is_dynamic": _int("is_dynamic"),
                **_ADDRESSES,
            },
        ),
        relationships=(
            *_HARDWARE_RELATIONSHIPS,
            _rel("model", "phone_model", "phonemodels_id"),
            _rel("type", "phone_type", "phonetypes_id"),
        ),
        keys_names=_hardware_keys("phonemodels_id", "phonetypes_id"),
        base_search=_NOT_TEMPLATES,
        with_networkports=True,
        form="phone",
    ),
    GlpiObjectType(
        name="printer",
        itemtype="Printer",
        group="Assets",
        display_name="Printer",
        plural="Printers",
        description="GLPI printers (Assets > Printers).",
        columns=(*_HARDWARE_COLUMNS, "primary_ip4"),
        search_fields=("name", "serial", "asset_tag", "comment"),
        attributes=_hardware(
            model="printermodels_id",
            kind="printertypes_id",
            extra={
                "contact": _text("contact"),
                "uuid": _text("uuid"),
                "sysdescr": _text("sysdescr"),
                "memory_size": _text("memory_size"),
                "comment": _text("comment"),
                "is_dynamic": _int("is_dynamic"),
                **_ADDRESSES,
            },
        ),
        relationships=(
            *_HARDWARE_RELATIONSHIPS,
            _rel("model", "printer_model", "printermodels_id"),
            _rel("type", "printer_type", "printertypes_id"),
        ),
        keys_names=_hardware_keys("printermodels_id", "printertypes_id"),
        base_search=_NOT_TEMPLATES,
        with_networkports=True,
        form="printer",
    ),
    GlpiObjectType(
        name="rack",
        itemtype="Rack",
        group="Assets",
        display_name="Rack",
        plural="Racks",
        description="GLPI racks (Assets > Racks).",
        columns=(*_HARDWARE_COLUMNS, "number_units"),
        search_fields=("name", "serial", "asset_tag", "comment"),
        attributes=_hardware(
            model="rackmodels_id",
            kind="racktypes_id",
            extra={
                "number_units": _int("number_units"),
                "width": _int("width"),
                "height": _int("height"),
                "depth": _int("depth"),
                "max_power": _int("max_power"),
                "max_weight": _int("max_weight"),
                "comment": _text("comment"),
            },
        ),
        relationships=(
            *_HARDWARE_RELATIONSHIPS,
            _rel("model", "rack_model", "rackmodels_id"),
            _rel("type", "rack_type", "racktypes_id"),
        ),
        keys_names=_hardware_keys("rackmodels_id", "racktypes_id"),
        base_search=_NOT_TEMPLATES,
        form="rack",
    ),
    GlpiObjectType(
        name="rack_item",
        itemtype="Item_Rack",
        group="Assets",
        display_name="Rack Item",
        plural="Rack Items",
        description=(
            "What is mounted in a rack, and where: the rack, the item and its lowest unit."
        ),
        columns=("rack", "itemtype", "items_id", "position", "orientation"),
        search_fields=("itemtype",),
        attributes={
            "rack": _name("racks_id"),
            "racks_id": _int("racks_id"),
            "itemtype": _text("itemtype"),
            "items_id": _int("items_id"),
            "position": _int("position"),
            "orientation": _int("orientation"),
            "hpos": _int("hpos"),
            "is_reserved": _int("is_reserved"),
        },
        relationships=(_rel("rack", "rack", "racks_id"), *_ITEM_EDGES),
        keys_names=("racks_id",),
        item_links=(("itemtype", "items_id"),),
    ),
    GlpiObjectType(
        name="location",
        itemtype="Location",
        group="Setup",
        display_name="Location",
        plural="Locations",
        description="GLPI locations: one tree. Every location becomes a platform site.",
        display_name_field="completename",
        columns=("name", "completename", "town", "building", "room"),
        search_fields=("name", "completename", "address", "comment"),
        attributes={
            "name": _text("name"),
            "completename": _text("completename"),
            "parent": _name("locations_id"),
            "level": _int("level"),
            "code": _text("code"),
            "alias": _text("alias"),
            "address": _text("address"),
            "postcode": _text("postcode"),
            "town": _text("town"),
            "state": _text("state"),
            "country": _text("country"),
            "building": _text("building"),
            "room": _text("room"),
            "latitude": _text("latitude"),
            "longitude": _text("longitude"),
            "altitude": _text("altitude"),
            "comment": _text("comment"),
            **_ENTITY,
            **_DATED,
        },
        relationships=(
            _rel("parent", "location", "locations_id"),
            _rel("entity", "entity", "entities_id"),
        ),
        binding=LOCATION_BINDING,
        keys_names=("entities_id", "locations_id"),
        form="location",
    ),
    GlpiObjectType(
        name="entity",
        itemtype="Entity",
        group="Administration",
        display_name="Entity",
        plural="Entities",
        description="GLPI entities: the tree that partitions what each user may see.",
        display_name_field="completename",
        columns=("name", "completename", "level"),
        search_fields=("name", "completename", "comment"),
        attributes={
            "name": _text("name"),
            "completename": _text("completename"),
            "parent": _name("entities_id"),
            "level": _int("level"),
            "registration_number": _text("registration_number"),
            "address": _text("address"),
            "town": _text("town"),
            "country": _text("country"),
            "email": _text("email"),
            "comment": _text("comment"),
            **_DATED,
        },
        relationships=(_rel("parent", "entity", "entities_id"),),
        keys_names=("entities_id",),
        form="entity",
    ),
    GlpiObjectType(
        name="state",
        itemtype="State",
        group="Setup",
        display_name="Status",
        plural="Statuses",
        description="GLPI statuses of items (Setup > Dropdowns > Status of items).",
        display_name_field="completename",
        columns=("name", "completename"),
        attributes={
            "name": _text("name"),
            "completename": _text("completename"),
            "parent": _name("states_id"),
            "comment": _text("comment"),
            **_ENTITY,
            **_DATED,
        },
        relationships=(
            _rel("parent", "state", "states_id"),
            _rel("entity", "entity", "entities_id"),
        ),
        keys_names=("entities_id", "states_id"),
        form="state",
    ),
    GlpiObjectType(
        name="manufacturer",
        itemtype="Manufacturer",
        group="Setup",
        display_name="Manufacturer",
        plural="Manufacturers",
        description="Hardware and software vendors.",
        columns=("name", "comment"),
        attributes={"name": _text("name"), "comment": _text("comment"), **_DATED},
        form="manufacturer",
    ),
    GlpiObjectType(
        name="network_equipment_model",
        itemtype="NetworkEquipmentModel",
        group="Setup",
        display_name="Network Device Model",
        plural="Network Device Models",
        description="Models of network device.",
        columns=("name", "product_number"),
        search_fields=("name", "product_number", "comment"),
        attributes={
            "name": _text("name"),
            "product_number": _text("product_number"),
            "comment": _text("comment"),
            **_DATED,
        },
        form="networkequipmentmodel",
    ),
    GlpiObjectType(
        name="network_equipment_type",
        itemtype="NetworkEquipmentType",
        group="Setup",
        display_name="Network Device Type",
        plural="Network Device Types",
        description="Kinds of network device, such as switch or router.",
        columns=("name", "comment"),
        attributes={"name": _text("name"), "comment": _text("comment"), **_DATED},
        form="networkequipmenttype",
    ),
    GlpiObjectType(
        name="computer_model",
        itemtype="ComputerModel",
        group="Setup",
        display_name="Computer Model",
        plural="Computer Models",
        description="Models of computer.",
        columns=("name", "product_number"),
        search_fields=("name", "product_number", "comment"),
        attributes={
            "name": _text("name"),
            "product_number": _text("product_number"),
            "comment": _text("comment"),
            **_DATED,
        },
        form="computermodel",
    ),
    GlpiObjectType(
        name="computer_type",
        itemtype="ComputerType",
        group="Setup",
        display_name="Computer Type",
        plural="Computer Types",
        description="Kinds of computer, such as server or laptop.",
        columns=("name", "comment"),
        attributes={"name": _text("name"), "comment": _text("comment"), **_DATED},
        form="computertype",
    ),
    _dropdown(
        "phone_model", "PhoneModel", "Phone Model", "Phone Models", "Models of phone.", "phonemodel"
    ),
    _dropdown(
        "phone_type",
        "PhoneType",
        "Phone Type",
        "Phone Types",
        "Kinds of phone, such as desk or conference.",
        "phonetype",
    ),
    _dropdown(
        "printer_model",
        "PrinterModel",
        "Printer Model",
        "Printer Models",
        "Models of printer.",
        "printermodel",
    ),
    _dropdown(
        "printer_type",
        "PrinterType",
        "Printer Type",
        "Printer Types",
        "Kinds of printer, such as laser or label.",
        "printertype",
    ),
    _dropdown(
        "rack_model", "RackModel", "Rack Model", "Rack Models", "Models of rack.", "rackmodel"
    ),
    _dropdown(
        "rack_type",
        "RackType",
        "Rack Type",
        "Rack Types",
        "Kinds of rack, such as open frame or cabinet.",
        "racktype",
    ),
    GlpiObjectType(
        name="network_port",
        itemtype="NetworkPort",
        group="Networking",
        display_name="Network Port",
        plural="Network Ports",
        description="Ports of network devices, computers and other assets.",
        columns=("name", "itemtype", "logical_number", "instantiation_type", "mac"),
        search_fields=("name", "mac", "comment"),
        attributes={
            "name": _text("name"),
            "itemtype": _text("itemtype"),
            "items_id": _int("items_id"),
            "logical_number": _int("logical_number"),
            "instantiation_type": _text("instantiation_type"),
            "mac": _text("mac"),
            "ifalias": _text("ifalias"),
            "ifdescr": _text("ifdescr"),
            "ifspeed": _int("ifspeed"),
            "ifmtu": _int("ifmtu"),
            "ifstatus": _text("ifstatus"),
            "comment": _text("comment"),
            "is_dynamic": _int("is_dynamic"),
            "entity": _name("entities_id"),
            **_DATED,
        },
        relationships=(*_ITEM_EDGES, _rel("entity", "entity", "entities_id")),
        keys_names=("entities_id",),
        item_links=(("itemtype", "items_id"),),
        form="networkport",
    ),
    GlpiObjectType(
        name="ip_address",
        itemtype="IPAddress",
        group="Networking",
        display_name="IP Address",
        plural="IP Addresses",
        description=(
            "IP addresses, with the asset each belongs to (through its port's network name)."
        ),
        columns=("name", "version", "mainitemtype", "mainitems_id"),
        search_fields=("name",),
        attributes={
            "address": _text("name"),
            "version": _int("version"),
            "mainitemtype": _text("mainitemtype"),
            "mainitems_id": _int("mainitems_id"),
            "itemtype": _text("itemtype"),
            "items_id": _int("items_id"),
            "is_dynamic": _int("is_dynamic"),
            "entity": _name("entities_id"),
        },
        relationships=(*_ITEM_EDGES, _rel("entity", "entity", "entities_id")),
        keys_names=("entities_id",),
        item_links=(("mainitemtype", "mainitems_id"),),
    ),
    GlpiObjectType(
        name="ip_network",
        itemtype="IPNetwork",
        group="Networking",
        display_name="IP Network",
        plural="IP Networks",
        description="IP networks, nested by their parent network.",
        display_name_field="completename",
        columns=("name", "address", "netmask", "gateway", "version"),
        search_fields=("name", "completename", "address", "comment"),
        attributes={
            "name": _text("name"),
            "completename": _text("completename"),
            "address": _text("address"),
            "netmask": _text("netmask"),
            "gateway": _text("gateway"),
            "version": _int("version"),
            "addressable": _int("addressable"),
            "parent": _name("ipnetworks_id"),
            "comment": _text("comment"),
            **_ENTITY,
            **_DATED,
        },
        relationships=(
            _rel("parent", "ip_network", "ipnetworks_id"),
            _rel("entity", "entity", "entities_id"),
        ),
        keys_names=("entities_id", "ipnetworks_id"),
        form="ipnetwork",
    ),
    GlpiObjectType(
        name="vlan",
        itemtype="Vlan",
        group="Networking",
        display_name="VLAN",
        plural="VLANs",
        description="VLANs.",
        columns=("name", "tag", "comment"),
        search_fields=("name", "tag", "comment"),
        attributes={
            "name": _text("name"),
            "tag": _int("tag"),
            "comment": _text("comment"),
            **_ENTITY,
            **_DATED,
        },
        relationships=(_rel("entity", "entity", "entities_id"),),
        keys_names=("entities_id",),
        form="vlan",
    ),
)

BY_ID: Mapping[str, GlpiObjectType] = MappingProxyType({entry.id: entry for entry in OBJECT_TYPES})
ALL_OBJECT_TYPE_IDS: tuple[str, ...] = tuple(sorted(BY_ID))
DEVICE_TYPE_ID = DEVICE_BINDING.object_type
LOCATION_TYPE_ID = LOCATION_BINDING.object_type


def object_type_specs() -> tuple[ObjectTypeSpec, ...]:
    return tuple(entry.spec for entry in OBJECT_TYPES)
