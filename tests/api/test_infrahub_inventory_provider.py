# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Infrahub inventory provider: discovery, GraphQL reads, paging, delta, bindings, config.

The HTTP hardening (caps, retries, origin pinning) is tested once for every provider
in ``test_http_sources.py``; this module covers what is Infrahub's own. A mock Infrahub
answers the REST schema API and enough GraphQL for the queries the provider writes.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime
from itertools import product
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from hegemony_inventory_infrahub import (
    _http,
    build_infrahub_provider,
    provider as provider_module,
    register,
)
from hegemony_inventory_infrahub.bindings import check_names, plan_bindings
from hegemony_inventory_infrahub.config import InfrahubProviderConfig
from hegemony_inventory_infrahub.naming import (
    attribute_key,
    family_id,
    slug,
    split_kind,
)
from hegemony_inventory_infrahub.provider import (
    InfrahubInventoryProvider,
    _infrahub_detail,
    _shape,
    _since,
    _spell,
    _started,
)
from hegemony_inventory_sdk import (
    SDK_ABI_VERSION,
    Capability,
    InventoryLimits,
    InventoryProviderError,
    ObjectFieldMapping,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
)
from tests.inventory_fakes import FakePlatformServices

URL = "https://infrahub.example"
TOKEN_REF = "{{ secret('vault://inventory/infrahub/token') }}"
TOKEN = "18f0aaaa-1111-2222-3333-444455556666"
DEVICES = "infrahub.infra.device"
SITES = "infrahub.location.site"
COUNTRIES = "infrahub.location.country"
ADDRESSES = "infrahub.ipam.ipaddress"
TAGS = "infrahub.builtin.tag"


def _provider(config: dict[str, Any] | None = None, *, max_pages: int = 100):
    return InfrahubInventoryProvider(
        provider_id="infrahub:primary",
        config={"url": URL, "token_ref": TOKEN_REF, **(config or {})},
        services=FakePlatformServices(
            token=TOKEN,
            provider_id="infrahub:primary",
            provider_type="infrahub",
            limits=InventoryLimits(
                max_provider_pages=max_pages, max_run_targets=1000, max_preview_devices=500
            ),
        ),
    )


def _ctx(operation: str = "op", **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id="infrahub:primary", operation=operation, **extra)


# -- a mock Infrahub ----------------------------------------------------------------------


def _attr(name: str, kind: str = "Text", **extra: Any) -> dict[str, Any]:
    return {"name": name, "kind": kind, **extra}


def _rel(name: str, peer: str, kind: str = "Attribute", cardinality: str = "one") -> dict:
    return {"name": name, "peer": peer, "kind": kind, "cardinality": cardinality}


_GROUPS = [
    _rel("member_of_groups", "CoreGroup", "Group", "many"),
    _rel("profiles", "CoreProfile", "Profile", "many"),
]
NODES: list[dict[str, Any]] = [
    {
        "kind": "InfraDevice",
        "namespace": "Infra",
        "name": "Device",
        "label": "Device",
        "description": "A network device",
        "attributes": [
            _attr("name", label="Name"),
            _attr("status", "Dropdown"),
            _attr("role", "Dropdown"),
            _attr("serial_number"),
            _attr("rack_units", "Number"),
            _attr("monitored", "Boolean"),
            _attr("config", "JSON"),
            _attr("installed", "DateTime"),
            _attr("enable_secret", "Password"),
            _attr("kind"),
        ],
        "relationships": [
            _rel("site", "LocationSite"),
            _rel("primary_address", "IpamIPAddress"),
            _rel("platform", "InfraPlatform"),
            _rel("tags", "BuiltinTag", cardinality="many"),
            _rel("interfaces", "InfraInterface", "Component", "many"),
            _rel("owner", "CoreAccount"),
            *_GROUPS,
        ],
    },
    {
        "kind": "InfraInterfaceL3",
        "namespace": "Infra",
        "name": "InterfaceL3",
        "attributes": [_attr("name"), _attr("speed", "Number")],
        "relationships": [_rel("device", "InfraDevice", "Parent"), *_GROUPS],
    },
    {
        "kind": "IpamIPAddress",
        "namespace": "Ipam",
        "name": "IPAddress",
        "attributes": [_attr("address", "IPHost")],
        "relationships": [_rel("interface", "InfraInterface"), *_GROUPS],
    },
    {
        "kind": "LocationCountry",
        "namespace": "Location",
        "name": "Country",
        "attributes": [_attr("name")],
        "relationships": [_rel("children", "LocationGeneric", "Hierarchy", "many"), *_GROUPS],
    },
    {
        "kind": "LocationSite",
        "namespace": "Location",
        "name": "Site",
        "attributes": [_attr("name"), _attr("address")],
        "relationships": [_rel("parent", "LocationCountry", "Hierarchy"), *_GROUPS],
    },
    {"kind": "BuiltinTag", "namespace": "Builtin", "name": "Tag", "attributes": [_attr("name")]},
    {"kind": "CoreAccount", "namespace": "Core", "name": "Account", "attributes": []},
    {"kind": "InfraGone", "namespace": "Infra", "name": "Gone", "state": "absent"},
]
GENERICS = [
    {"kind": "InfraInterface", "used_by": ["InfraInterfaceL3"]},
    {"kind": "LocationGeneric", "used_by": ["LocationCountry", "LocationSite"]},
]
NAMESPACES = [
    {"name": "Core", "user_editable": False},
    {"name": "Builtin", "user_editable": False},
    {"name": "Infra", "user_editable": True},
    {"name": "Ipam", "user_editable": True},
    {"name": "Location", "user_editable": True},
]

DATE = "Wed, 30 Dec 2026 12:00:00 GMT"


def _id(n: int) -> str:
    return f"18f0ac00-0000-4000-8000-{n:012d}"


CZ, PRG, BRQ, ADDR, IFACE, TAG = _id(900), _id(901), _id(902), _id(903), _id(904), _id(905)


def _device(n: int, **overrides: Any) -> dict[str, Any]:
    item = {
        "id": _id(n),
        "kind": "InfraDevice",
        "display_label": f"dev-{n}",
        "hfid": [f"dev-{n}"],
        "updated_at": "2026-12-13T01:35:22.016835+00:00",
        "created_at": "2026-12-13T01:30:00.000000+00:00",
        "attrs": {
            "name": f"dev-{n}",
            "status": "active",
            "role": "core",
            "serial_number": f"SN{n}",
            "rack_units": 2,
            "monitored": True,
            "config": {"a": [1]},
            "installed": "2026-01-01T00:00:00+00:00",
            "enable_secret": "never-read",
            "kind": "router",
        },
        "rels": {
            "site": {"id": PRG, "display_label": "Prague DC1", "__typename": "LocationSite"},
            "primary_address": {
                "id": ADDR,
                "display_label": f"192.0.2.{n}/24",
                "__typename": "IpamIPAddress",
            },
            "platform": None,
            "tags": ["blue", "red"],
            "owner": {"id": _id(906), "display_label": "admin", "__typename": "CoreAccount"},
        },
    }
    item.update(overrides)
    return item


def _object(kind: str, ident: str, label: str, **rels: Any) -> dict[str, Any]:
    return {
        "id": ident,
        "kind": kind,
        "display_label": label,
        "hfid": [label],
        "updated_at": "2026-12-13T01:00:00+00:00",
        "created_at": "2026-12-13T01:00:00+00:00",
        "attrs": {"name": label},
        "rels": rels,
    }


class MockInfrahub:
    """A mock Infrahub server: the REST schema API and a little GraphQL."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.objects: dict[str, list[dict[str, Any]]] = {
            "InfraDevice": [_device(n) for n in (1, 2, 3)],
            "LocationCountry": [_object("LocationCountry", CZ, "Czechia")],
            "LocationSite": [
                _object(
                    "LocationSite",
                    PRG,
                    "Prague DC1",
                    parent={"id": CZ, "display_label": "Czechia", "__typename": "LocationCountry"},
                ),
                _object("LocationSite", BRQ, "Brno DC2"),
            ],
            "InfraInterfaceL3": [
                _object(
                    "InfraInterfaceL3",
                    IFACE,
                    "eth0",
                    device={"id": _id(1), "display_label": "dev-1", "__typename": "InfraDevice"},
                )
            ],
            "IpamIPAddress": [
                _object(
                    "IpamIPAddress",
                    ADDR,
                    "192.0.2.1/24",
                    interface={
                        "id": IFACE,
                        "display_label": "eth0",
                        "__typename": "InfraInterfaceL3",
                    },
                )
            ],
        }
        self.date: str | None = DATE
        self.sort = True
        self.send_count = True
        #: Objects a page sends at most, whatever is asked.
        self.cap: int | None = None
        #: Refuse the delta filter, or the node metadata, as an older Infrahub might.
        self.no_delta_filter = False
        self.no_metadata = False
        #: Answer every GraphQL read with these errors.
        self.errors: list[Any] | None = None
        #: Called with each read's variables before it is answered.
        self.on_read: Any = None
        self.branches = ["main", "feature/x"]
        self.schema_kind_override: dict[str, Any] | None = None
        self.real: Any = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        sent = request.headers.get("X-INFRAHUB-KEY", "")
        if sent != TOKEN:
            # Echo what was sent, as a proxy might: the reader must mask it.
            return httpx.Response(401, json={"errors": [{"message": f"Invalid token {sent}"}]})
        path = request.url.path
        if path == "/api/info":
            return httpx.Response(200, json={"version": "1.12.5", "deployment_id": "x"})
        if path == "/api/schema":
            return httpx.Response(
                200,
                json={
                    "main": "89de070cf15984cf2006b37277928a99",
                    "nodes": NODES,
                    "generics": GENERICS,
                    "namespaces": NAMESPACES,
                },
            )
        if match := re.fullmatch(r"/api/schema/(\w+)", path):
            if self.schema_kind_override is not None:
                return httpx.Response(200, json=self.schema_kind_override)
            node = next((n for n in NODES if n["kind"] == match[1]), None)
            if node is None:
                return httpx.Response(422, json={"errors": [{"message": "unknown kind"}]})
            return httpx.Response(200, json=node)
        if path == "/graphql":
            return httpx.Response(
                200, json={"data": {"Branch": [{"name": b} for b in self.branches]}}
            )
        if path.startswith("/graphql/"):
            branch = path.removeprefix("/graphql/")
            if branch not in self.branches:
                return httpx.Response(404, json={"errors": [f"Branch: {branch} not found."]})
            return self._graphql(json.loads(request.content))
        return httpx.Response(404, json={"errors": ["not found"]})

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        query, variables = body["query"], body["variables"]
        if self.errors is not None:
            return httpx.Response(200, json={"data": None, "errors": self.errors})
        if self.no_delta_filter and "node_metadata__updated_at__after" in query:
            message = "Unknown argument 'node_metadata__updated_at__after' on field 'Query.X'."
            return httpx.Response(200, json={"data": None, "errors": [{"message": message}]})
        if self.no_metadata and "node_metadata {" in query:
            message = "Cannot query field 'node_metadata' on type 'EdgedX'."
            return httpx.Response(200, json={"data": None, "errors": [{"message": message}]})
        kind = re.search(r"\{ (\w+)\(", query)[1]  # ty: ignore[not-subscriptable]
        if self.on_read is not None:
            self.on_read(kind, variables)
        rows = list(self.objects.get(kind, []))
        if "ids" in variables:
            rows = [row for row in rows if row["id"] in variables["ids"]]
        if since := variables.get("since"):
            start = datetime.fromisoformat(since)
            rows = [row for row in rows if datetime.fromisoformat(row["updated_at"]) > start]
        for name, literal in re.findall(r'(\w+)__value: ("(?:[^"\\]|\\.)*"|\w+)', query):
            rows = [row for row in rows if row["attrs"].get(name) == json.loads(literal)]
        for name, literals in re.findall(r"(\w+)__values: \[([^\]]*)\]", query):
            wanted = json.loads(f"[{literals}]")
            rows = [row for row in rows if row["attrs"].get(name) in wanted]
        count = len(rows)
        if self.sort:
            rows.sort(key=lambda row: row["id"])
        offset = variables.get("offset", 0)
        limit = variables.get("limit", 1000)
        if self.cap:
            limit = min(limit, self.cap)
        page = rows[offset : offset + limit]
        metadata = "node_metadata {" in query
        connection: dict[str, Any] = {"edges": [self._edge(row, metadata) for row in page]}
        if self.send_count:
            connection["count"] = count
        headers = {"Date": self.date} if self.date is not None else {}
        return httpx.Response(200, json={"data": {kind: connection}}, headers=headers)

    @staticmethod
    def _edge(row: dict[str, Any], metadata: bool) -> dict[str, Any]:
        node: dict[str, Any] = {
            "id": row["id"],
            "hfid": row["hfid"],
            "display_label": row["display_label"],
            "__typename": row["kind"],
        }
        for name, value in row["attrs"].items():
            node[name] = {"value": value}
        for name, value in row["rels"].items():
            if isinstance(value, list):
                node[name] = {"edges": [{"node": {"display_label": v}} for v in value]}
            else:
                node[name] = {"node": value}
        edge: dict[str, Any] = {"node": node}
        if metadata:
            edge["node_metadata"] = {
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        return edge

    def reads(self) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)
            for r in self.requests
            if r.url.path.startswith("/graphql/") and r.method == "POST"
        ]


@pytest.fixture
def infrahub(monkeypatch) -> MockInfrahub:
    mock = MockInfrahub()
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(mock), **kwargs)

    monkeypatch.setattr(_http.httpx, "AsyncClient", factory)
    mock.real = real
    return mock


async def _discover(provider: InfrahubInventoryProvider | None = None):
    return await (provider or _provider()).discover(context=_ctx("discover"))


async def _mapping(object_type: str = DEVICES) -> ObjectFieldMapping:
    return (await _discover()).mappings[object_type]


async def _list(object_type: str = DEVICES, provider=None, **extra: Any):
    provider = provider or _provider()
    mapping = await _mapping(object_type)
    return await provider.list_objects(
        object_type, context=_ctx("sync", object_mapping=mapping, **extra)
    )


# -- registration and names ---------------------------------------------------------------


class _Registry:
    def __init__(self, api_version: Any = SDK_ABI_VERSION) -> None:
        self.api_version = api_version
        self.registered: dict[str, Any] = {}

    def register_provider_type(self, **kwargs: Any) -> None:
        self.registered = kwargs


def test_register_declares_the_provider_type():
    registry = _Registry()
    register(registry)  # ty: ignore[invalid-argument-type]
    assert registry.registered["provider_type"] == "infrahub"
    assert Capability.DELTA.value in registry.registered["capabilities"]
    provider = registry.registered["factory"](
        provider_id="infrahub:x",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(token=TOKEN),
    )
    assert isinstance(provider, InfrahubInventoryProvider)
    assert registry.registered["factory"] is build_infrahub_provider


def test_register_refuses_another_sdk_abi():
    with pytest.raises(RuntimeError, match="SDK ABI"):
        register(_Registry("0"))  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("InfraDevice", "infrahub.infra.device"),
        ("IpamIPAddress", "infrahub.ipam.ipaddress"),
        ("InfraInterfaceL3", "infrahub.infra.interfacel3"),
        ("infraDevice", None),
        ("Infra", None),
        ("", None),
    ],
)
def test_kinds_become_family_ids(kind, expected):
    assert family_id(kind) == expected


def test_names_become_keys():
    assert split_kind("LocationSite") == ("Location", "Site")
    assert slug("IP Address") == "ip_address"
    assert attribute_key("serial_number") == "serial_number"
    assert attribute_key("kind") == "attr__kind"
    assert attribute_key("9lives") == "attrx__9lives"
    assert attribute_key("---") == "attrx___x00002d_x00002d_x00002d"


def test_no_two_names_share_a_key():
    long_a, long_b = "x" * 60 + "_one", "x" * 60 + "_two"
    names = [
        "kind", "attr_kind", "attr__kind", "_kind", "kind_", "k__ind", "9lives",
        long_a, long_b, "serial", "a" * 64, "a" * 65,
    ]  # fmt: skip
    keys = [attribute_key(name) for name in names]
    assert len(set(keys)) == len(names)
    assert attribute_key(long_a) == long_a


def test_keys_read_back_to_one_name():
    # A hash let ("a" * 45) + "__016374" and ("a" * 45) + "__084291" share a key.
    first, second = "a" * 45 + "__016374", "a" * 45 + "__084291"
    assert attribute_key(first) != attribute_key(second)
    assert attribute_key("a__b") == "attrx__a_u_ub"
    alphabet = "ab_9-"
    names = {"".join(chars) for size in range(1, 6) for chars in product(alphabet, repeat=size)}
    names |= {"kind", "attr__kind", "attrx__kind", "Ünïcode", "a b"}
    keys = {attribute_key(name) for name in names}
    assert len(keys) == len(names)


def test_a_binding_never_reads_a_key_another_name_holds():
    # Every name a schema can hold keeps a key of its own, so a binding to one name
    # reads that name's key and no other.
    names = ["a__b", "a_u_b", "a_ub", "_a", "a_", "9a", "attrx__a_u_ub"]
    shape = _shape({"attributes": [{"name": name, "kind": "Text"} for name in names]})
    keys = {attribute.name: attribute.key for attribute in shape.attributes}
    assert [attribute.name for attribute in shape.attributes] == names
    assert len(set(keys.values())) == len(names)
    for name in names:
        assert keys[name] == attribute_key(name)


def test_a_kind_keeps_every_attribute_and_relationship_whose_names_collide():
    shape = _shape(
        {
            "attributes": [
                {"name": "kind", "kind": "Text"},
                {"name": "attr_kind", "kind": "Text"},
                {"name": "kind", "kind": "Text"},
            ],
            "relationships": [
                {"name": "attr__kind", "peer": "InfraDevice", "cardinality": "one"},
                {"name": "attr_kind", "peer": "InfraDevice", "cardinality": "one"},
            ],
        }
    )
    assert [attribute.name for attribute in shape.attributes] == ["kind", "attr_kind"]
    assert [relationship.name for relationship in shape.relationships] == ["attr__kind"]
    keys = [item.key for item in (*shape.attributes, *shape.relationships)]
    assert len(set(keys)) == 3


def test_a_binding_reads_the_key_discovery_gave_the_attribute_it_names():
    first, second = "x" * 60 + "_one", "x" * 60 + "_two"
    shape = _shape(
        {"attributes": [{"name": first, "kind": "Text"}, {"name": second, "kind": "IPHost"}]}
    )
    config = InfrahubProviderConfig.model_validate(
        {"url": URL, "token_ref": TOKEN_REF, "device": {"management_address": second}}
    )
    binding = plan_bindings(config, object_types=[DEVICES]).bindings[0]
    assert binding.hostname == next(a.key for a in shape.attributes if a.name == second)
    assert binding.hostname != shape.attributes[0].key


# -- config ------------------------------------------------------------------------------


def test_config_defaults_match_the_demo_schema():
    config = InfrahubProviderConfig.model_validate({"url": URL, "token_ref": TOKEN_REF})
    assert config.branch == "main"
    assert config.device.kinds == ["InfraDevice", "DcimDevice"]
    assert config.device.management_address == "primary_address"
    assert [s.kind for s in config.sites] == [
        "LocationContinent",
        "LocationCountry",
        "LocationSite",
    ]
    assert not config.sites_configured
    assert config.safe_config()["token_ref"] == TOKEN_REF


def test_config_takes_any_name_infrahub_takes():
    config = InfrahubProviderConfig.model_validate(
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "device": {"management_address": "_management_address", "role": "9role"},
        }
    )
    assert config.device.management_address == "_management_address"
    assert config.device.role == "9role"


@pytest.mark.parametrize(
    "change",
    [
        {"token_ref": "plain-token"},
        {"token_ref": ""},
        {"token_ref": "{{ secret(1) }}"},
        {"token_ref": "{{ secret('x' }}"},
        {"url": "http://infrahub.example"},
        {"branch": "../x"},
        {"branch": "a//b"},
        {"branch": "x/"},
        {"branch": "bad branch"},
        {"kinds": {"include": ["device"]}},
        {"device": {"kinds": ["Infra-Device"]}},
        {"device": {"site": "Site"}},
        {"device": {"management_address_fallbacks": ["Not Valid"]}},
        {"sites": [{"kind": "LocationSite", "parent": "Parent"}]},
        {"status_map": {"x": "gone"}},
        {"field_map": {"nope": "x"}},
        {"field_map": {"access_config.ssh.username_ref": "Bad Name"}},
        {"page_size": 0},
    ],
)
def test_config_refuses_what_it_cannot_read(change):
    with pytest.raises(ValidationError):
        InfrahubProviderConfig.model_validate({"url": URL, "token_ref": TOKEN_REF, **change})


def test_config_normalizes_what_it_accepts():
    config = InfrahubProviderConfig.model_validate(
        {
            "url": "http://infrahub.local",
            "allow_insecure_auth": True,
            "token_ref": "vault://infrahub/token",
            "branch": " feature/x ",
            "kinds": {"include": ["InfraDevice", "InfraDevice"], "exclude": ["IpamIPAddress"]},
            "device": {"kinds": [], "hostname": " ", "management_address_fallbacks": ["", "x"]},
            "sites": [],
            "status_map": {" Down ": "Disabled", "": "x", "y": ""},
            "field_map": {"access_config.ssh.username_ref": "ssh_user", "": "x"},
        }
    )
    assert config.token_ref == "{{ secret('vault://infrahub/token') }}"
    assert config.branch == "feature/x"
    assert config.kinds.include == ["InfraDevice"]
    assert config.device.hostname is None
    assert config.device.management_address_fallbacks == ["x"]
    assert config.status_map == {"down": "disabled"}
    assert config.field_map == {"access_config.ssh.username_ref": "ssh_user"}
    assert config.sites_configured


# -- discovery ---------------------------------------------------------------------------


async def test_discovery_reads_the_users_kinds_and_binds_devices_and_sites(infrahub):
    discovery = await _discover()
    assert {spec.id for spec in discovery.object_types} == {
        DEVICES,
        "infrahub.infra.interfacel3",
        ADDRESSES,
        COUNTRIES,
        SITES,
    }
    assert discovery.source_version == "1.12.5:main:89de070cf15984cf2006b37277928a99"
    assert {(b.target, b.object_type) for b in discovery.bindings} == {
        ("device", DEVICES),
        ("site", COUNTRIES),
        ("site", SITES),
    }
    device = next(b for b in discovery.bindings if b.target == "device")
    assert device.hostname == "primary_address"
    assert tuple(device.transforms["hostname"]) == ("strip", "host")
    assert device.site_edge == "site"
    assert device.maintenance_state_map["drained"] == "maintenance"
    assert device.tags == {"role": "role"}
    assert discovery.warnings == ()
    # The token went as X-INFRAHUB-KEY, never as Authorization.
    assert all("authorization" not in r.headers for r in infrahub.requests)
    assert all(r.headers["X-INFRAHUB-KEY"] == TOKEN for r in infrahub.requests)


async def test_a_family_describes_attributes_labels_and_edges(infrahub):
    discovery = await _discover()
    spec = next(s for s in discovery.object_types if s.id == DEVICES)
    properties = spec.field_schema["properties"]
    assert properties["rack_units"]["type"] == "integer"
    assert properties["monitored"]["type"] == "boolean"
    assert "type" not in properties["config"]
    assert properties["installed"]["format"] == "date-time"
    assert properties["tags"]["type"] == "array"
    assert properties["name"]["title"] == "Name"
    # A password is never read, and an attribute shadowing a descriptor key moves aside.
    assert "enable_secret" not in properties
    assert "attr__kind" in properties and properties["kind"]["title"] == "Kind"
    # Edges only to discovered kinds; many-sides and bookkeeping are left out.
    assert {(r.rel, r.target_object_type) for r in spec.relationships} == {
        ("site", SITES),
        ("primary_address", ADDRESSES),
    }
    assert "interfaces" not in properties and "member_of_groups" not in properties
    # owner points into Core, which is not read: its label stays, with no edge.
    assert "owner" in properties
    assert spec.group == "Infrahub: Infra"
    assert spec.display_name == "Device"
    assert spec.query_schema["properties"]["rack_units"]["type"] == "integer"
    assert "config" not in spec.query_schema["properties"]
    mapping = discovery.mappings[DEVICES]
    assert mapping.source["kind"] == "InfraDevice"
    assert json.loads(mapping.source["peers"]) == {
        "IpamIPAddress": ADDRESSES,
        "LocationSite": SITES,
    }
    # A relationship to a generic declares the first of its nodes, and knows them all.
    address = discovery.mappings[ADDRESSES]
    assert json.loads(address.source["peers"]) == {"InfraInterfaceL3": "infrahub.infra.interfacel3"}


async def test_include_exclude_and_bound_kinds_scope_the_families(infrahub):
    discovery = await _discover(
        _provider(
            {
                "kinds": {"include": ["BuiltinTag", "InfraNope"], "exclude": ["LocationCountry"]},
                "sites": [{"kind": "LocationSite"}, {"kind": "LocationCountry"}],
            }
        )
    )
    assert {spec.id for spec in discovery.object_types} == {TAGS, DEVICES, SITES}
    assert "included kind InfraNope is not a node kind on this branch" in discovery.warnings
    assert "site kind LocationCountry was not discovered." in discovery.warnings
    # Bound to a site whose parent's kind is not read: the tree has no edge to follow.
    assert (
        "infrahub.location.site.parent is not a relationship to a discovered kind"
        in discovery.warnings
    )
    # An excluded kind is refused even with a mapping stored before.
    country = (await _discover()).mappings[COUNTRIES]
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"kinds": {"exclude": ["LocationCountry"]}}).list_objects(
            COUNTRIES, context=_ctx("sync", object_mapping=country)
        )
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    # So is a kind the include list no longer names, though nothing excludes it.
    tags = (await _discover(_provider({"kinds": {"include": ["BuiltinTag"]}}))).mappings[TAGS]
    narrowed = _provider({"kinds": {"include": ["LocationSite"]}})
    with pytest.raises(InventoryProviderError) as raised:
        await narrowed.list_objects(TAGS, context=_ctx("sync", object_mapping=tags))
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    with pytest.raises(InventoryProviderError):
        await narrowed.get_object(TAGS, "x", context=_ctx("get_object", object_mapping=tags))
    # A stored peer kind excluded since discovery makes no edge; its label stays.
    devices = (await _discover()).mappings[DEVICES]
    [first, *_] = await _provider({"kinds": {"exclude": ["LocationSite"]}}).list_objects(
        DEVICES, context=_ctx("sync", object_mapping=devices)
    )
    assert {e.rel for e in first.relationships} == {"primary_address"}
    assert first.attributes["site"] == "Prague DC1"
    # A bound device or site kind stays in scope under an include list.
    assert narrowed._in_scope("InfraDevice")
    assert narrowed._in_scope("LocationSite")


async def test_a_schema_without_namespaces_leaves_out_infrahubs_own(infrahub, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "NAMESPACES", [])
    discovery = await _discover()
    assert TAGS not in {spec.id for spec in discovery.object_types}
    assert DEVICES in {spec.id for spec in discovery.object_types}


async def test_two_kinds_making_one_family_warn(infrahub, monkeypatch):
    twin = {"kind": "InfraDEVice", "namespace": "Infra", "name": "DEVice", "attributes": []}
    monkeypatch.setattr(sys.modules[__name__], "NODES", [*NODES, twin])
    discovery = await _discover()
    assert any("both make family infrahub.infra.device" in w for w in discovery.warnings)


async def test_discovery_warns_on_names_the_bound_kinds_lack(infrahub):
    discovery = await _discover(
        _provider(
            {
                "device": {"kinds": ["InfraNope", "InfraDevice"], "hostname": "fqdn"},
                "sites": [{"kind": "LocationSite", "parent": "region", "address": "street"}],
            }
        )
    )
    assert "infrahub.infra.device has no attribute 'fqdn'" in discovery.warnings
    assert "infrahub.location.site has no attribute 'street'" in discovery.warnings
    assert "infrahub.location.site has no relationship 'region'" in discovery.warnings
    discovery = await _discover(_provider({"device": {"kinds": ["DcimDevice"]}, "sites": []}))
    assert not discovery.bindings
    assert any("no devices are projected" in w for w in discovery.warnings)


def test_bindings_follow_the_config_alone():
    config = InfrahubProviderConfig.model_validate(
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "device": {"status": None, "role": None, "management_address": None},
            "field_map": {
                "access_config.ssh.username_ref": "ssh_user",
                "access_config.ssh.allow_legacy_ssh": "legacy_ssh",
            },
            "sites": [{"kind": "InfraDevice"}, {"kind": "LocationSite"}],
        }
    )
    plan = plan_bindings(config, object_types=[DEVICES, SITES])
    device, site = plan.bindings
    assert device.maintenance_state is None and device.maintenance_state_map == {}
    assert device.hostname is None and "hostname" not in device.transforms
    assert device.secret_refs == {"ssh.username_ref": "ssh_user"}
    assert device.access_flags == {"ssh.allow_legacy_ssh": "legacy_ssh"}
    # A kind bound as devices is not a site too.
    assert site.object_type == SITES and site.external_id_prefix == f"{SITES}:"
    plan = plan_bindings(config, object_types=[])
    assert "no site kind was discovered; no sites are projected." in plan.warnings
    assert check_names(config, plan, {}) == ()


# -- reads -------------------------------------------------------------------------------


async def test_a_read_maps_attributes_labels_edges_and_markers(infrahub):
    objects = await _list()
    assert [o.external_id for o in objects] == [_id(1), _id(2), _id(3)]
    first = objects[0]
    assert first.name == "dev-1"
    attributes = first.attributes
    assert attributes["status"] == "active"
    assert attributes["rack_units"] == 2
    assert attributes["monitored"] is True
    assert attributes["config"] == {"a": [1]}
    assert attributes["attr__kind"] == "router"
    assert attributes["kind"] == "InfraDevice"
    assert attributes["primary_address"] == "192.0.2.1/24"
    assert attributes["site"] == "Prague DC1"
    assert attributes["tags"] == ["blue", "red"]
    assert attributes["platform"] is None
    assert attributes["owner"] == "admin"
    assert attributes["hfid"] == ["dev-1"]
    assert "enable_secret" not in attributes
    assert {(e.rel, e.target_object_type, e.target_external_id) for e in first.relationships} == {
        ("site", SITES, PRG),
        ("primary_address", ADDRESSES, ADDR),
    }
    assert first.source_version["marker"] == "2026-12-13T01:35:22.016835Z"
    assert first.descriptive["provider_url"] == f"{URL}/objects/InfraDevice/{_id(1)}"
    [read] = infrahub.reads()
    assert "order: {disable: true}" in read["query"]
    assert "enable_secret" not in read["query"]
    assert "member_of_groups" not in read["query"]
    assert read["variables"] == {"limit": 100, "offset": 0}


async def test_an_edge_to_a_generic_names_the_family_of_the_node_it_holds(infrahub):
    [address] = await _list(ADDRESSES)
    assert [(e.rel, e.target_object_type) for e in address.relationships] == [
        ("interface", "infrahub.infra.interfacel3")
    ]
    # A peer of a kind no family holds makes no edge.
    infrahub.objects["IpamIPAddress"][0]["rels"]["interface"]["__typename"] = "InfraOther"
    [address] = await _list(ADDRESSES)
    assert address.relationships == ()
    assert address.attributes["interface"] == "eth0"


async def test_a_branch_is_read_from_its_own_path_and_linked(infrahub):
    objects = await _list(provider=_provider({"branch": "feature/x"}))
    assert objects[0].descriptive["provider_url"].endswith("?branch=feature%2Fx")
    assert {r.url.path for r in infrahub.requests if r.method == "POST"} == {"/graphql/feature/x"}
    schema_reads = [r for r in infrahub.requests if r.url.path == "/api/schema/InfraDevice"]
    assert schema_reads[-1].url.params["branch"] == "feature/x"


async def test_a_branch_infrahub_has_not_got_is_not_found(infrahub):
    with pytest.raises(InventoryProviderError) as raised:
        await _list(provider=_provider({"branch": "gone"}))
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


async def test_a_family_without_a_stored_mapping_is_found_from_the_schema(infrahub):
    provider = _provider()
    objects = await provider.list_objects(DEVICES, context=_ctx("preview"))
    assert len(objects) == 3
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects("infrahub.infra.nope", context=_ctx("preview"))
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    # A mapping for another family, or naming no kind, is not used.
    stored = await _mapping()
    odd = ObjectFieldMapping(
        object_type=DEVICES, identity="id", name_field="label", source={"kind": "Nope"}
    )
    for mapping in (stored, odd):
        got = await provider.list_objects(
            DEVICES, limit=1, context=_ctx("preview", object_mapping=mapping)
        )
        assert len(got) == 1
    got = await provider.list_objects(
        SITES, limit=1, context=_ctx("preview", object_mapping=stored)
    )
    assert got[0].object_type == SITES


async def test_stored_peers_that_do_not_parse_make_no_edges(infrahub):
    mapping = await _mapping()
    for peers in ("not json", "[1]"):
        broken = ObjectFieldMapping(
            object_type=mapping.object_type,
            identity=mapping.identity,
            name_field=mapping.name_field,
            field_map=mapping.field_map,
            relationships=mapping.relationships,
            source={"kind": "InfraDevice", "peers": peers},
        )
        objects = await _provider().list_objects(
            DEVICES, context=_ctx("sync", object_mapping=broken)
        )
        assert all(o.relationships == () for o in objects)


async def test_devices_and_sites_are_read_as_families():
    provider = _provider()
    for call in (
        provider.list(ResourceType.DEVICE, context=_ctx()),
        provider.get(ResourceType.SITE, "x", context=_ctx()),
        provider.query_devices("", context=_ctx()),
        provider.list_sites(context=_ctx()),
        provider.list_objects("device", context=_ctx()),
    ):
        with pytest.raises(InventoryProviderError) as raised:
            await call
        assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert await provider.list(ResourceType.VLAN, context=_ctx()) == []
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get(ResourceType.VLAN, "x", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    # A family that is not Infrahub's is the SDK's to refuse.
    with pytest.raises(InventoryProviderError):
        [p async for p in provider.iter_object_pages("vlan", context=_ctx())]


async def test_a_query_filters_on_attributes(infrahub):
    infrahub.objects["InfraDevice"][1]["attrs"]["role"] = "edge"
    infrahub.objects["InfraDevice"][2]["attrs"]["rack_units"] = 4
    provider = _provider()
    mapping = await _mapping()

    async def query(q):
        objects = await provider.list_objects(
            DEVICES, q, context=_ctx("preview", object_mapping=mapping)
        )
        return [o.name for o in objects]

    assert await query({"role": "edge"}) == ["dev-2"]
    assert await query({"role": ["core", "edge"], "rack_units": None}) == [
        "dev-1",
        "dev-2",
        "dev-3",
    ]
    assert await query({"rack_units": "4"}) == ["dev-3"]
    assert await query({"monitored": "true", "name": 'dev-"1'}) == []
    assert await query({"monitored": False}) == []
    assert await query({"role": []}) == ["dev-1", "dev-2", "dev-3"]
    assert 'name__value: "dev-\\"1"' in infrahub.reads()[-3]["query"]
    for bad in (
        {"nope": "x"},
        {"config": "x"},
        {"rack_units": "four"},
        {"rack_units": True},
        {"monitored": "maybe"},
        {"name": "a\nb"},
    ):
        with pytest.raises(InventoryProviderError) as raised:
            await query(bad)
        assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY, bad


# -- paging ------------------------------------------------------------------------------


def _many(count: int) -> list[dict[str, Any]]:
    return [_device(n) for n in range(1, count + 1)]


async def test_pages_overlap_by_one_and_read_everything_once(infrahub):
    infrahub.objects["InfraDevice"] = _many(7)
    provider = _provider({"page_size": 3})
    mapping = await _mapping()
    pages = [
        page
        async for page in provider.iter_object_pages(
            DEVICES, context=_ctx("sync", object_mapping=mapping)
        )
    ]
    assert [o.external_id for page in pages for o in page] == [_id(n) for n in range(1, 8)]
    offsets = [(r["variables"]["offset"], r["variables"]["limit"]) for r in infrahub.reads()]
    assert offsets == [(0, 3), (2, 4), (5, 4)]


async def test_objects_deleted_during_a_read_hide_no_other_object(infrahub):
    """After the first page, five objects on it and the next are deleted.

    Every later object moves five places up. Paged by plain offsets, those that move
    across the page boundary would not be read; the provider steps back instead.
    """
    infrahub.objects["InfraDevice"] = _many(20)
    gone = {_id(n) for n in range(3, 8)}

    def delete(kind, variables):
        if variables.get("offset", 0) > 0 and gone:
            infrahub.objects[kind] = [o for o in infrahub.objects[kind] if o["id"] not in gone]
            gone.clear()

    infrahub.on_read = delete
    objects = await _list(provider=_provider({"page_size": 5}))
    ids = [o.external_id for o in objects]
    assert len(ids) == len(set(ids))
    assert {_id(n) for n in (1, 2, *range(8, 21))} <= set(ids)


async def test_an_object_added_in_front_during_a_read_is_not_read_twice(infrahub):
    infrahub.objects["InfraDevice"] = _many(6)
    added = []

    def add(kind, variables):
        if variables.get("offset", 0) > 0 and not added:
            added.append(1)
            infrahub.objects[kind].insert(0, _device(0))

    infrahub.on_read = add
    objects = await _list(provider=_provider({"page_size": 2}))
    ids = [o.external_id for o in objects]
    assert len(ids) == len(set(ids))
    assert set(ids) >= {_id(n) for n in range(1, 7)}


async def test_a_streamed_read_keeps_no_ids_from_page_to_page(infrahub, monkeypatch):
    """Memory held across pages stays the same however large the family is."""
    infrahub.objects["InfraDevice"] = _many(200)
    reads: list[Any] = []

    class Recording(provider_module._Read):
        __slots__ = ()

        def __init__(self) -> None:
            super().__init__()
            reads.append(self)

    monkeypatch.setattr(provider_module, "_Read", Recording)
    provider = _provider({"page_size": 10})
    mapping = await _mapping()
    count = 0
    async for page in provider.iter_object_pages(
        DEVICES, context=_ctx("sync", object_mapping=mapping)
    ):
        count += len(page)
    assert count == 200
    assert reads
    assert not any(getattr(read, "seen", None) for read in reads)


async def test_an_object_sent_twice_is_kept_once(infrahub):
    infrahub.objects["InfraDevice"].insert(1, _device(1))
    objects = await _list(provider=_provider({"page_size": 2}))
    assert [o.external_id for o in objects] == [_id(1), _id(2), _id(3)]


async def test_paging_failures_are_errors_not_short_answers(infrahub):
    infrahub.objects["InfraDevice"] = _many(7)
    with pytest.raises(InventoryProviderError) as raised:
        await _list(provider=_provider({"page_size": 2}, max_pages=2))
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED

    infrahub.sort = False
    infrahub.objects["InfraDevice"].reverse()
    with pytest.raises(InventoryProviderError) as raised:
        await _list()
    assert "out of id order" in raised.value.envelope.message
    infrahub.sort = True

    infrahub.send_count = False
    with pytest.raises(InventoryProviderError) as raised:
        await _list()
    assert "how many" in raised.value.envelope.message
    infrahub.send_count = True

    infrahub.cap = 1
    with pytest.raises(InventoryProviderError) as raised:
        await _list(provider=_provider({"page_size": 2}))
    assert "counts more" in raised.value.envelope.message
    infrahub.cap = None

    infrahub.objects["InfraDevice"][3]["id"] = "not-an-id"
    with pytest.raises(InventoryProviderError) as raised:
        await _list()
    assert raised.value.envelope.safe_details["result_index"] == 6


async def test_a_short_page_while_more_are_counted_reads_on(infrahub):
    infrahub.objects["InfraDevice"] = _many(5)
    infrahub.cap = 2
    objects = await _list(provider=_provider({"page_size": 4}))
    assert [o.external_id for o in objects] == [_id(n) for n in range(1, 6)]


async def test_a_malformed_answer_fails_the_read(infrahub, monkeypatch):
    def answer(request):
        if request.url.path.startswith("/graphql/"):
            return httpx.Response(200, json={"data": {"InfraDevice": {"count": 1}}})
        return infrahub(request)

    mapping = await _mapping()
    real = infrahub.real
    monkeypatch.setattr(
        _http.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(DEVICES, context=_ctx("sync", object_mapping=mapping))
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


@pytest.mark.parametrize(
    "connection",
    [{"count": 1, "edges": [None]}, {"count": 3, "edges": []}],
    ids=["a null edge", "no edges while some are counted"],
)
async def test_a_page_that_does_not_hold_what_it_counts_fails_the_read(
    infrahub, monkeypatch, connection
):
    def answer(request):
        if request.url.path.startswith("/graphql/"):
            return httpx.Response(200, json={"data": {"InfraDevice": connection}})
        return infrahub(request)

    mapping = await _mapping()
    real = infrahub.real
    monkeypatch.setattr(
        _http.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(DEVICES, context=_ctx("sync", object_mapping=mapping))
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_malformed_schema_fails(infrahub):
    infrahub.schema_kind_override = {"kind": "Other"}
    with pytest.raises(InventoryProviderError) as raised:
        await _list()
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


async def test_a_limit_reads_no_more_than_it_shows(infrahub):
    infrahub.objects["InfraDevice"] = _many(7)
    provider = _provider({"page_size": 3})
    objects = await provider.list_objects(
        DEVICES, limit=2, context=_ctx("preview", object_mapping=await _mapping())
    )
    assert len(objects) == 2
    assert [r["variables"]["limit"] for r in infrahub.reads()] == [2]


# -- delta reads -------------------------------------------------------------------------


async def test_a_delta_read_filters_on_update_time_from_the_marker_less_grace(infrahub):
    infrahub.objects["InfraDevice"][2]["updated_at"] = "2026-12-13T02:00:00.000001+00:00"
    marker = "2026-12-13T02:00:00.000001Z"
    objects = await _list(provider=_provider({"delta_grace_seconds": 60}), since=marker)
    read = infrahub.reads()[-1]
    assert read["variables"]["since"] == "2026-12-13T01:59:00.000000Z"
    assert "node_metadata__updated_at__after: $since" in read["query"]
    assert [o.external_id for o in objects] == [_id(3)]
    # With no grace, an object stamped at the marker itself is read again.
    objects = await _list(provider=_provider({"delta_grace_seconds": 0}), since=marker)
    assert [o.external_id for o in objects] == [_id(3)]
    # A marker written in another zone is the same instant.
    objects = await _list(
        provider=_provider({"delta_grace_seconds": 0}), since="2026-12-13T03:00:00.000001+01:00"
    )
    assert [o.external_id for o in objects] == [_id(3)]


async def test_a_marker_the_provider_cannot_read_reads_everything(infrahub):
    objects = await _list(since="yesterday")
    assert len(objects) == 3
    assert "since" not in infrahub.reads()[-1]["variables"]


async def test_markers_are_capped_at_the_start_of_the_read(infrahub):
    infrahub.date = "Sun, 13 Dec 2026 01:35:30 GMT"
    infrahub.objects["InfraDevice"][1]["updated_at"] = "2026-12-13T01:40:00+00:00"
    objects = await _list()
    markers = [o.source_version["marker"] for o in objects]
    assert markers[0] == "2026-12-13T01:35:22.016835Z"
    # Later than the read's start, less the elapsed time and a second: the start.
    assert "2026-12-13T01:35:28.000000Z" <= markers[1] < "2026-12-13T01:35:30.000000Z"
    infrahub.date = None
    objects = await _list()
    assert all("marker" not in o.source_version for o in objects)


async def test_an_infrahub_without_the_delta_filter_is_read_in_full(infrahub, caplog):
    infrahub.no_delta_filter = True
    with caplog.at_level(logging.WARNING, logger=provider_module.__name__):
        objects = await _list(since="2026-12-13T02:00:00Z")
    assert len(objects) == 3
    assert all("marker" in o.source_version for o in objects)
    assert "does not filter by update time" in caplog.text
    queries = [r["query"] for r in infrahub.reads()]
    assert "node_metadata__updated_at__after" in queries[0]
    assert "node_metadata__updated_at__after" not in queries[1]


async def test_a_read_that_loses_the_delta_filter_part_way_fails_rather_than_skip(infrahub):
    """Offsets and the last id read come from the filtered list; carried over to the full
    one they would skip every object the filter left out before them."""
    infrahub.objects["InfraDevice"] = _many(6)

    def upgrade(kind, variables):
        if variables.get("offset", 0) > 0:
            infrahub.no_delta_filter = True

    infrahub.on_read = upgrade
    provider = _provider({"page_size": 2})
    since = "2026-12-13T01:00:00Z"
    with pytest.raises(InventoryProviderError) as raised:
        await _list(provider=provider, since=since)
    assert raised.value.envelope.code == ProviderErrorCode.UNAVAILABLE
    # The next read knows, and reads in full from the start: an object older than the
    # marker comes back too.
    infrahub.on_read = None
    infrahub.objects["InfraDevice"][0]["updated_at"] = "2026-12-12T00:00:00+00:00"
    infrahub.requests.clear()
    objects = await _list(provider=provider, since=since)
    assert {o.external_id for o in objects} == {_id(n) for n in range(1, 7)}
    reads = infrahub.reads()
    assert reads[0]["variables"]["offset"] == 0
    assert all("node_metadata__updated_at__after" not in r["query"] for r in reads)


async def test_a_refusal_is_matched_to_the_features_its_own_query_used(infrahub, monkeypatch):
    """Another read turned the metadata off while this one's query was on its way."""
    provider = _provider()
    mapping = await _mapping()
    real = infrahub.real
    refused: list[int] = []

    def answer(request):
        if request.url.path.startswith("/graphql/") and not refused:
            refused.append(1)
            provider._features.metadata = False
            provider._features.delta_filter = False
            message = "Cannot query field 'node_metadata' on type 'EdgedX'."
            return httpx.Response(200, json={"data": None, "errors": [{"message": message}]})
        return infrahub(request)

    monkeypatch.setattr(
        _http.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    objects = await provider.list_objects(
        DEVICES, context=_ctx("sync", object_mapping=mapping, since="2026-12-13T00:00:00Z")
    )
    assert len(objects) == 3


async def test_an_infrahub_without_node_metadata_sets_no_markers(infrahub, caplog):
    infrahub.no_metadata = True
    with caplog.at_level(logging.WARNING, logger=provider_module.__name__):
        objects = await _list(since="2026-12-13T02:00:00Z")
    assert len(objects) == 3
    assert all("marker" not in o.source_version for o in objects)
    assert "no delta markers" in caplog.text


@pytest.mark.parametrize(
    ("marker", "grace", "expected"),
    [
        ("2026-12-13T01:35:22.016835Z", 0, "2026-12-13T01:35:22.016834Z"),
        ("2026-12-13T01:35:22+01:00", 300, "2026-12-13T00:30:21.999999Z"),
        ("2026-12-13T01:35:22", 0, None),
        ("x" * 70, 0, None),
        ("0001-01-01T00:00:00Z", 300, "0001-01-01T00:00:00.000000Z"),
    ],
)
def test_since(marker, grace, expected):
    assert _since(marker, grace) == expected


def test_started_reads_the_date_header():
    headers = {"date": "Sun, 13 Dec 2026 01:35:30 GMT"}
    assert _started(headers, 0.2) == "2026-12-13T01:35:28.000000Z"
    assert _started({}, 0.2) is None
    assert _started({"date": "not a date"}, 0.2) is None
    assert _started({"date": "Sun, 13 Dec 2026 01:35:30 -0000"}, 0) is None
    assert _spell(datetime.fromisoformat("2026-12-13T02:00:00+01:00")) == (
        "2026-12-13T01:00:00.000000Z"
    )


# -- single objects ----------------------------------------------------------------------


async def test_get_object_reads_one_object_by_id(infrahub):
    infrahub.date = "Sun, 13 Dec 2026 01:00:00 GMT"
    mapping = await _mapping()
    obj = await _provider().get_object(
        DEVICES, _id(2).upper(), context=_ctx("get_object", object_mapping=mapping)
    )
    assert obj.external_id == _id(2)
    # One object: no earlier page to miss, so its marker is not capped.
    assert obj.source_version["marker"] == "2026-12-13T01:35:22.016835Z"
    read = infrahub.reads()[-1]
    assert read["variables"] == {"ids": [_id(2)]}


@pytest.mark.parametrize("external_id", ["987654321", _id(99), PRG])
async def test_get_object_of_nothing_or_another_kind_is_not_found(infrahub, external_id):
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object(
            DEVICES, external_id, context=_ctx("get_object", object_mapping=await _mapping())
        )
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


async def test_get_object_of_a_family_that_is_not_infrahubs_defers_to_the_sdk():
    with pytest.raises(InventoryProviderError):
        await _provider().get_object("device", "x", context=_ctx())


# -- failures ----------------------------------------------------------------------------


async def test_a_wrong_token_is_an_auth_failure_and_never_echoed(infrahub):
    provider = InfrahubInventoryProvider(
        provider_id="infrahub:primary",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(token="wrong-token-0123456789"),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects(DEVICES, context=_ctx("preview"))
    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.AUTH_FAILED
    assert "wrong-token-0123456789" not in json.dumps(envelope.to_dict())
    result = await provider.test_connection(context=_ctx("test_connection"))
    assert not result.ok and result.error and result.error["code"] == ProviderErrorCode.AUTH_FAILED


async def test_a_token_that_resolves_to_nothing_fails_before_any_request(infrahub):
    provider = InfrahubInventoryProvider(
        provider_id="infrahub:primary",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(token="  "),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.discover(context=_ctx("discover"))
    assert raised.value.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert infrahub.requests == []


@pytest.mark.parametrize(
    ("errors", "code"),
    [
        (
            [{"message": "attribute 'x' not defined", "extensions": {"code": 422}}],
            ProviderErrorCode.MALFORMED_QUERY,
        ),
        (
            [{"message": "nope", "extensions": {"code": "PERMISSION_DENIED"}}],
            ProviderErrorCode.AUTH_FAILED,
        ),
        ("something odd", ProviderErrorCode.MALFORMED_QUERY),
    ],
)
async def test_graphql_errors_keep_only_their_codes(infrahub, errors, code):
    mapping = await _mapping()
    infrahub.errors = errors
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(DEVICES, context=_ctx("sync", object_mapping=mapping))
    envelope = raised.value.envelope
    assert envelope.code == code
    assert "not defined" not in json.dumps(envelope.to_dict())


async def test_a_malformed_schema_list_fails_discovery(infrahub, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "NODES", {"not": "a list"})
    with pytest.raises(InventoryProviderError) as raised:
        await _discover()
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


def test_infrahub_detail_reads_both_error_shapes():
    assert _infrahub_detail({"errors": [{"message": " Invalid token "}]}) == "Invalid token"
    assert _infrahub_detail({"errors": ["Branch: x not found."]}) == "Branch: x not found."
    assert _infrahub_detail({"errors": [{"message": 3}]}) is None
    assert _infrahub_detail([]) is None


# -- connection test ---------------------------------------------------------------------


async def test_connection_names_the_version(infrahub):
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert result.ok
    assert result.message == "Infrahub 1.12.5 connection succeeded"
    assert result.safe_details == {"version": "1.12.5"}


async def test_connection_reports_a_missing_branch(infrahub):
    result = await _provider({"branch": "gone"}).test_connection(context=_ctx("test_connection"))
    assert not result.ok
    assert "no branch 'gone'" in result.message
    assert result.safe_details["branches"] == ["feature/x", "main"]


async def test_connection_reports_a_malformed_branch_list(infrahub, monkeypatch):
    def answer(request):
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"data": {"Branch": None}})
        return infrahub(request)

    real = infrahub.real
    monkeypatch.setattr(
        _http.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(answer), **kw),
    )
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert (
        not result.ok
        and result.error
        and result.error["code"] == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    )
    infrahub.errors = [{"message": "denied", "extensions": {"code": "PERMISSION_DENIED"}}]

    def refusing(request):
        if request.url.path == "/graphql":
            return httpx.Response(200, json={"errors": infrahub.errors})
        return infrahub(request)

    monkeypatch.setattr(
        _http.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(refusing), **kw),
    )
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert not result.ok and result.error and result.error["code"] == ProviderErrorCode.AUTH_FAILED
