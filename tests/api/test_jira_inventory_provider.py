# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Jira Assets inventory provider: discovery, AQL reads, paging, mapping, bindings, config.

The HTTP hardening (caps, retries, origin pinning) is tested once for every provider
in ``test_http_sources.py``; this module covers what is Jira's own.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from hegemony_inventory_jira import _http, build_jira_provider, provider as provider_module
from hegemony_inventory_jira.bindings import plan_bindings
from hegemony_inventory_jira.config import JiraProviderConfig, aql_quote, check_aql_clause
from hegemony_inventory_jira.naming import assign_keys, family_id, slug
from hegemony_inventory_jira.provider import JiraInventoryProvider, _jira_detail, _since
from hegemony_inventory_sdk import (
    Capability,
    InventoryLimits,
    InventoryProviderError,
    ObjectFieldMapping,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
)
from tests.inventory_fakes import FakePlatformServices

SITE = "https://example.atlassian.net"
WS = "ws-0123"
ASSETS = f"/gateway/api/jsm/assets/workspace/{WS}/v1"
TOKEN_REF = "{{ secret('vault://inventory/jira/api-token') }}"
TOKEN = "jira-api-token-0123456789"
USER = "inventory@example.com"
BASIC = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()


def _provider(
    config: dict[str, Any] | None = None, *, max_pages: int = 100
) -> JiraInventoryProvider:
    return JiraInventoryProvider(
        provider_id="jira:primary",
        config={"url": SITE, "username": USER, "api_token_ref": TOKEN_REF, **(config or {})},
        services=FakePlatformServices(
            token=TOKEN,
            provider_id="jira:primary",
            provider_type="jira",
            limits=InventoryLimits(
                max_provider_pages=max_pages, max_run_targets=1000, max_preview_devices=500
            ),
        ),
    )


def _ctx(operation: str = "op", **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id="jira:primary", operation=operation, **extra)


# -- a mock Assets workspace -----------------------------------------------------------


def _attr(ident: int, name: str, **extra: Any) -> dict[str, Any]:
    return {"id": str(ident), "name": name, "type": 0, "defaultType": {"id": 0}, **extra}


def _system(ident: int, name: str) -> dict[str, Any]:
    return _attr(ident, name, system=True)


def _ref(ident: int, name: str, target: int, schema: int = 34, **extra: Any) -> dict[str, Any]:
    return {
        "id": str(ident),
        "name": name,
        "type": 1,
        "referenceObjectTypeId": str(target),
        "referenceObjectType": {"id": str(target), "objectSchemaId": str(schema)},
        **extra,
    }


SCHEMAS = [
    {"id": "34", "objectSchemaKey": "HNET", "name": "Hegemony Network"},
    {"id": "1", "objectSchemaKey": "HEG", "name": "IT assets"},
]
TYPES = {
    "34": [
        {"id": "12", "name": "Location"},
        {"id": "15", "name": "Network Device", "description": "Routers and switches"},
        {"id": "16", "name": "Abstract Thing", "abstractObjectType": True},
    ],
    "1": [{"id": "3", "name": "Owner"}, {"id": "4", "name": "Network Device"}],
}
ATTRIBUTES = {
    "12": [
        _system(1, "Key"),
        _attr(2, "Name", label=True),
        _attr(3, "Code"),
        _attr(4, "Address"),
        _ref(5, "Parent", 12),
    ],
    "15": [
        _system(10, "Key"),
        _system(11, "Created"),
        _attr(12, "Name"),
        _attr(13, "Hostname"),
        _attr(14, "Management IPv4", defaultType={"id": 11}),
        _attr(15, "Management IPv6"),
        _attr(16, "Status", type=7),
        _ref(17, "Location", 12),
        _ref(18, "Owner", 3, schema=1),
        _attr(19, "Ports", defaultType={"id": 1}),
        _attr(20, "Weight", defaultType={"id": 3}),
        _attr(21, "Managed", defaultType={"id": 2}),
        _attr(22, "Tags", maximumCardinality=-1),
        _attr(23, "Serial Number"),
        _attr(24, "Platform"),
        _attr(25, "Role", defaultType={"id": 10}),
        _attr(26, "Admins", type=2),
    ],
    "3": [_attr(30, "Name")],
    "4": [_attr(40, "Name")],
}


def _values(attribute: int, *values: dict[str, Any]) -> dict[str, Any]:
    return {"objectTypeAttributeId": str(attribute), "objectAttributeValues": list(values)}


def _device(ident: int, **overrides: Any) -> dict[str, Any]:
    item = {
        "id": str(ident),
        "objectKey": f"HNET-{ident}",
        "label": f"edge-{ident}",
        "created": "2026-12-11T19:32:22.487Z",
        "updated": "2026-12-11T19:40:00.000Z",
        "objectType": {"id": "15"},
        "attributes": [
            _values(10, {"value": f"HNET-{ident}"}),
            _values(12, {"value": f"edge-{ident}"}),
            _values(13, {"value": f"edge-{ident}.example.net"}),
            _values(14, {"value": f"192.0.2.{ident}"}),
            _values(16, {"status": {"id": "2", "name": "Active"}, "displayValue": "Active"}),
            _values(17, {"referencedObject": {"id": "3", "label": "Amsterdam DC"}}),
            _values(18, {"referencedObject": {"id": "90", "label": "Network team"}}),
            _values(19, {"value": "48"}),
            _values(20, {"value": "1.5"}),
            _values(21, {"value": "true"}),
            _values(22, {"value": "core"}, {"value": "edge"}),
            _values(26, {"displayValue": "Jane Admin", "value": "account-1"}),
            _values(999, {"value": "an attribute nobody defined"}),
        ],
    }
    item.update(overrides)
    return item


class MockAssets:
    """A mock Jira site serving one Assets workspace; records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.objects: dict[str, list[dict[str, Any]]] = {"15": [], "12": []}
        #: Overrides for one path: a body, or a callable taking the request.
        self.routes: dict[str, Any] = {}
        #: How many objects one AQL page holds at most, whatever is asked.
        self.cap: int | None = None
        self.is_last: bool | None = True
        self.send_total = True
        #: Send isLast and hasMoreResults as the strings Atlassian documents.
        self.flags_as_text = False
        #: Send hasMoreResults, and cap total as Assets does at this many.
        self.has_more: bool | None = None
        self.total_cap: int | None = None
        #: Answer in id order, as Assets' key order does; off to test a bad order.
        self.sort = True
        #: Called with each AQL query before it is answered, to change data mid-read.
        self.on_query: Any = None
        #: The Date header of AQL answers: Jira's clock, which caps a paged read's
        #: markers. Later than every object here unless a test moves it; None sends none.
        self.date: str | None = "Wed, 30 Dec 2026 12:00:00 GMT"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("Authorization") not in (BASIC, f"Bearer {TOKEN}"):
            # Echo what was sent, as a gateway might: the reader must mask it.
            sent = request.headers.get("Authorization", "")
            token = base64.b64decode(sent.removeprefix("Basic ")).decode().partition(":")[2]
            return httpx.Response(401, json={"errorMessages": [f"Bad token {token} {sent}"]})
        path = request.url.path
        if path in self.routes:
            answer = self.routes[path]
            return answer(request) if callable(answer) else httpx.Response(200, json=answer)
        if path == "/rest/servicedeskapi/assets/workspace":
            return httpx.Response(200, json={"values": [{"workspaceId": WS}]})
        if not path.startswith(ASSETS + "/"):
            return httpx.Response(404, json={"errorMessages": ["no such page"]})
        rest = path[len(ASSETS) + 1 :]
        if rest == "objectschema/list":
            start = int(request.url.params["startAt"])
            page = SCHEMAS[start : start + 1]
            return httpx.Response(
                200, json={"values": page, "total": len(SCHEMAS), "isLast": start + 1 >= 2}
            )
        if match := re.fullmatch(r"objectschema/(\d+)/objecttypes/flat", rest):
            return httpx.Response(200, json=TYPES.get(match[1], []))
        if match := re.fullmatch(r"objecttype/(\d+)/attributes", rest):
            return httpx.Response(200, json=ATTRIBUTES.get(match[1], []))
        if rest == "object/aql" and request.method == "POST":
            return self._aql(request)
        return httpx.Response(404, json={"errorMessages": ["not found"]})

    def _aql(self, request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["qlQuery"]
        type_id = re.match(r"objectTypeId = (\d+)", query)
        object_id = re.search(r"objectId = (\d+)", query)
        rows = self.objects.get(type_id[1] if type_id else "", [])
        if object_id:
            rows = [row for row in rows if row["id"] == object_id[1]]
        if after := re.search(r"objectId > (\d+)", query):
            rows = [row for row in rows if int(row["id"]) > int(after[1])]
        if since := re.search(r'Updated >= "([^"]+)"', query):
            # As Assets does for a zoned time: the instant, whatever zone it is written in.
            start = datetime.fromisoformat(since[1])
            rows = [row for row in rows if datetime.fromisoformat(row["updated"]) >= start]
        if self.sort:
            rows = sorted(rows, key=lambda row: int(row["id"]))
        if self.on_query is not None:
            self.on_query(query)
        start = int(request.url.params["startAt"])
        size = int(request.url.params["maxResults"])
        if self.cap:
            size = min(size, self.cap)
        page = rows[start : start + size]
        body: dict[str, Any] = {"values": page, "objectTypeAttributes": []}
        done = start + len(page) >= len(rows)
        if self.send_total:
            body["total"] = min(len(rows), self.total_cap or len(rows))
        if self.is_last is not None:
            body["isLast"] = done if self.is_last else False
        if self.has_more is not None:
            # As a live site does: true only past the 1000-object cap, else false.
            body["hasMoreResults"] = bool(self.has_more) and not done
        if self.flags_as_text:
            for flag in ("isLast", "hasMoreResults"):
                if flag in body:
                    body[flag] = str(body[flag]).lower()
        headers = {"Date": self.date} if self.date is not None else {}
        return httpx.Response(200, json=body, headers=headers)

    def aql_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.endswith("/object/aql")]

    def queries(self) -> list[str]:
        return [json.loads(r.content)["qlQuery"] for r in self.aql_requests()]


@pytest.fixture
def assets(monkeypatch) -> MockAssets:
    mock = MockAssets()
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(mock), **kwargs)

    monkeypatch.setattr(_http.httpx, "AsyncClient", factory)
    return mock


async def _discover(provider: JiraInventoryProvider | None = None):
    return await (provider or _provider({"schemas": ["HNET"]})).discover(context=_ctx("discover"))


async def _mapping(object_type: str = "jira.hnet.network_device") -> ObjectFieldMapping:
    return (await _discover()).mappings[object_type]


# -- names ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Network Device", "network_device"),
        ("  IPv4 (mgmt) ", "ipv4_mgmt"),
        ("Série-Nº", "s_rie_n"),
        ("---", ""),
        ("x" * 80, "x" * 60),
    ],
)
def test_names_become_keys(name, expected):
    assert slug(name) == expected


def test_a_long_collision_key_survives_slug():
    long = "x" * 70
    keys = assign_keys([{"id": "1", "name": long}, {"id": "31", "name": long + "!"}])
    assert keys["1"] == "x" * 60
    assert keys["31"] == "x" * 57 + "_31"
    assert slug(keys["31"]) == keys["31"]


def test_a_taken_long_collision_key_still_finds_a_free_one():
    keys = assign_keys(
        [
            {"id": "1", "name": "x" * 60},
            {"id": "2", "name": "x" * 57 + "_31"},
            {"id": "31", "name": "x" * 70},
        ]
    )
    assert keys["31"] == "x" * 54 + "_31_31"
    assert len(set(keys.values())) == 3
    assert all(slug(key) == key for key in keys.values())


def test_many_taken_retries_still_give_a_key_that_fits():
    """Past the repeats that fit, retries number themselves and stay within 60."""
    from hegemony_inventory_jira.naming import _retry

    stem = "x" * 70
    items = [{"id": "1", "name": stem}]
    # Older items take every candidate id 999 would try first: repeats and numbered.
    items += [{"id": str(1 + n), "name": _retry(stem, "999", n)} for n in range(1, 40)]
    items.append({"id": "999", "name": stem})
    keys = assign_keys(items)
    assert len(set(keys.values())) == len(items)
    assert all(len(key) <= 60 and slug(key) == key for key in keys.values())
    assert keys["999"] == _retry(stem, "999", 40) == "x" * 53 + "_999_40"


def test_keys_stay_unique_and_the_oldest_keeps_the_plain_one():
    keys = assign_keys(
        [
            {"id": "9", "name": "IP Address"},
            {"id": "3", "name": "IP-Address"},
            {"id": "4", "name": "---"},
            {"id": "5", "name": "Created"},
            {"id": "6", "name": "ip_address 9"},
        ],
        reserved={"created"},
    )
    assert keys == {
        "3": "ip_address",
        "4": "a_4",
        "5": "created_5",
        "6": "ip_address_9",
        "9": "ip_address_9_9",
    }


def test_family_ids_carry_the_schema_key():
    assert family_id("HNET", "network_device") == "jira.hnet.network_device"


# -- config -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"username": None},
        {"url": "http://jira.example"},
        {"api_token_ref": "plain-token"},
        {"username": "a:b"},
        {"schemas": ["HN-ET"]},
        {"status_map": {"closed": "gone"}},
        {"field_map": {"nope": "x"}},
        {"inventory_filter": {"queries": {"network_device": "Status = 1"}}},
        {"inventory_filter": {"queries": {"jira.hnet.network_device": "x) OR (y"}}},
        {"workspace_id": "../other"},
    ],
)
def test_bad_config_is_refused(config):
    base = {"url": SITE, "username": USER, "api_token_ref": TOKEN_REF}
    with pytest.raises(ValidationError):
        JiraProviderConfig.model_validate({**base, **config})


def test_config_is_normalized():
    config = JiraProviderConfig.model_validate(
        {
            "url": "http://jira.internal",
            "allow_insecure_auth": True,
            "auth_type": "bearer",
            "username": "  ",
            "api_token_ref": "vault://jira/token",
            "schemas": ["hnet", "HNET", "heg"],
            "status_map": {" Retired ": "DISABLED", "": "active"},
            "field_map": {"access_config.ssh.username_ref": " SSH User ", "": "x"},
            "inventory_filter": {"queries": {"jira.hnet.vlan": "  ", "jira.hnet.x": " a = 1 "}},
        }
    )
    assert config.username is None
    assert config.api_token_ref == "{{ secret('vault://jira/token') }}"
    assert config.schemas == ["HNET", "HEG"]
    assert config.status_map == {"retired": "disabled"}
    assert config.field_map == {"access_config.ssh.username_ref": "SSH User"}
    assert config.inventory_filter.queries == {"jira.hnet.x": "a = 1"}


@pytest.mark.parametrize(
    "clause",
    [
        'Name = "a)" AND (Status = "x")',
        'Name = "say \\"hi\\" (twice)"',
        '((Status = "Active"))',
        'Name = "order by Key"',
    ],
)
def test_filters_that_stay_inside_their_parentheses_are_kept(clause):
    assert check_aql_clause(clause) == clause


@pytest.mark.parametrize(
    "clause",
    [
        "",
        'Status = "Active") OR (objectSchemaId = 1',
        "(Status = 1",
        'Name = "open',
        'Name = "x\\',
        'Status = "Active" order by Name',
        "Status = 1\x00",
    ],
)
def test_filters_that_could_widen_the_read_are_refused(clause):
    with pytest.raises(ValueError):
        check_aql_clause(clause)


@pytest.mark.parametrize("value", ['a"b', "a\\b", "a\nb"])
def test_values_aql_would_read_specially_are_refused(value):
    with pytest.raises(ValueError):
        aql_quote(value)


# -- discovery and bindings ---------------------------------------------------------------


async def test_discovery_makes_a_family_of_every_concrete_type(assets):
    result = await _discover()
    assert [spec.id for spec in result.object_types] == [
        "jira.hnet.location",
        "jira.hnet.network_device",
    ]
    assert result.warnings == ()
    device = next(spec for spec in result.object_types if spec.id == "jira.hnet.network_device")
    assert device.display_name == "Network Device"
    assert device.group == "Jira Assets: Hegemony Network"
    assert device.description == "Routers and switches"
    props = device.field_schema["properties"]
    assert "key" not in props and "created" in props
    assert props["ports"]["type"] == "integer"
    assert props["weight"]["type"] == "number"
    assert props["managed"]["type"] == "boolean"
    assert props["tags"] == {"type": "array", "items": {"type": "string"}, "title": "Tags"}
    assert {(r.rel, r.target_object_type) for r in device.relationships} == {
        ("location", "jira.hnet.location"),
        ("owner", "jira.heg.owner"),
    }
    mapping = result.mappings["jira.hnet.network_device"]
    assert mapping.source == {"schema_id": "34", "schema_key": "HNET", "object_type_id": "15"}
    assert mapping.field_map["management_ipv4"] == "attrs.management_ipv4"
    # A reference into an unread schema still names its family, by reading that
    # schema's types; its attributes are not read.
    assert not any("objecttype/3/" in str(r.url) for r in assets.requests)


async def test_discovery_binds_the_named_device_and_site_types(assets):
    result = await _discover()
    device, site = result.bindings
    assert device.target == "device" and device.object_type == "jira.hnet.network_device"
    assert device.hostname == "management_ipv4"
    assert device.hostname_fallbacks == ("management_ipv6",)
    assert device.device_hostname == "hostname"
    assert device.site_edge == "location"
    assert device.maintenance_state == "status"
    assert device.maintenance_state_map["closed"] == "disabled"
    assert device.maintenance_state_map["*"] == "active"
    assert device.tags == {"role": "role"}
    assert device.transforms["maintenance_state"] == ("lower",)
    assert site.target == "site" and site.object_type == "jira.hnet.location"
    assert site.parent_edge == "parent" and site.location == "address"
    assert site.external_id_prefix == "jira.hnet.location:"


async def test_every_schema_is_read_when_none_is_named(assets):
    result = await _discover(_provider())
    assert {spec.id for spec in result.object_types} == {
        "jira.hnet.location",
        "jira.hnet.network_device",
        "jira.heg.owner",
        "jira.heg.network_device",
    }
    # Two schemas have a Network Device: the plain name binds neither.
    assert [binding.target for binding in result.bindings] == ["site"]
    assert any(
        "matches jira.heg.network_device, jira.hnet.network_device" in w for w in result.warnings
    )


async def test_a_qualified_type_name_picks_one_schema(assets):
    provider = _provider({"device": {"object_type": "HEG/Network Device"}, "sites": []})
    result = await _discover(provider)
    assert [binding.object_type for binding in result.bindings] == ["jira.heg.network_device"]


async def test_unknown_schemas_and_types_are_warned_about(assets):
    provider = _provider(
        {
            "schemas": ["HNET", "GONE"],
            "device": {"object_type": "Router"},
            "sites": [{"object_type": "Rack"}],
        }
    )
    result = await _discover(provider)
    assert result.bindings == ()
    assert len(result.warnings) == 3
    assert "GONE" in result.warnings[0]


@pytest.fixture
def colliding_names(monkeypatch):
    """Two device attributes whose names make one key; the newer one gets its id."""
    renamed = [
        *[a for a in ATTRIBUTES["15"] if a["id"] != "14"],
        _attr(14, "Management-IPv4"),
        _attr(31, "Management IPv4", defaultType={"id": 11}),
    ]
    monkeypatch.setitem(ATTRIBUTES, "15", renamed)


async def test_a_name_whose_key_has_its_id_added_is_warned_about(assets, colliding_names):
    result = await _discover()
    mapping = result.mappings["jira.hnet.network_device"]
    assert mapping.field_map["management_ipv4"] == "attrs.management_ipv4"
    assert mapping.field_map["management_ipv4_31"] == "attrs.management_ipv4_31"
    # The binding reads management_ipv4, which is the older "Management-IPv4".
    assert result.bindings[0].hostname == "management_ipv4"
    assert result.warnings == (
        "jira.hnet.network_device: attribute 'Management IPv4' is stored as "
        "'management_ipv4_31', but the name reads 'management_ipv4'; write "
        "'management_ipv4_31' in the config instead",
    )


async def test_a_binding_may_name_the_key_itself(assets, colliding_names):
    provider = _provider(
        {"schemas": ["HNET"], "device": {"management_address": "management_ipv4_31"}}
    )
    result = await _discover(provider)
    assert result.bindings[0].hostname == "management_ipv4_31"
    assert result.warnings == ()


async def test_a_type_name_whose_key_has_its_id_added_is_warned_about(assets, monkeypatch):
    monkeypatch.setitem(TYPES, "34", [*TYPES["34"], {"id": "40", "name": "Network-Device"}])
    provider = _provider({"schemas": ["HNET"], "device": {"object_type": "HNET/Network-Device"}})
    result = await _discover(provider)
    assert "jira.hnet.network_device_40" in result.mappings
    # The name reads the older type, so discovery says which key to write.
    assert result.bindings[0].object_type == "jira.hnet.network_device"
    assert (
        "object type 'HNET/Network-Device' is stored as 'jira.hnet.network_device_40', but "
        "the name reads another family; write 'HNET/network_device_40' in the config instead"
    ) in result.warnings
    keyed = _provider({"schemas": ["HNET"], "device": {"object_type": "HNET/network_device_40"}})
    result = await _discover(keyed)
    assert result.bindings[0].object_type == "jira.hnet.network_device_40"
    assert not any("is stored as" in w for w in result.warnings)


async def test_a_bare_type_name_suggests_its_schema_key(assets, monkeypatch):
    monkeypatch.setitem(TYPES, "34", [*TYPES["34"], {"id": "41", "name": "Location-"}])
    provider = _provider({"schemas": ["HNET"], "sites": [{"object_type": "Location-"}]})
    result = await _discover(provider)
    assert result.bindings[1].object_type == "jira.hnet.location"
    assert (
        "object type 'Location-' is stored as 'jira.hnet.location_41', but the name reads "
        "another family; write 'HNET/location_41' in the config instead"
    ) in result.warnings


async def test_a_site_name_in_two_schemas_binds_neither(assets, monkeypatch):
    monkeypatch.setitem(TYPES, "1", [*TYPES["1"], {"id": "5", "name": "Location"}])
    provider = _provider({"device": {"object_type": "HNET/Network Device"}})
    result = await _discover(provider)
    assert [binding.target for binding in result.bindings] == ["device"]
    assert any(
        "site object type 'Location' matches jira.heg.location, jira.hnet.location" in w
        for w in result.warnings
    )


@pytest.mark.parametrize("name", ["HNET/LAN/WAN", "LAN/WAN", "hnet/lan_wan"])
async def test_a_type_name_may_hold_a_slash(assets, monkeypatch, name):
    monkeypatch.setitem(TYPES, "34", [*TYPES["34"], {"id": "42", "name": "LAN/WAN"}])
    provider = _provider(
        {
            "schemas": ["HNET"],
            "device": {"object_type": None},
            "sites": [{"object_type": name, "parent": None, "address": None}],
        }
    )
    result = await _discover(provider)
    assert [b.object_type for b in result.bindings] == ["jira.hnet.lan_wan"]
    assert result.warnings == ()


async def test_a_bare_site_name_does_not_fall_through_to_the_other_schema(assets, monkeypatch):
    monkeypatch.setitem(TYPES, "1", [*TYPES["1"], {"id": "5", "name": "Location"}])
    provider = _provider(
        {
            "device": {"object_type": "HNET/Network Device"},
            "sites": [{"object_type": "HNET/Location"}, {"object_type": "Location"}],
        }
    )
    result = await _discover(provider)
    assert [b.object_type for b in result.bindings] == [
        "jira.hnet.network_device",
        "jira.hnet.location",
    ]
    assert any("site object type 'Location' matches" in w for w in result.warnings)


async def test_site_names_are_checked_from_the_entry_that_bound(assets, monkeypatch):
    monkeypatch.setitem(TYPES, "1", [*TYPES["1"], {"id": "5", "name": "Location"}])
    provider = _provider(
        {
            "device": {"object_type": "HNET/Network Device"},
            "sites": [
                {"object_type": "Location", "address": "Address"},
                {"object_type": "HNET/Location", "address": "Street"},
            ],
        }
    )
    result = await _discover(provider)
    assert "jira.hnet.location has no attribute 'Street'" in result.warnings


async def test_a_filter_for_a_family_discovery_did_not_find_stops_discovery(assets):
    """A filter whose family is gone must not let a sync run without its scope."""
    provider = _provider(
        {
            "schemas": ["HNET"],
            "inventory_filter": {
                "queries": {
                    "jira.hnet.network_device": '"Status" = "Active"',
                    "jira.hnet.router": '"Status" = "Active"',
                }
            },
        }
    )
    with pytest.raises(InventoryProviderError) as raised:
        await _discover(provider)
    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert "jira.hnet.router" in envelope.message
    assert envelope.safe_details == {"families": ["jira.hnet.router"]}


async def test_filters_that_all_match_keep_discovery_clean(assets):
    provider = _provider(
        {
            "schemas": ["HNET"],
            "inventory_filter": {"queries": {"jira.hnet.network_device": '"Status" = "Active"'}},
        }
    )
    assert (await _discover(provider)).warnings == ()


async def test_a_binding_naming_a_missing_attribute_is_warned_about(assets):
    provider = _provider(
        {
            "schemas": ["HNET"],
            "device": {"serial": "Serial No"},
            "sites": [{"object_type": "Location", "address": "Street"}],
            "field_map": {"access_config.ssh.username_ref": "SSH User"},
        }
    )
    result = await _discover(provider)
    assert result.warnings == (
        "jira.hnet.network_device has no attribute 'Serial No'",
        "jira.hnet.network_device has no attribute 'SSH User'",
        "jira.hnet.location has no attribute 'Street'",
    )


def test_bindings_follow_the_current_config():
    config = JiraProviderConfig.model_validate(
        {
            "url": SITE,
            "username": USER,
            "api_token_ref": TOKEN_REF,
            "device": {
                "object_type": "Network Device",
                "management_address": "Address",
                "management_address_fallbacks": [],
                "hostname": None,
                "site": None,
                "status": None,
                "platform": None,
                "serial": None,
                "role": None,
            },
            "sites": [{"object_type": "Location", "parent": None, "address": None}],
            "field_map": {
                "access_config.ssh.username_ref": "SSH User",
                "access_config.ssh.allow_legacy_ssh": "Legacy SSH",
            },
            "default_access_config": {"ssh": {"port": 2222}},
        }
    )
    device, site = plan_bindings(
        config, object_types=["jira.a.network_device", "jira.a.location"]
    ).bindings
    assert device.hostname == "address"
    assert device.maintenance_state is None and device.maintenance_state_map == {}
    assert device.tags == {}
    assert device.secret_refs == {"ssh.username_ref": "ssh_user"}
    assert device.access_flags == {"ssh.allow_legacy_ssh": "legacy_ssh"}
    assert device.default_access_config == {"ssh": {"port": 2222}}
    assert site.parent_edge is None
    provider = _provider({"device": {"object_type": None}})
    assert [b.target for b in provider.configured_projection_bindings(["jira.a.location"])] == [
        "site"
    ]


# -- reading ----------------------------------------------------------------------------


async def test_records_map_attributes_edges_and_links(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(13)]
    provider = _provider({"public_url": "https://jira.example.com/"})
    [device] = await provider.list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert device.external_id == "13"
    assert device.name == "edge-13"
    assert device.attributes["object_key"] == "HNET-13"
    assert device.attributes["management_ipv4"] == "192.0.2.13"
    assert device.attributes["management_ipv6"] is None
    assert device.attributes["status"] == "Active"
    assert device.attributes["location"] == "Amsterdam DC"
    assert device.attributes["ports"] == 48
    assert device.attributes["weight"] == 1.5
    assert device.attributes["managed"] is True
    assert device.attributes["tags"] == ["core", "edge"]
    assert device.attributes["admins"] == "Jane Admin"
    assert device.attributes["platform"] is None
    assert {(r.rel, r.target_external_id) for r in device.relationships} == {
        ("location", "3"),
        ("owner", "90"),
    }
    assert device.descriptive["provider_url"] == "https://jira.example.com/jira/assets/object/13"


@pytest.mark.parametrize(
    ("attribute", "raw", "expected"),
    [
        (19, {"value": 7}, 7),
        (19, {"value": "seven"}, None),
        (20, {"value": "x"}, None),
        (21, {"value": False}, False),
        (21, {"value": "maybe"}, None),
        (16, {"displayValue": "no status object"}, None),
        (17, {"displayValue": "no reference"}, None),
        (13, {"value": 5}, "5"),
    ],
)
async def test_odd_values_are_read_as_none_or_converted(assets, attribute, raw, expected):
    mapping = await _mapping()
    key = {19: "ports", 20: "weight", 21: "managed", 16: "status", 17: "location", 13: "hostname"}
    assets.objects["15"] = [_device(13, attributes=[_values(attribute, raw), "junk"])]
    [device] = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert device.attributes[key[attribute]] == expected
    if attribute == 17:
        assert device.relationships == ()


async def test_a_read_sends_the_credentials_and_a_scoped_ordered_query(assets):
    mapping = await _mapping()
    assets.requests.clear()
    provider = _provider(
        {
            "page_size": 50,
            "inventory_filter": {"queries": {"jira.hnet.network_device": 'Status = "Active"'}},
        }
    )
    await provider.list_objects(
        "jira.hnet.network_device",
        {"status": "Active", "location": ["Amsterdam DC", "Lab"], "platform": None, "tags": []},
        context=_ctx(object_mapping=mapping),
    )
    assert assets.queries() == [
        'objectTypeId = 15 AND (Status = "Active") AND "Location" IN ("Amsterdam DC", "Lab") '
        'AND "Status" = "Active" order by Key asc'
    ]
    request = assets.aql_requests()[0]
    assert request.headers["Authorization"] == BASIC
    assert request.headers["Content-Type"] == "application/json"
    assert parse_qs(urlsplit(str(request.url)).query) == {
        "startAt": ["0"],
        "maxResults": ["50"],
        "includeAttributes": ["true"],
    }
    # The workspace is looked up once per operation.
    lookups = [r for r in assets.requests if "servicedeskapi" in r.url.path]
    assert len(lookups) == 1


async def test_bearer_and_a_configured_workspace(assets):
    mapping = await _mapping()
    assets.requests.clear()
    provider = _provider({"auth_type": "bearer", "username": None, "workspace_id": WS})
    await provider.list_objects("jira.hnet.network_device", context=_ctx(object_mapping=mapping))
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in assets.requests)
    assert not any("servicedeskapi" in r.url.path for r in assets.requests)


@pytest.mark.parametrize(
    "query",
    [{"nope": "x"}, {"status": 'Act"ive'}, {"hostname": ["a\\b"]}],
)
async def test_a_query_aql_cannot_take_is_malformed(assets, query):
    mapping = await _mapping()
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(
            "jira.hnet.network_device", query, context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY


async def test_a_query_on_the_key_uses_the_key_attribute(assets):
    mapping = await _mapping()
    await _provider().list_objects(
        "jira.hnet.network_device", {"object_key": "HNET-13"}, context=_ctx(object_mapping=mapping)
    )
    assert assets.queries()[-1] == 'objectTypeId = 15 AND "Key" = "HNET-13" order by Key asc'


async def test_pages_are_keyed_by_the_last_object_id(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in (5, 1, 4, 2, 3)]
    pages = [
        [d.external_id for d in page]
        async for page in _provider({"page_size": 2}).iter_object_pages(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    ]
    assert pages == [["1", "2"], ["3", "4"], ["5"]]
    assert [int(r.url.params["startAt"]) for r in assets.aql_requests()] == [0, 0, 0]
    keys = [re.findall(r"objectId > \d+", q) for q in assets.queries()]
    assert keys == [[], ["objectId > 2"], ["objectId > 4"]]
    assert all(q.endswith(" order by Key asc") for q in assets.queries())


async def test_an_object_deleted_during_a_read_does_not_hide_a_live_one(assets):
    """With offsets, deleting object 1 after page one moved object 3 out of reach."""
    mapping = await _mapping()
    rows = [_device(i) for i in range(1, 6)]
    assets.objects["15"] = rows

    def delete_first(query: str) -> None:
        if "objectId >" in query and rows and rows[0]["id"] == "1":
            rows.pop(0)

    assets.on_query = delete_first
    found = await _provider({"page_size": 2}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert [d.external_id for d in found] == ["1", "2", "3", "4", "5"]


async def test_a_repeated_boundary_object_is_kept_once(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(1), _device(2)]
    assets.routes[f"{ASSETS}/object/aql"] = lambda request: httpx.Response(
        200,
        json={
            "values": [_device(2), _device(3)]
            if "objectId >" in json.loads(request.content)["qlQuery"]
            else [_device(1), _device(2)],
            "isLast": "objectId >" in json.loads(request.content)["qlQuery"],
        },
    )
    found = await _provider({"page_size": 2}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert [d.external_id for d in found] == ["1", "2", "3"]


async def test_objects_out_of_id_order_fail_the_read(assets):
    """A key order that does not follow the id would leave gaps: refuse it."""
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in (1, 3, 2)]
    assets.sort = False
    assets.is_last = False
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 3}).list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


@pytest.mark.parametrize(("is_last", "send_total"), [(None, True), (None, False), (False, True)])
async def test_without_is_last_the_total_or_a_short_page_ends_the_read(assets, is_last, send_total):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 6)]
    assets.is_last = is_last
    assets.send_total = send_total
    # Without either, a page shorter than asked is the last, so Assets must not cap.
    assets.cap = 2 if send_total else None
    found = await _provider({"page_size": 3}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert [d.external_id for d in found] == ["1", "2", "3", "4", "5"]


async def test_text_flags_and_a_capped_total_do_not_end_the_read_early(assets):
    """Assets caps total at 1000 and documents isLast as a string."""
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 8)]
    assets.flags_as_text = True
    found = await _provider({"page_size": 2}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert len(found) == 7
    assert len(assets.aql_requests()) == 4


async def test_has_more_results_false_does_not_end_the_read(assets):
    """A live site sends hasMoreResults false on page one of three: isLast decides."""
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 6)]
    assets.has_more = False
    found = await _provider({"page_size": 2}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert len(found) == 5


@pytest.mark.parametrize("is_last", [None, False])
async def test_has_more_results_decides_when_the_total_is_capped(assets, monkeypatch, is_last):
    mapping = await _mapping()
    rows = [_device(i) for i in range(1, 1206)]
    assets.objects["15"] = rows
    assets.is_last = is_last
    assets.has_more = True
    assets.total_cap = 1000
    found = await _provider({"page_size": 500}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert len(found) == 1205


async def test_a_total_of_1000_without_flags_reads_until_a_short_page(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 1206)]
    assets.is_last = None
    assets.total_cap = 1000
    found = await _provider({"page_size": 500}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert len(found) == 1205


@pytest.mark.parametrize(
    "entry",
    [
        {"objectTypeAttributeId": "13", "objectAttributeValues": None},
        {"objectTypeAttributeId": "13"},
        {"objectTypeAttributeId": "13", "objectAttributeValues": []},
    ],
    ids=["null", "absent", "empty"],
)
async def test_null_absent_or_empty_values_leave_the_attribute_unset(assets, entry):
    """JSON null, like a missing key or an empty list, says the attribute holds nothing."""
    mapping = await _mapping()
    assets.objects["15"] = [_device(1, attributes=[entry])]
    [found] = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert found.attributes["hostname"] is None


async def test_attribute_values_that_are_not_a_list_are_a_schema_error(assets):
    mapping = await _mapping()
    assets.objects["15"] = [
        _device(1, attributes=[{"objectTypeAttributeId": "13", "objectAttributeValues": 1}])
    ]
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


async def test_an_empty_family_is_one_search(assets):
    mapping = await _mapping()
    assert (
        await _provider().list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
        == []
    )
    assert len(assets.aql_requests()) == 1


async def test_the_page_limit_raises_rather_than_truncating(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 6)]
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 1}, max_pages=2).list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_limit_reads_no_more_than_it_shows(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i) for i in range(1, 6)]
    found = await _provider().list_objects(
        "jira.hnet.network_device", limit=2, context=_ctx(object_mapping=mapping)
    )
    assert [d.external_id for d in found] == ["1", "2"]
    assert assets.aql_requests()[-1].url.params["maxResults"] == "2"


@pytest.mark.parametrize(
    "body",
    [[], {"values": "x"}, {"values": [1]}, {"values": [{"id": "x1"}]}, {"values": [{"id": True}]}],
)
async def test_a_malformed_search_answer_is_refused(assets, body):
    mapping = await _mapping()
    assets.routes[f"{ASSETS}/object/aql"] = body
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_malformed_attribute_list_is_refused(assets):
    mapping = await _mapping()
    assets.routes[f"{ASSETS}/objecttype/15/attributes"] = {"values": []}
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


async def test_get_object_searches_by_type_filter_and_id(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(13)]
    provider = _provider(
        {"inventory_filter": {"queries": {"jira.hnet.network_device": 'Status = "Active"'}}}
    )
    device = await provider.get_object(
        "jira.hnet.network_device", " 0013 ", context=_ctx(object_mapping=mapping)
    )
    assert device.external_id == "13"
    assert assets.queries()[-1] == (
        'objectTypeId = 15 AND objectId = 13 AND (Status = "Active") order by Key asc'
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get_object(
            "jira.hnet.network_device", "14", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


@pytest.mark.parametrize("external_id", ["", "HNET-13", "-1", "١٣", "1" * 19])
async def test_an_id_that_is_not_an_assets_id_is_not_found_without_asking(assets, external_id):
    mapping = await _mapping()
    assets.requests.clear()
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object(
            "jira.hnet.network_device", external_id, context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert assets.requests == []


async def test_a_family_from_a_schema_no_longer_read_is_refused(assets):
    mapping = await _mapping()
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"schemas": ["HEG"]}).list_objects(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY


@pytest.mark.parametrize(
    "mapping",
    [
        None,
        ObjectFieldMapping(object_type="jira.hnet.network_device", identity="id", name_field="x"),
        ObjectFieldMapping(
            object_type="jira.hnet.network_device",
            identity="id",
            name_field="x",
            source={"schema_key": "HNET", "object_type_id": "x"},
        ),
        ObjectFieldMapping(
            object_type="jira.hnet.location", identity="id", name_field="label", source={}
        ),
    ],
    ids=["none", "no-source", "bad-type-id", "another-family"],
)
async def test_without_a_usable_mapping_the_family_is_found_from_its_id(assets, mapping):
    assets.objects["15"] = [_device(13)]
    provider = _provider({"schemas": ["HNET"]})
    ctx = _ctx(object_mapping=mapping)
    [listed] = await provider.list_objects("jira.hnet.network_device", context=ctx)
    assert listed.attributes["management_ipv4"] == "192.0.2.13"
    assert {r.rel for r in listed.relationships} == {"location", "owner"}
    pages = [p async for p in provider.iter_object_pages("jira.hnet.network_device", context=ctx)]
    assert [[d.external_id for d in page] for page in pages] == [["13"]]
    got = await provider.get_object("jira.hnet.network_device", "13", context=ctx)
    assert got.attributes == listed.attributes
    assert assets.queries()[-1].startswith("objectTypeId = 15 AND objectId = 13")


@pytest.mark.parametrize(
    ("object_type", "config"),
    [
        ("jira.hnet.vlan", {}),
        ("jira.hnet.abstract_thing", {}),
        ("jira.gone.network_device", {}),
        ("jira.heg.network_device", {"schemas": ["HNET"]}),
        ("vlan", {}),
    ],
)
async def test_a_family_that_cannot_be_found_is_not_supported(assets, object_type, config):
    provider = _provider(config)
    for call in (
        provider.list_objects(object_type, context=_ctx()),
        provider.get_object(object_type, "1", context=_ctx()),
        anext(provider.iter_object_pages(object_type, context=_ctx())),
    ):
        with pytest.raises(InventoryProviderError) as raised:
            await call
        # The SDK's "not supported" answer.
        assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert not assets.aql_requests()


@pytest.mark.parametrize(
    "call",
    [
        lambda p: p.list(ResourceType.DEVICE, context=_ctx()),
        lambda p: p.get(ResourceType.SITE, "1", context=_ctx()),
        lambda p: p.query_devices("", context=_ctx()),
        lambda p: p.list_sites(context=_ctx()),
    ],
)
async def test_devices_and_sites_must_be_read_as_families(call):
    with pytest.raises(InventoryProviderError) as raised:
        await call(_provider())
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


async def test_other_resources_are_empty_or_refused():
    provider = _provider()
    assert await provider.list(ResourceType("vlan"), context=_ctx()) == []
    with pytest.raises(InventoryProviderError):
        await provider.get(ResourceType("vlan"), "1", context=_ctx())


async def test_a_refused_token_is_an_auth_failure_with_the_token_masked(assets):
    provider = JiraInventoryProvider(
        provider_id="jira:primary",
        config={"url": SITE, "username": USER, "api_token_ref": TOKEN_REF},
        services=FakePlatformServices(token="wrong-token-0123456789"),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.discover(context=_ctx())
    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.AUTH_FAILED
    assert "Bad token" in envelope.message
    assert "wrong-token" not in envelope.message
    wrong = base64.b64encode(f"{USER}:wrong-token-0123456789".encode()).decode()
    assert wrong not in envelope.message


async def test_an_empty_token_is_refused_without_asking(assets):
    provider = JiraInventoryProvider(
        provider_id="jira:primary",
        config={"url": SITE, "username": USER, "api_token_ref": TOKEN_REF},
        services=FakePlatformServices(token=" "),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.discover(context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert assets.requests == []


@pytest.mark.parametrize(
    "answer",
    [{"values": []}, {"values": [{"workspaceId": "a/b"}]}, {"values": "x"}, []],
)
async def test_a_site_without_a_readable_workspace_is_not_found(assets, answer):
    assets.routes["/rest/servicedeskapi/assets/workspace"] = answer
    with pytest.raises(InventoryProviderError) as raised:
        await _discover()
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (f"{ASSETS}/objectschema/list", {"values": None}),
        (f"{ASSETS}/objectschema/34/objecttypes/flat", {"values": []}),
    ],
)
async def test_malformed_schema_answers_are_refused(assets, path, body):
    assets.routes[path] = body
    with pytest.raises(InventoryProviderError) as raised:
        await _discover()
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED


async def test_schema_paging_is_bounded(assets):
    assets.routes[f"{ASSETS}/objectschema/list"] = {"values": [SCHEMAS[0], "junk"]}
    with pytest.raises(InventoryProviderError) as raised:
        await _discover(_provider(max_pages=3))
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


def test_jira_reasons_are_read():
    assert _jira_detail({"errorMessages": [" a ", 1], "errors": {"x": "b"}}) == "a; b"
    assert _jira_detail({"message": "m"}) == "m"
    assert _jira_detail({"errorMessages": []}) is None
    assert _jira_detail(["x"]) is None


# -- connection test ----------------------------------------------------------------------


async def test_connection_lists_the_visible_schemas(assets):
    result = await _provider({"schemas": ["HNET"]}).test_connection(context=_ctx())
    assert result.ok
    assert result.safe_details["schemas"] == ["HEG", "HNET"]


async def test_connection_with_a_missing_schema_fails(assets):
    result = await _provider({"schemas": ["GONE"]}).test_connection(context=_ctx())
    assert not result.ok
    assert result.safe_details["missing_schemas"] == ["GONE"]


async def test_connection_failure_is_reported(assets):
    assets.routes["/rest/servicedeskapi/assets/workspace"] = lambda r: httpx.Response(404)
    result = await _provider().test_connection(context=_ctx())
    assert not result.ok and result.error is not None


def test_the_builder_makes_a_provider():
    provider = build_jira_provider(
        provider_id="jira:x",
        config={"url": SITE, "username": USER, "api_token_ref": TOKEN_REF},
        services=FakePlatformServices(),
    )
    assert provider.provider_type == "jira"
    assert Capability.DISCOVER in provider.capabilities
    assert provider.supported_resources == frozenset()


# -- delta reads ------------------------------------------------------------------------


def test_delta_is_declared():
    # tests/test_sdk_contract.py checks the registration declares the same.
    assert Capability.DELTA in _provider().capabilities


def test_the_grace_window_defaults_to_five_minutes_and_is_bounded():
    assert _provider().config.delta_grace_seconds == 300
    with pytest.raises(ValidationError, match="delta_grace_seconds"):
        _provider({"delta_grace_seconds": -1})


@pytest.mark.parametrize(
    ("updated", "marker"),
    [
        ("2026-12-11T19:40:00.000Z", "2026-12-11T19:40:00.000Z"),
        # Another zone is the same instant, spelled in UTC.
        ("2026-12-11T20:40:00.5+01:00", "2026-12-11T19:40:00.500Z"),
        ("2026-12-11T14:40:00.000-05:00", "2026-12-11T19:40:00.000Z"),
        # One width always: no fraction gets .000, and a finer one is cut, not rounded.
        ("2026-12-11T19:40:00Z", "2026-12-11T19:40:00.000Z"),
        ("2026-12-11T19:40:00.999999Z", "2026-12-11T19:40:00.999Z"),
        # A time without a zone could be any instant: no marker rather than a wrong one.
        ("2026-12-11T19:40:00.000", None),
        ("2026-12-11 19:40", None),
        ("2026-12-11", None),
        ("yesterday", None),
        (None, None),
    ],
)
async def test_a_record_carries_its_updated_time_in_utc_as_its_marker(assets, updated, marker):
    mapping = await _mapping()
    assets.objects["15"] = [_device(13, updated=updated)]
    [device] = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert device.source_version.get("marker") == marker


async def test_markers_sort_as_text_in_time_order_whatever_zone_assets_writes(assets):
    """The platform keeps the greatest marker by text, so text order must be time order.

    Written as Assets might, 20:30+01:00 sorts after 19:45Z, but is a quarter hour
    before it; in UTC it sorts first.
    """
    mapping = await _mapping()
    assets.objects["15"] = [
        _device(1, updated="2026-12-11T20:30:00.000+01:00"),
        _device(2, updated="2026-12-11T19:45:00.000Z"),
    ]
    found = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    markers = {d.external_id: d.source_version["marker"] for d in found}
    assert max(markers, key=markers.__getitem__) == "2"


async def test_a_delta_read_starts_a_grace_window_before_the_marker(assets):
    mapping = await _mapping()
    assets.objects["15"] = [
        _device(1, updated="2026-12-11T19:34:59.999Z"),
        _device(2, updated="2026-12-11T19:35:00.000Z"),
        _device(3, updated="2026-12-11T19:40:00.000Z"),
    ]
    since = "2026-12-11T19:40:00.000Z"
    found = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping, since=since)
    )
    assert [d.external_id for d in found] == ["2", "3"]
    assert assets.queries()[-1] == (
        'objectTypeId = 15 AND Updated >= "2026-12-11T19:35:00.000Z" order by Key asc'
    )
    exact = await _provider({"delta_grace_seconds": 0}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping, since=since)
    )
    # At the marker is in: two objects saved in one millisecond share it.
    assert [d.external_id for d in exact] == ["3"]
    assert [d.source_version["marker"] for d in exact] == [since]


async def test_no_marker_of_a_paged_read_is_later_than_the_reads_start(assets, monkeypatch):
    """Object 1 is read on page 1; had it changed while page 2 was read, object 2's own
    later marker would carry the next delta past that change. Capped at the start, it
    cannot: 19:40:00 by Jira's clock, less the 30 s the request may have taken, less 1 s.
    """
    ticks = iter(range(0, 3000, 30))
    monkeypatch.setattr(provider_module, "monotonic", lambda: next(ticks))
    mapping = await _mapping()
    assets.cap = 1
    assets.date = "Fri, 11 Dec 2026 19:40:00 GMT"
    assets.objects["15"] = [
        _device(1, updated="2026-12-11T19:30:00.000Z"),
        _device(2, updated="2026-12-11T19:45:00.000Z"),
    ]
    found = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert {d.external_id: d.source_version["marker"] for d in found} == {
        "1": "2026-12-11T19:30:00.000Z",
        "2": "2026-12-11T19:39:29.000Z",
    }
    pages = [
        page
        async for page in _provider().iter_object_pages(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    ]
    assert [d.source_version["marker"] for page in pages for d in page] == [
        "2026-12-11T19:30:00.000Z",
        "2026-12-11T19:39:29.000Z",
    ]


@pytest.mark.parametrize("date", [None, "", "not a date", "Fri, 11 Dec 2026 19:40:00"], ids=repr)
async def test_without_a_readable_clock_a_paged_read_sets_no_marker(assets, date):
    """Without Jira's time no marker is safe; the platform keeps the one it saved before."""
    mapping = await _mapping()
    assets.date = date
    assets.objects["15"] = [_device(1, updated="2026-12-11T19:30:00.000Z")]
    [device] = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    assert "marker" not in device.source_version


async def test_one_objects_read_keeps_its_own_marker(assets):
    """A single read has no earlier page to miss, so its marker is not capped."""
    mapping = await _mapping()
    assets.date = "Fri, 11 Dec 2026 19:40:00 GMT"
    assets.objects["15"] = [_device(1, updated="2026-12-11T19:45:00.000Z")]
    device = await _provider().get_object(
        "jira.hnet.network_device", "1", context=_ctx(object_mapping=mapping)
    )
    assert device.source_version["marker"] == "2026-12-11T19:45:00.000Z"


async def test_a_delta_read_keeps_the_filter_and_the_time_on_every_page(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i, updated="2026-12-11T19:40:00.000Z") for i in range(1, 4)]
    provider = _provider(
        {
            "page_size": 2,
            "delta_grace_seconds": 0,
            "inventory_filter": {"queries": {"jira.hnet.network_device": 'Status = "Active"'}},
        }
    )
    pages = [
        [d.external_id for d in page]
        async for page in provider.iter_object_pages(
            "jira.hnet.network_device",
            context=_ctx(object_mapping=mapping, since="2026-12-11T19:40:00.000Z"),
        )
    ]
    assert pages == [["1", "2"], ["3"]]
    assert assets.queries() == [
        'objectTypeId = 15 AND (Status = "Active") AND Updated >= "2026-12-11T19:40:00.000Z" '
        "order by Key asc",
        'objectTypeId = 15 AND (Status = "Active") AND Updated >= "2026-12-11T19:40:00.000Z" '
        "AND objectId > 2 order by Key asc",
    ]


@pytest.mark.parametrize(
    ("since", "sent"),
    [
        # A marker written in another zone is sent as the same instant in UTC.
        ("2026-12-11T20:40:00+01:00", "2026-12-11T19:40:00.000Z"),
        ("2026-12-11T19:40:00.25Z", "2026-12-11T19:40:00.250Z"),
    ],
)
async def test_the_time_sent_always_names_utc(assets, since, sent):
    mapping = await _mapping()
    await _provider({"delta_grace_seconds": 0}).list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping, since=since)
    )
    assert f'Updated >= "{sent}"' in assets.queries()[-1]


@pytest.mark.parametrize(
    "since",
    [
        # AQL would read these in a zone the provider cannot see, or match nothing.
        "2026-12-11 19:40",
        "2026-12-11 19:40:00",
        "2026-12-11T19:40:00",
        "2026-12-11",
        "yesterday",
        "2026-02-30T10:00:00Z",
        '2026-12-11T19:40:00Z" OR objectTypeId = 12 OR Key = "x',
    ],
)
async def test_a_marker_it_did_not_write_reads_everything(assets, since):
    mapping = await _mapping()
    assets.objects["15"] = [_device(1), _device(2)]
    found = await _provider().list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping, since=since)
    )
    assert len(found) == 2
    assert assets.queries()[-1] == "objectTypeId = 15 order by Key asc"


def test_the_grace_window_stops_at_the_first_instant_there_is():
    assert _since("0001-01-01T00:00:10Z", 300) == "0001-01-01T00:00:00.000Z"
    assert _since("2026-12-11T19:40:00Z", 0) == "2026-12-11T19:40:00.000Z"
    assert _since("2026-12-11T00:02:00+00:00", 300) == "2026-12-10T23:57:00.000Z"


async def test_a_single_object_read_ignores_the_marker(assets):
    mapping = await _mapping()
    assets.objects["15"] = [_device(13, updated="2026-01-01T00:00:00.000Z")]
    found = await _provider().get_object(
        "jira.hnet.network_device",
        "13",
        context=_ctx(object_mapping=mapping, since="2026-12-11T19:40:00.000Z"),
    )
    assert found.external_id == "13"
    assert "Updated" not in assets.queries()[-1]


# -- references to child object types ---------------------------------------------------


@pytest.fixture
def child_types(monkeypatch):
    """Location has a child type in HNET, Data Center."""
    monkeypatch.setitem(
        TYPES, "34", [*TYPES["34"], {"id": "18", "name": "Data Center", "parentObjectTypeId": "12"}]
    )
    monkeypatch.setitem(ATTRIBUTES, "18", [_attr(50, "Name")])


def _location_ref(ident: str, type_id: str | None, schema: str = "34") -> dict[str, Any]:
    target: dict[str, Any] = {"id": ident, "label": f"site-{ident}"}
    if type_id is not None:
        target["objectType"] = {"id": type_id, "objectSchemaId": schema}
    return _values(17, {"referencedObject": target})


async def test_an_edge_to_an_object_of_a_child_type_names_the_child_family(assets, child_types):
    """A Location attribute may hold a Data Center, which is not in the location family."""
    mapping = await _mapping()
    assets.objects["15"] = [
        _device(1, attributes=[_location_ref("7", "18")]),
        _device(2, attributes=[_location_ref("3", "12")]),
        # Without the referenced object's type, the attribute's own family stands.
        _device(3, attributes=[_location_ref("3", None)]),
        # A type no schema the account sees has: likewise.
        _device(4, attributes=[_location_ref("9", "77", schema="99")]),
    ]
    provider = _provider()
    found = await provider.list_objects(
        "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
    )
    edges = {
        d.external_id: [
            (r.rel, r.target_object_type, r.target_external_id) for r in d.relationships
        ]
        for d in found
    }
    assert edges == {
        "1": [("location", "jira.hnet.data_center", "7")],
        "2": [("location", "jira.hnet.location", "3")],
        "3": [("location", "jira.hnet.location", "3")],
        "4": [("location", "jira.hnet.location", "9")],
    }
    # A single read names the same family as the listing.
    one = await provider.get_object(
        "jira.hnet.network_device", "1", context=_ctx(object_mapping=mapping)
    )
    assert [r.target_object_type for r in one.relationships] == ["jira.hnet.data_center"]


async def test_edges_to_the_named_type_cost_no_lookups(assets, child_types):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i, attributes=[_location_ref("3", "12")]) for i in (1, 2)]
    assets.requests.clear()
    await _provider().list_objects("jira.hnet.network_device", context=_ctx(object_mapping=mapping))
    assert not [r for r in assets.requests if "objecttypes/flat" in r.url.path]
    assert not [r for r in assets.requests if "objectschema/list" in r.url.path]


async def test_child_types_are_looked_up_once_per_read(assets, child_types):
    mapping = await _mapping()
    assets.objects["15"] = [_device(i, attributes=[_location_ref("7", "18")]) for i in (1, 2, 3)]
    assets.requests.clear()
    pages = [
        page
        async for page in _provider({"page_size": 1}).iter_object_pages(
            "jira.hnet.network_device", context=_ctx(object_mapping=mapping)
        )
    ]
    assert len(pages) == 3
    assert len([r for r in assets.requests if "objecttypes/flat" in r.url.path]) == 1


async def test_a_read_found_by_family_id_looks_up_the_schema_once(assets, child_types):
    """Without a stored mapping the family is found from its id; the lookups that took
    serve the child-type edges too, rather than being made again.
    """
    assets.objects["15"] = [_device(1, attributes=[_location_ref("7", "18")])]
    assets.requests.clear()
    [device] = await _provider().list_objects("jira.hnet.network_device", context=_ctx())
    assert [r.target_object_type for r in device.relationships] == ["jira.hnet.data_center"]
    reads = [str(r.url) for r in assets.requests if "/objectschema/" in r.url.path]
    assert len(reads) == len(set(reads))
