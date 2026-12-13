# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GLPI inventory provider, over GLPI's REST API (``apirest.php``).

That API is the one GLPI 10, 11 and 12 all serve, and it reads with a revocable user
API token rather than a stored password: GLPI's newer high-level API reads only under a
user's password grant.

**Sessions.** GLPI trades the user token (and the API client's app token) for a session
token at ``initSession``, and reads only under a session. Each provider operation opens
one, reads under it and closes it at ``killSession``, so no session outlives the
operation that needed it.

**Entities.** GLPI shows a session what its user's default entity allows. With
``entity_id`` set, the provider makes that entity (and, with ``entity_recursive``, the
entities below it) the session's active entities (``changeActiveEntities``) before it
reads anything, and GLPI then scopes every read to them.

**Pages.** A list is a JSON array; the ``range`` parameter picks rows by offset and the
``Content-Range`` header says how many there are. Rows are read in id order, and every
page after the first starts one row early, on the last row already read. When that row
is not the one it should be, rows before it were deleted (or left the provider's
filters) during the read, and every later row moved up; the read steps back until the
page starts at or before the last row read again, so no row slips past a page boundary
unread. A row created during a read gets a higher id and lands on the last page. Rows
are de-duplicated by id, so a row is never read twice.

**Delta reads.** See :mod:`.delta`: each dated row carries a UTC marker worked out
with GLPI's own clock, and a read with ``since`` asks for ``date_mod`` prefixes that
cover everything from that marker on.
"""

from __future__ import annotations

import builtins
import ipaddress
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Mapping
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from time import monotonic
from typing import Any, cast
from urllib.parse import quote, urlencode

import httpx
from pydantic import ValidationError

from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    DiscoveryResult,
    InventoryProvider,
    InventoryProviderError,
    ObjectDescriptor,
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
from .catalogue import ALL_OBJECT_TYPE_IDS, BY_ID, ITEM_FAMILIES, OBJECT_TYPES, GlpiObjectType
from .config import GlpiFilterRule, GlpiProviderConfig
from .delta import GlpiClock

_API = "apirest.php"

#: Reasons GLPI gives, with a 400 as often as a 401, for credentials it refuses or an
#: API it will not serve to this caller.
_AUTH_REFUSALS = (
    "ERROR_GLPI_LOGIN",
    "ERROR_LOGIN_PARAMETERS_MISSING",
    "ERROR_LOGIN_WITH_CREDENTIALS_DISABLED",
    "ERROR_LOGIN_WITH_TOKEN_DISABLED",
    "ERROR_WRONG_APP_TOKEN_PARAMETER",
    "ERROR_APP_TOKEN_PARAMETERS_MISSING",
    "ERROR_SESSION_TOKEN_INVALID",
    "ERROR_SESSION_TOKEN_MISSING",
    "ERROR_NOT_ALLOWED_IP",
    "ERROR: API disabled",
)
#: GLPI keys every item by an unsigned 32-bit id.
_MAX_ID = 2**32 - 1
_DOC_LINK = "; view documentation in your browser"


def _glpi_detail(payload: Any) -> str | None:
    """GLPI's reason for a refusal: ``["ERROR_CODE", "message; view documentation..."]``."""
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], str):
        return None
    code = payload[0].strip()
    message = payload[1] if len(payload) > 1 and isinstance(payload[1], str) else ""
    # The documentation link names GLPI's own address as GLPI sees it; it says nothing.
    message = message.split(_DOC_LINK, 1)[0].strip()
    return f"{code}: {message}" if message else code


def _total(content_range: str | None) -> int | None:
    """The row count in ``Content-Range: 0-99/1234``, or ``None`` without a readable one."""
    if not content_range:
        return None
    _, _, total = content_range.rpartition("/")
    total = total.strip()
    # ASCII digits only, and short: int() refuses "²" and very long numbers alike.
    if not total.isascii() or not total.isdigit() or len(total) > 18:
        return None
    return int(total)


def _range_refused(exc: InventoryProviderError) -> bool:
    """Whether GLPI refused a request with a 400, as it refuses a range past the end."""
    envelope = exc.envelope
    return (
        envelope.code == ProviderErrorCode.MALFORMED_QUERY
        and envelope.safe_details.get("status_code") == 400
    )


def _sort_key(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 1 << 62


def _addresses(blob: Any) -> dict[str, Any]:
    """The addresses on a record's ``_networkports``, ports in their logical order.

    GLPI nests them by port kind, then under each port's network name. Anything that is
    not an IP address is skipped: these feed a device's management address.
    """
    ports: list[Mapping[str, Any]] = []
    if isinstance(blob, Mapping):
        for entries in blob.values():
            if isinstance(entries, list):
                ports.extend(entry for entry in entries if isinstance(entry, Mapping))
    ports.sort(
        key=lambda port: (_sort_key(port.get("logical_number")), _sort_key(port.get("netport_id")))
    )
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for port in ports:
        names = port.get("NetworkName")
        for name in names if isinstance(names, list) else [names]:
            if not isinstance(name, Mapping):
                continue
            entries = name.get("IPAddress")
            for entry in entries if isinstance(entries, list) else []:
                text = entry.get("name") if isinstance(entry, Mapping) else None
                if not isinstance(text, str):
                    continue
                try:
                    address = ipaddress.ip_address(text.strip())
                except ValueError:
                    continue
                if address not in found:
                    found.append(address)
    v4 = next((str(a) for a in found if a.version == 4), None)
    v6 = next((str(a) for a in found if a.version == 6), None)
    return {"primary_ip4": v4, "primary_ip6": v6, "all": [str(a) for a in found]}


@dataclass(frozen=True, slots=True)
class _Session:
    """One open GLPI session: its client, its headers and the secrets they carry."""

    http: HttpSource
    client: httpx.AsyncClient
    headers: Mapping[str, str]
    secrets: tuple[str | None, ...]

    async def get(self, path: str, operation: str) -> HttpResponse:
        return await self.http.request(
            path,
            operation,
            client=self.client,
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
        )

    async def post(self, path: str, operation: str, body: Any) -> HttpResponse:
        return await self.http.request(
            path,
            operation,
            client=self.client,
            method="POST",
            headers=self.headers,
            send_token=False,
            secrets=self.secrets,
            json_body=body,
        )


@dataclass(slots=True)
class _Read:
    """What one read has done so far, across every request it makes.

    Within one search the ids rise, so a row at or below the last id read is a repeat
    and needs no memory of its own. Only a read of several searches (a delta read, one
    per ``date_mod`` prefix) keeps the ids it has read: an item edited mid-read can
    move to a later prefix. A full read thus holds a page, not the family.
    """

    pages: int = 0
    remember: bool = False
    seen: set[int] = field(default_factory=set)


def _row_id(row: Mapping[str, Any]) -> int | None:
    """A row's id as a number: GLPI sends it as one, or as its digits."""
    ident = row.get("id")
    if isinstance(ident, bool):
        return None
    if isinstance(ident, int):
        return ident
    if isinstance(ident, str) and ident.isascii() and ident.isdigit() and len(ident) <= 10:
        return int(ident)
    return None


def _search_text_matches(search_text: str, text: str) -> bool:
    """Whether GLPI's ``searchText`` (as ``GlpiFilterRule.search_text`` builds it) matches.

    The value is literal (a rule refuses ``%``, and GLPI escapes ``_``); ``^`` and ``$``
    anchor it, and GLPI compares without regard to case.
    """
    starts, ends = search_text.startswith("^"), search_text.endswith("$")
    value = search_text[1 if starts else 0 : -1 if ends else None].casefold()
    text = text.casefold()
    if starts and ends:
        return text == value
    if starts:
        return text.startswith(value)
    if ends:
        return text.endswith(value)
    return value in text


class GlpiInventoryProvider(InventoryProvider):
    provider_type = "glpi"
    capabilities = frozenset(
        {Capability.READ, Capability.QUERY, Capability.DISCOVER, Capability.DELTA}
    )
    # Devices and sites are projected from the glpi.network_equipment and glpi.location
    # families, so the platform must not ask for them through query_devices/list_sites.
    supported_resources = frozenset(ALL_OBJECT_TYPE_IDS)
    config_schema = GlpiProviderConfig.model_json_schema()

    def __init__(
        self, *, provider_id: str, config: dict[str, Any], services: PlatformServices
    ) -> None:
        self.id = provider_id
        self.config = GlpiProviderConfig.model_validate(config or {})
        self._services = services
        self._http = HttpSource(
            HttpSettings(
                product="GLPI",
                base_url=str(self.config.url),
                token_ref=self.config.token_ref,
                auth_schemes=("user_token",),
                verify_tls=self.config.verify_tls,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                public_url=str(self.config.public_url) if self.config.public_url else None,
                extra_headers=(("Accept", "application/json"),),
                detail_reader=_glpi_detail,
                auth_refusal_details=_AUTH_REFUSALS,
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
            f"GLPI does not serve resource type {resource_type}",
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
            "This GLPI provider reads network devices and locations as object families "
            "and the platform writes them from the stored rows. Run Discover on this "
            "provider once so it can say which families those are.",
            operation,
        )

    # -- sessions -------------------------------------------------------------------

    @asynccontextmanager
    async def _session(self, operation: str) -> AsyncIterator[_Session]:
        """A GLPI session for one operation, closed when the operation is done."""
        app_token = None
        if self.config.app_token_ref:
            app_token = await self._services.resolve_secret_ref(
                self.config.app_token_ref, operation=operation
            )
        app_headers = {"App-Token": app_token} if app_token else {}
        async with self._http.client() as client:
            opened = await self._http.request_json(
                f"{_API}/initSession",
                operation,
                client=client,
                headers=app_headers,
                secrets=(app_token,),
            )
            session_token = opened.get("session_token")
            if not isinstance(session_token, str) or not session_token.strip():
                raise self._http.error(
                    ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
                    "GLPI did not open a session",
                    operation,
                )
            session = _Session(
                http=self._http,
                client=client,
                headers={**app_headers, "Session-Token": session_token},
                secrets=(app_token, session_token),
            )
            try:
                await self._activate_entity(session, operation)
                yield session
            finally:
                # Best effort: GLPI expires an abandoned session on its own, and a
                # failure to close must not hide the operation's own outcome.
                with suppress(InventoryProviderError):
                    await session.get(f"{_API}/killSession", operation)

    async def _activate_entity(self, session: _Session, operation: str) -> None:
        """Make the configured entity the session's active one, when one is configured."""
        entity = self.config.entity_id
        if entity is None:
            return
        body = {"entities_id": entity, "is_recursive": self.config.entity_recursive}
        response = await session.post(f"{_API}/changeActiveEntities", operation, body)
        # GLPI answers false, with a 200, for an entity it has not got or this user
        # may not see; reading on would read the user's default entity instead.
        if response.data is not True:
            raise self._http.error(
                ProviderErrorCode.NOT_FOUND,
                f"GLPI would not make entity {entity} active: it does not exist, or the "
                "user this provider reads as has no profile that sees it",
                operation,
                safe_details={"entity_id": entity},
            )

    async def _clock(self, session: _Session, operation: str) -> GlpiClock | None:
        """GLPI's own clock, from its session and the same response's ``Date``.

        ``None`` when it cannot be read, a refused or failed request included: the
        family is then read in full and without markers, which is always correct. Only
        a refused credential stands, since every later request would be refused too.
        """
        try:
            response = await session.get(f"{_API}/getFullSession", operation)
        except InventoryProviderError as exc:
            if exc.envelope.code == ProviderErrorCode.AUTH_FAILED:
                raise
            return None
        data = response.data.get("session") if isinstance(response.data, dict) else None
        current = data.get("glpi_currenttime") if isinstance(data, dict) else None
        return GlpiClock.read(current, response.headers.get("date"))

    # -- object families ------------------------------------------------------------

    def _family(self, object_type: str, operation: str) -> GlpiObjectType:
        family = BY_ID.get(object_type)
        if family is None:
            raise self._http.error(
                ProviderErrorCode.MALFORMED_QUERY,
                f"GLPI object type {object_type} is not supported",
                operation,
            )
        return family

    def _search(
        self, family: GlpiObjectType, query: Mapping[str, Any] | None, operation: str
    ) -> dict[str, str]:
        """``searchText`` by column: the family's own, the configured, then ``query``.

        GLPI takes one ``searchText`` per column, so two restrictions on one column hold
        together only when they are the same; anything else is refused rather than
        sent as one of them.
        """
        search = dict(family.base_search)
        rules = list(self.config.inventory_filter.queries.get(family.id, ()))
        for key, value in (query or {}).items():
            if value is None:
                continue
            if isinstance(value, list | tuple | set):
                values = [item for item in value if item is not None]
                if len(values) != 1:
                    raise self._http.error(
                        ProviderErrorCode.MALFORMED_QUERY,
                        f"GLPI matches one value per field; {key} has {len(values)}",
                        operation,
                    )
                value = values[0]
            try:
                rules.append(GlpiFilterRule(field=str(key), value=str(value)))
            except ValidationError as exc:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"GLPI query field {key!r} or its value is not accepted: "
                    f"{exc.errors()[0].get('msg', 'invalid')}",
                    operation,
                ) from exc
        for rule in rules:
            text = rule.search_text
            existing = search.get(rule.field)
            if existing is not None and existing != text:
                raise self._http.error(
                    ProviderErrorCode.MALFORMED_QUERY,
                    f"GLPI cannot require two different matches on {rule.field} in one request",
                    operation,
                )
            search[rule.field] = text
        return search

    def _params(self, family: GlpiObjectType) -> builtins.list[tuple[str, str]]:
        """What every read of ``family`` asks for besides its filters and its range."""
        params = [("get_hateoas", "false")]
        params.extend(("add_keys_names[]", key) for key in family.keys_names)
        if family.with_networkports:
            params.append(("with_networkports", "true"))
        return params

    def _list_path(
        self, family: GlpiObjectType, search: Mapping[str, str], start: int, size: int
    ) -> str:
        params = [
            *self._params(family),
            *((f"searchText[{column}]", text) for column, text in sorted(search.items())),
            ("sort", "id"),
            ("order", "ASC"),
            ("range", f"{start}-{start + size - 1}"),
        ]
        return f"{family.endpoint}?{urlencode(params)}"

    def _rows(self, data: Any, operation: str, page: int) -> builtins.list[dict[str, Any]]:
        if not isinstance(data, list):
            raise self._http.error(
                ProviderErrorCode.PAGINATION_FAILED,
                "GLPI list response is malformed",
                operation,
                safe_details={"page": page},
            )
        rows: builtins.list[dict[str, Any]] = []
        for index, item in enumerate(data):
            if not isinstance(item, dict):
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI list result is not an object",
                    operation,
                    safe_details={"page": page, "result_index": index},
                )
            # Every row is keyed by its id: rows are told apart, named and paged by it.
            if _row_id(cast(dict[str, Any], item)) is None:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI list result has no usable id",
                    operation,
                    safe_details={"page": page, "result_index": index},
                )
            rows.append(cast(dict[str, Any], item))
        return rows

    async def _pages(
        self,
        session: _Session,
        family: GlpiObjectType,
        search: Mapping[str, str],
        operation: str,
        *,
        size: int | None = None,
        read: _Read | None = None,
    ) -> AsyncGenerator[builtins.list[dict[str, Any]]]:
        """Each page of ``family``'s rows, in id order, until ``Content-Range`` is used up.

        Every page after the first asks for one row more, starting on the last row read
        (the anchor). If the page does not start at or before it, rows in front were
        deleted while reading and the rest moved up: the read steps back, twice as far
        each time, until it does. ``max_provider_pages`` counts every request and raises
        rather than returning a short answer that looks complete.
        """
        size = size or self.config.page_size
        page_limit = self._services.limits.max_provider_pages
        read = read if read is not None else _Read()
        anchor = 0
        last: int | None = None
        back = 1
        while True:
            read.pages += 1
            if read.pages > page_limit:
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI pagination limit exceeded",
                    operation,
                    safe_details={"page": read.pages},
                )
            asked = size if last is None else size + 1
            try:
                response = await session.get(
                    self._list_path(family, search, anchor, asked), operation
                )
            except InventoryProviderError as exc:
                # GLPI refuses a page that starts past the last row (with a 400 whose
                # reason the HTTP layer keeps private): rows were deleted, so step
                # back. The same query was served at a lower offset, so nothing else
                # about it can be refused; at offset 0 the refusal stands.
                if last is None or not anchor or not _range_refused(exc):
                    raise
                anchor, back = max(0, anchor - back), back * 2
                continue
            rows = self._rows(response.data, operation, read.pages)
            ids = [cast(int, _row_id(row)) for row in rows]
            if ids != sorted(ids):
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI returned rows out of id order",
                    operation,
                    safe_details={"page": read.pages},
                )
            if last is not None and anchor and (not ids or ids[0] > last):
                anchor, back = max(0, anchor - back), back * 2
                continue
            back = 1
            fresh = []
            kept: set[int] = set()
            for row, ident in zip(rows, ids, strict=True):
                # Kept once: a repeat on an earlier page is at or below the last id
                # read, one on this page is in ``kept``, one from an earlier search in
                # ``read.seen``.
                repeat = ident in kept or ident in read.seen
                if (last is None or ident > last) and not repeat:
                    kept.add(ident)
                    fresh.append(row)
            if read.remember:
                read.seen |= kept
            if fresh:
                yield [self._prepare(family, row) for row in fresh]
            if not rows:
                return
            # The first page asks for no boundary row, so one row there can still move on.
            first = last is None
            last = max(ids[-1], last if last is not None else ids[-1])
            # The count decides: GLPI may send fewer rows than asked (its own cap on a
            # page) while more remain, and a short page then is not the end. Only
            # without a count does a short page mean the end.
            total = _total(response.headers.get("content-range"))
            if total is None:
                if len(rows) < asked:
                    return
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI did not say how many rows there are (no Content-Range)",
                    operation,
                    safe_details={"page": read.pages},
                )
            if anchor + len(rows) >= total:
                return
            if len(rows) == 1 and not first:
                # Only the boundary row came back, yet GLPI counts more: the next page
                # would start in the same place, at any offset, the first included.
                raise self._http.error(
                    ProviderErrorCode.PAGINATION_FAILED,
                    "GLPI counts more rows than it sends",
                    operation,
                    safe_details={"page": read.pages},
                )
            # The next page starts on this page's last row.
            anchor += len(rows) - 1

    def _prepare(self, family: GlpiObjectType, row: Mapping[str, Any]) -> dict[str, Any]:
        """A row as the mapping reads it: "none" as null, item links and addresses split out."""
        record = dict(row)
        names = record.get("_keys_names")
        names = dict(names) if isinstance(names, Mapping) else {}
        for key, value in row.items():
            # GLPI writes 0 for "no location", "no status"... in every *_id column. The
            # root entity is the one real row with id 0.
            if key.endswith("_id") and key != "entities_id" and value == 0:
                record[key] = None
                names.pop(key, None)
        # A name GLPI could not give comes back as "".
        record["_keys_names"] = {key: value for key, value in names.items() if value != ""}
        links: dict[str, str] = {}
        for type_column, id_column in family.item_links:
            target = ITEM_FAMILIES.get(str(row.get(type_column)))
            item_id = row.get(id_column)
            if target and isinstance(item_id, int) and not isinstance(item_id, bool) and item_id:
                links[target] = str(item_id)
        record["_item"] = links
        if family.with_networkports:
            record["_addresses"] = _addresses(record.pop("_networkports", None))
        return record

    async def _read_family(
        self,
        session: _Session,
        family: GlpiObjectType,
        search: Mapping[str, str],
        context: ProviderCallContext,
        *,
        size: int | None = None,
    ) -> AsyncGenerator[builtins.list[ObjectDescriptor]]:
        """Pages of descriptors: the whole family, or what changed since ``context.since``.

        A delta read is one read per ``date_mod`` prefix (see :mod:`.delta`), sharing
        one page budget and one set of ids already read. A family GLPI does not date, a
        filter of the provider's own on ``date_mod``, or a marker the clock cannot bound
        reads everything, which is always correct.
        """
        operation = context.operation
        clock = await self._clock(session, operation) if family.dated else None
        searches = [search]
        if clock is not None and context.since and "date_mod" not in search:
            prefixes = clock.prefixes_since(context.since, self.config.delta_grace_seconds)
            if prefixes is not None:
                searches = [{**search, "date_mod": f"^{prefix}"} for prefix in prefixes]
        read = _Read(remember=len(searches) > 1)
        for each in searches:
            pages = self._pages(session, family, each, operation, size=size, read=read)
            async with aclosing(pages):
                async for rows in pages:
                    yield [self._describe(family, row, clock) for row in rows]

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
        search = self._search(family, query, context.operation)
        items: builtins.list[ObjectDescriptor] = []
        async with self._session(context.operation) as session:
            # A preview reads no more than it shows.
            size = min(limit, self.config.page_size) if limit else None
            pages = self._read_family(session, family, search, context, size=size)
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
        search = self._search(family, query, context.operation)
        async with self._session(context.operation) as session:
            pages = self._read_family(session, family, search, context)
            async with aclosing(pages):
                async for page in pages:
                    yield page

    async def get_object(
        self, object_type: str, external_id: str, *, context: ProviderCallContext
    ) -> ObjectDescriptor:
        """One object, read through its family's filters when the family has any.

        GLPI's item route takes no filters, so a scoped family resolves the id through
        the filtered list instead: an object outside the provider's scope is then
        indistinguishable from one that does not exist.
        """
        if object_type not in BY_ID:
            return await super().get_object(object_type, external_id, context=context)
        family = self._family(object_type, context.operation)
        identifier = str(external_id).strip()
        # Every GLPI item is keyed by a whole number; anything else names nothing.
        if not identifier.isascii() or not identifier.isdigit():
            raise self._not_found(object_type, identifier, context.operation)
        # Leading zeros dropped as text: int() refuses very long numbers. A GLPI id is
        # an unsigned 32-bit column; the length check keeps int() to ten digits.
        number = identifier.lstrip("0") or "0"
        if len(number) > 10 or int(number) > _MAX_ID:
            raise self._not_found(object_type, identifier, context.operation)
        search = self._search(family, None, context.operation)
        # The id column takes one searchText, so a configured id rule is checked here
        # before the requested id replaces it; otherwise the rule would be lost.
        scope = search.get("id")
        if scope is not None and not _search_text_matches(scope, number):
            raise self._not_found(object_type, identifier, context.operation, scoped=True)
        async with self._session(context.operation) as session:
            if search:
                search = {**search, "id": f"^{number}$"}
                response = await session.get(
                    self._list_path(family, search, 0, 1), context.operation
                )
                rows = self._rows(response.data, context.operation, 1)
                if not rows:
                    raise self._not_found(object_type, identifier, context.operation, scoped=True)
                return self._describe(family, self._prepare(family, rows[0]))
            path = f"{family.endpoint}/{quote(number, safe='')}"
            response = await session.get(
                f"{path}?{urlencode(self._params(family))}", context.operation
            )
        record = response.data
        # The item route also serves an item in the trash, which no list shows.
        if not isinstance(record, dict) or record.get("is_deleted") not in (None, 0, False):
            raise self._not_found(object_type, identifier, context.operation)
        return self._describe(family, self._prepare(family, cast(dict[str, Any], record)))

    def _not_found(
        self, object_type: str, identifier: str, operation: str, *, scoped: bool = False
    ) -> InventoryProviderError:
        where = " within this provider's filters" if scoped else ""
        return self._http.error(
            ProviderErrorCode.NOT_FOUND,
            f"GLPI {object_type} {identifier!r} was not found{where}",
            operation,
        )

    def _describe(
        self,
        family: GlpiObjectType,
        record: Mapping[str, Any],
        clock: GlpiClock | None = None,
    ) -> ObjectDescriptor:
        """One record as a descriptor, with its link into GLPI's UI and its marker."""
        descriptor = map_record(record, family.mapping, provider_id=self.id)
        marker = clock.marker(record.get("date_mod")) if clock is not None else None
        if marker is not None:
            descriptor = replace(
                descriptor, source_version={**descriptor.source_version, "marker": marker}
            )
        if not family.form or not descriptor.external_id:
            return descriptor
        public = str(self.config.public_url or self.config.url).rstrip("/")
        link = f"{public}/front/{family.form}.form.php?{urlencode({'id': descriptor.external_id})}"
        return replace(descriptor, descriptive={**descriptor.descriptive, "provider_url": link})

    # -- connection test and discovery --------------------------------------------------

    async def _version(self, operation: str) -> str | None:
        """GLPI's release, from its configuration (``getGlpiConfig``)."""
        async with self._session(operation) as session:
            response = await session.get(f"{_API}/getGlpiConfig", operation)
        config = response.data.get("cfg_glpi") if isinstance(response.data, dict) else None
        version = config.get("version") if isinstance(config, dict) else None
        return version.strip() if isinstance(version, str) and version.strip() else None

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """Open a session and read GLPI's release: the token, the app token and the API."""
        start = monotonic()
        details: dict[str, Any] = {}
        try:
            await self._services.validate_url(str(self.config.url), operation="test_connection")
            version = await self._version(context.operation)
            ok, error = True, None
            message = (
                f"GLPI {version} connection succeeded" if version else "GLPI connection succeeded"
            )
            if version:
                details["glpi_version"] = version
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
        """The families this instance serves, and which become devices and sites.

        The catalogue is the same on every GLPI this provider supports; discovery adds
        proof that this instance answers with these credentials, its release, and the
        projection bindings built from this provider's config.
        """
        version = await self._version(context.operation)
        return DiscoveryResult(
            source_version=version,
            object_types=tuple(entry.spec for entry in OBJECT_TYPES),
            mappings={entry.id: entry.mapping for entry in OBJECT_TYPES},
            bindings=bindings_for(self.config, object_types=ALL_OBJECT_TYPE_IDS),
        )
