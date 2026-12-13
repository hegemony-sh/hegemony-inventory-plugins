# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Nautobot inventory provider."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    ObjectRelationship,
    PlatformServices,
    ProjectionBinding,
    ProviderCallContext,
    ProviderErrorCode,
    ProviderTestResult,
    ResourceRef,
    ResourceType,
    SiteRef,
    extract_path,
    map_record,
)

from ._http import HttpSettings, HttpSource
from .apps import app_families, family_from_mapping
from .bindings import bindings_for
from .catalogue import (
    ALL_OBJECT_TYPE_IDS,
    BY_ID,
    OBJECT_TYPES,
    TENANT_TYPE_ID,
    NautobotObjectType,
    custom_field_attributes,
)
from .config import APP_ID_PREFIX, NautobotProviderConfig
from .filters import LOOKUP_SUFFIX, intersect_queries

#: Seconds allowed for Nautobot to generate its OpenAPI document, at the least.
_SCHEMA_TIMEOUT = 120.0
#: Records are read with each related object nested once; see catalogue.py.
_DEPTH = "1"
#: The order every listing asks for. Nautobot keys objects by random UUIDs, so ordering
#: by id alone would scatter a record inserted mid-listing across pages; ``created`` only
#: grows, so a concurrent insert lands on the last page, and ``id`` breaks the ties that
#: objects created by one migration share. Both go in one comma-separated ``sort``:
#: Nautobot (through Django REST framework) reads only the last ``sort`` parameter.
_ORDERING = (("sort", "created,id"),)


def _query_to_expr(query: Mapping[str, Any] | None) -> str:
    """A query mapping as a querystring; a sequence repeats its key, ``None`` is dropped."""
    if not query:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, list | tuple | set):
            pairs.extend((str(key), str(item)) for item in value if item is not None)
        else:
            pairs.append((str(key), str(value)))
    return urlencode(pairs)


def _list_edges(
    family: NautobotObjectType, item: Mapping[str, Any]
) -> Iterator[ObjectRelationship]:
    """One edge per related object in each of the family's list-valued relationships."""
    for relationship in family.list_relationships:
        related = extract_path(item, relationship.source)
        if not isinstance(related, list):
            continue
        seen: set[str] = set()
        for element in related:
            raw = element.get("id") if isinstance(element, Mapping) else None
            target = raw.strip() if isinstance(raw, str) else ""
            if not target or target in seen:
                continue
            seen.add(target)
            yield ObjectRelationship(
                rel=relationship.rel,
                target_object_type=relationship.target_object_type,
                target_external_id=target,
            )


def _mapping(family: NautobotObjectType, context: ProviderCallContext) -> ObjectFieldMapping:
    """``family``'s mapping, plus the attribute paths only this instance's discovery knows.

    Custom fields are defined per Nautobot, so the catalogue cannot name them; discovery
    adds one attribute per field and the platform hands that mapping back with every
    read. Only the field map is combined, and the catalogue's own paths win where the
    two disagree: identity, edges and the endpoint stay the plugin's.
    """
    shipped = family.mapping
    discovered = context.object_mapping
    if discovered is None or discovered.object_type != family.id or not discovered.field_map:
        return shipped
    field_map = {**discovered.field_map, **shipped.field_map}
    if field_map == dict(shipped.field_map):
        return shipped
    return replace(shipped, field_map=field_map)


def _installed_apps(status: Mapping[str, Any]) -> bool:
    """Whether ``/api/status/`` lists an installed app (``plugins`` before 2.x names)."""
    return any(
        isinstance(status.get(key), Mapping) and bool(status.get(key))
        for key in ("nautobot-apps", "plugins")
    )


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


class NautobotInventoryProvider(InventoryProvider):
    provider_type = "nautobot"
    capabilities = frozenset(
        {Capability.READ, Capability.QUERY, Capability.DISCOVER, Capability.DELTA}
    )
    # Devices and sites are projected from the nautobot.device and nautobot.location
    # families, so the platform must not ask for them through query_devices/list_sites.
    supported_resources = frozenset(ALL_OBJECT_TYPE_IDS)
    config_schema = NautobotProviderConfig.model_json_schema()

    def __init__(
        self, *, provider_id: str, config: dict[str, Any], services: PlatformServices
    ) -> None:
        self.id = provider_id
        self.config = NautobotProviderConfig.model_validate(config or {})
        self._services = services
        self._http = HttpSource(
            HttpSettings(
                product="Nautobot",
                base_url=str(self.config.url),
                token_ref=self.config.token_ref,
                auth_schemes=("Token",),
                verify_tls=self.config.verify_tls,
                timeout_seconds=self.config.timeout_seconds,
                max_response_bytes=self.config.max_response_bytes,
                public_url=str(self.config.public_url) if self.config.public_url else None,
                extra_headers=(("Accept", "application/json"),),
            ),
            provider_id=provider_id,
            provider_type=self.provider_type,
            services=services,
        )

    # -- devices and sites are object families ----------------------------------------

    def configured_projection_bindings(
        self, object_types: Iterable[str]
    ) -> tuple[ProjectionBinding, ...]:
        """The bindings for these families, rebuilt from the current configuration.

        Status map, credential fields and tag prefix are ordinary provider settings and
        take effect on the next sync rather than being frozen into a discovery.
        """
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
            f"Nautobot does not serve resource type {resource_type}",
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
        """Devices and locations are families; the platform projects them from the rows.

        A loud refusal rather than an empty answer, which would let a sync succeed while
        refreshing nothing.
        """
        return self._http.error(
            ProviderErrorCode.SCHEMA_VALIDATION_FAILED,
            "This Nautobot provider reads devices and locations as object families and "
            "the platform writes them from the stored rows. Run Discover on this "
            "provider once so it can say which families those are.",
            operation,
        )

    # -- object families ------------------------------------------------------------

    def _resolve(self, object_type: str, context: ProviderCallContext) -> NautobotObjectType | None:
        """The family ``object_type`` names: from the catalogue, or an app family.

        An app family exists only in the discovery that found it, so it is rebuilt from
        the mapping the platform hands back -- and only while this provider is set to
        discover app models, so turning that off stops their reads too.
        """
        family = BY_ID.get(object_type)
        if family is not None:
            return family
        if self.config.discover_app_models:
            return family_from_mapping(object_type, context.object_mapping)
        return None

    async def list_objects(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        context: ProviderCallContext,
    ) -> builtins.list[ObjectDescriptor]:
        family = self._resolve(object_type, context)
        if family is None:
            return await super().list_objects(
                object_type, query, limit=limit, cursor=cursor, context=context
            )
        if not self._tenant_scope_allows(family):
            return []
        path = self._list_path(family, _query_to_expr(query), context)
        items = await self._http.paginated(
            path,
            context.operation,
            page_limit=self._services.limits.max_provider_pages,
            # None means a complete listing; a preview passes its own cap.
            result_limit=limit,
        )
        mapping = _mapping(family, context)
        return [self._describe(family, mapping, item) for item in items]

    async def iter_object_pages(
        self,
        object_type: str,
        query: Mapping[str, Any] | None = None,
        *,
        context: ProviderCallContext,
    ) -> AsyncIterator[builtins.list[ObjectDescriptor]]:
        family = self._resolve(object_type, context)
        if family is None:
            yield await super().list_objects(object_type, query, context=context)
            return
        if not self._tenant_scope_allows(family):
            # One complete, empty page: the platform then stales the rows an earlier,
            # wider configuration stored, instead of leaving them active.
            yield []
            return
        path = self._list_path(family, _query_to_expr(query), context)
        mapping = _mapping(family, context)
        async for items in self._http.iter_pages(
            path, context.operation, page_limit=self._services.limits.max_provider_pages
        ):
            yield [self._describe(family, mapping, item) for item in items]

    async def get_object(
        self, object_type: str, external_id: str, *, context: ProviderCallContext
    ) -> ObjectDescriptor:
        """One object, read through its family's filters when the family has any.

        Nautobot's detail route takes no filters, so a scoped family resolves the id
        through the filtered list instead: an object outside the provider's scope is
        then indistinguishable from one that does not exist.
        """
        family = self._resolve(object_type, context)
        if family is None:
            return await super().get_object(object_type, external_id, context=context)
        if not self._tenant_scope_allows(family):
            raise self._http.error(
                ProviderErrorCode.NOT_FOUND,
                f"Nautobot {object_type} is not read under this provider's tenant: the "
                "family has no tenant filter and is not in tenant_scope_exemptions",
                context.operation,
            )
        identifier = str(external_id).strip()
        if not _is_uuid(identifier):
            # Every Nautobot object is keyed by a UUID, so anything else names nothing.
            # Asking would only earn a 400 that reads like a malformed query.
            raise self._http.error(
                ProviderErrorCode.NOT_FOUND,
                f"Nautobot {object_type} {identifier!r} was not found",
                context.operation,
            )
        tenant = self.config.inventory_filter.tenant
        if family.id == TENANT_TYPE_ID and tenant and _is_uuid(tenant):
            # The scope already pins the tenant list to one id; any other tenant is
            # outside it, and the same id in another spelling is that tenant.
            if uuid.UUID(identifier) != uuid.UUID(tenant):
                raise self._http.error(
                    ProviderErrorCode.NOT_FOUND,
                    f"Nautobot {object_type} {identifier} was not found within this "
                    "provider's filters",
                    context.operation,
                )
            identifier = tenant
        scope = self._scope(family, context.operation)
        if not scope:
            controls = urlencode((("depth", _DEPTH), *family.read_params))
            payload = await self._http.request_json(
                f"{family.endpoint}{quote(identifier, safe='')}/?{controls}",
                context.operation,
            )
        else:
            matches = await self._http.paginated(
                self._list_path(family, urlencode({"id": identifier}), context),
                context.operation,
                page_limit=self._services.limits.max_provider_pages,
                result_limit=1,
            )
            if not matches:
                raise self._http.error(
                    ProviderErrorCode.NOT_FOUND,
                    f"Nautobot {object_type} {identifier} was not found within this "
                    "provider's filters",
                    context.operation,
                )
            payload = matches[0]
        return self._describe(family, _mapping(family, context), payload)

    def _tenant_filter(self, family: NautobotObjectType) -> tuple[str, str] | None:
        """The filter that holds ``family`` to the configured tenant, if it has one."""
        tenant = self.config.inventory_filter.tenant
        if not tenant:
            return None
        if family.id == TENANT_TYPE_ID:
            # The tenant itself: Nautobot's `tenant` filter takes a name or a UUID, the
            # tenant list is filtered by whichever of the two was given.
            return ("id" if _is_uuid(tenant) else "name", tenant)
        if family.tenant_filter:
            return ("tenant", tenant)
        return None

    def _tenant_scope_allows(self, family: NautobotObjectType) -> bool:
        """Whether ``family`` may be read at all under the configured tenant.

        Fails closed, as the NetBox provider does: a family Nautobot cannot filter by
        tenant would be read in full, so it is read only when the operator exempted it,
        for shared reference data or a token whose permissions draw the boundary.
        """
        scope = self.config.inventory_filter
        if not scope.tenant:
            return True
        return self._tenant_filter(family) is not None or family.id in scope.tenant_scope_exemptions

    def _scope(self, family: NautobotObjectType, operation: str) -> str:
        """The filters this provider always applies to ``family``: built in and configured."""
        query = family.base_query
        tenant_filter = self._tenant_filter(family)
        if tenant_filter is not None:
            query = self._intersect(query, urlencode([tenant_filter]), operation=operation)
        for rule in self.config.inventory_filter.queries.get(family.id, ()):
            parameter = f"{rule.field}{LOOKUP_SUFFIX[rule.lookup]}"
            query = self._intersect(
                query, urlencode({parameter: rule.value}, doseq=True), operation=operation
            )
        return query

    def _intersect(self, *queries: str, operation: str) -> str:
        try:
            return intersect_queries(*queries)
        except ValueError as exc:
            raise self._http.error(ProviderErrorCode.MALFORMED_QUERY, str(exc), operation) from exc

    def _list_path(
        self, family: NautobotObjectType, expr: str, context: ProviderCallContext
    ) -> str:
        """The first page of ``family``, scoped, sized, ordered and at the read depth."""
        query = self._intersect(
            self._scope(family, context.operation), expr, operation=context.operation
        )
        if context.since and family.delta:
            # __gte, not __gt: two objects saved in the same instant share a stamp, and
            # excluding the boundary would drop whichever the previous read missed.
            query = self._intersect(
                query,
                urlencode({"last_updated__gte": self._since_with_grace(context.since)}),
                operation=context.operation,
            )
        controls = [
            ("limit", str(self.config.page_size)),
            ("depth", _DEPTH),
            *family.read_params,
            *_ORDERING,
        ]
        tail = urlencode(controls)
        return f"{family.endpoint}?{query}&{tail}" if query else f"{family.endpoint}?{tail}"

    def _since_with_grace(self, marker: str) -> str:
        """The marker moved back by ``delta_grace_seconds``, in the marker's own spelling.

        ``last_updated`` is stamped when a save begins, not when it commits, so a long
        transaction can carry a stamp older than the marker the previous pass recorded.
        A marker this provider cannot parse is handed back unchanged rather than
        dropped, which would turn a delta into a full read without saying so.
        """
        grace = self.config.delta_grace_seconds
        if not grace:
            return marker
        try:
            stamp = datetime.fromisoformat(marker)
        except ValueError:
            return marker
        try:
            earlier = stamp - timedelta(seconds=grace)
        except OverflowError:
            earlier = datetime.min.replace(tzinfo=stamp.tzinfo)
        if stamp.tzinfo is not None and marker.endswith("Z"):
            naive = earlier.astimezone(UTC).replace(tzinfo=None)
            return naive.isoformat(timespec="microseconds") + "Z"
        return earlier.isoformat()

    def _describe(
        self, family: NautobotObjectType, mapping: ObjectFieldMapping, item: Mapping[str, Any]
    ) -> ObjectDescriptor:
        """One record as a descriptor, with its source link and delta marker."""
        descriptor = map_record(item, mapping, provider_id=self.id)
        descriptive = dict(descriptor.descriptive)
        link = self._http.provider_url([(item.get("url"), True)])
        if link:
            descriptive["provider_url"] = link
        source_version = dict(descriptor.source_version)
        marker = item.get("last_updated")
        if family.delta and isinstance(marker, str) and marker:
            source_version["marker"] = marker
        return replace(
            descriptor,
            descriptive=descriptive,
            source_version=source_version,
            relationships=(*descriptor.relationships, *_list_edges(family, item)),
        )

    # -- connection test and discovery --------------------------------------------------

    async def _status(self, operation: str) -> Mapping[str, Any]:
        return await self._http.request_json("/api/status/", operation)

    @staticmethod
    def _version(status: Mapping[str, Any]) -> str | None:
        version = status.get("nautobot-version")
        return version.strip() if isinstance(version, str) and version.strip() else None

    async def test_connection(self, *, context: ProviderCallContext) -> ProviderTestResult:
        """``/api/status/``: the cheapest authenticated read, and it names the release."""
        start = monotonic()
        details: dict[str, Any] = {}
        try:
            await self._services.validate_url(str(self.config.url), operation="test_connection")
            version = self._version(await self._status(context.operation))
            ok, error = True, None
            message = (
                f"Nautobot {version} connection succeeded"
                if version
                else "Nautobot connection succeeded"
            )
            if version:
                details["nautobot_version"] = version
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

        The catalogue is the same on every instance this provider supports; what discovery
        adds is proof that this instance answers with these credentials, its release for
        the platform's cache, and the projection bindings built from this provider's
        config. Unlike the connection test, a failure is raised: the caller asked for a
        description and there is none to give.
        """
        status = await self._status(context.operation)
        version = self._version(status)
        warnings: list[str] = []
        custom_fields = await self._custom_fields(context.operation, warnings)
        families = tuple(
            entry.with_attributes(
                custom_field_attributes(custom_fields, content_type=entry.content_type)
            )
            for entry in OBJECT_TYPES
        )
        apps: builtins.list[NautobotObjectType] | None = []
        if self.config.discover_app_models and _installed_apps(status):
            apps = await self._app_families(context.operation, warnings)
        if apps is not None:
            families += tuple(apps)
            warnings.extend(self._unserved_app_keys({entry.id for entry in apps}))
        return DiscoveryResult(
            source_version=version,
            object_types=tuple(entry.spec for entry in families),
            mappings={entry.id: entry.mapping for entry in families},
            bindings=bindings_for(self.config, object_types=ALL_OBJECT_TYPE_IDS),
            warnings=tuple(warnings),
        )

    async def _app_families(
        self, operation: str, warnings: builtins.list[str]
    ) -> builtins.list[NautobotObjectType] | None:
        """The families of installed apps, from Nautobot's OpenAPI document.

        Generating the document takes Nautobot several seconds, so the read gets a
        timeout of its own. A failure costs the app families, not the discovery: the
        built-in families do not depend on it, and the warning says what was lost. It then
        returns None, not an empty list: which app families exist is unknown.
        """
        client = self._http.client()
        client.timeout = httpx.Timeout(max(self.config.timeout_seconds, _SCHEMA_TIMEOUT))
        try:
            async with client:
                document = await self._http.request_json(
                    "/api/swagger.json", operation, client=client
                )
        except InventoryProviderError as exc:
            warnings.append(
                "App models were not discovered: Nautobot's OpenAPI document "
                f"(/api/swagger.json) could not be read: {exc.envelope.message}"
            )
            return None
        families, problems = app_families(document)
        warnings.extend(problems)
        return families

    def _unserved_app_keys(self, served: set[str]) -> builtins.list[str]:
        """Warnings for filter keys that name an app family this instance does not serve.

        Config validation accepts any key shaped like an app family's id, because those
        families exist only after discovery. A misspelled one would scope nothing: in
        ``queries`` the real family is then read unfiltered, in the exemptions it is not
        read at all. Neither can be refused at read time, so discovery, which runs when
        the object-type editor loads and before every sync, says so.
        """
        scope = self.config.inventory_filter
        named = (
            ("inventory_filter.queries", scope.queries),
            ("inventory_filter.tenant_scope_exemptions", scope.tenant_scope_exemptions),
        )
        return [
            f"{setting} names {key}, which this Nautobot does not serve; "
            + (
                "its rules apply to nothing"
                if setting.endswith("queries")
                else "it exempts nothing"
            )
            for setting, keys in named
            for key in sorted(keys)
            if key.startswith(APP_ID_PREFIX) and key not in served
        ]

    async def _custom_fields(
        self, operation: str, warnings: builtins.list[str]
    ) -> builtins.list[dict[str, Any]]:
        """Every custom field this instance defines, or none if the token may not see them.

        Viewing custom fields is a Nautobot permission of its own, and a token scoped to
        the inventory may lack it. That costs the per-field attributes, not the families:
        each object still carries all of its fields packed in ``custom_fields``, so the
        discovery goes on and says what was left out.
        """
        try:
            return await self._http.paginated(
                f"/api/extras/custom-fields/?{urlencode({'limit': self.config.page_size})}",
                operation,
                page_limit=self._services.limits.max_provider_pages,
                # No cap: a field dropped here is an attribute the families never offer.
                result_limit=None,
            )
        except InventoryProviderError as exc:
            if exc.envelope.code != ProviderErrorCode.AUTH_FAILED:
                raise
            warnings.append(
                "Custom fields were not read: this token may not view "
                "/api/extras/custom-fields/, so each object keeps its custom fields only "
                "in the custom_fields attribute"
            )
            return []
