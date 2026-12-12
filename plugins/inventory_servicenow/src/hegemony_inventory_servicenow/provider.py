# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ServiceNow inventory provider, over the Table API (``api/now/table``).

**Queries.** A read is one encoded query: the family's own conditions, the configured
filter rules, the caller's query, and, for a delta read, ``sys_updated_on>=<marker>``,
joined with ``^`` (AND). A value can never carry a ``^`` (config.py refuses it), so no
value can end its condition and start an ``^OR`` or an ``^NQ`` that widens the read.
ServiceNow drops a condition on a column it does not know and answers with every row,
so a rule may only name a column the family reads.

**Pages are keyed, not offset.** Each page asks for ``sys_id > <last sys_id read>``,
ordered by sys_id, with no offset. With offsets, a record deleted during a read moved
every later one up a place and one live record was never read. ServiceNow leaves a row
the user's ACLs (access control rules) hide out of a page without filling its place, so
a page can be short, or empty, while more follow: ``X-Total-Count`` (rows matching the
query before ACLs) says whether they do, and a read without it fails. A window the ACLs
empty entirely is asked for again under the same key, four times as wide, up to
``MAX_WINDOW`` rows; past that the read fails.

**Delta reads.** Every record carries ``sys_updated_on``, in UTC as
``YYYY-MM-DD HH:MM:SS``, which sorts as text in time order, and an encoded query reads a
date in UTC. It is each record's marker, and a delta read asks for records at or after
the marker the platform hands back, less ``delta_grace_seconds``.

**A CI of any class.** A reference such as a network adapter's ``cmdb_ci`` is read with
the referenced CI's class (a dot-walk). Which family a class belongs to is asked of
ServiceNow once per class and read: the family's table is queried for one record of that
class, and ``X-Total-Count`` (counted before ACLs) says whether the table holds it. The
families' tables hold no class in common, so at most one answers.

**CI relationships** (``cmdb_rel_ci``, with ``ci_relationships`` set). For each page of
CIs, the relationships whose parent is on the page and whose child is a CI of a family
this provider serves are read, ``parentIN`` at most :data:`_IN_CHUNK` sys_ids at a time,
and keyed by sys_id like any other read. Each becomes an edge on the parent, named after
the type's parent side (``Depends on::Used by`` is ``depends_on``), to the child in the
family its class is in. A relationship is a record of its own, so saving one does not
touch either CI's ``sys_updated_on``: a delta read also reads the relationships changed
since the marker and reads their parents again, those it did not read already. A deleted
relationship leaves nothing to read; the next full read drops its edge.
"""

from __future__ import annotations

import base64
import builtins
import math
import re
import unicodedata
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any, cast
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError

from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    DiscoveryResult,
    InventoryProvider,
    InventoryProviderError,
    ObjectDescriptor,
    ObjectRelationship,
    PlatformServices,
    ProjectionBinding,
    ProviderCallContext,
    ProviderErrorCode,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
    map_record,
)

from ._http import HttpResponse, HttpSettings, HttpSource
from .bindings import bindings_for
from .catalogue import (
    ALL_OBJECT_TYPE_IDS,
    BY_ID,
    CI_LINKS,
    CI_TYPES,
    CLASS,
    DEVICE_TYPE_ID,
    DISPLAY,
    ID_PREFIX,
    OBJECT_TYPES,
    RELATIONSHIPS,
    UPDATED,
    ServiceNowObjectType,
)
from .config import ServiceNowFilterRule, ServiceNowProviderConfig

_TABLE = "api/now/table"
#: A sys_id: 32 lower-case hexadecimal digits.
_SYS_ID = re.compile(r"^[0-9a-f]{32}$")
#: A table name, as a record's sys_class_name gives it.
_TABLE_NAME = re.compile(r"^[a-z0-9_]{1,80}$")
#: ``sys_updated_on`` as the Table API gives its value: UTC, to the second.
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
#: The widest window a read asks for: the Table API's documented default maximum.
MAX_WINDOW = 10_000
#: The most sys_ids one ``IN`` condition carries, so a request line stays a few KB long.
_IN_CHUNK = 100
#: A relationship's child is a CI of a family this provider serves.
_CHILD_IS_A_CI = "^OR".join(f"child.{CLASS}INSTANCEOF{entry.table}" for entry in CI_TYPES)


def _rel_name(type_label: Any) -> str | None:
    """A relationship type's parent side, in snake case: ``Depends on::Used by`` is
    ``depends_on``. Two types that read the same from the parent share a name. Accents
    are folded first, so ``Hängt ab von`` is ``hangt_ab_von``, not ``h_ngt_ab_von``."""
    if not isinstance(type_label, str):
        return None
    parent_side = unicodedata.normalize("NFKD", type_label.split("::", 1)[0])
    parent_side = "".join(char for char in parent_side if not unicodedata.combining(char))
    name = re.sub(r"[^a-z0-9]+", "_", parent_side.lower()).strip("_")
    return name or None


def _started(headers: Mapping[str, str], elapsed: float) -> str | None:
    """The instance's time when a request reached it, at the latest, as
    ``YYYY-MM-DD HH:MM:SS`` in UTC; ``None`` without a readable ``Date`` header.

    ``Date`` is the instance's own clock, the one that stamps ``sys_updated_on``, read
    when it answered. The request reached it no more than ``elapsed`` seconds earlier,
    and ``Date`` drops the fraction of its second: so the request reached it no later
    than ``Date`` less ``elapsed`` rounded up, less one more second.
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
    moment -= timedelta(seconds=math.ceil(max(elapsed, 0.0)) + 1)
    return moment.astimezone(UTC).strftime(_STAMP_FORMAT)


def _chunks(ids: builtins.list[str]) -> Iterable[builtins.list[str]]:
    return (ids[start : start + _IN_CHUNK] for start in range(0, len(ids), _IN_CHUNK))


def _servicenow_detail(payload: Any) -> str | None:
    """ServiceNow's reason for a refusal: ``{"error": {"message": ..., "detail": ...}}``."""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None
    message = error.get("message")
    detail = error.get("detail")
    parts = [part.strip() for part in (message, detail) if isinstance(part, str) and part.strip()]
    return ": ".join(parts) or None


def _total(value: str | None) -> int | None:
    """``X-Total-Count`` as a number, or ``None`` without a readable one."""
    text = (value or "").strip()
    # ASCII digits only, and short: int() refuses "²" and very long numbers alike.
    if not text.isascii() or not text.isdigit() or len(text) > 18:
        return None
    return int(text)


def _text(value: Any) -> str | None:
    """A cell as text, with ServiceNow's "" for "none" read as no value."""
    if value is None or isinstance(value, dict | list):
        return None
    text = value if isinstance(value, str) else str(value)
    return text if text != "" else None


def _prepare(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as the mapping reads it: values by column, labels under ``_display``."""
    record: dict[str, Any] = {}
    labels: dict[str, Any] = {}
    for column, cell in row.items():
        if isinstance(cell, Mapping):
            value, label = _text(cell.get("value")), _text(cell.get("display_value"))
        else:
            value = label = _text(cell)
        record[column] = value
        labels[column] = label
    record[DISPLAY] = labels
    return record


def _stamp(value: Any) -> str | None:
    """``value`` when it is a real ``YYYY-MM-DD HH:MM:SS`` time, else ``None``."""
    if not isinstance(value, str) or not _STAMP.match(value):
        return None
    try:
        datetime.strptime(value, _STAMP_FORMAT)
    except ValueError:  # 2026-02-30 has the shape of a date but is none
        return None
    return value


def _earlier(marker: str, seconds: int) -> str:
    """``marker`` moved back by ``seconds``, in the same spelling."""
    if not seconds:
        return marker
    stamp = datetime.strptime(marker, _STAMP_FORMAT)
    try:
        return (stamp - timedelta(seconds=seconds)).strftime(_STAMP_FORMAT)
    except (OverflowError, ValueError):
        return "0001-01-01 00:00:00"


@dataclass(frozen=True, slots=True)
class _Reader:
    """One operation's client, with the credentials its requests carry."""

    http: HttpSource
    client: httpx.AsyncClient
    headers: Mapping[str, str]
    secrets: tuple[str | None, ...]
    #: Whether a family's table holds a class, by (table, class), for this operation.
    holds: dict[tuple[str, str], bool] = field(default_factory=dict)
    #: ServiceNow's clock no later than this operation's first request reached it
    #: (``started``), in UTC; see :func:`_started`.
    clock: dict[str, str] = field(default_factory=dict)

    async def get(self, path: str, operation: str) -> HttpResponse:
        sent = monotonic()
        response = await self.http.request(
            path,
            operation,
            client=self.client,
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
        )
        if "first" not in self.clock:
            self.clock["first"] = path
            if started := _started(response.headers, monotonic() - sent):
                self.clock["started"] = started
        return response


class ServiceNowInventoryProvider(InventoryProvider):
    provider_type = "servicenow"
    capabilities = frozenset(
        {Capability.READ, Capability.QUERY, Capability.DISCOVER, Capability.DELTA}
    )
    # Devices and sites are projected from the servicenow.network_gear and
    # servicenow.location families, so the platform must not ask for them through
    # query_devices/list_sites.
    supported_resources = frozenset(ALL_OBJECT_TYPE_IDS)
    config_schema = ServiceNowProviderConfig.model_json_schema()

    def __init__(
        self, *, provider_id: str, config: dict[str, Any], services: PlatformServices
    ) -> None:
        self.id = provider_id
        self.config = ServiceNowProviderConfig.model_validate(config or {})
        self._services = services
        self._http = HttpSource(
            HttpSettings(
                product="ServiceNow",
                base_url=str(self.config.url),
                token_ref=self.config.secret_ref,
                # Not used: the credential header is built in _reader(), because basic
                # authentication needs the username and an API key its own header.
                auth_schemes=("Bearer",),
                verify_tls=self.config.verify_tls,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                public_url=str(self.config.public_url) if self.config.public_url else None,
                extra_headers=(("Accept", "application/json"),),
                detail_reader=_servicenow_detail,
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
        return bindings_for(self.config, object_types=object_types)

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
            f"ServiceNow does not serve resource type {resource_type}",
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
        """Devices and locations are families; the platform projects them from the rows."""
        return self._http.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            "This ServiceNow provider reads network gear and locations as object "
            "families and the platform writes devices and sites from the stored rows. "
            "Run Discover on this provider once so it can say which families those are.",
            operation,
        )

    # -- requests -------------------------------------------------------------------

    async def _credentials(self, operation: str) -> tuple[dict[str, str], tuple[str | None, ...]]:
        """The header that carries the configured credential, and the secrets in it."""
        resolved = await self._http.token(operation) or ""
        # A password may start or end with a space, so Basic keeps it as stored, less
        # the line break a secret file tends to end with; a token holds no spaces.
        secret = resolved.rstrip("\r\n") if self.config.auth_type == "basic" else resolved.strip()
        if not secret.strip():
            raise self._http.error(
                ProviderErrorCode.AUTH_FAILED,
                "ServiceNow credential reference resolved to nothing",
                operation,
            )
        if self.config.auth_type == "basic":
            pair = f"{self.config.username}:{secret}".encode()
            encoded = base64.b64encode(pair).decode("ascii")
            return {"Authorization": f"Basic {encoded}"}, (secret, encoded)
        if self.config.auth_type == "api_key":
            return {"x-sn-apikey": secret}, (secret,)
        return {"Authorization": f"Bearer {secret}"}, (secret,)

    @asynccontextmanager
    async def _reader(self, operation: str) -> AsyncIterator[_Reader]:
        headers, secrets = await self._credentials(operation)
        async with self._http.client() as client:
            yield _Reader(http=self._http, client=client, headers=headers, secrets=secrets)

    # -- object families ------------------------------------------------------------

    def _family(self, object_type: str, operation: str) -> ServiceNowObjectType:
        family = BY_ID.get(object_type)
        if family is None:
            raise self._http.error(
                ProviderErrorCode.MALFORMED_QUERY,
                f"ServiceNow object type {object_type} is not supported",
                operation,
            )
        return family

    def _conditions(
        self,
        family: ServiceNowObjectType,
        query: Mapping[str, Any] | None,
        operation: str,
        *,
        since: str | None = None,
    ) -> builtins.list[str]:
        """The family's own conditions, the configured rules, ``query`` and the delta.

        A query key is an attribute name or a column the family reads, and its value is
        compared with the column's stored value; a list matches any of its values.
        """
        conditions = list(family.base_query)
        rules = list(self.config.inventory_filter.queries.get(family.id, ()))
        for key, value in (query or {}).items():
            if value is None:
                continue
            attr = family.attributes.get(str(key))
            column = attr.column if attr is not None else str(key)
            if column not in family.columns_read:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"ServiceNow {family.id} has no attribute or column {key!r}",
                    operation,
                )
            many = isinstance(value, list | tuple | set)
            try:
                rules.append(
                    ServiceNowFilterRule(
                        field=column,
                        lookup="one_of" if many else "exact",
                        value=[str(item) for item in value if item is not None]
                        if many
                        else str(value),
                    )
                )
            except ValidationError as exc:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"ServiceNow query field {key!r} or its value is not accepted: "
                    f"{exc.errors()[0].get('msg', 'invalid')}",
                    operation,
                ) from exc
        conditions.extend(rule.condition for rule in rules)
        # The platform hands back a marker this provider wrote. One it cannot read is
        # dropped rather than sent, so the read is a full one: more, never less.
        if since and _stamp(since):
            conditions.append(f"{UPDATED}>={_earlier(since, self.config.delta_grace_seconds)}")
        return conditions

    def _list_path(
        self,
        family: ServiceNowObjectType,
        conditions: Iterable[str],
        *,
        size: int,
    ) -> str:
        params = {
            "sysparm_query": "^".join([*conditions, "ORDERBYsys_id"]),
            "sysparm_fields": ",".join(sorted(family.fields_read)),
            "sysparm_display_value": "all",
            "sysparm_exclude_reference_link": "true",
            "sysparm_limit": size,
        }
        return f"{_TABLE}/{family.table}?{urlencode(params)}"

    def _rows(self, data: Any, operation: str, page: int) -> builtins.list[dict[str, Any]]:
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, list):
            raise self._http.error(
                ProviderErrorCode.PAGINATION_FAILED,
                "ServiceNow list response is malformed",
                operation,
                safe_details={"page": page},
            )
        rows: builtins.list[dict[str, Any]] = []
        for index, item in enumerate(result):
            record = _prepare(cast(dict[str, Any], item)) if isinstance(item, dict) else None
            ident = record.get("sys_id") if record else None
            # Every row is keyed and paged by its sys_id.
            if record is None or not isinstance(ident, str) or not _SYS_ID.match(ident):
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "ServiceNow list result has no usable sys_id",
                    operation,
                    safe_details={"page": page, "result_index": index},
                )
            rows.append(record)
        return rows

    async def _pages(
        self,
        reader: _Reader,
        family: ServiceNowObjectType,
        conditions: builtins.list[str],
        operation: str,
        *,
        size: int | None = None,
    ) -> AsyncGenerator[builtins.list[dict[str, Any]]]:
        """Each page of ``family``'s records, keyed by sys_id, until none are left.

        ``max_provider_pages`` raises rather than returning a short answer that looks
        complete.
        """
        size = size or self.config.page_size
        page_limit = self._services.limits.max_provider_pages
        after: str | None = None
        window = size
        pages = 0
        while True:
            pages += 1
            if pages > page_limit:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "ServiceNow pagination limit exceeded",
                    operation,
                    safe_details={"page": pages},
                )
            keyed = conditions if after is None else [*conditions, f"sys_id>{after}"]
            response = await reader.get(self._list_path(family, keyed, size=window), operation)
            rows = self._rows(response.data, operation, pages)
            fresh = []
            for row in rows:
                ident = row["sys_id"]
                if after is not None and ident <= after:
                    raise self._http.error(
                        ProviderErrorCode.PAGINATION_FAILED,
                        "ServiceNow returned records out of sys_id order",
                        operation,
                        safe_details={"page": pages},
                    )
                after = ident
                fresh.append(row)
            if fresh:
                yield fresh
            total = _total(response.headers.get("x-total-count"))
            # Without a total, a short page cannot tell the end from rows the ACLs hid,
            # and ending there would leave live records unread: fail rather than guess.
            if total is None:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "ServiceNow did not say how many records there are (no X-Total-Count)",
                    operation,
                    safe_details={"page": pages},
                )
            # The query matched no more than this window held: nothing is left.
            if total <= window:
                return
            if fresh:
                window = size
                continue
            # The ACLs hid the whole window. Ask again under the same key with a wider
            # one, never by offset: a record created or deleted in front of an offset
            # moves every later one, and a readable record could slip past unseen.
            if window >= MAX_WINDOW:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    f"ServiceNow ACLs hide more than {MAX_WINDOW} records in a row",
                    operation,
                    safe_details={"page": pages},
                )
            window = min(window * 4, MAX_WINDOW)

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        if object_type not in BY_ID:
            return await super().list_objects(
                object_type, query, limit=limit, cursor=cursor, context=context
            )
        family = self._family(object_type, context.operation)
        conditions = self._conditions(family, query, context.operation, since=context.since)
        items: builtins.list[ObjectDescriptor] = []
        async with self._reader(context.operation) as reader:
            # A preview reads no more than it shows.
            size = min(limit, self.config.page_size) if limit else None
            pages = self._object_pages(
                reader, family, query, conditions, context.operation, since=context.since, size=size
            )
            async with aclosing(pages):
                async for page in pages:
                    items.extend(page)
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
        if object_type not in BY_ID:
            yield await super().list_objects(object_type, query, context=context)
            return
        family = self._family(object_type, context.operation)
        conditions = self._conditions(family, query, context.operation, since=context.since)
        async with self._reader(context.operation) as reader:
            pages = self._object_pages(
                reader, family, query, conditions, context.operation, since=context.since
            )
            async with aclosing(pages):
                async for page in pages:
                    yield page

    async def _object_pages(
        self,
        reader: _Reader,
        family: ServiceNowObjectType,
        query: Mapping[str, Any] | None,
        conditions: builtins.list[str],
        operation: str,
        *,
        since: str | None,
        size: int | None = None,
    ) -> AsyncGenerator[builtins.list[ObjectDescriptor]]:
        """Each page of ``family``'s records as descriptors.

        In a delta read with ``ci_relationships``, the CIs whose relationships changed
        since the marker follow, those the read did not return already, read through the
        same filters. Such a CI's marker is its newest changed relationship's time when
        that is later than its own, so the next delta read starts past the change.
        """
        changed = await self._changed_parents(reader, family, since, operation)
        seen: set[str] = set()
        pages = self._pages(reader, family, conditions, operation, size=size)
        async with aclosing(pages):
            async for rows in pages:
                if changed:
                    seen.update(row["sys_id"] for row in rows)
                yield await self._describe_page(reader, family, rows, operation, changed)
        missing = sorted(changed.keys() - seen)
        if not missing:
            return
        scope = self._conditions(family, query, operation)
        for chunk in _chunks(missing):
            pages = self._pages(
                reader, family, [*scope, f"sys_idIN{','.join(chunk)}"], operation, size=size
            )
            async with aclosing(pages):
                async for rows in pages:
                    yield await self._describe_page(reader, family, rows, operation, changed)

    async def _changed_parents(
        self, reader: _Reader, family: ServiceNowObjectType, since: str | None, operation: str
    ) -> dict[str, str]:
        """The CIs of ``family`` that are the parent of a relationship changed since then,
        each with the newest such relationship's ``sys_updated_on``.

        Every child counts, not only CIs of a family: a relationship whose child became
        a CI no family reads still drops its old edge, and only reading the parent again
        drops it.
        """
        if not (self.config.ci_relationships and family.ci and since and _stamp(since)):
            return {}
        conditions = [
            f"{UPDATED}>={_earlier(since, self.config.delta_grace_seconds)}",
            f"parent.{CLASS}INSTANCEOF{family.table}",
        ]
        parents: dict[str, str] = {}
        pages = self._pages(reader, RELATIONSHIPS, conditions, operation)
        async with aclosing(pages):
            async for rows in pages:
                for row in rows:
                    parent, stamp = row.get("parent"), row.get(UPDATED)
                    if not (isinstance(parent, str) and _SYS_ID.match(parent)):
                        continue
                    stamp = stamp if isinstance(stamp, str) and _stamp(stamp) else ""
                    parents[parent] = max(parents.get(parent, ""), stamp)
        return parents

    async def _relationship_edges(
        self,
        reader: _Reader,
        family: ServiceNowObjectType,
        ids: builtins.list[str],
        operation: str,
    ) -> dict[str, tuple[ObjectRelationship, ...]]:
        """The CI relationship edges of the records ``ids``, by the parent's sys_id."""
        if not (self.config.ci_relationships and family.ci and ids):
            return {}
        edges: dict[str, set[tuple[str, str, str]]] = {}
        for chunk in _chunks(ids):
            wanted = set(chunk)
            conditions = [f"parentIN{','.join(chunk)}", _CHILD_IS_A_CI]
            pages = self._pages(reader, RELATIONSHIPS, conditions, operation)
            async with aclosing(pages):
                async for rows in pages:
                    for row in rows:
                        parent, child = row.get("parent"), row.get("child")
                        # The stored name, not the label: a translated label would
                        # rename every edge when the integration user's language changed.
                        rel = _rel_name(row.get("type.name") or row[DISPLAY].get("type"))
                        if parent not in wanted or not rel:
                            continue
                        if not isinstance(child, str) or not _SYS_ID.match(child):
                            continue
                        target = await self._family_of_class(
                            reader, row.get(f"child.{CLASS}"), CI_TYPES, operation
                        )
                        if target is not None:
                            edges.setdefault(str(parent), set()).add((rel, target.id, child))
        return {
            parent: tuple(ObjectRelationship(*edge) for edge in sorted(found))
            for parent, found in edges.items()
        }

    async def get_object(
        self, object_type: str, external_id: str, *, context: ProviderCallContext
    ) -> ObjectDescriptor:
        """One record, read through its family's filters.

        It is read as a one-row list with ``sys_id=<id>`` added to the family's
        conditions, so a record outside the provider's scope is indistinguishable from
        one that does not exist.
        """
        if object_type not in BY_ID:
            return await super().get_object(object_type, external_id, context=context)
        family = self._family(object_type, context.operation)
        identifier = str(external_id).strip()
        if not _SYS_ID.match(identifier):
            raise self._not_found(object_type, identifier, context.operation)
        conditions = [*self._conditions(family, None, context.operation), f"sys_id={identifier}"]
        async with self._reader(context.operation) as reader:
            response = await reader.get(
                self._list_path(family, conditions, size=1), context.operation
            )
            rows = self._rows(response.data, context.operation, 1)
            if not rows or rows[0]["sys_id"] != identifier:
                raise self._not_found(object_type, identifier, context.operation)
            [described] = await self._describe_page(reader, family, rows, context.operation)
        return described

    def _not_found(
        self, object_type: str, identifier: str, operation: str
    ) -> InventoryProviderError:
        return self._http.error(
            ProviderErrorCode.NOT_FOUND,
            f"ServiceNow {object_type} {identifier!r} was not found within this provider's filters",
            operation,
        )

    async def _holds(self, reader: _Reader, table: str, class_name: str, operation: str) -> bool:
        """Whether ``table`` holds records of ``class_name``: it is that class or below it.

        Asked once per operation: one record of the class, and ``X-Total-Count``, which
        counts the records the query matches before ACLs, says whether there are any.
        """
        if class_name == table:
            return True
        key = (table, class_name)
        if key not in reader.holds:
            path = f"{_TABLE}/{table}?" + urlencode(
                {
                    "sysparm_query": f"{CLASS}={class_name}",
                    "sysparm_fields": "sys_id",
                    "sysparm_limit": 1,
                }
            )
            response = await reader.get(path, operation)
            total = _total(response.headers.get("x-total-count"))
            reader.holds[key] = (
                bool(total) if total is not None else bool(self._rows(response.data, operation, 1))
            )
        return reader.holds[key]

    async def _family_of_class(
        self,
        reader: _Reader,
        class_name: Any,
        candidates: Iterable[ServiceNowObjectType],
        operation: str,
    ) -> ServiceNowObjectType | None:
        """The family among ``candidates`` whose table holds ``class_name``, if any."""
        if not isinstance(class_name, str) or not _TABLE_NAME.match(class_name):
            return None
        candidates = tuple(candidates)
        # A class that is a family's own table needs no question.
        for candidate in candidates:
            if candidate.table == class_name:
                return candidate
        for candidate in candidates:
            if await self._holds(reader, candidate.table, class_name, operation):
                return candidate
        return None

    async def _describe_page(
        self,
        reader: _Reader,
        family: ServiceNowObjectType,
        rows: builtins.list[dict[str, Any]],
        operation: str,
        changed: Mapping[str, str] | None = None,
    ) -> builtins.list[ObjectDescriptor]:
        """A page of records as descriptors, with each CI reference split by class.

        ``changed`` is a later marker for a CI whose relationships changed after it did.

        With ``ci_relationships``, no CI's marker is later than the moment the read's
        first request reached ServiceNow, before any relationship was read. A
        relationship saved during the read, after its parent was read, does not move the
        parent's ``sys_updated_on``; were a CI saved later still handed back as the
        marker, the next delta would start past that relationship. Without that moment
        (no readable ``Date`` header) no CI carries a marker, and the platform's marker
        stays where it was.
        """
        if family.ci_reference is not None:
            column = family.ci_reference
            targets = [BY_ID[ID_PREFIX + name] for name in family.ci_targets]
            for row in rows:
                target = row.get(column)
                found = await self._family_of_class(
                    reader, row.get(f"{column}.{CLASS}"), targets, operation
                )
                row[CI_LINKS] = {found.name: target} if found and target else {}
        edges = await self._relationship_edges(
            reader, family, [row["sys_id"] for row in rows], operation
        )
        changed = changed or {}
        capped = bool(self.config.ci_relationships and family.ci)
        # "" caps every marker away: no moment to cap at, so no marker at all.
        cap = reader.clock.get("started", "") if capped else None
        return [
            self._describe(
                family, row, edges.get(row["sys_id"], ()), changed.get(row["sys_id"]), cap
            )
            for row in rows
        ]

    def _describe(
        self,
        family: ServiceNowObjectType,
        record: Mapping[str, Any],
        edges: tuple[ObjectRelationship, ...] = (),
        later: str | None = None,
        cap: str | None = None,
    ) -> ObjectDescriptor:
        """One record as a descriptor, with its link into ServiceNow, its marker and the
        ``edges`` its CI relationships make. ``later`` is a changed relationship's time,
        the marker when it is later than the record's own; ``cap`` is the latest marker
        it may carry."""
        descriptor = map_record(record, family.mapping, provider_id=self.id)
        if edges:
            descriptor = replace(descriptor, relationships=(*descriptor.relationships, *edges))
        public = str(self.config.public_url or self.config.url).rstrip("/")
        # The record's own class has the form that shows all of it.
        table = record.get("sys_class_name")
        if not isinstance(table, str) or not _TABLE_NAME.match(table):
            table = family.table
        link = f"{public}/{table}.do?{urlencode({'sys_id': descriptor.external_id})}"
        descriptor = replace(
            descriptor, descriptive={**descriptor.descriptive, "provider_url": link}
        )
        marker = record.get(UPDATED)
        if not (isinstance(marker, str) and _stamp(marker)):
            marker = None
        if later and (marker is None or later > marker):
            marker = later
        if marker is not None and cap is not None and marker > cap:
            marker = cap or None
        if marker is not None:
            descriptor = replace(
                descriptor, source_version={**descriptor.source_version, "marker": marker}
            )
        return descriptor

    # -- connection test and discovery --------------------------------------------------

    async def _probe(self, operation: str) -> None:
        """Read one network gear record: the credential, the API and the table's ACLs."""
        family = BY_ID[DEVICE_TYPE_ID]
        async with self._reader(operation) as reader:
            response = await reader.get(
                f"{_TABLE}/{family.table}?"
                + urlencode({"sysparm_fields": "sys_id", "sysparm_limit": 1}),
                operation,
            )
        self._rows(response.data, operation, 1)

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """Read one record of the device table with the configured credential."""
        start = monotonic()
        try:
            await self._services.validate_url(str(self.config.url), operation="test_connection")
            await self._probe(context.operation)
            ok, error, message = True, None, "ServiceNow connection succeeded"
        except InventoryProviderError as exc:
            ok, error, message = False, exc.envelope.to_dict(), exc.envelope.message
        return ProviderTestResult(
            ok=ok,
            provider_id=self.id,
            provider_type=self.provider_type,
            latency_ms=int((monotonic() - start) * 1000),
            message=message,
            error=error,
        )

    async def discover(self, *, context: ProviderCallContext) -> DiscoveryResult:
        """The families this instance serves, and which become devices and sites.

        The catalogue is the same on every instance; discovery adds proof that this one
        answers with this credential, and the bindings built from this provider's config.
        """
        await self._probe(context.operation)
        return DiscoveryResult(
            object_types=tuple(entry.spec for entry in OBJECT_TYPES),
            mappings={entry.id: entry.mapping for entry in OBJECT_TYPES},
            bindings=bindings_for(self.config, object_types=ALL_OBJECT_TYPE_IDS),
        )
