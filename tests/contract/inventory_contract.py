# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""What the Hegemony platform does with an inventory provider, replayed against one.

Every provider's contract module subclasses :class:`InventoryProviderContract`, so
every provider runs the same flows. The helpers below make the calls the platform
makes, in the same order and with the same checks (``apps/api/services/inventory/``
in the platform repository):

- ``sync.py``: discovery first when the provider discovers, then ``list_sites`` and
  ``query_devices("")``, then every object family through ``iter_object_pages``,
  refusing a descriptor for another provider, an empty external id, or one external
  id twice in a family. Once an instance is discovered, its families are the ones
  discovery found.
- ``projection.py``: a provider whose discovery binds families onto devices and sites
  (NetBox does) is not asked for them directly; they are read as families and
  projected from the rows, and the contract compares the projected devices and sites.
- ``discovery.py``: ``discover`` with ``operation="discover"``; the result must be
  usable as stored.
- ``routers/inventory.py``: ``test_connection``, which reports failure in its result
  rather than raising.

The platform builds a fresh provider for every operation, so the contract does too.

A subclass provides these fixtures:

- ``make_provider``: a callable returning a new provider instance over the seeded data
- ``expected``: an :class:`ExpectedInventory` describing that data
- ``broken_provider`` (optional): a provider whose source refuses it (a wrong token,
  a missing path), for the failure flows; return ``None`` to skip them
- ``secret_values`` (optional): strings that must never appear in anything the
  provider returns, such as the token it authenticates with
- ``device_object_type`` (optional): the family the broken provider's devices are read
  from, for a provider whose device family is not named ``device`` (Nautobot's ids
  carry a ``nautobot.`` prefix)
- ``delta_exact`` (optional): ``True`` when ``make_provider`` reads deltas with no
  grace window, so a delta read must also leave out records older than ``since``

Tests that only make sense for one provider stay in that provider's module.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from hegemony_inventory_sdk import (
    Capability,
    DeviceDescriptor,
    DiscoveryResult,
    InventoryProvider,
    InventoryProviderError,
    ObjectDescriptor,
    ProjectionBinding,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
    SiteRef,
    apply_transforms,
    validate_object_type_id,
)

# --- What the seeded source holds ----------------------------------------------------


@dataclass(frozen=True)
class ExpectedDevice:
    name: str
    mgmt_host: str
    site_external_id: str | None = None


@dataclass(frozen=True)
class ExpectedSite:
    name: str
    parent_external_id: str | None = None


@dataclass(frozen=True)
class ExpectedInventory:
    """The data a subclass seeded, keyed by the external id the provider reports."""

    devices: Mapping[str, ExpectedDevice]
    sites: Mapping[str, ExpectedSite]
    #: Object families beyond devices and sites, by object type: the external ids the
    #: family must hold. A family not listed here is still read and checked, but its
    #: contents are not compared.
    objects: Mapping[str, frozenset[str]] = field(default_factory=dict)


# --- The platform's calls, step by step ----------------------------------------------


def context(provider: InventoryProvider, operation: str, **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id=provider.id, operation=operation, **extra)


def _object_types(values: Iterable[Any]) -> set[str]:
    return {v.value if isinstance(v, ResourceType) else str(v) for v in values}


async def platform_discover(provider: InventoryProvider, *, cached: bool) -> DiscoveryResult:
    """``discovery.py``: ask, then refuse an answer the platform could not store."""
    result = await provider.discover(
        context=context(provider, "discover_cached" if cached else "discover")
    )
    assert isinstance(result, DiscoveryResult)
    declared = {spec.id for spec in result.object_types}
    assert len(declared) == len(result.object_types), "an object type is declared twice"
    for type_id in declared:
        validate_object_type_id(type_id)
    for type_id in result.mappings:
        assert type_id in declared, f"mapping for undeclared object type {type_id}"
    for binding in result.bindings:
        assert binding.object_type in declared, binding
    return result


@dataclass
class SyncResult:
    sites: list[SiteRef]
    devices: list[DeviceDescriptor]
    objects: dict[str, list[ObjectDescriptor]]
    discovery: DiscoveryResult | None
    bindings: tuple[ProjectionBinding, ...] = ()


def family_context(
    provider: InventoryProvider,
    operation: str,
    object_type: str,
    discovery: DiscoveryResult | None,
    *,
    since: str | None = None,
) -> ProviderCallContext:
    """A call context carrying the family's stored discovery, as the platform passes it."""
    mapping = discovery.mappings.get(object_type) if discovery else None
    query_schema: Mapping[str, Any] = {}
    if discovery:
        for spec in discovery.object_types:
            if spec.id == object_type:
                query_schema = spec.query_schema
    return context(
        provider,
        operation,
        object_mapping=mapping,
        object_query_schema=query_schema,
        since=since,
    )


async def read_family(
    provider: InventoryProvider,
    object_type: str,
    *,
    discovery: DiscoveryResult | None = None,
    since: str | None = None,
) -> list[ObjectDescriptor]:
    """``sync.py``'s family loop: stream the pages and check them as the platform does."""
    ctx = family_context(
        provider, f"auto_sync_objects:{object_type}", object_type, discovery, since=since
    )
    seen: set[str] = set()
    objects: list[ObjectDescriptor] = []
    async for page in provider.iter_object_pages(object_type, context=ctx):
        for obj in page:
            assert isinstance(obj, ObjectDescriptor)
            assert obj.provider_id == provider.id, "descriptor for a different provider_id"
            external_id = (obj.external_id or "").strip()
            assert external_id, "provider object missing stable external_id"
            assert external_id not in seen, f"duplicate external id {external_id}"
            assert obj.object_type == object_type, (obj.object_type, object_type)
            seen.add(external_id)
        objects.extend(page)
    return objects


def _read(attributes: Mapping[str, Any], path: str | None) -> Any:
    if not path:
        return None
    current: Any = attributes
    for segment in path.split("."):
        if not isinstance(current, Mapping):
            return None
        current = current.get(segment)
    return current


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _field(binding: ProjectionBinding, attributes: Mapping[str, Any], name: str) -> str | None:
    value = _read(attributes, getattr(binding, name, None))
    chain = binding.transforms.get(name)
    return _text(apply_transforms(value, chain) if chain else value)


def _edge(obj: ObjectDescriptor, rel: str | None) -> tuple[str | None, str | None]:
    if not rel:
        return None, None
    for edge in obj.relationships:
        if edge.rel == rel:
            return edge.target_object_type, edge.target_external_id
    return None, None


def project(
    provider_id: str,
    bindings: Iterable[ProjectionBinding],
    objects: Mapping[str, list[ObjectDescriptor]],
) -> tuple[list[SiteRef], list[DeviceDescriptor]]:
    """Stored object rows onto sites and devices, as ``projection.py`` does.

    Only the columns the contract compares: identity, name, parent, management host
    and site. The platform's projection is the authority; this follows its rules for
    those columns (prefixes from the bound family, transforms, hostname fallbacks, a
    device without a management address is skipped).
    """
    bindings = list(bindings)
    prefix_by_family = {b.object_type: b.external_id_prefix for b in bindings}
    sites: list[SiteRef] = []
    devices: list[DeviceDescriptor] = []
    for binding in bindings:
        for obj in objects.get(binding.object_type, []):
            attributes = obj.attributes or {}
            if binding.target == "site":
                family, parent = _edge(obj, binding.parent_edge)
                parent_prefix = prefix_by_family.get(family or "", binding.external_id_prefix)
                sites.append(
                    SiteRef(
                        provider_id=provider_id,
                        external_id=f"{binding.external_id_prefix}{obj.external_id}",
                        name=_field(binding, attributes, "name") or obj.name,
                        parent_external_id=f"{parent_prefix}{parent}" if parent else None,
                    )
                )
                continue
            mgmt_host = _field(binding, attributes, "hostname")
            if mgmt_host is None:
                chain = binding.transforms.get("hostname")
                for path in binding.hostname_fallbacks:
                    value = _read(attributes, path)
                    mgmt_host = _text(apply_transforms(value, chain) if chain else value)
                    if mgmt_host is not None:
                        break
            if mgmt_host is None:
                continue
            site_family, site_id = _edge(obj, binding.site_edge)
            site_prefix = prefix_by_family.get(site_family or "", "")
            devices.append(
                DeviceDescriptor(
                    provider_id=provider_id,
                    external_id=obj.external_id,
                    name=_field(binding, attributes, "name") or obj.name,
                    mgmt_host=mgmt_host,
                    site=(
                        SiteRef(
                            provider_id=provider_id,
                            external_id=f"{site_prefix}{site_id}",
                            name=site_id,
                        )
                        if site_id is not None
                        else None
                    ),
                )
            )
    return sites, devices


async def projection_bindings(provider: InventoryProvider) -> tuple[ProjectionBinding, ...]:
    """The bindings a sync of this provider would use: discovered, then refreshed."""
    if Capability.DISCOVER not in provider.capabilities:
        return ()
    discovery = await platform_discover(provider, cached=False)
    bindings = tuple(discovery.bindings)
    refreshed = provider.configured_projection_bindings(list(discovery.mappings))
    if bindings and refreshed is not None:
        bindings = tuple(refreshed)
    return bindings


async def platform_sync(make_provider: Callable[[], InventoryProvider]) -> SyncResult:
    """One scheduled sync, as ``sync.py`` runs it, on providers built fresh as it builds them.

    Discovery first (stored, in the platform). A provider whose discovery binds families
    onto devices or sites is not asked for them through ``list_sites`` and
    ``query_devices``: they are read as families and projected from the rows.
    """
    provider = make_provider()
    discovery = None
    bindings: tuple[ProjectionBinding, ...] = ()
    if Capability.DISCOVER in provider.capabilities:
        discovery = await platform_discover(provider, cached=True)
        bindings = tuple(discovery.bindings)
        refreshed = provider.configured_projection_bindings(list(discovery.mappings))
        if bindings and refreshed is not None:
            bindings = tuple(refreshed)
    projects_devices = any(b.target == "device" for b in bindings)
    projects_sites = any(b.target == "site" for b in bindings)
    supported = _object_types(provider.supported_resources)
    sites: list[SiteRef] = []
    devices: list[DeviceDescriptor] = []
    if not projects_sites and ResourceType.SITE.value in supported:
        sites = await provider.list_sites(context=context(provider, "auto_sync_sites"))
    if not projects_devices and ResourceType.DEVICE.value in supported:
        devices = await provider.query_devices("", context=context(provider, "auto_sync_devices"))
    # discovery.py's effective_object_types: once an instance has been discovered, its
    # families are what discovery found, not everything the plugin's catalogue knows.
    families = set(supported)
    if discovery is not None:
        families = {spec.id for spec in discovery.object_types} | (
            supported & {ResourceType.DEVICE.value, ResourceType.SITE.value}
        )
    families |= {b.object_type for b in bindings}
    # A provider that answers for devices and sites itself has had them read already;
    # a family named "device" or "site" is read here only when a binding projects it.
    families -= {ResourceType.DEVICE.value, ResourceType.SITE.value} - {
        b.object_type for b in bindings
    }
    objects = {
        object_type: await read_family(provider, object_type, discovery=discovery)
        for object_type in sorted(families)
    }
    projected_sites, projected_devices = project(provider.id, bindings, objects)
    return SyncResult(
        sites=[*sites, *projected_sites],
        devices=[*devices, *projected_devices],
        objects=objects,
        discovery=discovery,
        bindings=bindings,
    )


def _walk_strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _walk_strings(item)
    elif isinstance(value, list | tuple | set | frozenset):
        for item in value:
            yield from _walk_strings(item)
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for f in dataclasses.fields(value):
            yield from _walk_strings(getattr(value, f.name))
    elif value is not None:
        yield str(value)


# --- The contract --------------------------------------------------------------------


class InventoryProviderContract:
    """The flows every inventory provider must pass. Subclass it; see the module doc."""

    @pytest.fixture
    def broken_provider(self) -> InventoryProvider | None:
        return None

    @pytest.fixture
    def secret_values(self) -> tuple[str, ...]:
        return ()

    @pytest.fixture
    def device_object_type(self) -> str:
        return ResourceType.DEVICE.value

    @pytest.fixture
    def delta_exact(self) -> bool:
        # A grace window re-reads records just before ``since`` on purpose, so by default
        # only the boundary and the upper bound are checked.
        return False

    # -- Connection test --

    async def test_connection_succeeds(self, make_provider):
        provider = make_provider()
        result = await provider.test_connection(context=context(provider, "test_connection"))
        assert result.ok, result
        assert result.provider_id == provider.id
        assert result.provider_type == provider.provider_type
        assert result.error is None

    async def test_connection_failure_is_reported_not_raised(self, broken_provider, secret_values):
        if broken_provider is None:
            pytest.skip("this provider declares no broken configuration")
        result = await broken_provider.test_connection(
            context=context(broken_provider, "test_connection")
        )
        assert not result.ok
        assert result.error is not None
        assert result.error["code"] in {code.value for code in ProviderErrorCode}
        assert result.message
        self._assert_no_secret(result, secret_values)

    async def test_read_failure_is_a_provider_error(
        self, broken_provider, secret_values, device_object_type
    ):
        if broken_provider is None:
            pytest.skip("this provider declares no broken configuration")
        # list_objects reaches the source for every provider: the SDK adapts it onto
        # query_devices for one that answers for devices itself, and a projecting one
        # (NetBox) serves the family directly, where query_devices would refuse
        # without a request and the wrong credential would never be tried.
        operation = f"auto_sync_objects:{device_object_type}"
        with pytest.raises(InventoryProviderError) as raised:
            await broken_provider.list_objects(
                device_object_type, limit=1, context=context(broken_provider, operation)
            )
        envelope = raised.value.envelope
        # not_supported() is MALFORMED_QUERY: a refusal made without asking the source.
        assert envelope.code != ProviderErrorCode.MALFORMED_QUERY, envelope.message
        assert envelope.provider_id == broken_provider.id
        assert envelope.provider_type == broken_provider.provider_type
        assert envelope.operation == operation
        self._assert_no_secret(envelope.to_dict(), secret_values)
        self._assert_no_secret(str(raised.value), secret_values)

    # -- Sync --

    async def test_sync_reads_the_seeded_devices_and_sites(self, make_provider, expected):
        synced = await platform_sync(make_provider)

        sites = {site.external_id: site for site in synced.sites}
        assert len(sites) == len(synced.sites), "a site is listed twice"
        assert set(sites) == set(expected.sites)
        for external_id, want in expected.sites.items():
            assert sites[external_id].name == want.name
            assert sites[external_id].parent_external_id == want.parent_external_id

        devices = {device.external_id: device for device in synced.devices}
        assert len(devices) == len(synced.devices), "a device is listed twice"
        assert set(devices) == set(expected.devices)
        for external_id, want in expected.devices.items():
            device = devices[external_id]
            assert device.name == want.name
            assert device.mgmt_host == want.mgmt_host
            assert (device.site.external_id if device.site else None) == want.site_external_id

    async def test_sync_descriptors_are_well_formed(self, make_provider):
        synced = await platform_sync(make_provider)
        provider = make_provider()
        site_ids = {site.external_id for site in synced.sites}
        for site in synced.sites:
            assert site.provider_id == provider.id
            assert site.external_id.strip()
            assert site.name.strip()
            if site.parent_external_id is not None:
                assert site.parent_external_id in site_ids, site
        for device in synced.devices:
            assert device.provider_id == provider.id
            assert (device.external_id or "").strip()
            assert device.name.strip()
            assert device.mgmt_host.strip()
            if device.mgmt_port is not None:
                assert 0 < device.mgmt_port < 65536
            if device.site is not None:
                assert device.site.provider_id == provider.id
                assert device.site.external_id in site_ids, device.site

    async def test_sync_reads_the_seeded_object_families(self, make_provider, expected):
        synced = await platform_sync(make_provider)
        for object_type, external_ids in expected.objects.items():
            assert object_type in synced.objects, f"family {object_type} was not read"
            got = {obj.external_id for obj in synced.objects[object_type]}
            assert got == set(external_ids), object_type

    async def test_a_second_sync_reports_the_same_identities(self, make_provider):
        """External ids are the platform's join key: they must not drift between reads."""
        first = await platform_sync(make_provider)
        second = await platform_sync(make_provider)
        assert sorted(s.external_id for s in first.sites) == sorted(
            s.external_id for s in second.sites
        )
        assert sorted(d.external_id or "" for d in first.devices) == sorted(
            d.external_id or "" for d in second.devices
        )
        assert set(first.objects) == set(second.objects)
        for object_type, objects in first.objects.items():
            assert sorted(o.external_id or "" for o in objects) == sorted(
                o.external_id or "" for o in second.objects[object_type]
            ), object_type

    async def test_nothing_returned_carries_a_secret(self, make_provider, secret_values):
        synced = await platform_sync(make_provider)
        provider = make_provider()
        tested = await provider.test_connection(context=context(provider, "test_connection"))
        for value in (synced.sites, synced.devices, synced.objects, synced.discovery, tested):
            self._assert_no_secret(value, secret_values)

    # -- Single reads --

    async def test_get_matches_the_listing(self, make_provider, expected):
        bindings = await projection_bindings(make_provider())
        if bindings:
            await self._get_projected(make_provider, expected, bindings)
            return
        provider = make_provider()
        for external_id, want in expected.devices.items():
            device = await provider.get(
                ResourceType.DEVICE, external_id, context=context(provider, "get_device")
            )
            assert isinstance(device, DeviceDescriptor)
            assert device.external_id == external_id
            assert device.name == want.name
            assert device.mgmt_host == want.mgmt_host
        for external_id, want in expected.sites.items():
            site = await provider.get(
                ResourceType.SITE, external_id, context=context(provider, "get_site")
            )
            assert isinstance(site, SiteRef)
            assert site.external_id == external_id
            assert site.name == want.name

    async def _get_projected(self, make_provider, expected, bindings) -> None:
        """A projecting provider is read one object at a time through its bound families."""
        device_binding = next(b for b in bindings if b.target == "device")
        site_bindings = [b for b in bindings if b.target == "site"]
        provider = make_provider()
        discovery = (
            await platform_discover(provider, cached=True)
            if Capability.DISCOVER in provider.capabilities
            else None
        )
        for external_id, want in expected.devices.items():
            obj = await provider.get_object(
                device_binding.object_type,
                external_id,
                context=family_context(
                    provider, "get_object", device_binding.object_type, discovery
                ),
            )
            _, [device] = project(provider.id, [device_binding], {obj.object_type: [obj]})
            assert device.name == want.name
            assert device.mgmt_host == want.mgmt_host
        for external_id, want in expected.sites.items():
            binding = max(
                (b for b in site_bindings if external_id.startswith(b.external_id_prefix)),
                key=lambda b: len(b.external_id_prefix),
            )
            obj = await provider.get_object(
                binding.object_type,
                external_id.removeprefix(binding.external_id_prefix),
                context=family_context(provider, "get_object", binding.object_type, discovery),
            )
            [site], _ = project(provider.id, [binding], {obj.object_type: [obj]})
            assert site.external_id == external_id
            assert site.name == want.name

    @pytest.mark.parametrize("resource_type", [ResourceType.DEVICE, ResourceType.SITE])
    async def test_get_unknown_is_not_found(self, make_provider, resource_type):
        bindings = await projection_bindings(make_provider())
        provider = make_provider()
        with pytest.raises(InventoryProviderError) as raised:
            bound = [b.object_type for b in bindings if b.target == resource_type.value]
            if bound:
                await provider.get_object(
                    bound[0], "987654321", context=context(provider, "get_unknown")
                )
            else:
                await provider.get(
                    resource_type, "987654321", context=context(provider, "get_unknown")
                )
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND

    async def test_get_object_matches_the_family_listing(self, make_provider, expected):
        """``get_object`` returns what the family listing holds for that id, not a stub."""
        synced = await platform_sync(make_provider)
        for object_type, external_ids in expected.objects.items():
            listed = {o.external_id: o for o in synced.objects[object_type]}
            provider = make_provider()
            for external_id in sorted(external_ids):
                obj = await provider.get_object(
                    object_type,
                    external_id,
                    context=family_context(provider, "get_object", object_type, synced.discovery),
                )
                assert obj.object_type == object_type
                assert obj.external_id == external_id
                assert obj.provider_id == provider.id
                want = listed[external_id]
                where = f"{object_type}/{external_id}"
                assert obj.name == want.name, where
                assert obj.attributes == want.attributes, where
                assert sorted(map(repr, obj.relationships)) == sorted(
                    map(repr, want.relationships)
                ), where

    async def test_resource_refs_match_the_listing(self, make_provider, expected):
        if await projection_bindings(make_provider()):
            pytest.skip("devices and sites are projected from object families")
        provider = make_provider()
        devices = await provider.list(ResourceType.DEVICE, context=context(provider, "list"))
        sites = await provider.list(ResourceType.SITE, context=context(provider, "list"))
        assert {ref.external_id for ref in devices} == set(expected.devices)
        assert {ref.external_id for ref in sites} == set(expected.sites)
        for ref in [*devices, *sites]:
            assert ref.provider_id == provider.id
            assert ref.display_name.strip()

    async def test_limit_is_honoured(self, make_provider, expected):
        bindings = await projection_bindings(make_provider())
        provider = make_provider()
        if bindings:
            for binding in bindings:
                objects = await provider.list_objects(
                    binding.object_type, limit=1, context=context(provider, "preview")
                )
                assert len(objects) <= 1, binding.object_type
            return
        devices = await provider.query_devices("", limit=1, context=context(provider, "preview"))
        sites = await provider.list_sites(limit=1, context=context(provider, "preview"))
        assert len(devices) == min(1, len(expected.devices))
        assert len(sites) == min(1, len(expected.sites))

    # -- Discovery --

    async def test_discovery_is_storable(self, make_provider):
        provider = make_provider()
        if Capability.DISCOVER not in provider.capabilities:
            with pytest.raises(InventoryProviderError):
                await provider.discover(context=context(provider, "discover"))
            return
        first = await platform_discover(provider, cached=False)
        second = await platform_discover(make_provider(), cached=False)
        assert sorted(spec.id for spec in first.object_types) == sorted(
            spec.id for spec in second.object_types
        ), "discovering the same instance twice must describe it the same way"

    # -- Delta reads --

    async def test_delta_read_returns_records_at_or_after_the_marker(
        self, make_provider, delta_exact
    ):
        """A DELTA provider stamps markers, and honours ``since`` at the boundary.

        With ``delta_exact`` it must also leave out what is older: a provider that ignores
        ``since`` and returns the whole family fails here, not only in a large test.
        """
        provider = make_provider()
        if Capability.DELTA not in provider.capabilities:
            pytest.skip("provider does not declare DELTA")
        synced = await platform_sync(make_provider)
        families = dict(synced.objects)
        # Devices and sites a provider answers for itself are families too (the SDK adapts
        # them through list_objects); a provider stamping only those is still checked.
        supported = _object_types(provider.supported_resources)
        for object_type in (ResourceType.DEVICE.value, ResourceType.SITE.value):
            if object_type in supported and object_type not in families:
                families[object_type] = await read_family(make_provider(), object_type)
        checked = 0
        for object_type, objects in families.items():
            # The SDK lets a descriptor go without a marker; the boundary is checked on
            # the ones that carry one.
            marked = {
                o.external_id: str(o.source_version["marker"])
                for o in objects
                if "marker" in (o.source_version or {})
            }
            if not marked:
                continue
            newest = max(marked.values())
            at_newest = {eid for eid, marker in marked.items() if marker == newest}
            delta = await read_family(
                make_provider(), object_type, discovery=synced.discovery, since=newest
            )
            got = {o.external_id for o in delta}
            assert at_newest <= got, f"{object_type}: a record at the marker was skipped"
            assert got <= {o.external_id for o in objects}, object_type
            if delta_exact:
                older = {eid for eid, marker in marked.items() if marker < newest}
                assert not got & older, f"{object_type}: records before the marker came back"
            checked += 1
        assert checked, "a DELTA provider stamped no descriptor with a marker"

    # -- Helpers --

    @staticmethod
    def _assert_no_secret(value: Any, secret_values: Iterable[str]) -> None:
        secrets = [s for s in secret_values if s]
        if not secrets:
            return
        for text in _walk_strings(value):
            for secret in secrets:
                assert secret not in text, "a secret value reached the provider's output"
