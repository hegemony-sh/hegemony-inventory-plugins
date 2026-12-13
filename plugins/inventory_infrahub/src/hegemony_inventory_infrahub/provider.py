# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Infrahub inventory provider, over Infrahub's REST schema API and its GraphQL API.

**No fixed model.** Every Infrahub runs the operator's own schema, so this provider
ships no catalogue. Discovery reads the branch's schema (``GET /api/schema``) and turns
every node kind in scope into a family (``infrahub.<namespace>.<name>``); the platform
hands the stored mapping back on each read, and its ``source`` names the kind.

**Scope.** By default every node kind in a namespace users can edit: Infrahub's own
(Core, Builtin, Internal, Lineage, Profile, Template) are left out, unless the config
includes or binds one. Generics are not families; their nodes are.

**Reads.** One GraphQL query per page at ``/graphql/<branch>``, with ``limit`` and
``offset`` and ``order: {disable: true}``, which drops the kind's own ``order_by`` and
leaves Infrahub's last ordering, by id. Paging follows GLPI's: every page after the
first asks for one object more and starts on the last one read; when it does not start
at or before that one, objects in front were deleted while reading, and the read steps
back, twice as far each time, until it does. An object read twice is kept once. A read
that would need more than ``max_provider_pages`` requests raises rather than returning a
short answer that looks complete.

**Records.** An attribute stores its value; a password is never read. A relationship
to one peer stores the peer's display label and makes an edge to its id, in the family
of the peer's own kind (``__typename``), so a relationship to a generic lands in the
family of whichever node it holds. A relationship to many peers of kind Attribute (tags,
for example) stores their labels; one of any other kind is the far side of another
relationship and is left out.

**Delta reads.** Every object carries ``node_metadata.updated_at``. Its UTC spelling to
the microsecond is the object's marker, and a delta read adds
``node_metadata__updated_at__after`` less ``delta_grace_seconds`` (see :func:`_since`).
A change to an object's own relationships moves its ``updated_at``; a change to the peer
alone (its name, say) does not, so a stored peer label can lag until the next full read.
No marker of a paged read is later than the moment the read began, by Infrahub's own
clock (see :func:`_started`), and without a readable clock no marker is set at all. An
Infrahub that does not know the filter, or the metadata, is read in full instead, with a
logged warning.
"""

from __future__ import annotations

import builtins
import json
import logging
import math
import re
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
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
from .config import FAMILY_ID, InfrahubProviderConfig
from .naming import attribute_key, family_id, split_kind

logger = logging.getLogger(__name__)

#: Namespaces Infrahub keeps for itself, when the schema does not say which users edit.
_SYSTEM_NAMESPACES = frozenset({"Core", "Builtin", "Internal", "Lineage", "Profile", "Template"})
#: Relationship kinds that are Infrahub's bookkeeping, not the operator's model.
_SKIPPED_RELATIONSHIPS = frozenset({"Group", "Profile", "Template"})
#: Attribute kinds never read: a secret has no place in an inventory.
_SECRET_ATTRIBUTES = frozenset({"Password", "HashedPassword"})
_INTEGER_ATTRIBUTES = frozenset({"Number", "NumberPool", "Bandwidth"})
_BOOLEAN_ATTRIBUTES = frozenset({"Boolean", "Checkbox"})
_ANY_ATTRIBUTES = frozenset({"JSON", "List", "Any"})
#: An Infrahub id: a UUID, as Infrahub writes one.
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: The filter a delta read adds, and the metadata a marker comes from.
_DELTA_FILTER = "node_metadata__updated_at__after"
_METADATA = "node_metadata"


def _infrahub_detail(payload: Any) -> str | None:
    """Infrahub's reason for a refusal: ``{"errors": [{"message": ...}]}`` or strings."""
    if not isinstance(payload, Mapping):
        return None
    errors = payload.get("errors")
    reasons: list[str] = []
    for error in errors if isinstance(errors, list) else []:
        message = error.get("message") if isinstance(error, Mapping) else error
        if isinstance(message, str) and message.strip():
            reasons.append(message.strip())
    return "; ".join(reasons) or None


def _text(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    return text or None


def _uuid(value: Any) -> str | None:
    """``value`` as an Infrahub id, lower case; ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if _ID.match(text) else None


def _stamp(value: Any) -> datetime | None:
    """An Infrahub time, ``2026-12-13T01:35:22.016835+00:00``, as an aware time in UTC.

    Only a time that names its zone is read: a bare one could be in any zone.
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
    """``stamp`` in UTC to the microsecond, with ``Z``: ``2026-12-13T01:35:22.016835Z``.

    One width and one zone, so the platform's text comparison of two markers is their
    time order. Infrahub keeps microseconds, so a marker is the time itself.
    """
    naive = stamp.astimezone(UTC).replace(tzinfo=None)
    return naive.isoformat(timespec="microseconds") + "Z"


def _started(headers: Mapping[str, str], elapsed: float) -> str | None:
    """When a request reached Infrahub, at the latest, as a marker; ``None`` without a
    readable ``Date`` header.

    ``Date`` is Infrahub's clock when it answered. The request reached it no more than
    ``elapsed`` seconds earlier, and ``Date`` drops the fraction of its second: so the
    request reached it no later than ``Date`` less ``elapsed`` rounded up, less one more
    second.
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
    """Where a delta read from ``marker`` starts, as the filter takes it; ``None`` for none.

    Infrahub's filter is strictly after, so the start is one microsecond before the
    marker less the grace window: an object stamped at the marker itself is read
    again, as the SDK asks. A marker this provider cannot read gives ``None``: the read
    is a full one, more rather than less.
    """
    stamp = _stamp(marker)
    if stamp is None:
        return None
    try:
        stamp -= timedelta(seconds=grace_seconds, microseconds=1)
    except OverflowError:
        stamp = datetime.min.replace(tzinfo=UTC)
    return _spell(stamp)


# -- the shape of one kind ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Attribute:
    name: str
    key: str
    label: str
    #: string, integer, boolean, datetime or any.
    kind: str


@dataclass(frozen=True, slots=True)
class _Relationship:
    name: str
    key: str
    label: str
    peer: str
    #: True: the labels of many peers, and no edge. False: one peer, and an edge.
    many: bool


@dataclass(frozen=True, slots=True)
class _Shape:
    attributes: tuple[_Attribute, ...]
    relationships: tuple[_Relationship, ...]


def _label(item: Mapping[str, Any], name: str) -> str:
    label = item.get("label")
    return label.strip() if isinstance(label, str) and label.strip() else name


def _named_kinds(config: InfrahubProviderConfig) -> set[str]:
    """The kinds the config names: included, or bound as devices or sites."""
    named = set(config.kinds.include) | set(config.device.kinds)
    return named | {site.kind for site in config.sites}


def _shape(schema: Mapping[str, Any]) -> _Shape:
    """A node kind's attributes and relationships as the provider reads them.

    Every name keeps a key of its own: see :func:`attribute_key`. Should two names
    still share a key, the first keeps it and the second is left out, so a binding to
    one never reads the other's value.
    """
    attributes: list[tuple[str, str, str, str]] = []
    relationships: list[tuple[str, str, str, str, bool]] = []
    seen: set[str] = set()
    keys: set[str] = set()
    raw_attributes = schema.get("attributes")
    for item in raw_attributes if isinstance(raw_attributes, list) else []:
        if not isinstance(item, Mapping):
            continue
        name, kind = item.get("name"), item.get("kind")
        if not isinstance(name, str) or not name or not isinstance(kind, str):
            continue
        key = attribute_key(name)
        if kind in _SECRET_ATTRIBUTES or name in seen or key in keys:
            continue
        seen.add(name)
        keys.add(key)
        if kind in _INTEGER_ATTRIBUTES:
            typed = "integer"
        elif kind in _BOOLEAN_ATTRIBUTES:
            typed = "boolean"
        elif kind == "DateTime":
            typed = "datetime"
        elif kind in _ANY_ATTRIBUTES:
            typed = "any"
        else:
            typed = "string"
        attributes.append((name, key, _label(item, name), typed))
    raw_relationships = schema.get("relationships")
    for item in raw_relationships if isinstance(raw_relationships, list) else []:
        if not isinstance(item, Mapping):
            continue
        name, peer, kind = item.get("name"), item.get("peer"), item.get("kind")
        if not isinstance(name, str) or not name or not isinstance(peer, str):
            continue
        if kind in _SKIPPED_RELATIONSHIPS:
            continue
        many = item.get("cardinality") != "one"
        # A many side of anything but an Attribute relationship is the far side of
        # another kind's relationship (a site's devices, a device's interfaces), and
        # can hold thousands; that kind's own edge says it already.
        key = attribute_key(name)
        if (many and kind != "Attribute") or name in seen or key in keys:
            continue
        seen.add(name)
        keys.add(key)
        relationships.append((name, key, _label(item, name), peer, many))
    return _Shape(
        tuple(_Attribute(*attribute) for attribute in attributes),
        tuple(_Relationship(*relationship) for relationship in relationships),
    )


def _selection(shape: _Shape, *, metadata: bool) -> str:
    """The fields of one page's edges, as a GraphQL selection."""
    fields = ["id", "hfid", "display_label", "__typename"]
    fields.extend(f"{attribute.name} {{ value }}" for attribute in shape.attributes)
    for relationship in shape.relationships:
        if relationship.many:
            fields.append(f"{relationship.name} {{ edges {{ node {{ display_label }} }} }}")
        else:
            fields.append(f"{relationship.name} {{ node {{ id display_label __typename }} }}")
    node = " ".join(fields)
    extra = f" {_METADATA} {{ created_at updated_at }}" if metadata else ""
    return f"count edges {{ node {{ {node} }}{extra} }}"


def _value(attribute: _Attribute, holder: Any) -> Any:
    value = holder.get("value") if isinstance(holder, Mapping) else None
    if value is None:
        return None
    if attribute.kind == "integer":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        try:
            return int(str(value))
        except ValueError:
            return None
    if attribute.kind == "boolean":
        return value if isinstance(value, bool) else None
    if attribute.kind == "any":
        return value
    return value if isinstance(value, str) else _text(value)


def _record(edge: Any, shape: _Shape) -> dict[str, Any] | None:
    """One edge of a page as the mapping reads it; ``None`` without a usable id."""
    node = edge.get("node") if isinstance(edge, Mapping) else None
    if not isinstance(node, Mapping):
        return None
    ident = _uuid(node.get("id"))
    if ident is None:
        return None
    attrs: dict[str, Any] = {
        attribute.key: _value(attribute, node.get(attribute.name)) for attribute in shape.attributes
    }
    refs: dict[str, str] = {}
    ref_kinds: dict[str, str] = {}
    for relationship in shape.relationships:
        holder = node.get(relationship.name)
        if relationship.many:
            edges = holder.get("edges") if isinstance(holder, Mapping) else None
            attrs[relationship.key] = [
                label
                for item in (edges if isinstance(edges, list) else [])
                if isinstance(item, Mapping)
                and isinstance(peer := item.get("node"), Mapping)
                and (label := _text(peer.get("display_label")))
            ]
            continue
        peer = holder.get("node") if isinstance(holder, Mapping) else None
        if not isinstance(peer, Mapping):
            attrs[relationship.key] = None
            continue
        attrs[relationship.key] = _text(peer.get("display_label"))
        peer_id, peer_kind = _uuid(peer.get("id")), peer.get("__typename")
        if peer_id and isinstance(peer_kind, str):
            refs[relationship.key] = peer_id
            ref_kinds[relationship.key] = peer_kind
    hfid = node.get("hfid")
    hfid = [str(part) for part in hfid if _text(part)] if isinstance(hfid, list) else None
    label = _text(node.get("display_label")) or ("/".join(hfid) if hfid else None) or ident
    metadata = edge.get(_METADATA)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    kind = node.get("__typename")
    return {
        "id": ident,
        "kind": kind if isinstance(kind, str) else None,
        "display_label": _text(node.get("display_label")),
        "label": label,
        "hfid": hfid,
        "created_at": _text(metadata.get("created_at")),
        "updated_at": _text(metadata.get("updated_at")),
        "attrs": attrs,
        "refs": refs,
        "ref_kinds": ref_kinds,
    }


class _GraphQLError(Exception):
    """A GraphQL answer that carries errors, not data; the caller decides what it is."""

    def __init__(self, messages: Sequence[str], codes: Sequence[str]) -> None:
        super().__init__("; ".join(messages))
        self.messages = tuple(messages)
        self.codes = tuple(codes)

    def mentions(self, name: str) -> bool:
        return any(name in message for message in self.messages)


def _graphql_errors(data: Any) -> _GraphQLError | None:
    errors = data.get("errors") if isinstance(data, Mapping) else None
    if not errors:
        return None
    messages: list[str] = []
    codes: list[str] = []
    for error in errors if isinstance(errors, list) else [errors]:
        if isinstance(error, Mapping):
            message = error.get("message")
            extensions = error.get("extensions")
            code = extensions.get("code") if isinstance(extensions, Mapping) else None
            if isinstance(code, str | int) and not isinstance(code, bool):
                codes.append(str(code))
        else:
            message = error
        if isinstance(message, str):
            messages.append(message)
    return _GraphQLError(messages, codes)


# -- requests -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Reader:
    """Requests to one Infrahub branch, under one client and one credential."""

    http: HttpSource
    client: httpx.AsyncClient
    headers: Mapping[str, str]
    secrets: tuple[str | None, ...]
    branch: str

    async def get(self, path: str, operation: str) -> HttpResponse:
        return await self.http.request(
            path,
            operation,
            client=self.client,
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
        )

    async def graphql(
        self,
        query: str,
        variables: Mapping[str, Any],
        operation: str,
        *,
        branch: bool = True,
    ) -> HttpResponse:
        path = f"graphql/{quote(self.branch, safe='/')}" if branch else "graphql"
        return await self.http.request(
            path,
            operation,
            client=self.client,
            method="POST",
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
            json_body={"query": query, "variables": dict(variables)},
        )


@dataclass(frozen=True, slots=True)
class _Family:
    """How to reach one family: from the mapping discovery stored."""

    mapping: ObjectFieldMapping
    kind: str
    #: The family of every kind an edge of this family may point at.
    peers: Mapping[str, str]


@dataclass(slots=True)
class _Read:
    """What one read has done so far, across every request it makes."""

    pages: int = 0
    #: When the first page's request reached Infrahub, if its answer says.
    started: str | None = None


@dataclass(slots=True)
class _Features:
    """What this Infrahub answers to; turned off the first time it refuses one."""

    delta_filter: bool = True
    metadata: bool = True


class InfrahubInventoryProvider(InventoryProvider):
    provider_type = "infrahub"
    capabilities = frozenset(
        {Capability.READ, Capability.QUERY, Capability.DISCOVER, Capability.DELTA}
    )
    # Every family is discovered; devices and sites are projected from some of them, so
    # the platform must not ask for those through query_devices/list_sites.
    supported_resources: frozenset[str] = frozenset()
    config_schema = InfrahubProviderConfig.model_json_schema()

    def __init__(
        self, *, provider_id: str, config: dict[str, Any], services: PlatformServices
    ) -> None:
        self.id = provider_id
        self.config = InfrahubProviderConfig.model_validate(config or {})
        self._services = services
        self._features = _Features()
        self._http = HttpSource(
            HttpSettings(
                product="Infrahub",
                base_url=str(self.config.url),
                token_ref=self.config.token_ref,
                # Not used: the token goes in X-INFRAHUB-KEY, set in _reader().
                auth_schemes=("Bearer",),
                verify_tls=self.config.verify_tls,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                public_url=str(self.config.public_url) if self.config.public_url else None,
                extra_headers=(("Accept", "application/json"),),
                detail_reader=_infrahub_detail,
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
            f"Infrahub does not serve resource type {resource_type}",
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
            "This Infrahub provider reads node kinds as object families and the platform "
            "writes devices and sites from the stored rows. Run Discover on this provider "
            "so it can say which families those are.",
            operation,
        )

    # -- requests -------------------------------------------------------------------

    @asynccontextmanager
    async def _reader(self, operation: str) -> AsyncIterator[_Reader]:
        token = (await self._http.token(operation) or "").strip()
        if not token:
            raise self._http.error(
                ProviderErrorCode.AUTH_FAILED,
                "Infrahub API token reference resolved to nothing",
                operation,
            )
        async with self._http.client() as client:
            yield _Reader(
                http=self._http,
                client=client,
                headers={"X-INFRAHUB-KEY": token},
                secrets=(token,),
                branch=self.config.branch,
            )

    def _malformed(self, message: str, operation: str, **details: Any) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED, message, operation, safe_details=details
        )

    def _refused(
        self, error: _GraphQLError, operation: str, **details: Any
    ) -> InventoryProviderError:
        """A GraphQL answer with errors, as a provider error.

        Infrahub refuses a bad credential with a 401 before any GraphQL runs, so an error
        here is about the query, or about what the account may read. The messages can
        quote the query back, so only Infrahub's error codes are kept.
        """
        denied = any(
            code in {"401", "403", "AUTHENTICATION_REQUIRED", "PERMISSION_DENIED", "FORBIDDEN"}
            for code in error.codes
        )
        return self._http.error(
            ProviderErrorCode.AUTH_FAILED if denied else ProviderErrorCode.MALFORMED_QUERY,
            "Infrahub refused the read" if denied else "Infrahub rejected the query",
            operation,
            safe_details={**details, "source_codes": sorted(set(error.codes))},
        )

    async def _query(
        self,
        reader: _Reader,
        kind: str,
        build: Callable[[_Features], tuple[str, dict[str, Any]]],
        operation: str,
        page: int,
    ) -> tuple[Mapping[str, Any], HttpResponse, _Features]:
        """One GraphQL read of ``kind``: its connection, the response, and the features
        the answered query was written for.

        ``build(features)`` writes the query and its variables for what this Infrahub
        answers to. When it refuses the delta filter or the metadata, that is turned off
        and the query is asked again: a full read, with a warning, rather than no read.
        A refusal is matched against the features its own query used, not the shared
        ones, which a read running alongside may have turned off in the meantime.
        """
        while True:
            features = self._features
            used = replace(features)
            text, variables = build(used)
            response = await reader.graphql(text, variables, operation)
            error = _graphql_errors(response.data)
            if error is None:
                break
            if used.delta_filter and error.mentions(_DELTA_FILTER):
                if features.delta_filter:
                    logger.warning(
                        "Infrahub does not filter by update time; reading %s in full", kind
                    )
                    features.delta_filter = False
                continue
            if used.metadata and error.mentions(_METADATA):
                if features.metadata:
                    logger.warning(
                        "Infrahub does not report node metadata; %s carries no delta markers",
                        kind,
                    )
                    features.metadata = False
                    features.delta_filter = False
                continue
            raise self._refused(error, operation, page=page)
        data = response.data.get("data") if isinstance(response.data, Mapping) else None
        connection = data.get(kind) if isinstance(data, Mapping) else None
        if not isinstance(connection, Mapping) or not isinstance(connection.get("edges"), list):
            raise self._http.error(
                ProviderErrorCode.PAGINATION_FAILED,
                "Infrahub GraphQL response is malformed",
                operation,
                safe_details={"page": page},
            )
        return connection, response, used

    async def _kind_shape(self, reader: _Reader, kind: str, operation: str) -> _Shape:
        """The kind's current attributes and relationships, from the branch's schema."""
        params = urlencode({"branch": self.config.branch})
        response = await reader.get(f"api/schema/{quote(kind, safe='')}?{params}", operation)
        if not isinstance(response.data, Mapping) or response.data.get("kind") not in (
            kind,
            None,
        ):
            raise self._malformed("Infrahub schema of a kind is malformed", operation)
        return _shape(response.data)

    # -- object families ------------------------------------------------------------

    def _in_scope(self, kind: str) -> bool:
        """Whether discovery with the current config can still make a family of ``kind``.

        The namespace rule needs the branch's schema, so a stored mapping is held only
        to the exclude and include lists.
        """
        kinds = self.config.kinds
        if kind in kinds.exclude:
            return False
        return not kinds.include or kind in _named_kinds(self.config)

    def _family(self, object_type: str, context: ProviderCallContext) -> _Family | None:
        mapping = context.object_mapping
        if mapping is None or mapping.object_type != object_type:
            return None
        kind = str(mapping.source.get("kind", ""))
        if split_kind(kind) is None or family_id(kind) != object_type:
            return None
        if not self._in_scope(kind):
            # Discovered while the kind was in scope; reading it now would read past
            # what the provider is configured to see.
            raise self._http.error(
                ProviderErrorCode.MALFORMED_QUERY,
                f"Infrahub kind {kind} is outside this provider's kinds; run Discover again",
                context.operation,
            )
        try:
            peers = json.loads(str(mapping.source.get("peers") or "{}"))
        except ValueError:
            peers = {}
        if not isinstance(peers, dict):
            peers = {}
        return _Family(
            mapping=mapping,
            kind=kind,
            # A peer kind taken out of scope since discovery gets no edge; its label stays.
            peers={
                str(k): str(v)
                for k, v in peers.items()
                if isinstance(v, str) and self._in_scope(str(k))
            },
        )

    async def _resolve(
        self, reader: _Reader, object_type: str, context: ProviderCallContext
    ) -> _Family:
        """A family the platform passed no stored mapping for, found from its id.

        The platform hands back what discovery stored; a call made before that, or
        without it, names only the family, so the branch's schema is read to find it.
        """
        if FAMILY_ID.match(object_type):
            catalogue = await self._catalogue(reader, context.operation)
            described = catalogue.describe(object_type)
            if described is not None:
                _, mapping = described
                found = self._family(object_type, replace(context, object_mapping=mapping))
                if found is not None:
                    return found
        raise self._missing(object_type, context)

    def _missing(self, object_type: str, context: ProviderCallContext) -> InventoryProviderError:
        return not_supported(self.id, self.provider_type, f"{context.operation}:{object_type}")

    def _filters(
        self, shape: _Shape, query: Mapping[str, Any] | None, family: _Family, operation: str
    ) -> builtins.list[str]:
        """``query`` as GraphQL arguments: ``name__value: "x"``, ``role__values: [..]``."""
        by_key = {attribute.key: attribute for attribute in shape.attributes}
        arguments: builtins.list[str] = []
        for key, value in sorted((query or {}).items()):
            if value is None:
                continue
            attribute = by_key.get(str(key))
            if attribute is None or attribute.kind in {"any", "datetime"}:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"Infrahub kind {family.kind} has no filterable attribute {key!r}",
                    operation,
                )
            values = (
                [item for item in value if item is not None]
                if isinstance(value, builtins.list | tuple | set)
                else [value]
            )
            try:
                literals = [_literal(attribute, item) for item in values]
            except ValueError as exc:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"Infrahub query on {key!r} is not accepted: {exc}",
                    operation,
                ) from exc
            if not literals:
                continue
            if len(literals) == 1:
                arguments.append(f"{attribute.name}__value: {literals[0]}")
            else:
                arguments.append(f"{attribute.name}__values: [{', '.join(literals)}]")
        return arguments

    @staticmethod
    def _read_query(
        family: _Family,
        shape: _Shape,
        filters: Sequence[str],
        *,
        limit: int,
        offset: int,
        start: str | None,
    ) -> Callable[[_Features], tuple[str, dict[str, Any]]]:
        """A function writing one page's query for the features this Infrahub has."""

        def build(features: _Features) -> tuple[str, dict[str, Any]]:
            variables: dict[str, Any] = {"limit": limit, "offset": offset}
            declared = "$limit: Int!, $offset: Int!"
            arguments = ["limit: $limit", "offset: $offset", "order: {disable: true}"]
            if start is not None and features.delta_filter:
                declared += ", $since: DateTime"
                arguments.append(f"{_DELTA_FILTER}: $since")
                variables["since"] = start
            arguments.extend(filters)
            selection = _selection(shape, metadata=features.metadata)
            query = (
                f"query Read({declared}) {{ {family.kind}({', '.join(arguments)}) "
                f"{{ {selection} }} }}"
            )
            return query, variables

        return build

    async def _pages(
        self,
        reader: _Reader,
        family: _Family,
        shape: _Shape,
        query: Mapping[str, Any] | None,
        operation: str,
        *,
        since: str | None,
        size: int | None = None,
        read: _Read | None = None,
    ) -> AsyncGenerator[builtins.list[dict[str, Any]]]:
        """Each page of ``family``'s records, in id order, until ``count`` is used up.

        Every page after the first asks for one object more, starting on the last one
        read (the anchor). If the page does not start at or before it, objects in front
        were deleted while reading and the rest moved up: the read steps back, twice as
        far each time, until it does. ``max_provider_pages`` counts every request and
        raises rather than returning a short answer that looks complete.
        """
        size = size or self.config.page_size
        page_limit = self._services.limits.max_provider_pages
        read = read if read is not None else _Read()
        start = _since(since, self.config.delta_grace_seconds) if since else None
        filters = self._filters(shape, query, family, operation)
        anchor = 0
        last: str | None = None
        back = 1
        #: Whether this read's pages use the delta filter; set by its first answer.
        filtering: bool | None = None
        while True:
            read.pages += 1
            if read.pages > page_limit:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Infrahub pagination limit exceeded",
                    operation,
                    safe_details={"page": read.pages},
                )
            asked = size if last is None else size + 1
            build = self._read_query(
                family, shape, filters, limit=asked, offset=anchor, start=start
            )
            sent = monotonic()
            connection, response, used = await self._query(
                reader, family.kind, build, operation, read.pages
            )
            filtered = start is not None and used.delta_filter
            if filtering is None:
                filtering = filtered
            elif filtering and not filtered:
                # Offsets and ``last`` come from the filtered list; carried over to the
                # full one they would skip every object the filter left out before here.
                raise self._http.error(
                    ProviderErrorCode.UNAVAILABLE,
                    "Infrahub stopped filtering by update time during the read; "
                    "the next read reads in full",
                    operation,
                    safe_details={"page": read.pages},
                )
            if read.pages == 1 and self._features.metadata:
                read.started = _started(response.headers, monotonic() - sent)
            records = [_record(edge, shape) for edge in connection["edges"]]
            if not all(records):
                index = records.index(None)
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Infrahub result has no usable id",
                    operation,
                    safe_details={"page": read.pages, "result_index": index},
                )
            rows = [record for record in records if record is not None]
            ids = [str(row["id"]) for row in rows]
            if ids != sorted(ids):
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Infrahub returned objects out of id order",
                    operation,
                    safe_details={"page": read.pages},
                )
            if last is not None and anchor and (not ids or ids[0] > last):
                anchor, back = max(0, anchor - back), back * 2
                continue
            back = 1
            # Ids come in order, so one from an earlier page is at or below ``last``;
            # only a repeat on this page needs remembering, and only for this page.
            # Holding every id read would grow with the family, not the page.
            fresh = []
            kept: set[str] = set()
            for row, ident in zip(rows, ids, strict=True):
                if (last is None or ident > last) and ident not in kept:
                    kept.add(ident)
                    fresh.append(row)
            if fresh:
                yield fresh
            if not rows:
                total = connection.get("count")
                if last is None and type(total) is int and total > 0:
                    raise self._http.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        "Infrahub counts objects but sends none",
                        operation,
                        safe_details={"page": read.pages},
                    )
                return
            first = last is None
            last = max(ids[-1], last if last is not None else ids[-1])
            total = connection.get("count")
            if not isinstance(total, int) or isinstance(total, bool):
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Infrahub did not say how many objects there are",
                    operation,
                    safe_details={"page": read.pages},
                )
            if anchor + len(rows) >= total:
                return
            if len(rows) == 1 and not first:
                # Only the boundary object came back, yet Infrahub counts more: the next
                # page would start in the same place.
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "Infrahub counts more objects than it sends",
                    operation,
                    safe_details={"page": read.pages},
                )
            # The next page starts on this page's last object.
            anchor += len(rows) - 1

    async def _open(
        self, reader: _Reader, object_type: str, context: ProviderCallContext
    ) -> tuple[_Family, _Shape]:
        family = self._family(object_type, context) or await self._resolve(
            reader, object_type, context
        )
        return family, await self._kind_shape(reader, family.kind, context.operation)

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        if self._family(object_type, context) is None and not FAMILY_ID.match(object_type):
            return await super().list_objects(
                object_type, query, limit=limit, cursor=cursor, context=context
            )
        items: builtins.list[ObjectDescriptor] = []
        async with self._reader(context.operation) as reader:
            family, shape = await self._open(reader, object_type, context)
            # A preview reads no more than it shows.
            size = min(limit, self.config.page_size) if limit else None
            read = _Read()
            pages = self._pages(
                reader, family, shape, query, context.operation, since=context.since, size=size,
                read=read,
            )  # fmt: skip
            async with aclosing(pages):
                async for records in pages:
                    items.extend(self._describe(family, r, cap=read.started or "") for r in records)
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
        if self._family(object_type, context) is None and not FAMILY_ID.match(object_type):
            yield await super().list_objects(object_type, query, context=context)
            return
        async with self._reader(context.operation) as reader:
            family, shape = await self._open(reader, object_type, context)
            read = _Read()
            pages = self._pages(
                reader, family, shape, query, context.operation, since=context.since, read=read
            )
            async with aclosing(pages):
                async for records in pages:
                    yield [self._describe(family, r, cap=read.started or "") for r in records]

    async def get_object(
        self, object_type: str, external_id: str, *, context: ProviderCallContext
    ) -> ObjectDescriptor:
        """One object of the family's kind, by id.

        An object of another kind is indistinguishable from one that does not exist.
        """
        if self._family(object_type, context) is None and not FAMILY_ID.match(object_type):
            return await super().get_object(object_type, external_id, context=context)
        identifier = str(external_id).strip()
        ident = _uuid(identifier)
        if ident is None:
            raise self._not_found(object_type, identifier, context.operation)
        async with self._reader(context.operation) as reader:
            family, shape = await self._open(reader, object_type, context)

            def build(features: _Features) -> tuple[str, dict[str, Any]]:
                selection = _selection(shape, metadata=features.metadata)
                query = (
                    f"query Get($ids: [ID]) {{ {family.kind}(ids: $ids, limit: 2) "
                    f"{{ {selection} }} }}"
                )
                return query, {"ids": [ident]}

            connection, _, _ = await self._query(reader, family.kind, build, context.operation, 1)
            records = [_record(edge, shape) for edge in connection["edges"]]
            match = next((r for r in records if r is not None and r["id"] == ident), None)
            if match is None:
                raise self._not_found(object_type, identifier, context.operation)
        return self._describe(family, match)

    def _not_found(
        self, object_type: str, identifier: str, operation: str
    ) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.NOT_FOUND,
            f"Infrahub {object_type} {identifier!r} was not found within this provider's scope",
            operation,
        )

    def _describe(
        self, family: _Family, record: Mapping[str, Any], *, cap: str | None = None
    ) -> ObjectDescriptor:
        """One record as a descriptor, with its edges, its link into Infrahub and marker.

        Each edge names the family of the peer's own kind; a peer of a kind outside the
        provider's families makes no edge. ``cap`` is set on a paged read: no marker is
        later than it, and an empty one means no marker at all (see the module
        docstring). A single object's read has no earlier page to miss, so it passes none.
        """
        descriptor = map_record(record, family.mapping, provider_id=self.id)
        ref_kinds: Mapping[str, str] = record.get("ref_kinds") or {}
        edges = tuple(
            replace(edge, target_object_type=target)
            for edge in descriptor.relationships
            if (target := family.peers.get(ref_kinds.get(edge.rel, ""))) is not None
        )
        descriptor = replace(descriptor, relationships=edges)
        stamp = _stamp(record.get("updated_at"))
        marker = _spell(stamp) if stamp is not None else None
        if marker is not None and cap is not None and marker > cap:
            marker = cap or None
        if marker is not None:
            descriptor = replace(
                descriptor, source_version={**descriptor.source_version, "marker": marker}
            )
        public = str(self.config.public_url or self.config.url).rstrip("/")
        link = f"{public}/objects/{quote(family.kind, safe='')}/{quote(str(record['id']), safe='')}"
        if self.config.branch != "main":
            link += "?" + urlencode({"branch": self.config.branch})
        return replace(descriptor, descriptive={**descriptor.descriptive, "provider_url": link})

    # -- connection test and discovery --------------------------------------------------

    async def _version(self, reader: _Reader, operation: str) -> str | None:
        response = await reader.get("api/info", operation)
        version = response.data.get("version") if isinstance(response.data, Mapping) else None
        return _text(version)

    async def _branches(self, reader: _Reader, operation: str) -> set[str]:
        response = await reader.graphql("query { Branch { name } }", {}, operation, branch=False)
        error = _graphql_errors(response.data)
        if error is not None:
            raise self._refused(error, operation)
        data = response.data.get("data") if isinstance(response.data, Mapping) else None
        branches = data.get("Branch") if isinstance(data, Mapping) else None
        if not isinstance(branches, builtins.list):
            raise self._malformed("Infrahub branch list is malformed", operation)
        return {
            item["name"]
            for item in branches
            if isinstance(item, Mapping) and isinstance(item.get("name"), str)
        }

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """Read the version and the branches: the credential, the API and the branch."""
        start = monotonic()
        details: dict[str, Any] = {}
        try:
            await self._services.validate_url(str(self.config.url), operation="test_connection")
            async with self._reader(context.operation) as reader:
                version = await self._version(reader, context.operation)
                branches = await self._branches(reader, context.operation)
            details["version"] = version
            ok, error = self.config.branch in branches, None
            if ok:
                message = f"Infrahub {version or ''} connection succeeded".replace("  ", " ")
            else:
                message = f"Infrahub answered, but has no branch {self.config.branch!r}"
                details["branches"] = sorted(branches)[:50]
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

    async def _catalogue(self, reader: _Reader, operation: str) -> _Catalogue:
        params = urlencode({"branch": self.config.branch})
        response = await reader.get(f"api/schema?{params}", operation)
        if not isinstance(response.data, Mapping) or not isinstance(
            response.data.get("nodes"), builtins.list
        ):
            raise self._malformed("Infrahub schema is malformed", operation)
        return _Catalogue(self.config, response.data)

    async def discover(self, *, context: ProviderCallContext) -> DiscoveryResult:
        """Every node kind in scope, as a family, and the bindings."""
        operation = context.operation
        async with self._reader(operation) as reader:
            version = await self._version(reader, operation)
            catalogue = await self._catalogue(reader, operation)
        specs: builtins.list[ObjectTypeSpec] = []
        mappings: dict[str, ObjectFieldMapping] = {}
        for fid in catalogue.families:
            described = catalogue.describe(fid)
            if described is None:  # pragma: no cover - every listed family describes
                continue
            spec, mapping = described
            specs.append(spec)
            mappings[fid] = mapping
        plan = plan_bindings(self.config, object_types=mappings)
        schema_hash = catalogue.hash
        return DiscoveryResult(
            source_version=":".join(
                part for part in (version, self.config.branch, schema_hash) if part
            )
            or None,
            object_types=tuple(specs),
            mappings=mappings,
            bindings=plan.bindings,
            warnings=(
                *catalogue.warnings,
                *plan.warnings,
                *check_names(self.config, plan, {spec.id: spec for spec in specs}),
            ),
        )


def _literal(attribute: _Attribute, value: Any) -> str:
    """``value`` as a GraphQL literal for ``attribute``'s filter."""
    if attribute.kind == "integer":
        if isinstance(value, bool):
            raise ValueError("expected a whole number")
        try:
            return str(int(str(value).strip()))
        except ValueError:
            raise ValueError("expected a whole number") from None
    if attribute.kind == "boolean":
        if isinstance(value, bool):
            return "true" if value else "false"
        text = str(value).strip().lower()
        if text not in {"true", "false"}:
            raise ValueError("expected true or false")
        return text
    text = str(value)
    if any(ord(ch) < 0x20 for ch in text):
        raise ValueError("a value may not contain control characters")
    # A JSON string is a GraphQL string literal: the same quotes and escapes.
    return json.dumps(text, ensure_ascii=True)


class _Catalogue:
    """The branch's schema, and the families this provider makes of it."""

    def __init__(self, config: InfrahubProviderConfig, schema: Mapping[str, Any]) -> None:
        self.config = config
        self.warnings: builtins.list[str] = []
        raw_hash = schema.get("main")
        self.hash = raw_hash if isinstance(raw_hash, str) and len(raw_hash) <= 128 else None
        namespaces = schema.get("namespaces")
        editable: set[str] | None = None
        if isinstance(namespaces, builtins.list) and namespaces:
            editable = {
                str(item.get("name"))
                for item in namespaces
                if isinstance(item, Mapping) and item.get("user_editable") is True
            }
        named = _named_kinds(config)
        #: Every node kind, by kind; a family is made of those in scope.
        self.nodes: dict[str, Mapping[str, Any]] = {}
        for item in schema.get("nodes") or []:
            if not isinstance(item, Mapping) or item.get("state") == "absent":
                continue
            kind = item.get("kind")
            if isinstance(kind, str) and split_kind(kind) is not None:
                self.nodes[kind] = item
        #: Generic kind -> the node kinds that inherit it.
        self.used_by: dict[str, builtins.list[str]] = {}
        for item in schema.get("generics") or []:
            if isinstance(item, Mapping) and isinstance(item.get("kind"), str):
                users = item.get("used_by")
                self.used_by[item["kind"]] = (
                    sorted(str(user) for user in users if isinstance(user, str))
                    if isinstance(users, builtins.list)
                    else []
                )
        #: Family id -> kind, for the kinds in scope.
        self.families: dict[str, str] = {}
        for kind in sorted(self.nodes):
            parts = split_kind(kind) or ("", "")
            namespace = str(self.nodes[kind].get("namespace") or parts[0])
            if kind in config.kinds.exclude:
                continue
            if config.kinds.include:
                wanted = kind in named
            elif editable is not None:
                wanted = namespace in editable or kind in named
            else:
                wanted = namespace not in _SYSTEM_NAMESPACES or kind in named
            if not wanted:
                continue
            fid = family_id(kind)
            if fid is None:  # pragma: no cover - split_kind() vouched for it
                continue
            if fid in self.families:
                self.warnings.append(
                    f"kinds {self.families[fid]} and {kind} both make family {fid}; "
                    f"{kind} is not read"
                )
                continue
            self.families[fid] = kind
        for kind in config.kinds.include:
            if family_id(kind) not in self.families and kind not in config.kinds.exclude:
                self.warnings.append(f"included kind {kind} is not a node kind on this branch")
        self._kinds = {kind: fid for fid, kind in self.families.items()}

    def _targets(self, peer: str) -> builtins.list[str]:
        """The families a relationship to ``peer`` can land in: its own, or its nodes'."""
        kinds = [peer] if peer in self.nodes else self.used_by.get(peer, [])
        return [self._kinds[kind] for kind in kinds if kind in self._kinds]

    def describe(self, fid: str) -> tuple[ObjectTypeSpec, ObjectFieldMapping] | None:
        kind = self.families.get(fid)
        if kind is None:
            return None
        schema = self.nodes[kind]
        shape = _shape(schema)
        peers: dict[str, str] = {}
        declared: dict[str, str] = {}
        for relationship in shape.relationships:
            if relationship.many:
                continue
            targets = self._targets(relationship.peer)
            if not targets:
                continue
            declared[relationship.key] = targets[0]
            kinds = (
                [relationship.peer]
                if relationship.peer in self.nodes
                else self.used_by.get(relationship.peer, [])
            )
            peers.update((k, self._kinds[k]) for k in kinds if k in self._kinds)
        return _family_description(fid, kind, schema, shape, declared, peers)


def _family_description(
    fid: str,
    kind: str,
    schema: Mapping[str, Any],
    shape: _Shape,
    declared: Mapping[str, str],
    peers: Mapping[str, str],
) -> tuple[ObjectTypeSpec, ObjectFieldMapping]:
    """The spec the platform renders and the mapping it hands back, for one kind."""
    properties: dict[str, Any] = {
        "object_id": {"type": "string", "title": "Id"},
        "kind": {"type": "string", "title": "Kind"},
        "display_label": {"type": "string", "title": "Display label"},
        "hfid": {"type": "array", "items": {"type": "string"}, "title": "Human-friendly id"},
        "created_at": {"type": "string", "format": "date-time", "title": "Created"},
        "updated_at": {"type": "string", "format": "date-time", "title": "Updated"},
    }
    query: dict[str, Any] = {}
    for attribute in shape.attributes:
        if attribute.kind == "datetime":
            prop: dict[str, Any] = {"type": "string", "format": "date-time"}
        elif attribute.kind == "any":
            prop = {}
        else:
            prop = {"type": attribute.kind}
        properties[attribute.key] = {**prop, "title": attribute.label}
        if attribute.kind not in {"any", "datetime"}:
            query[attribute.key] = {"type": attribute.kind, "title": attribute.label}
    for relationship in shape.relationships:
        prop = (
            {"type": "array", "items": {"type": "string"}}
            if relationship.many
            else {"type": "string"}
        )
        properties[relationship.key] = {**prop, "title": relationship.label}
    relationships = tuple(
        ObjectTypeRelationshipSpec(
            rel=relationship.key,
            target_object_type=declared[relationship.key],
            label=relationship.label,
            many=False,
        )
        for relationship in shape.relationships
        if relationship.key in declared
    )
    namespace, name = split_kind(kind) or ("", kind)
    description = schema.get("description")
    label = schema.get("label")
    spec = ObjectTypeSpec(
        id=fid,
        display_name=label.strip() if isinstance(label, str) and label.strip() else name,
        description=description[:500] if isinstance(description, str) else None,
        group=f"Infrahub: {schema.get('namespace') or namespace}",
        field_schema={"type": "object", "properties": properties},
        identity_keys=("object_id",),
        relationships=relationships,
        ui=ObjectTypeUIHints(
            columns=("display_label", *(attribute.key for attribute in shape.attributes[:5])),
            search_fields=("display_label",),
            default_sort="display_label",
        ),
        query_schema={"type": "object", "properties": query},
    )
    mapping = ObjectFieldMapping(
        object_type=fid,
        identity="id",
        name_field="label",
        field_map={
            "object_id": "id",
            "kind": "kind",
            "display_label": "display_label",
            "hfid": "hfid",
            "created_at": "created_at",
            "updated_at": "updated_at",
            **{attribute.key: f"attrs.{attribute.key}" for attribute in shape.attributes},
            **{
                relationship.key: f"attrs.{relationship.key}"
                for relationship in shape.relationships
            },
        },
        relationships=tuple(
            RelationshipMapping(rel=key, target_object_type=target, source=f"refs.{key}")
            for key, target in declared.items()
        ),
        source={"kind": kind, "peers": json.dumps(dict(sorted(peers.items())))},
    )
    return spec, mapping
