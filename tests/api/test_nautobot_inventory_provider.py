# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Nautobot inventory provider: requests, mapping, bindings and config.

The HTTP hardening (caps, retries, origin pinning) is tested once for every provider
in ``test_http_sources.py``; this module covers what is Nautobot's own.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from hegemony_inventory_nautobot import _http, build_nautobot_provider
from hegemony_inventory_nautobot.catalogue import (
    ALL_OBJECT_TYPE_IDS,
    BY_ID,
    ID_PREFIX,
    object_type_specs,
)
from hegemony_inventory_nautobot.config import NautobotProviderConfig
from hegemony_inventory_nautobot.filters import intersect_queries
from hegemony_inventory_nautobot.provider import NautobotInventoryProvider
from hegemony_inventory_sdk import (
    Capability,
    InventoryProviderError,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
    validate_object_type_id,
)
from tests.inventory_fakes import FakePlatformServices

URL = "https://nautobot.example"
TOKEN_REF = "{{ secret('vault://inventory/nautobot/token') }}"
DEVICE_ID = "0b6e3c1e-62a5-4a0e-9b7c-3c0d1d6e2f10"
LOCATION_ID = "5f0f2a3e-1b0c-4c8e-8a51-0d4c3a7e9b21"


def _provider(config: dict[str, Any] | None = None) -> NautobotInventoryProvider:
    return NautobotInventoryProvider(
        provider_id="nautobot:primary",
        config={"url": URL, "token_ref": TOKEN_REF, **(config or {})},
        services=FakePlatformServices(
            token="nautobot-token", provider_id="nautobot:primary", provider_type="nautobot"
        ),
    )


def _ctx(operation: str = "op", **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id="nautobot:primary", operation=operation, **extra)


def _device(**overrides: Any) -> dict[str, Any]:
    record = {
        "id": DEVICE_ID,
        "url": f"{URL}/api/dcim/devices/{DEVICE_ID}/",
        "display": "edge-1",
        "name": "edge-1",
        "serial": "S1",
        "status": {"id": "s", "name": "Active"},
        "role": {"id": "r", "name": "Edge"},
        "platform": {"id": "p", "name": "IOS XE", "network_driver": "cisco_xe"},
        "device_type": {"id": "t", "model": "Router 1000", "display": "Example Router 1000"},
        "location": {"id": LOCATION_ID, "name": "Amsterdam DC"},
        "tenant": None,
        "primary_ip4": {"id": "i", "address": "10.0.0.1/32"},
        "primary_ip6": None,
        "tags": [{"id": "g", "name": "managed"}],
        "custom_fields": {},
        "last_updated": "2026-12-01T10:00:00.000000Z",
    }
    record.update(overrides)
    return record


class Recorder:
    """A mock Nautobot: records each request and answers from ``routes``."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.routes = routes or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for prefix, answer in self.routes.items():
            if request.url.path == prefix:
                return answer(request) if callable(answer) else httpx.Response(200, json=answer)
        return httpx.Response(404, json={"detail": "Not found."})

    def query(self, index: int = -1) -> dict[str, list[str]]:
        return parse_qs(urlsplit(str(self.requests[index].url)).query)


@pytest.fixture
def nautobot(monkeypatch) -> Recorder:
    recorder = Recorder()
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(recorder), **kwargs)

    monkeypatch.setattr(_http.httpx, "AsyncClient", factory)
    return recorder


# -- catalogue ------------------------------------------------------------------------


def test_every_object_type_is_prefixed_and_valid():
    assert ALL_OBJECT_TYPE_IDS
    for type_id in ALL_OBJECT_TYPE_IDS:
        assert type_id.startswith(ID_PREFIX)
        validate_object_type_id(type_id)
    specs = object_type_specs()
    assert sorted(spec.id for spec in specs) == sorted(ALL_OBJECT_TYPE_IDS)


def test_relationships_point_at_catalogued_families():
    for family in BY_ID.values():
        for relationship in family.mapping.relationships:
            assert relationship.target_object_type in BY_ID, (family.id, relationship)


def test_devices_and_sites_are_not_served_directly():
    provider = _provider()
    supported = {
        str(r.value if isinstance(r, ResourceType) else r) for r in provider.supported_resources
    }
    assert ResourceType.DEVICE.value not in supported
    assert ResourceType.SITE.value not in supported
    assert {Capability.READ, Capability.DISCOVER, Capability.DELTA} <= set(provider.capabilities)


# -- config ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"url": URL, "token_ref": "plain-token"},
        {"url": URL, "token_ref": TOKEN_REF, "field_map": {"unknown": "x"}},
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "inventory_filter": {
                "queries": {"nautobot.device": [{"field": "a&b", "lookup": "exact", "value": "1"}]}
            },
        },
    ],
)
def test_bad_config_is_refused(config):
    with pytest.raises(ValidationError):
        NautobotProviderConfig.model_validate(config)


@pytest.mark.parametrize("key", ["device", "nautobot.devices", "netbox.device"])
def test_a_filter_key_naming_no_family_is_refused(key):
    """Otherwise the rules would be ignored and the read would widen to everything."""
    with pytest.raises(ValidationError, match="nautobot.device"):
        NautobotProviderConfig.model_validate(
            {
                "url": URL,
                "token_ref": TOKEN_REF,
                "inventory_filter": {"queries": {key: [{"field": "tags", "value": "x"}]}},
            }
        )


def test_status_map_keys_are_lower_cased():
    config = NautobotProviderConfig.model_validate(
        {"url": URL, "token_ref": TOKEN_REF, "status_map": {"Active": "active"}}
    )
    assert config.status_map == {"active": "active"}


# -- reads ----------------------------------------------------------------------------


async def test_list_reads_at_depth_one_in_a_stable_order(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [_device()], "next": None}
    provider = _provider({"page_size": 50})
    [obj] = await provider.list_objects("nautobot.device", context=_ctx())
    query = nautobot.query()
    assert query["depth"] == ["1"]
    assert query["limit"] == ["50"]
    assert query["sort"] == ["created,id"]
    assert nautobot.requests[0].headers["Authorization"] == "Token nautobot-token"
    assert obj.object_type == "nautobot.device"
    assert obj.external_id == DEVICE_ID
    assert obj.attributes["status"] == "Active"
    assert obj.attributes["platform"] == "cisco_xe"
    assert obj.attributes["primary_ip4"] == "10.0.0.1/32"
    assert obj.descriptive["provider_url"] == f"{URL}/dcim/devices/{DEVICE_ID}/"
    assert obj.source_version["marker"] == "2026-12-01T10:00:00.000000Z"
    edges = {edge.rel: edge for edge in obj.relationships}
    assert edges["location"].target_object_type == "nautobot.location"
    assert edges["location"].target_external_id == LOCATION_ID


async def test_a_link_off_the_origin_is_dropped(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {
        "results": [_device(url="https://evil.example/api/dcim/devices/x/")],
        "next": None,
    }
    [obj] = await _provider().list_objects("nautobot.device", context=_ctx())
    assert "provider_url" not in obj.descriptive


async def test_configured_filters_reach_nautobot(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [], "next": None}
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {
                    "nautobot.device": [
                        {"field": "name", "lookup": "starts_with", "value": "edge-"},
                        {"field": "tags", "lookup": "exact", "value": ["a", "b"]},
                        {"field": "status", "lookup": "not", "value": "Planned"},
                    ]
                }
            }
        }
    )
    await provider.list_objects("nautobot.device", context=_ctx())
    query = nautobot.query()
    assert query["name__isw"] == ["edge-"]
    assert query["tags"] == ["a", "b"]
    assert query["status__n"] == ["Planned"]


@pytest.mark.parametrize(
    ("grace", "since", "expected"),
    [
        (0, "2026-12-01T10:00:00.000000Z", "2026-12-01T10:00:00.000000Z"),
        (300, "2026-12-01T10:00:00.000000Z", "2026-12-01T09:55:00.000000Z"),
        (300, "not-a-date", "not-a-date"),
    ],
)
async def test_delta_reads_ask_for_records_at_or_after_the_marker(nautobot, grace, since, expected):
    nautobot.routes["/api/dcim/devices/"] = {"results": [], "next": None}
    provider = _provider({"delta_grace_seconds": grace})
    async for _ in provider.iter_object_pages("nautobot.device", context=_ctx(since=since)):
        pass
    assert nautobot.query()["last_updated__gte"] == [expected]


async def test_get_object_reads_the_detail_route(nautobot):
    nautobot.routes[f"/api/dcim/devices/{DEVICE_ID}/"] = _device()
    obj = await _provider().get_object("nautobot.device", DEVICE_ID, context=_ctx())
    assert obj.external_id == DEVICE_ID
    assert nautobot.query()["depth"] == ["1"]


async def test_get_object_in_a_scoped_family_goes_through_the_filters(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [], "next": None}
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {
                    "nautobot.device": [{"field": "role", "lookup": "exact", "value": "edge"}]
                }
            }
        }
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get_object("nautobot.device", DEVICE_ID, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    query = nautobot.query()
    assert query["id"] == [DEVICE_ID]
    assert query["role"] == ["edge"]


@pytest.mark.parametrize("external_id", ["987654321", "", "../status", "x" * 40])
async def test_an_id_that_is_not_a_uuid_is_not_found_without_asking(nautobot, external_id):
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object("nautobot.device", external_id, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert nautobot.requests == []


@pytest.mark.parametrize("call", ["query_devices", "list_sites", "list", "get"])
async def test_devices_and_sites_must_be_read_as_families(nautobot, call):
    provider = _provider()
    with pytest.raises(InventoryProviderError) as raised:
        if call == "query_devices":
            await provider.query_devices("", context=_ctx())
        elif call == "list_sites":
            await provider.list_sites(context=_ctx())
        elif call == "list":
            await provider.list(ResourceType.DEVICE, context=_ctx())
        else:
            await provider.get(ResourceType.SITE, LOCATION_ID, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert "Discover" in raised.value.envelope.message
    assert nautobot.requests == []


async def test_an_unknown_family_is_refused(nautobot):
    with pytest.raises(InventoryProviderError):
        await _provider().list_objects("nautobot.nothing", context=_ctx())
    assert nautobot.requests == []


# -- connection test and discovery ----------------------------------------------------


async def test_connection_reports_the_release(nautobot):
    nautobot.routes["/api/status/"] = {"nautobot-version": "3.3.0"}
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert result.ok
    assert result.safe_details == {"nautobot_version": "3.3.0"}
    assert result.message == "Nautobot 3.3.0 connection succeeded"


async def test_connection_failure_is_reported(nautobot):
    nautobot.routes["/api/status/"] = lambda request: httpx.Response(
        403, json={"detail": "Invalid token"}
    )
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert not result.ok
    assert result.error is not None
    assert result.error["code"] == ProviderErrorCode.AUTH_FAILED.value


async def test_discovery_binds_devices_and_locations(nautobot):
    nautobot.routes["/api/status/"] = {"nautobot-version": "2.4.20"}
    nautobot.routes["/api/extras/custom-fields/"] = {"results": [], "next": None}
    provider = _provider({"status_map": {"planned": "disabled"}, "tag_key_prefix": "nb:"})
    discovery = await provider.discover(context=_ctx("discover"))
    assert discovery.source_version == "2.4.20"
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    bindings = {binding.target: binding for binding in discovery.bindings}
    device, site = bindings["device"], bindings["site"]
    assert device.object_type == "nautobot.device"
    assert site.object_type == "nautobot.location"
    assert device.site_edge == "location"
    assert site.parent_edge == "parent"
    assert device.maintenance_state_map["planned"] == "disabled"
    assert device.tag_prefix == "nb:"
    assert list(device.transforms["maintenance_state"]) == ["lower"]
    # Refreshed from the current config, without a new discovery.
    refreshed = provider.configured_projection_bindings(["nautobot.device"])
    assert [b.object_type for b in refreshed] == ["nautobot.device"]


def test_the_builder_makes_a_provider():
    """Registration itself is covered against the real registry in test_release_metadata."""
    provider = build_nautobot_provider(
        provider_id="nautobot:x",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(
            token="t", provider_id="nautobot:x", provider_type="nautobot"
        ),
    )
    assert isinstance(provider, NautobotInventoryProvider)


# -- filter intersection --------------------------------------------------------------


@pytest.mark.parametrize(
    ("queries", "expected"),
    [
        (("status=Active", "role=edge"), {"status": ["Active"], "role": ["edge"]}),
        (("status=Active&status=Planned", "status=Active"), {"status": ["Active"]}),
        (("status__n=Planned", "status__n=Offline"), {"status__n": ["Planned", "Offline"]}),
        (("tags=a", "tags=b"), {"tags": ["a", "b"]}),
        (("position__gte=1&position__gte=5", "position__gte=3"), {"position__gte": ["3"]}),
        (("position__lt=10", "position__lt=4&position__lt=8"), {"position__lt": ["8"]}),
        (
            ("last_updated__gte=2026-01-01T00:00:00", "last_updated__gte=2026-02-01T00:00:00"),
            {"last_updated__gte": ["2026-02-01T00:00:00"]},
        ),
        (("name__ic=edge", "name__ic=edge&name__ic=core"), {"name__ic": ["edge"]}),
    ],
)
def test_intersect_queries_keeps_every_restriction(queries, expected):
    assert parse_qs(intersect_queries(*queries)) == expected


@pytest.mark.parametrize(
    "queries",
    [
        ("status=Active", "status=Planned"),
        ("name__ic=edge", "name__ic=core"),
        ("position__gte=1", "position__gte=2026-01-01"),
        ("position__gte=abc", "position__gte=1"),
        ("position__gte=NaN", "position__gte=1"),
        ("last_updated__gte=2026-01-01T00:00:00", "last_updated__gte=2026-01-02T00:00:00Z"),
    ],
)
def test_intersect_queries_refuses_what_nautobot_cannot_express(queries):
    with pytest.raises(ValueError):
        intersect_queries(*queries)


async def test_a_query_conflicting_with_the_filters_is_malformed(nautobot):
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {
                    "nautobot.device": [{"field": "status", "lookup": "exact", "value": "Active"}]
                }
            }
        }
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects(
            "nautobot.device", {"status": "Planned", "skip": None}, context=_ctx()
        )
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert nautobot.requests == []


async def test_interfaces_have_no_delta_filter_and_are_read_in_full(nautobot):
    """Nautobot's interface endpoints answer last_updated__gte with 400."""
    nautobot.routes["/api/dcim/interfaces/"] = {
        "results": [
            {
                "id": DEVICE_ID,
                "name": "Gi0/0",
                "display": "Gi0/0",
                "last_updated": "2026-12-01T10:00:00.000000Z",
            }
        ],
        "next": None,
    }
    pages = [
        page
        async for page in _provider().iter_object_pages(
            "nautobot.interface", context=_ctx(since="2026-12-01T10:00:00.000000Z")
        )
    ]
    assert "last_updated__gte" not in nautobot.query()
    assert "marker" not in pages[0][0].source_version


async def test_an_address_links_to_its_namespace_through_its_parent(nautobot):
    """Nautobot 2.4 serves an address's own namespace write-only, so it is never read."""
    namespace = "9d1c2b3a-4e5f-4a6b-8c7d-0e1f2a3b4c5d"
    nautobot.routes["/api/ipam/ip-addresses/"] = {
        "results": [
            {
                "id": DEVICE_ID,
                "address": "10.0.0.1/32",
                "display": "10.0.0.1/32",
                "parent": {
                    "id": LOCATION_ID,
                    "prefix": "10.0.0.0/16",
                    "namespace": {"id": namespace, "object_type": "ipam.namespace"},
                },
            }
        ],
        "next": None,
    }
    [obj] = await _provider().list_objects("nautobot.ip_address", context=_ctx())
    edges = {edge.rel: edge for edge in obj.relationships}
    assert edges["namespace"].target_object_type == "nautobot.namespace"
    assert edges["namespace"].target_external_id == namespace
    assert edges["parent"].target_external_id == LOCATION_ID
    assert obj.attributes["parent"] == "10.0.0.0/16"


async def test_an_address_links_to_every_interface_it_is_assigned_to(nautobot):
    """One edge per assignment, read inline: 3.x serves them only with exclude_m2m=false."""
    interface_a = "1a2b3c4d-0000-4000-8000-000000000001"
    interface_b = "1a2b3c4d-0000-4000-8000-000000000002"
    vm_interface = "1a2b3c4d-0000-4000-8000-000000000003"
    nautobot.routes["/api/ipam/ip-addresses/"] = {
        "results": [
            {
                "id": DEVICE_ID,
                "address": "10.0.0.1/32",
                "display": "10.0.0.1/32",
                "interfaces": [
                    {"id": interface_a, "object_type": "dcim.interface"},
                    {"id": interface_b, "object_type": "dcim.interface"},
                    {"id": interface_a, "object_type": "dcim.interface"},
                    {"object_type": "dcim.interface"},
                ],
                "vm_interfaces": [
                    {"id": vm_interface, "object_type": "virtualization.vminterface"}
                ],
            }
        ],
        "next": None,
    }
    [obj] = await _provider().list_objects("nautobot.ip_address", context=_ctx())
    assert nautobot.query()["exclude_m2m"] == ["false"]
    edges = sorted((e.rel, e.target_object_type, e.target_external_id) for e in obj.relationships)
    assert edges == [
        ("interface", "nautobot.interface", interface_a),
        ("interface", "nautobot.interface", interface_b),
        ("vm_interface", "nautobot.vm_interface", vm_interface),
    ]
    spec = BY_ID["nautobot.ip_address"].spec
    assert {(r.rel, r.target_object_type) for r in spec.relationships} >= {
        ("interface", "nautobot.interface"),
        ("vm_interface", "nautobot.vm_interface"),
    }


async def test_an_unassigned_address_has_no_interface_edge(nautobot):
    nautobot.routes[f"/api/ipam/ip-addresses/{DEVICE_ID}/"] = {
        "id": DEVICE_ID,
        "address": "10.0.0.1/32",
        "interfaces": [],
        "vm_interfaces": None,
    }
    obj = await _provider().get_object("nautobot.ip_address", DEVICE_ID, context=_ctx())
    assert nautobot.query()["exclude_m2m"] == ["false"]
    assert not [e for e in obj.relationships if e.rel in {"interface", "vm_interface"}]


async def test_other_families_do_not_ask_for_many_to_many_fields(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [], "next": None}
    await _provider().list_objects("nautobot.device", context=_ctx())
    assert "exclude_m2m" not in nautobot.query()


# -- custom fields --------------------------------------------------------------------

_CUSTOM_FIELDS = [
    {
        "key": "rack_units_free",
        "type": {"value": "integer", "label": "Integer"},
        "content_types": ["dcim.device", "dcim.rack"],
    },
    {"key": "audited", "type": {"value": "boolean"}, "content_types": ["ipam.prefix"]},
    {"key": "owner_team", "type": {"value": "text"}, "content_types": ["dcim.device"]},
    {
        "key": "providers_note",
        "type": {"value": "markdown"},
        "content_types": ["circuits.provider"],
    },
    {"key": "", "type": {"value": "text"}, "content_types": ["dcim.device"]},
    {"key": "odd", "type": {"value": "multi-select"}, "content_types": "dcim.device"},
]


def test_families_are_named_by_their_django_content_type():
    """Custom fields name the families they apply to in this spelling."""
    assert BY_ID["nautobot.device"].content_type == "dcim.device"
    assert BY_ID["nautobot.device_type"].content_type == "dcim.devicetype"
    assert BY_ID["nautobot.ip_address"].content_type == "ipam.ipaddress"
    assert BY_ID["nautobot.vm_interface"].content_type == "virtualization.vminterface"
    assert BY_ID["nautobot.circuit_provider"].content_type == "circuits.provider"


async def test_discovery_offers_each_custom_field_as_an_attribute(nautobot):
    nautobot.routes["/api/status/"] = {"nautobot-version": "3.3.0"}
    nautobot.routes["/api/extras/custom-fields/"] = {"results": _CUSTOM_FIELDS, "next": None}
    discovery = await _provider().discover(context=_ctx("discover"))
    assert not discovery.warnings
    device = discovery.mappings["nautobot.device"].field_map
    assert device["custom_field_rack_units_free"] == "custom_fields.rack_units_free"
    assert device["custom_field_owner_team"] == "custom_fields.owner_team"
    # The packed attribute stays for whoever reads it today.
    assert device["custom_fields"] == "custom_fields"
    assert "custom_field_audited" not in device
    assert "custom_field_odd" not in device
    assert "custom_field_" not in device
    specs = {spec.id: spec for spec in discovery.object_types}
    properties = specs["nautobot.device"].field_schema["properties"]
    assert properties["custom_field_rack_units_free"] == {"type": ["integer", "null"]}
    assert specs["nautobot.prefix"].field_schema["properties"]["custom_field_audited"] == {
        "type": ["boolean", "null"]
    }
    assert (
        "custom_field_providers_note"
        in specs["nautobot.circuit_provider"].field_schema["properties"]
    )
    assert "custom_field_rack_units_free" in discovery.mappings["nautobot.rack"].field_map


async def test_discovery_goes_on_without_custom_fields_the_token_may_not_see(nautobot):
    nautobot.routes["/api/status/"] = {"nautobot-version": "3.3.0"}
    nautobot.routes["/api/extras/custom-fields/"] = lambda request: httpx.Response(
        403, json={"detail": "You do not have permission to perform this action."}
    )
    discovery = await _provider().discover(context=_ctx("discover"))
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    assert any("custom_fields" in warning for warning in discovery.warnings)
    assert not [
        name
        for name in discovery.mappings["nautobot.device"].field_map
        if name.startswith("custom_field_")
    ]


async def test_reads_fill_the_custom_field_attributes_discovery_offered(nautobot):
    nautobot.routes["/api/status/"] = {"nautobot-version": "3.3.0"}
    nautobot.routes["/api/extras/custom-fields/"] = {"results": _CUSTOM_FIELDS, "next": None}
    nautobot.routes["/api/dcim/devices/"] = {
        "results": [_device(custom_fields={"rack_units_free": 4, "owner_team": "noc"})],
        "next": None,
    }
    provider = _provider()
    discovery = await provider.discover(context=_ctx("discover"))
    mapping = discovery.mappings["nautobot.device"]
    [obj] = await provider.list_objects("nautobot.device", context=_ctx(object_mapping=mapping))
    assert obj.attributes["custom_field_rack_units_free"] == 4
    assert obj.attributes["custom_field_owner_team"] == "noc"
    assert obj.attributes["custom_fields"] == {"rack_units_free": 4, "owner_team": "noc"}
    # A mapping for another family adds nothing, and the catalogue's paths win.
    other = discovery.mappings["nautobot.rack"]
    [plain] = await provider.list_objects("nautobot.device", context=_ctx(object_mapping=other))
    assert "custom_field_rack_units_free" not in plain.attributes


async def test_a_discovered_path_never_replaces_the_catalogues_own(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [_device()], "next": None}
    stale = replace(
        BY_ID["nautobot.device"].mapping,
        field_map={"name": "serial", "custom_field_x": "custom_fields.x"},
    )
    [obj] = await _provider().list_objects("nautobot.device", context=_ctx(object_mapping=stale))
    assert obj.attributes["name"] == "edge-1"
    assert "custom_field_x" in obj.attributes


# -- tenant scope ---------------------------------------------------------------------

TENANT_ID = "7e57a1b2-3c4d-4e5f-8a9b-0c1d2e3f4a5b"


def _scoped(**extra: Any) -> NautobotInventoryProvider:
    return _provider({"inventory_filter": {"tenant": " Contract ", **extra}})


async def test_a_tenant_scopes_every_family_that_filters_by_tenant(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [_device()], "next": None}
    [obj] = await _scoped().list_objects("nautobot.device", context=_ctx())
    assert nautobot.query()["tenant"] == ["Contract"]
    assert obj.external_id == DEVICE_ID
    tenant_filtered = {family.id for family in BY_ID.values() if family.tenant_filter}
    assert {"nautobot.device", "nautobot.location", "nautobot.ip_address"} <= tenant_filtered
    # Nautobot 2.4 refuses `tenant` on namespaces, so it never gets one.
    assert "nautobot.namespace" not in tenant_filtered


@pytest.mark.parametrize(
    ("tenant", "expected"), [("Contract", {"name": ["Contract"]}), (TENANT_ID, {"id": [TENANT_ID]})]
)
async def test_the_tenant_family_is_scoped_to_the_tenant_itself(nautobot, tenant, expected):
    nautobot.routes["/api/tenancy/tenants/"] = {"results": [], "next": None}
    provider = _provider({"inventory_filter": {"tenant": tenant}})
    await provider.list_objects("nautobot.tenant", context=_ctx())
    query = nautobot.query()
    assert {key: query[key] for key in expected} == expected
    assert "tenant" not in query


async def test_another_tenant_is_not_found_under_a_tenant_id_scope(nautobot):
    """The scope pins the tenant list to one id; another id is outside it, not malformed."""
    provider = _provider({"inventory_filter": {"tenant": TENANT_ID}})
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get_object("nautobot.tenant", DEVICE_ID, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert nautobot.requests == []


@pytest.mark.parametrize("tenant", [TENANT_ID, TENANT_ID.upper(), "Contract"])
async def test_the_scoped_tenant_itself_can_be_read(nautobot, tenant):
    """The same id in another spelling is the same tenant; a name scope still works."""
    nautobot.routes["/api/tenancy/tenants/"] = {
        "results": [{"id": TENANT_ID, "name": "Contract", "display": "Contract"}],
        "next": None,
    }
    provider = _provider({"inventory_filter": {"tenant": tenant}})
    obj = await provider.get_object("nautobot.tenant", TENANT_ID.upper(), context=_ctx())
    assert obj.external_id == TENANT_ID
    query = nautobot.query()
    assert len(query["id"]) == 1
    if tenant == "Contract":
        assert query["name"] == ["Contract"]


async def test_a_family_without_a_tenant_filter_is_not_read_under_a_tenant(nautobot):
    """Fail closed: reading it would return every tenant's objects."""
    provider = _scoped()
    assert await provider.list_objects("nautobot.interface", context=_ctx()) == []
    pages = [page async for page in provider.iter_object_pages("nautobot.platform", context=_ctx())]
    assert pages == [[]]
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get_object("nautobot.platform", DEVICE_ID, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert nautobot.requests == []


async def test_an_exempted_family_is_read_in_full_under_a_tenant(nautobot):
    nautobot.routes["/api/dcim/platforms/"] = {"results": [], "next": None}
    provider = _scoped(tenant_scope_exemptions=["nautobot.platform", "nautobot.platform"])
    assert provider.config.inventory_filter.tenant_scope_exemptions == ["nautobot.platform"]
    await provider.list_objects("nautobot.platform", context=_ctx())
    assert "tenant" not in nautobot.query()


async def test_a_scoped_get_object_goes_through_the_tenant_filter(nautobot):
    nautobot.routes["/api/dcim/devices/"] = {"results": [_device()], "next": None}
    obj = await _scoped().get_object("nautobot.device", DEVICE_ID, context=_ctx())
    assert obj.external_id == DEVICE_ID
    query = nautobot.query()
    assert query["id"] == [DEVICE_ID]
    assert query["tenant"] == ["Contract"]


async def test_a_rule_for_another_tenant_conflicts_rather_than_widening(nautobot):
    provider = _scoped(
        queries={"nautobot.device": [{"field": "tenant", "value": "Other"}]},
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects("nautobot.device", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert nautobot.requests == []


async def test_without_a_tenant_nothing_is_scoped(nautobot):
    nautobot.routes["/api/dcim/interfaces/"] = {"results": [], "next": None}
    provider = _provider({"inventory_filter": {"tenant": "  "}})
    assert provider.config.inventory_filter.tenant is None
    await provider.list_objects("nautobot.interface", context=_ctx())
    assert "tenant" not in nautobot.query()


def test_an_exemption_naming_no_family_is_refused():
    with pytest.raises(ValidationError, match="nautobot.platform"):
        NautobotProviderConfig.model_validate(
            {
                "url": URL,
                "token_ref": TOKEN_REF,
                "inventory_filter": {"tenant": "x", "tenant_scope_exemptions": ["platform"]},
            }
        )


# -- app (plugin) families ------------------------------------------------------------

_LOCATION_REF = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "object_type": {"type": "string"},
        "url": {"type": "string"},
    },
}
_APP_SCHEMA = {
    "openapi": "3.0.3",
    "paths": {
        "/plugins/floor-plan/floor-plans/": {
            "get": {
                "parameters": [{"name": "last_updated__gte"}, {"name": "tenant"}],
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PaginatedFloorPlanList"}
                            }
                        }
                    }
                },
            }
        },
        "/plugins/floor-plan/floor-plans/{id}/": {"get": {}},
        "/plugins/broken/things/": {"get": {"responses": {}}},
        "/dcim/devices/": {"get": {}},
    },
    "components": {
        "schemas": {
            "PaginatedFloorPlanList": {
                "type": "object",
                "properties": {
                    "results": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/FloorPlan"},
                    }
                },
            },
            "AxisLabelsEnum": {"type": "string", "enum": ["numbers", "letters"]},
            "FloorPlan": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "object_type": {"type": "string"},
                    "url": {"type": "string"},
                    "display": {"type": "string"},
                    "x_size": {"type": "integer"},
                    "is_tile_movable": {"type": "boolean"},
                    "x_axis_labels": {"allOf": [{"$ref": "#/components/schemas/AxisLabelsEnum"}]},
                    "kind": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}, "label": {"type": "string"}},
                    },
                    "location": _LOCATION_REF,
                    "racks": {"type": "array", "items": _LOCATION_REF},
                    "tags": {"type": "array", "items": _LOCATION_REF},
                    "custom_fields": {"type": "object", "additionalProperties": {}},
                    "last_updated": {"type": "string", "format": "date-time"},
                },
            },
        }
    },
}
APP_ID = "nautobot.app.floor-plan.floor-plans"
_APPS_STATUS = {"nautobot-version": "3.3.0", "nautobot-apps": {"nautobot_floor_plan": "3.0.2"}}


def _app_routes(nautobot: Recorder, status: dict[str, Any] = _APPS_STATUS) -> None:
    nautobot.routes["/api/status/"] = status
    nautobot.routes["/api/extras/custom-fields/"] = {"results": [], "next": None}
    nautobot.routes["/api/swagger.json"] = _APP_SCHEMA


async def test_app_models_are_not_discovered_unless_asked_for(nautobot):
    """Off by default: no schema read, and the same families as before."""
    _app_routes(nautobot)
    discovery = await _provider().discover(context=_ctx("discover"))
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    assert "/api/swagger.json" not in {request.url.path for request in nautobot.requests}


async def test_without_an_installed_app_the_schema_is_not_read(nautobot):
    _app_routes(nautobot, {"nautobot-version": "3.3.0", "nautobot-apps": {}, "plugins": {}})
    discovery = await _provider({"discover_app_models": True}).discover(context=_ctx("discover"))
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    assert "/api/swagger.json" not in {request.url.path for request in nautobot.requests}


async def test_an_installed_apps_list_endpoints_become_families(nautobot):
    _app_routes(nautobot)
    discovery = await _provider({"discover_app_models": True}).discover(context=_ctx("discover"))
    assert set(discovery.mappings) == {*ALL_OBJECT_TYPE_IDS, APP_ID}
    assert any("/api/plugins/broken/things/" in warning for warning in discovery.warnings)
    mapping = discovery.mappings[APP_ID]
    assert mapping.source["endpoint"] == "/api/plugins/floor-plan/floor-plans/"
    assert mapping.source["delta"] == "true"
    assert mapping.source["tenant_filter"] == "true"
    assert mapping.name_field == "display"
    assert dict(mapping.field_map) == {
        "display": "display",
        "x_size": "x_size",
        "is_tile_movable": "is_tile_movable",
        "x_axis_labels": "x_axis_labels",
        "kind": "kind.value",
        "location": "location.display",
        "tags": "tags",
        "custom_fields": "custom_fields",
        "last_updated": "last_updated",
    }
    [spec] = [spec for spec in discovery.object_types if spec.id == APP_ID]
    assert spec.group == "Nautobot app Floor Plan"
    assert spec.display_name == "Floor Plan"
    assert spec.field_schema["properties"]["x_size"] == {"type": ["integer", "null"]}


def test_app_family_names_write_acronyms_as_people_do():
    from hegemony_inventory_nautobot.apps import _titleize

    assert _titleize("ip-addresses") == "IP Addresses"
    assert _titleize("vlan_groups") == "VLAN Groups"
    assert _titleize("floor-plans") == "Floor Plans"


async def test_app_attribute_types_follow_the_schema(nautobot):
    """OpenAPI 3.1 nullable unions, typed choice values and referenced array items."""
    document: dict[str, Any] = copy.deepcopy(_APP_SCHEMA)
    document["openapi"] = "3.1.0"
    properties: dict[str, Any] = document["components"]["schemas"]["FloorPlan"]["properties"]
    properties.update(
        {
            "y_size": {"type": ["integer", "null"]},
            "either": {"type": ["string", "integer"]},
            "notes": {"type": ["array", "null"], "items": {"type": ["string", "null"]}},
            "axes": {"type": "array", "items": {"$ref": "#/components/schemas/AxisLabelsEnum"}},
            "priority": {
                "type": "object",
                "properties": {"value": {"type": "integer"}, "label": {"type": "string"}},
            },
            "enabled": {
                "type": "object",
                "properties": {"value": {"type": ["boolean", "null"]}, "label": {}},
            },
        }
    )
    _app_routes(nautobot)
    nautobot.routes["/api/swagger.json"] = document
    discovery = await _provider({"discover_app_models": True}).discover(context=_ctx("discover"))
    mapping = discovery.mappings[APP_ID]
    assert "either" not in mapping.field_map
    assert mapping.field_map["priority"] == "priority.value"
    [spec] = [spec for spec in discovery.object_types if spec.id == APP_ID]
    types = {name: spec.field_schema["properties"][name]["type"][0] for name in mapping.field_map}
    assert types["y_size"] == "integer"
    assert types["notes"] == "array"
    assert types["axes"] == "array"
    assert types["priority"] == "integer"
    assert types["enabled"] == "boolean"
    assert types["kind"] == "string"


async def test_a_schema_that_cannot_be_read_costs_only_the_app_families(nautobot):
    _app_routes(nautobot)
    nautobot.routes["/api/swagger.json"] = lambda request: httpx.Response(500, text="boom")
    discovery = await _provider({"discover_app_models": True}).discover(context=_ctx("discover"))
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    assert any("swagger.json" in warning for warning in discovery.warnings)


async def test_an_app_family_is_read_from_the_mapping_discovery_returned(nautobot):
    _app_routes(nautobot)
    provider = _provider({"discover_app_models": True, "inventory_filter": {"tenant": "Contract"}})
    mapping = (await provider.discover(context=_ctx("discover"))).mappings[APP_ID]
    nautobot.routes["/api/plugins/floor-plan/floor-plans/"] = {
        "results": [
            {
                "id": DEVICE_ID,
                "display": "Floor Plan for Amsterdam DC",
                "x_size": 4,
                "kind": {"value": "grid", "label": "Grid"},
                "location": {"id": LOCATION_ID, "display": "Amsterdam DC"},
                "last_updated": "2026-12-01T10:00:00.000000Z",
            }
        ],
        "next": None,
    }
    pages = [
        page
        async for page in provider.iter_object_pages(
            APP_ID, context=_ctx(object_mapping=mapping, since="2026-12-01T10:00:00.000000Z")
        )
    ]
    [obj] = pages[0]
    assert obj.object_type == APP_ID
    assert obj.name == "Floor Plan for Amsterdam DC"
    assert obj.attributes["kind"] == "grid"
    assert obj.attributes["location"] == "Amsterdam DC"
    assert obj.source_version["marker"] == "2026-12-01T10:00:00.000000Z"
    query = nautobot.query()
    assert query["tenant"] == ["Contract"]
    assert "last_updated__gte" in query
    assert query["depth"] == ["1"]


async def test_an_app_family_is_not_read_when_app_models_are_off(nautobot):
    mapping = replace(
        BY_ID["nautobot.device"].mapping,
        object_type=APP_ID,
        source={"endpoint": "/api/plugins/floor-plan/floor-plans/"},
    )
    with pytest.raises(InventoryProviderError):
        await _provider().list_objects(APP_ID, context=_ctx(object_mapping=mapping))
    assert nautobot.requests == []


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/dcim/devices/",
        "/api/users/tokens/",
        "https://evil.example/api/x/",
        "",
        # An app endpoint, but not the one the family id names.
        "/api/plugins/floor-plan/floor-plan-tiles/",
        "/api/plugins/other-app/floor-plans/",
    ],
)
async def test_a_stored_mapping_cannot_point_an_app_family_elsewhere(nautobot, endpoint):
    mapping = replace(
        BY_ID["nautobot.device"].mapping, object_type=APP_ID, source={"endpoint": endpoint}
    )
    with pytest.raises(InventoryProviderError):
        await _provider({"discover_app_models": True}).list_objects(
            APP_ID, context=_ctx(object_mapping=mapping)
        )
    assert nautobot.requests == []


def test_rules_and_exemptions_may_name_app_families():
    config = NautobotProviderConfig.model_validate(
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "inventory_filter": {
                "tenant": "Contract",
                "tenant_scope_exemptions": [APP_ID],
                "queries": {APP_ID: [{"field": "location", "value": "Amsterdam DC"}]},
            },
        }
    )
    assert config.inventory_filter.tenant_scope_exemptions == [APP_ID]
    with pytest.raises(ValidationError):
        NautobotProviderConfig.model_validate(
            {
                "url": URL,
                "token_ref": TOKEN_REF,
                "inventory_filter": {"tenant_scope_exemptions": ["nautobot.app.floor-plan"]},
            }
        )


async def test_discovery_warns_about_filter_keys_naming_no_served_app_family(nautobot):
    """A misspelled app family id passes validation; discovery says it applies to nothing."""
    _app_routes(nautobot)
    typo = "nautobot.app.floor_plan.floor_plans"
    rule = {"field": "status", "value": "active"}
    config = {
        "discover_app_models": True,
        "inventory_filter": {
            "queries": {APP_ID: [rule], typo: [rule]},
            "tenant_scope_exemptions": [APP_ID, typo],
        },
    }
    discovery = await _provider(config).discover(context=_ctx("discover"))
    unserved = [warning for warning in discovery.warnings if "does not serve" in warning]
    assert unserved == [
        f"inventory_filter.queries names {typo}, which this Nautobot does not serve; "
        "its rules apply to nothing",
        f"inventory_filter.tenant_scope_exemptions names {typo}, which this Nautobot "
        "does not serve; it exempts nothing",
    ]


async def test_app_filter_keys_are_flagged_when_app_models_are_off(nautobot):
    _app_routes(nautobot)
    rule = {"field": "status", "value": "active"}
    config = {"inventory_filter": {"queries": {APP_ID: [rule]}}}
    discovery = await _provider(config).discover(context=_ctx("discover"))
    assert any(APP_ID in warning and "does not serve" in warning for warning in discovery.warnings)


async def test_app_filter_keys_are_not_flagged_when_the_schema_could_not_be_read(nautobot):
    """Which app families exist is unknown then; the read failure is the warning."""
    _app_routes(nautobot)
    nautobot.routes["/api/swagger.json"] = lambda request: httpx.Response(500, text="boom")
    rule = {"field": "status", "value": "active"}
    config = {"discover_app_models": True, "inventory_filter": {"queries": {APP_ID: [rule]}}}
    discovery = await _provider(config).discover(context=_ctx("discover"))
    assert not any("does not serve" in warning for warning in discovery.warnings)
    assert any("swagger.json" in warning for warning in discovery.warnings)
