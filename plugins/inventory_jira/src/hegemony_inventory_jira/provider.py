# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Jira Assets inventory provider, over the Assets REST API on the Jira site.

**No fixed model.** Every Assets customer builds their own object schemas and object
types, so this provider ships no catalogue. Discovery turns every object type in the
configured schemas into a family (``jira.<schema key>.<type>``), and the platform hands
the stored mapping back on each read: its ``source`` says which object type to read.

**One host.** Assets is read through the site's own gateway,
``<site>/gateway/api/jsm/assets/workspace/<id>/v1/``, with the same credentials as the
rest of Jira, so the provider never talks to any host but the configured site.

**Reads.** Objects are searched with AQL (Assets Query Language), always as
``objectTypeId = <type> AND (<configured filter>)``, ordered by key, which follows the
object id. Pages are keyed by object id (``objectId > <last id seen>``) until Assets
says the last one was read, so an object deleted during a read never hides a later one;
an object created during a read lands on the last page, and one read twice is kept once.

**Records.** An object's attributes are keyed by name (see :mod:`.naming`). A reference
attribute stores the referenced object's label and makes an edge to its id, in the
family of the referenced object's own type; a status stores the status name. Only the
first referenced object of a multi-valued reference makes an edge.

**Delta reads.** Every object carries ``updated``, an ISO 8601 time with its zone. Its
UTC spelling to the millisecond is the object's marker, and a delta read adds
``Updated >= "<marker less delta_grace_seconds>"``, always with ``Z``: AQL reads a time
without a zone in a zone the provider cannot see (see :func:`_since`). Pages are keyed
by id, so an object on an early page that changes during a long read is not read again;
a later page may still hold an object stamped after that change. No marker of a paged
read is therefore later than the moment the read began, by Jira's own clock (see
:func:`_started`), and without a readable clock no marker is set at all.
"""

from __future__ import annotations

import base64
import builtins
import math
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    DiscoveryResult,
    InventoryProvider,
    InventoryProviderError,
    ObjectDescriptor,
    ObjectFieldMapping,
    ObjectTypeRelationshipSpec,
    ObjectTypeSpec,
    ObjectTypeUIHints,
    PlatformServices,
    ProjectionBinding,
    ProviderCallContext,
    ProviderErrorCode,
    ProviderTestResult,
    RelationshipMapping,
    ResourceRef,
    ResourceType,
    SiteRef,
    map_record,
    not_supported,
)

from ._http import HttpResponse, HttpSettings, HttpSource
from .bindings import check_names, plan_bindings
from .config import FAMILY_ID, JiraProviderConfig, aql_quote
from .naming import RESERVED_KEYS, assign_keys, family_id, slug

_WORKSPACE = "rest/servicedeskapi/assets/workspace"
_ASSETS = "gateway/api/jsm/assets/workspace/{workspace}/v1/"
#: Assets ids are decimal; anything longer than this names nothing.
_MAX_ID_DIGITS = 18
_SCHEMA_PAGE = 50


def _jira_detail(payload: Any) -> str | None:
    """Jira's reason for a refusal: ``{"errorMessages": [...], "errors": {...}}``."""
    if not isinstance(payload, Mapping):
        return None
    reasons: list[str] = []
    messages = payload.get("errorMessages")
    if isinstance(messages, list):
        reasons.extend(m.strip() for m in messages if isinstance(m, str) and m.strip())
    errors = payload.get("errors")
    if isinstance(errors, Mapping):
        reasons.extend(v.strip() for v in errors.values() if isinstance(v, str) and v.strip())
    message = payload.get("message")
    if not reasons and isinstance(message, str) and message.strip():
        reasons.append(message.strip())
    return "; ".join(reasons) or None


def _text(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    text = str(value).strip()
    return text or None


#: Assets orders by Key, whose number is the object id: the keyed read relies on it.
_ORDER = " order by Key asc"


def _flag(value: Any) -> bool | None:
    """A boolean Assets sends as a bool or as the strings ``"true"``/``"false"``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    return None


def _digits(value: Any) -> str | None:
    """``value`` as a canonical Assets id, or ``None`` when it is not one."""
    text = _text(value)
    if text is None or not text.isascii() or not text.isdigit():
        return None
    text = text.lstrip("0") or "0"
    return text if len(text) <= _MAX_ID_DIGITS else None


def _stamp(value: Any) -> datetime | None:
    """An Assets time, ``2026-12-11T19:34:07.097Z``, as an aware time in UTC.

    Only a time that names its zone is read. A bare one could be in any zone, and a
    marker read in the wrong one would move a delta read hours past a change.
    """
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value.strip())
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None
        return stamp.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def _spell(stamp: datetime) -> str:
    """``stamp`` in UTC to the millisecond, with ``Z``: ``2026-12-11T19:34:07.097Z``.

    One width and one zone, so the platform's text comparison of two markers is their
    time order. Assets keeps milliseconds; anything finer is cut, never rounded up, so
    a marker is never later than the time it stands for.
    """
    naive = stamp.astimezone(UTC).replace(tzinfo=None)
    return naive.isoformat(timespec="milliseconds") + "Z"


def _started(headers: Mapping[str, str], elapsed: float) -> str | None:
    """When a request reached Jira, at the latest, as a marker; ``None`` without a
    readable ``Date`` header.

    ``Date`` is Jira's clock when it answered. The request reached it no more than
    ``elapsed`` seconds earlier, and ``Date`` drops the fraction of its second: so the
    request reached it no later than ``Date`` less ``elapsed`` rounded up, less one more
    second. Any skew between that clock and the one stamping ``updated`` is far inside
    ``delta_grace_seconds``, which the next read subtracts again.
    """
    value = headers.get("date")
    if not value:
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment.tzinfo is None:
        return None
    return _spell(moment - timedelta(seconds=math.ceil(max(elapsed, 0.0)) + 1))


def _since(marker: str, grace_seconds: int) -> str | None:
    """Where a delta read from ``marker`` starts, as AQL reads it; ``None`` for none.

    AQL reads a date without a zone in a zone the provider cannot see. On a Jira Cloud
    site whose account and server time were Europe/Prague, ``yyyy-MM-dd HH:mm`` was
    read as UTC, and ``yyyy-MM-dd HH:mm:ss`` matched nothing at all rather than
    failing. An ISO 8601 time ending in ``Z`` was read as that instant, to the
    millisecond, so that is the only form sent. A marker this provider cannot read
    gives ``None``: the read is a full one, more rather than less.
    """
    stamp = _stamp(marker)
    if stamp is None:
        return None
    try:
        stamp -= timedelta(seconds=grace_seconds)
    except OverflowError:
        stamp = datetime.min.replace(tzinfo=UTC)
    return _spell(stamp)


@dataclass(frozen=True, slots=True)
class _Attribute:
    """One attribute of an object type, as the provider stores it."""

    id: str
    key: str
    name: str
    #: text, int, float, bool, ref, status or other.
    kind: str
    many: bool
    ref_type_id: str | None = None


_DEFAULT_KINDS = {1: "int", 2: "bool", 3: "float"}
_JSON_TYPES = {
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
}


def _attributes(definitions: Any) -> builtins.list[_Attribute]:
    """An object type's attributes, system ones (key, created, updated) left out."""
    items = definitions if isinstance(definitions, list) else []
    usable = [
        item
        for item in items
        if isinstance(item, Mapping) and _digits(item.get("id")) and not item.get("system")
    ]
    keys = assign_keys(
        [{"id": _digits(item["id"]), "name": item.get("name")} for item in usable],
        reserved=RESERVED_KEYS,
    )
    found: list[_Attribute] = []
    for item in usable:
        ident = str(_digits(item["id"]))
        kind = "other"
        ref_type_id = None
        if item.get("type") == 0:
            default = item.get("defaultType")
            default_id = default.get("id") if isinstance(default, Mapping) else None
            kind = _DEFAULT_KINDS.get(default_id, "text") if isinstance(default_id, int) else "text"
        elif item.get("type") == 1:
            kind = "ref"
            ref_type_id = _digits(item.get("referenceObjectTypeId"))
        elif item.get("type") == 7:
            kind = "status"
        cardinality = item.get("maximumCardinality")
        name = item.get("name")
        found.append(
            _Attribute(
                id=ident,
                key=keys[ident],
                name=name if isinstance(name, str) and name.strip() else keys[ident],
                kind=kind,
                many=isinstance(cardinality, int) and cardinality != 1,
                ref_type_id=ref_type_id,
            )
        )
    found.sort(key=lambda attribute: int(attribute.id))
    return found


def _value(attribute: _Attribute, raw: Mapping[str, Any]) -> Any:
    """One stored value of ``attribute``, from an ``objectAttributeValues`` entry."""
    if attribute.kind == "ref":
        target = raw.get("referencedObject")
        return _text(target.get("label")) if isinstance(target, Mapping) else None
    if attribute.kind == "status":
        status = raw.get("status")
        return _text(status.get("name")) if isinstance(status, Mapping) else None
    value = raw.get("value")
    if attribute.kind == "text":
        return value if isinstance(value, str) else _text(value)
    if attribute.kind in ("int", "float"):
        if isinstance(value, int | float) and not isinstance(value, bool):
            return value
        try:
            number = float(str(value)) if attribute.kind == "float" else int(str(value))
        except ValueError:
            return None
        return number
    if attribute.kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        return True if text == "true" else False if text == "false" else None
    return _text(raw.get("displayValue")) or _text(value)


class _MalformedRecord(ValueError):
    """An object whose attribute values are not a list; the reader turns it typed."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _record(item: Mapping[str, Any], attributes: Iterable[_Attribute]) -> dict[str, Any]:
    """An Assets object as the mapping reads it: ``attrs`` by key, ``refs`` for edges."""
    by_id = {attribute.id: attribute for attribute in attributes}
    attrs: dict[str, Any] = {
        attribute.key: [] if attribute.many else None for attribute in by_id.values()
    }
    refs: dict[str, str | None] = {}
    #: The object type of each edge's target, as (type id, schema id), when Assets says.
    ref_types: dict[str, tuple[str, str]] = {}
    entries = item.get("attributes")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping):
            continue
        attribute = by_id.get(str(_digits(entry.get("objectTypeAttributeId"))))
        if attribute is None:
            continue
        # null, like a missing key or [], is an attribute holding nothing: Assets has no
        # other way to say so, and refusing it would fail a sync over an empty field.
        listed = entry.get("objectAttributeValues")
        if listed is not None and not isinstance(listed, list):
            raise _MalformedRecord(attribute.key)
        raws = [raw for raw in listed or [] if isinstance(raw, Mapping)]
        values = [value for raw in raws if (value := _value(attribute, raw)) is not None]
        attrs[attribute.key] = values if attribute.many else (values[0] if values else None)
        if attribute.kind == "ref":
            targets = [
                target
                for raw in raws
                if isinstance(target := raw.get("referencedObject"), Mapping)
                and _digits(target.get("id"))
            ]
            first = targets[0] if targets else None
            refs[attribute.key] = _digits(first.get("id")) if first else None
            kind = first.get("objectType") if first else None
            if isinstance(kind, Mapping) and (type_id := _digits(kind.get("id"))):
                ref_types[attribute.key] = (type_id, _digits(kind.get("objectSchemaId")) or "")
    return {
        "id": _digits(item.get("id")),
        "object_key": _text(item.get("objectKey")),
        "label": _text(item.get("label")),
        "created": _text(item.get("created")),
        "updated": _text(item.get("updated")),
        "attrs": attrs,
        "refs": refs,
        "ref_types": ref_types,
    }


@dataclass(frozen=True, slots=True)
class _Reader:
    """Requests to one Assets workspace, under one client and one credential."""

    http: HttpSource
    client: httpx.AsyncClient
    headers: Mapping[str, str]
    secrets: tuple[str | None, ...]
    assets: str

    async def get(self, path: str, operation: str) -> HttpResponse:
        return await self.http.request(
            self.assets + path,
            operation,
            client=self.client,
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
        )

    async def aql(self, query: str, start: int, size: int, operation: str) -> HttpResponse:
        params = urlencode({"startAt": start, "maxResults": size, "includeAttributes": "true"})
        return await self.http.request(
            f"{self.assets}object/aql?{params}",
            operation,
            client=self.client,
            method="POST",
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
            json_body={"qlQuery": query},
        )


@dataclass(frozen=True, slots=True)
class _Family:
    """How to reach one family: from the mapping discovery stored."""

    mapping: ObjectFieldMapping
    schema_key: str
    type_id: str


class _Catalogue:
    """What one operation has learnt of the workspace: schemas, types, family ids.

    Each is read once, when first needed. A reference can point into any schema, read
    or not, and its family id needs that schema's type keys, so a schema's types are
    read when a reference asks for them too.
    """

    def __init__(self, provider: JiraInventoryProvider, reader: _Reader, operation: str) -> None:
        self.provider = provider
        self.reader = reader
        self.operation = operation
        self._schemas: builtins.list[dict[str, str]] | None = None
        self.types: dict[str, builtins.list[dict[str, Any]]] = {}
        self._families: dict[str, str] = {}

    async def schemas(self) -> builtins.list[dict[str, str]]:
        if self._schemas is None:
            self._schemas = await self.provider._schemas(self.reader, self.operation)
        return self._schemas

    async def types_of(self, schema: Mapping[str, str]) -> builtins.list[dict[str, Any]]:
        if schema["id"] not in self.types:
            types = await self.provider._types(self.reader, schema, self.operation)
            self.types[schema["id"]] = types
            self._families.update((entry["id"], entry["family"]) for entry in types)
        return self.types[schema["id"]]

    async def family_of(self, type_id: str, schema_id: str) -> str | None:
        if type_id not in self._families:
            schema = next((s for s in await self.schemas() if s["id"] == schema_id), None)
            if schema is not None and schema_id not in self.types:
                await self.types_of(schema)
        return self._families.get(type_id)

    async def describe(
        self, schema: Mapping[str, str], entry: Mapping[str, Any]
    ) -> tuple[ObjectTypeSpec, ObjectFieldMapping]:
        """The spec and mapping of one type, its references named by family."""
        response = await self.reader.get(f"objecttype/{entry['id']}/attributes", self.operation)
        if not isinstance(response.data, list):
            raise self.provider._malformed(
                "Jira Assets attribute list is malformed", self.operation
            )
        attributes = _attributes(response.data)
        reference_schemas = _reference_schemas(response.data)
        targets: dict[str, str] = {}
        for attribute in attributes:
            if attribute.kind == "ref" and attribute.ref_type_id:
                target = await self.family_of(
                    attribute.ref_type_id,
                    reference_schemas.get(attribute.ref_type_id, schema["id"]),
                )
                if target:
                    targets[attribute.key] = target
        return _family_description(schema, entry, attributes, targets)


class JiraInventoryProvider(InventoryProvider):
    provider_type = "jira"
    capabilities = frozenset(
        {Capability.READ, Capability.QUERY, Capability.DISCOVER, Capability.DELTA}
    )
    # Every family is discovered; devices and sites are projected from two of them, so
    # the platform must not ask for those through query_devices/list_sites.
    supported_resources: frozenset[str] = frozenset()
    config_schema = JiraProviderConfig.model_json_schema()

    def __init__(
        self, *, provider_id: str, config: dict[str, Any], services: PlatformServices
    ) -> None:
        self.id = provider_id
        self.config = JiraProviderConfig.model_validate(config or {})
        self._services = services
        self._http = HttpSource(
            HttpSettings(
                product="Jira",
                base_url=str(self.config.url),
                token_ref=self.config.api_token_ref,
                # Not used: the Authorization header is built in _reader(), because
                # basic authentication needs the username as well as the token.
                auth_schemes=("Bearer",),
                verify_tls=self.config.verify_tls,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                public_url=str(self.config.public_url) if self.config.public_url else None,
                extra_headers=(("Accept", "application/json"),),
                detail_reader=_jira_detail,
            ),
            provider_id=provider_id,
            provider_type=self.provider_type,
            services=services,
        )

    # -- devices and sites are object families ----------------------------------------

    def configured_projection_bindings(
        self, object_types: Iterable[str]
    ) -> tuple[ProjectionBinding, ...]:
        """The bindings for these families, rebuilt from the current configuration."""
        return plan_bindings(self.config, object_types=object_types).bindings

    async def list(
        self,
        resource_type: ResourceType,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ResourceRef]:
        if resource_type in (ResourceType.DEVICE, ResourceType.SITE):
            raise self._read_them_as_objects(context.operation)
        return []

    async def get(
        self, resource_type: ResourceType, external_id: str, *, context: ProviderCallContext
    ) -> DeviceDescriptor | SiteRef | ResourceRef:
        if resource_type in (ResourceType.DEVICE, ResourceType.SITE):
            raise self._read_them_as_objects(context.operation)
        raise self._http.error(
            ProviderErrorCode.MALFORMED_QUERY,
            f"Jira does not serve resource type {resource_type}",
            context.operation,
        )

    async def query_devices(
        self, expr: str, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[DeviceDescriptor]:
        raise self._read_them_as_objects(context.operation)

    async def list_sites(
        self, *, limit: int | None = None, context: ProviderCallContext
    ) -> builtins.list[SiteRef]:
        raise self._read_them_as_objects(context.operation)

    def _read_them_as_objects(self, operation: str) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            "This Jira provider reads Assets object types as object families and the "
            "platform writes devices and sites from the stored rows. Run Discover on "
            "this provider so it can say which families those are.",
            operation,
        )

    # -- requests -------------------------------------------------------------------

    async def _authorization(self, operation: str) -> tuple[str, tuple[str | None, ...]]:
        token = (await self._http.token(operation) or "").strip()
        if not token:
            raise self._http.error(
                ProviderErrorCode.AUTH_FAILED,
                "Jira API token reference resolved to nothing",
                operation,
            )
        if self.config.auth_type == "basic":
            pair = f"{self.config.username}:{token}".encode()
            encoded = base64.b64encode(pair).decode("ascii")
            return f"Basic {encoded}", (token, encoded)
        return f"Bearer {token}", (token,)

    async def _workspace(self, reader: _Reader, operation: str) -> str:
        if self.config.workspace_id:
            return self.config.workspace_id
        response = await self._http.request(
            _WORKSPACE,
            operation,
            client=reader.client,
            headers=reader.headers,
            send_token=False,
            secrets=reader.secrets,
        )
        values = response.data.get("values") if isinstance(response.data, Mapping) else None
        first = values[0] if isinstance(values, list) and values else None
        workspace = first.get("workspaceId") if isinstance(first, Mapping) else None
        if (
            not isinstance(workspace, str)
            or not workspace
            or len(workspace) > 64
            or not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in workspace)
        ):
            raise self._http.error(
                ProviderErrorCode.NOT_FOUND,
                "This Jira site has no Assets workspace the account can see",
                operation,
            )
        return workspace

    @asynccontextmanager
    async def _reader(self, operation: str) -> AsyncIterator[_Reader]:
        authorization, secrets = await self._authorization(operation)
        async with self._http.client() as client:
            reader = _Reader(
                http=self._http,
                client=client,
                headers={"Authorization": authorization},
                secrets=secrets,
                assets="",
            )
            workspace = await self._workspace(reader, operation)
            yield replace(reader, assets=_ASSETS.format(workspace=quote(workspace, safe="")))

    def _malformed(self, message: str, operation: str, **details: Any) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            message,
            operation,
            safe_details=details,
        )

    def _record(
        self, item: Mapping[str, Any], attributes: Iterable[_Attribute], operation: str
    ) -> dict[str, Any]:
        try:
            return _record(item, attributes)
        except _MalformedRecord as exc:
            raise self._malformed(
                "Jira Assets object attribute values are malformed", operation, attribute=exc.key
            ) from None

    # -- object families ------------------------------------------------------------

    def _family(self, object_type: str, context: ProviderCallContext) -> _Family | None:
        mapping = context.object_mapping
        if mapping is None or mapping.object_type != object_type:
            return None
        type_id = _digits(mapping.source.get("object_type_id"))
        schema_key = str(mapping.source.get("schema_key", "")).upper()
        if type_id is None or not schema_key:
            return None
        if self.config.schemas and schema_key not in self.config.schemas:
            # Discovered while the schema was configured; reading it now would read
            # past what the provider is configured to see.
            raise self._http.error(
                ProviderErrorCode.MALFORMED_QUERY,
                f"Jira object type {object_type} is in schema {schema_key}, which this "
                "provider no longer reads; run Discover again",
                context.operation,
            )
        return _Family(mapping=mapping, schema_key=schema_key, type_id=type_id)

    async def _resolve(
        self, catalogue: _Catalogue, object_type: str, context: ProviderCallContext
    ) -> _Family:
        """A family the platform passed no stored mapping for, found from its id.

        The platform hands back what discovery stored; a call made before that, or
        without it, names only the family. ``jira.<schema key>.<type key>`` is enough to
        find it again, in a schema this provider reads.
        """
        operation = context.operation
        if FAMILY_ID.match(object_type):
            _, schema_part, _ = object_type.split(".", 2)
            schema = next(
                (s for s in await catalogue.schemas() if slug(s["key"]) == schema_part), None
            )
            if schema is not None and (
                not self.config.schemas or schema["key"] in self.config.schemas
            ):
                entry = next(
                    (
                        entry
                        for entry in await catalogue.types_of(schema)
                        if entry["family"] == object_type and not entry["abstract"]
                    ),
                    None,
                )
                if entry is not None:
                    _, mapping = await catalogue.describe(schema, entry)
                    return _Family(mapping=mapping, schema_key=schema["key"], type_id=entry["id"])
        raise not_supported(self.id, self.provider_type, f"{operation}:{object_type}")

    async def _type_attributes(
        self, reader: _Reader, type_id: str, operation: str
    ) -> builtins.list[_Attribute]:
        response = await reader.get(f"objecttype/{type_id}/attributes", operation)
        if not isinstance(response.data, list):
            raise self._malformed("Jira Assets attribute list is malformed", operation)
        return _attributes(response.data)

    def _aql(
        self,
        family: _Family,
        attributes: Iterable[_Attribute],
        query: Mapping[str, Any] | None,
        operation: str,
        *,
        object_id: str | None = None,
        since: str | None = None,
    ) -> str:
        """``objectTypeId = N AND (<filter>) AND <since> AND <query> order by Key asc``.

        ``since`` is a marker the platform handed back; the read starts
        ``delta_grace_seconds`` before it (see :func:`_since`).
        """
        clauses = [f"objectTypeId = {family.type_id}"]
        if object_id is not None:
            clauses.append(f"objectId = {object_id}")
        configured = self.config.inventory_filter.queries.get(family.mapping.object_type)
        if configured:
            clauses.append(f"({configured})")
        start = _since(since, self.config.delta_grace_seconds) if since else None
        if start is not None:
            # At or after, not after: two objects saved in one millisecond share a time.
            clauses.append(f'Updated >= "{start}"')
        names = {attribute.key: attribute.name for attribute in attributes}
        names["object_key"] = "Key"
        for key, value in sorted((query or {}).items()):
            if value is None:
                continue
            name = names.get(str(key))
            if name is None:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"Jira object type {family.mapping.object_type} has no attribute {key!r}",
                    operation,
                )
            values = (
                [item for item in value if item is not None]
                if isinstance(value, list | tuple | set)
                else [value]
            )
            try:
                literals = [aql_quote(str(item)) for item in values]
                attribute = aql_quote(name)
            except ValueError as exc:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"Jira query on {key!r} is not accepted: {exc}",
                    operation,
                ) from exc
            if not literals:
                continue
            if len(literals) == 1:
                clauses.append(f"{attribute} = {literals[0]}")
            else:
                clauses.append(f"{attribute} IN ({', '.join(literals)})")
        return " AND ".join(clauses) + _ORDER

    def _objects(self, data: Any, operation: str, page: int) -> builtins.list[Mapping[str, Any]]:
        values = data.get("values") if isinstance(data, Mapping) else None
        if not isinstance(values, list):
            raise self._http.error(
                ProviderErrorCode.PAGINATION_FAILED,
                "Jira Assets search response is malformed",
                operation,
                safe_details={"page": page},
            )
        for index, item in enumerate(values):
            if not isinstance(item, Mapping) or _digits(item.get("id")) is None:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Jira Assets search result has no usable id",
                    operation,
                    safe_details={"page": page, "result_index": index},
                )
        return values

    async def _pages(
        self,
        reader: _Reader,
        query: str,
        attributes: builtins.list[_Attribute],
        operation: str,
        *,
        size: int | None = None,
        clock: dict[str, str] | None = None,
    ) -> AsyncGenerator[builtins.list[dict[str, Any]]]:
        """Each page of records, by object id, until Assets says it sent the last one.

        Pages are keyed, not offset: each asks for ``objectId > <last id seen>`` from
        ``startAt=0``. With offsets, an object deleted during the read moved every later
        one up a place and one live object was never read, so a device that still exists
        went stale for a sync. A key order that does not follow the id, which a keyed
        read would turn into a gap, fails the read instead.

        ``max_provider_pages`` raises rather than returning a short answer that looks
        complete. ``clock`` gets ``started``: when the first page's request reached Jira,
        if its answer says (see :func:`_started`).
        """
        size = size or self.config.page_size
        page_limit = self._services.limits.max_provider_pages
        base = query.removesuffix(_ORDER)
        after: int | None = None
        pages = 0
        while True:
            pages += 1
            if pages > page_limit:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Jira Assets pagination limit exceeded",
                    operation,
                    safe_details={"page": pages},
                )
            keyed = base if after is None else f"{base} AND objectId > {after}"
            sent = monotonic()
            response = await reader.aql(keyed + _ORDER, 0, size, operation)
            if clock is not None and after is None:
                started = _started(response.headers, monotonic() - sent)
                if started is not None:
                    clock["started"] = started
            items = self._objects(response.data, operation, pages)
            fresh = []
            for item in items:
                ident = int(str(_digits(item.get("id"))))
                if after is not None and ident <= after:
                    if ident == after:
                        continue  # the boundary again: already kept
                    raise self._http.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        "Jira Assets returned objects out of id order",
                        operation,
                        safe_details={"page": pages},
                    )
                after = ident
                fresh.append(self._record(item, attributes, operation))
            if not fresh:
                return
            yield fresh
            data = response.data
            is_last = _flag(data.get("isLast"))
            if is_last is True:
                return
            # hasMoreResults only says the match passed Assets' 1000-object total cap:
            # a live site sends false on the first of three pages. True keeps reading.
            if is_last is None and _flag(data.get("hasMoreResults")) is not True:
                # Without isLast, the total (of what is left) decides; without that, a
                # short page. A total of 1000 or more may be the cap, so proves nothing.
                total = data.get("total")
                if isinstance(total, int) and not isinstance(total, bool) and total < 1000:
                    if len(items) >= total:
                        return
                elif len(items) < size:
                    return

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        family = self._family(object_type, context)
        if family is None and not FAMILY_ID.match(object_type):
            return await super().list_objects(
                object_type, query, limit=limit, cursor=cursor, context=context
            )
        items: builtins.list[ObjectDescriptor] = []
        async with self._reader(context.operation) as reader:
            catalogue = _Catalogue(self, reader, context.operation)
            family = family or await self._resolve(catalogue, object_type, context)
            attributes = await self._type_attributes(reader, family.type_id, context.operation)
            aql = self._aql(family, attributes, query, context.operation, since=context.since)
            # A preview reads no more than it shows.
            size = min(limit, self.config.page_size) if limit else None
            clock: dict[str, str] = {}
            pages = self._pages(reader, aql, attributes, context.operation, size=size, clock=clock)
            async with aclosing(pages):
                async for records in pages:
                    items.extend(
                        await self._descriptors(
                            catalogue, family, attributes, records, cap=clock.get("started", "")
                        )
                    )
                    if limit is not None and len(items) >= limit:
                        return items[:limit]
        return items

    async def iter_object_pages(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        context: ProviderCallContext,
    ) -> AsyncIterator[builtins.list[ObjectDescriptor]]:
        family = self._family(object_type, context)
        if family is None and not FAMILY_ID.match(object_type):
            yield await super().list_objects(object_type, query, context=context)
            return
        async with self._reader(context.operation) as reader:
            catalogue = _Catalogue(self, reader, context.operation)
            family = family or await self._resolve(catalogue, object_type, context)
            attributes = await self._type_attributes(reader, family.type_id, context.operation)
            aql = self._aql(family, attributes, query, context.operation, since=context.since)
            clock: dict[str, str] = {}
            pages = self._pages(reader, aql, attributes, context.operation, clock=clock)
            async with aclosing(pages):
                async for records in pages:
                    yield await self._descriptors(
                        catalogue, family, attributes, records, cap=clock.get("started", "")
                    )

    async def get_object(
        self, object_type: str, external_id: str, *, context: ProviderCallContext
    ) -> ObjectDescriptor:
        """One object, read through its family's type and filter.

        An object of another type, or outside the filter, is indistinguishable from one
        that does not exist.
        """
        family = self._family(object_type, context)
        if family is None and not FAMILY_ID.match(object_type):
            return await super().get_object(object_type, external_id, context=context)
        identifier = str(external_id).strip()
        number = _digits(identifier)
        if number is None:
            raise self._not_found(object_type, identifier, context.operation)
        async with self._reader(context.operation) as reader:
            catalogue = _Catalogue(self, reader, context.operation)
            family = family or await self._resolve(catalogue, object_type, context)
            attributes = await self._type_attributes(reader, family.type_id, context.operation)
            aql = self._aql(family, attributes, None, context.operation, object_id=number)
            response = await reader.aql(aql, 0, 1, context.operation)
            items = self._objects(response.data, context.operation, 1)
            match = next((item for item in items if _digits(item.get("id")) == number), None)
            if match is None:
                raise self._not_found(object_type, identifier, context.operation)
            record = self._record(match, attributes, context.operation)
            [descriptor] = await self._descriptors(catalogue, family, attributes, [record])
        return descriptor

    def _not_found(
        self, object_type: str, identifier: str, operation: str
    ) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.NOT_FOUND,
            f"Jira {object_type} {identifier!r} was not found within this provider's scope",
            operation,
        )

    async def _descriptors(
        self,
        catalogue: _Catalogue,
        family: _Family,
        attributes: Iterable[_Attribute],
        records: Iterable[Mapping[str, Any]],
        *,
        cap: str | None = None,
    ) -> builtins.list[ObjectDescriptor]:
        """A page of records as descriptors, each edge naming its target's own family.

        A reference attribute names one object type, and discovery points its edge into
        that type's family. Assets also lets it hold an object of a child type, which
        is in a family of its own; Assets says which type the referenced object has, so
        such an edge names that type's family. A type no configured lookup can name
        (its schema is not visible) keeps the attribute's family.

        ``cap`` is set on a paged read: no marker is later than it, and an empty one
        means no marker at all (see the module docstring). A single object's read has
        no earlier page to miss, so it passes none.
        """
        records = builtins.list(records)
        declared = {a.key: a.ref_type_id for a in attributes if a.kind == "ref"}
        families: dict[str, str] = {}
        asked: set[str] = set()
        for record in records:
            for key, (type_id, schema_id) in record["ref_types"].items():
                if type_id == declared.get(key) or type_id in asked or not schema_id:
                    continue
                asked.add(type_id)
                if found := await catalogue.family_of(type_id, schema_id):
                    families[type_id] = found
        return [self._describe(family, record, families, cap=cap) for record in records]

    def _describe(
        self,
        family: _Family,
        record: Mapping[str, Any],
        families: Mapping[str, str] | None = None,
        *,
        cap: str | None = None,
    ) -> ObjectDescriptor:
        """One record as a descriptor, with its link into Jira's Assets UI and marker."""
        descriptor = map_record(record, family.mapping, provider_id=self.id)
        ref_types: Mapping[str, tuple[str, str]] = record.get("ref_types") or {}
        if families and ref_types:
            edges = tuple(
                replace(edge, target_object_type=target)
                if edge.rel in ref_types
                and (target := families.get(ref_types[edge.rel][0])) is not None
                else edge
                for edge in descriptor.relationships
            )
            descriptor = replace(descriptor, relationships=edges)
        stamp = _stamp(record.get("updated"))
        marker = _spell(stamp) if stamp is not None else None
        if marker is not None and cap is not None and marker > cap:
            marker = cap or None
        if marker is not None:
            descriptor = replace(
                descriptor, source_version={**descriptor.source_version, "marker": marker}
            )
        if not descriptor.external_id:
            return descriptor
        public = str(self.config.public_url or self.config.url).rstrip("/")
        link = f"{public}/jira/assets/object/{quote(descriptor.external_id, safe='')}"
        return replace(descriptor, descriptive={**descriptor.descriptive, "provider_url": link})

    # -- connection test and discovery --------------------------------------------------

    async def _schemas(self, reader: _Reader, operation: str) -> builtins.list[dict[str, str]]:
        """Every object schema the account can see: id, key and name."""
        schemas: list[dict[str, str]] = []
        start = 0
        for page in range(1, self._services.limits.max_provider_pages + 1):
            params = urlencode({"startAt": start, "maxResults": _SCHEMA_PAGE})
            response = await reader.get(f"objectschema/list?{params}", operation)
            data = response.data
            values = data.get("values") if isinstance(data, Mapping) else None
            if not isinstance(values, list):
                raise self._malformed("Jira Assets schema list is malformed", operation, page=page)
            for item in values:
                if not isinstance(item, Mapping):
                    continue
                ident = _digits(item.get("id"))
                key = _text(item.get("objectSchemaKey"))
                if ident is None or key is None or slug(key) != key.lower():
                    continue
                schemas.append(
                    {"id": ident, "key": key.upper(), "name": _text(item.get("name")) or key}
                )
            start += len(values)
            total = data.get("total") if isinstance(data, Mapping) else None
            if (
                not values
                or data.get("isLast") is True
                or (isinstance(total, int) and start >= total)
            ):
                return schemas
        raise self._http.error(
            ProviderErrorCode.PAGINATION_FAILED,
            "Jira Assets pagination limit exceeded",
            operation,
        )

    async def _types(
        self, reader: _Reader, schema: Mapping[str, str], operation: str
    ) -> builtins.list[dict[str, Any]]:
        """A schema's object types, each with its family id, abstract ones left out."""
        response = await reader.get(f"objectschema/{schema['id']}/objecttypes/flat", operation)
        if not isinstance(response.data, list):
            raise self._malformed("Jira Assets object type list is malformed", operation)
        types = [
            dict(item, id=ident)
            for item in response.data
            if isinstance(item, Mapping) and (ident := _digits(item.get("id")))
        ]
        keys = assign_keys(types, prefix="type")
        return [
            {
                "id": item["id"],
                "family": family_id(schema["key"], keys[item["id"]]),
                "name": _text(item.get("name")) or keys[item["id"]],
                "description": _text(item.get("description")),
                "abstract": item.get("abstractObjectType") is True,
            }
            for item in types
        ]

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """Read the workspace and its schemas: the credentials, Assets and the scope."""
        start = monotonic()
        details: dict[str, Any] = {}
        try:
            await self._services.validate_url(str(self.config.url), operation="test_connection")
            async with self._reader(context.operation) as reader:
                schemas = await self._schemas(reader, context.operation)
            visible = {schema["key"] for schema in schemas}
            missing = [key for key in self.config.schemas if key not in visible]
            details["schemas"] = sorted(visible)
            ok, error = not missing, None
            if missing:
                message = (
                    "Jira Assets answered, but these schemas are not visible to the "
                    f"account: {', '.join(missing)}"
                )
                details["missing_schemas"] = missing
            else:
                message = f"Jira Assets connection succeeded ({len(visible)} schemas visible)"
        except InventoryProviderError as exc:
            ok, error, message = False, exc.envelope.to_dict(), exc.envelope.message
        return ProviderTestResult(
            ok=ok,
            provider_id=self.id,
            provider_type=self.provider_type,
            latency_ms=int((monotonic() - start) * 1000),
            message=message,
            error=error,
            safe_details=details,
        )

    async def discover(self, *, context: ProviderCallContext) -> DiscoveryResult:
        """Every object type in the configured schemas, as a family, and the bindings."""
        operation = context.operation
        warnings: list[str] = []
        specs: list[ObjectTypeSpec] = []
        mappings: dict[str, ObjectFieldMapping] = {}
        async with self._reader(operation) as reader:
            catalogue = _Catalogue(self, reader, operation)
            by_key = {schema["key"]: schema for schema in await catalogue.schemas()}
            wanted = self.config.schemas or sorted(by_key)
            for key in wanted:
                if key not in by_key:
                    warnings.append(f"schema {key} is not visible to the account")
            selected = [by_key[key] for key in wanted if key in by_key]
            # Every selected schema's types first, so a reference between them is
            # named without reading a schema twice.
            for schema in selected:
                await catalogue.types_of(schema)
            for schema in selected:
                for entry in catalogue.types[schema["id"]]:
                    if entry["abstract"]:
                        continue
                    spec, mapping = await catalogue.describe(schema, entry)
                    specs.append(spec)
                    mappings[spec.id] = mapping
        unmatched = sorted(set(self.config.inventory_filter.queries) - set(mappings))
        if unmatched:
            # A filter narrows what is synced: one whose family is gone (renamed, or its
            # schema dropped) must stop the sync rather than let it run unscoped.
            raise self._http.error(
                ProviderErrorCode.MALFORMED_QUERY,
                "inventory_filter names families discovery did not find: "
                f"{', '.join(unmatched)}. Rename or remove them; nothing is synced until then.",
                context.operation,
                safe_details={"families": unmatched},
            )
        plan = plan_bindings(self.config, object_types=mappings)
        return DiscoveryResult(
            source_version=None,
            object_types=tuple(specs),
            mappings=mappings,
            bindings=plan.bindings,
            warnings=(
                *warnings,
                *plan.warnings,
                *check_names(self.config, plan, {spec.id: spec for spec in specs}),
            ),
        )


def _reference_schemas(definitions: Any) -> dict[str, str]:
    """The schema of every object type the attribute list references, by type id."""
    found: dict[str, str] = {}
    for item in definitions if isinstance(definitions, list) else []:
        target = item.get("referenceObjectType") if isinstance(item, Mapping) else None
        if not isinstance(target, Mapping):
            continue
        type_id = _digits(target.get("id"))
        schema_id = _digits(target.get("objectSchemaId"))
        if type_id and schema_id:
            found[type_id] = schema_id
    return found


def _family_description(
    schema: Mapping[str, str],
    entry: Mapping[str, Any],
    attributes: builtins.list[_Attribute],
    targets: Mapping[str, str],
) -> tuple[ObjectTypeSpec, ObjectFieldMapping]:
    """The spec the platform renders and the mapping it hands back, for one type."""
    fid = str(entry["family"])
    properties: dict[str, Any] = {
        "object_key": {"type": "string", "title": "Key"},
        "object_id": {"type": "string", "title": "Object id"},
        "created": {"type": "string", "format": "date-time", "title": "Created"},
        "updated": {"type": "string", "format": "date-time", "title": "Updated"},
    }
    query: dict[str, Any] = {"object_key": {"type": "string", "title": "Key"}}
    for attribute in attributes:
        scalar = dict(_JSON_TYPES.get(attribute.kind, {"type": "string"}))
        prop = {"type": "array", "items": scalar} if attribute.many else scalar
        properties[attribute.key] = {**prop, "title": attribute.name}
        query[attribute.key] = {"type": "string", "title": attribute.name}
    relationships = tuple(
        ObjectTypeRelationshipSpec(
            rel=attribute.key,
            target_object_type=targets[attribute.key],
            label=attribute.name,
            many=attribute.many,
        )
        for attribute in attributes
        if attribute.key in targets
    )
    description = entry.get("description")
    spec = ObjectTypeSpec(
        id=fid,
        display_name=str(entry["name"]),
        description=description[:500] if isinstance(description, str) else None,
        group=f"Jira Assets: {schema['name']}",
        field_schema={"type": "object", "properties": properties},
        identity_keys=("object_id",),
        relationships=relationships,
        ui=ObjectTypeUIHints(
            columns=("object_key", *(attribute.key for attribute in attributes[:5])),
            search_fields=("object_key",),
            default_sort="object_key",
        ),
        query_schema={"type": "object", "properties": query},
    )
    mapping = ObjectFieldMapping(
        object_type=fid,
        identity="id",
        name_field="label",
        field_map={
            "object_key": "object_key",
            "object_id": "id",
            "created": "created",
            "updated": "updated",
            **{attribute.key: f"attrs.{attribute.key}" for attribute in attributes},
        },
        relationships=tuple(
            RelationshipMapping(
                rel=attribute.key,
                target_object_type=targets[attribute.key],
                source=f"refs.{attribute.key}",
            )
            for attribute in attributes
            if attribute.key in targets
        ),
        source={
            "schema_id": str(schema["id"]),
            "schema_key": str(schema["key"]),
            "object_type_id": str(entry["id"]),
        },
    )
    return spec, mapping
