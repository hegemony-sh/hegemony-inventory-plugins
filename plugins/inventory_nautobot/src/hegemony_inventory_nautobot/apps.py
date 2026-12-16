# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Families for the models of installed Nautobot apps, found in the instance's schema.

The catalogue names Nautobot's built-in models; an app (Nautobot's word for a plugin)
adds models the catalogue cannot know. Each app serves its models under
``/api/plugins/<app>/<model>/``, and Nautobot's OpenAPI document (``/api/swagger.json``)
describes every one of them. That document is large (15-20 MB, several seconds to
generate), so it is read only when the operator asked for app models and
``/api/status/`` says an app is installed.

An app family is generic: its scalar properties become attributes, a choice its value,
a related object its display name. Edges are not derived, because the schema says a
property is a related object but not which model it points at. A family is read back
from the mapping discovery returned (the platform hands it to every read), so
everything a read needs is written into that mapping's ``source``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from hegemony_inventory_sdk import validate_object_type_id

from .catalogue import CUSTOM_FIELD_PREFIX, ID_PREFIX, Attr, NautobotObjectType
from .config import APP_ID_PREFIX

#: An app's list endpoint as the schema names it (relative to ``/api``).
_SCHEMA_PATH = re.compile(r"^/plugins/([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_-]*)/$")
#: The same endpoint as a read requests it, which is all a handed-back mapping may name.
ENDPOINT = re.compile(r"^/api/plugins/([a-z0-9][a-z0-9_-]*)/([a-z0-9][a-z0-9_-]*)/$")


def family_id(app: str, segment: str) -> str:
    """The object type id of the app endpoint ``/api/plugins/<app>/<segment>/``."""
    return f"{APP_ID_PREFIX}{app}.{segment}"


#: Properties every Nautobot serializer carries that say nothing an operator reads:
#: links, the type label, and the containers of related data.
_NOISE = frozenset(
    {
        "id",
        "object_type",
        "url",
        "natural_slug",
        "notes_url",
        "computed_fields",
        "relationships",
        "config_context",
    }
)
_SCALARS = frozenset({"string", "integer", "number", "boolean"})


#: Words NetBox and Nautobot spell in lower case in an endpoint segment but people write
#: as acronyms. Without this, ``ip-addresses`` reads as "Ip Addresses" and ``vlans`` as
#: "Vlans". Keyed by the lower-case word; a plural adds a lower-case "s" ("VLANs").
_ACRONYMS: Mapping[str, str] = {
    "asn": "ASN",
    "fhrp": "FHRP",
    "ike": "IKE",
    "ip": "IP",
    "ipsec": "IPsec",
    "l2vpn": "L2VPN",
    "lan": "LAN",
    "mac": "MAC",
    "rir": "RIR",
    "vlan": "VLAN",
    "vrf": "VRF",
}


def _title_word(word: str) -> str:
    lower = word.lower()
    if lower in _ACRONYMS:
        return _ACRONYMS[lower]
    if lower.endswith("s") and lower[:-1] in _ACRONYMS:
        return _ACRONYMS[lower[:-1]] + "s"
    return word.capitalize()


def _titleize(segment: str) -> str:
    return " ".join(_title_word(word) for word in segment.replace("_", "-").split("-") if word)


def _singular(segment: str) -> str:
    for suffix, replacement in (("ies", "y"), ("sses", "ss"), ("xes", "x")):
        if segment.endswith(suffix) and segment != suffix:
            return segment[: -len(suffix)] + replacement
    if segment.endswith("s") and not segment.endswith(("ss", "is", "us")):
        return segment[:-1]
    return segment


class _Schema:
    def __init__(self, document: Mapping[str, Any]) -> None:
        components = document.get("components")
        schemas = components.get("schemas") if isinstance(components, Mapping) else None
        self.components: Mapping[str, Any] = schemas if isinstance(schemas, Mapping) else {}

    def resolve(self, node: Any, depth: int = 0) -> Mapping[str, Any]:
        """``node`` with a ``$ref`` (or a lone ``allOf`` of one) followed."""
        if not isinstance(node, Mapping) or depth > 8:
            return {}
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            return self.resolve(self.components.get(ref.rsplit("/", 1)[-1]), depth + 1)
        all_of = node.get("allOf")
        if isinstance(all_of, list) and len(all_of) == 1:
            return self.resolve(all_of[0], depth + 1)
        return node

    def results_item(self, operation: Mapping[str, Any]) -> Mapping[str, Any]:
        """The component a paginated list operation returns rows of."""
        responses = operation.get("responses")
        ok = responses.get("200") if isinstance(responses, Mapping) else None
        content = ok.get("content") if isinstance(ok, Mapping) else None
        body = content.get("application/json") if isinstance(content, Mapping) else None
        page = self.resolve(body.get("schema") if isinstance(body, Mapping) else None)
        properties = page.get("properties")
        results = properties.get("results") if isinstance(properties, Mapping) else None
        return self.resolve(results.get("items") if isinstance(results, Mapping) else None)


def _kind(node: Mapping[str, Any]) -> str | None:
    """The one JSON type ``node`` declares, with OpenAPI 3.1's ``"null"`` member dropped.

    OpenAPI 3.1 writes a nullable property as ``type: ["string", "null"]``; a union of
    two real types has no single stored type, so it is ``None``.
    """
    kind = node.get("type")
    if isinstance(kind, str):
        return kind
    if isinstance(kind, list):
        kinds = {member for member in kind if isinstance(member, str) and member != "null"}
        if len(kinds) == 1:
            return kinds.pop()
    return None


def _attribute(name: str, node: Mapping[str, Any], schema: _Schema) -> Attr | None:
    """One property as a stored attribute, or ``None`` when it is not one."""
    kind = _kind(node)
    if kind in _SCALARS:
        return Attr(name, str(kind))
    if kind == "array":
        item_kind = _kind(schema.resolve(node.get("items")))
        # Tags keep the whole list, as on the built-in families; any other list of
        # related objects is a many-to-many field and not an attribute.
        if item_kind in _SCALARS or name == "tags":
            return Attr(name, "array")
        return None
    properties = node.get("properties")
    if kind == "object" and isinstance(properties, Mapping):
        if "value" in properties:
            # A choice served as {value, label}: stored as its value, typed as the value is.
            value_kind = _kind(schema.resolve(properties["value"]))
            return Attr(f"{name}.value", str(value_kind) if value_kind in _SCALARS else "string")
        if "id" in properties and "object_type" in properties:
            # A related object: read at depth 1, so it arrives with its display name.
            return Attr(f"{name}.display")
        return None
    if kind == "object" or "additionalProperties" in node:
        return Attr(name, "object")
    return None


def app_families(document: Mapping[str, Any]) -> tuple[list[NautobotObjectType], list[str]]:
    """Every app list endpoint in a Nautobot OpenAPI document, as a family.

    Returns the families and a warning for each app endpoint that could not be read as
    one; a warning never stops the others.
    """
    schema = _Schema(document)
    paths = document.get("paths")
    families: list[NautobotObjectType] = []
    warnings: list[str] = []
    for path, operations in sorted(paths.items() if isinstance(paths, Mapping) else ()):
        match = _SCHEMA_PATH.fullmatch(str(path))
        operation = operations.get("get") if isinstance(operations, Mapping) else None
        if match is None or not isinstance(operation, Mapping):
            continue
        app, segment = match.groups()
        type_id = family_id(app, segment)
        try:
            validate_object_type_id(type_id)
        except ValueError:
            warnings.append(f"/api{path}: the id {type_id!r} is not a valid object type id")
            continue
        component = schema.results_item(operation)
        properties = component.get("properties")
        if not isinstance(properties, Mapping) or "id" not in properties:
            warnings.append(f"/api{path}: the schema names no row with an id")
            continue
        attributes: dict[str, Attr] = {}
        for name, node in properties.items():
            if not isinstance(name, str) or name in _NOISE or name.startswith(CUSTOM_FIELD_PREFIX):
                continue
            attribute = _attribute(name, schema.resolve(node), schema)
            if attribute is not None:
                attributes[name] = attribute
        parameters = {
            parameter.get("name")
            for parameter in operation.get("parameters") or ()
            if isinstance(parameter, Mapping)
        }
        name_field = "name" if "name" in attributes else "display"
        singular = _titleize(_singular(segment))
        families.append(
            NautobotObjectType(
                name=type_id.removeprefix(ID_PREFIX),
                endpoint=f"/api{path}",
                app=app,
                display_name=singular,
                plural=_titleize(segment),
                description=f"Rows of the Nautobot app endpoint /api{path}.",
                attributes=attributes,
                name_field=name_field,
                columns=(name_field,),
                search_fields=tuple(
                    field for field in ("name", "display", "description") if field in attributes
                )
                or (name_field,),
                delta="last_updated__gte" in parameters,
                tenant_filter="tenant" in parameters,
                group=f"Nautobot app {_titleize(app)}",
            )
        )
    return families, warnings


def family_from_mapping(object_type: str, mapping: Any) -> NautobotObjectType | None:
    """The app family a discovery mapping describes, or ``None`` if it describes none.

    The mapping comes back from the platform's store, so nothing in it is trusted to
    widen what this provider reads: the id must be an app id, and the endpoint an app
    list endpoint on the configured Nautobot, and the very endpoint the id names, so a
    mapping cannot read one app's model under another family's id.
    """
    if mapping is None or not object_type.startswith(APP_ID_PREFIX):
        return None
    if getattr(mapping, "object_type", None) != object_type:
        return None
    source = mapping.source or {}
    endpoint = str(source.get("endpoint", ""))
    match = ENDPOINT.fullmatch(endpoint)
    if match is None or family_id(*match.groups()) != object_type:
        return None
    field_map = dict(mapping.field_map or {})
    return NautobotObjectType(
        name=object_type.removeprefix(ID_PREFIX),
        endpoint=endpoint,
        app=match.group(1),
        display_name=object_type,
        plural=object_type,
        description="",
        attributes={name: Attr(str(path)) for name, path in field_map.items()},
        name_field=str(mapping.name_field or "display"),
        delta=source.get("delta") == "true",
        tenant_filter=source.get("tenant_filter") == "true",
    )
