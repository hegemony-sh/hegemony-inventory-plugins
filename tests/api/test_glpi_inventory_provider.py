# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GLPI inventory provider: sessions, requests, paging, mapping, bindings and config.

The HTTP hardening (caps, retries, origin pinning) is tested once for every provider
in ``test_http_sources.py``; this module covers what is GLPI's own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from hegemony_inventory_glpi import _http, build_glpi_provider
from hegemony_inventory_glpi.bindings import bindings_for
from hegemony_inventory_glpi.catalogue import (
    ALL_OBJECT_TYPE_IDS,
    BY_ID,
    ID_PREFIX,
    object_type_specs,
)
from hegemony_inventory_glpi.config import GlpiFilterRule, GlpiProviderConfig
from hegemony_inventory_glpi.provider import GlpiInventoryProvider, _addresses, _glpi_detail
from hegemony_inventory_sdk import (
    Capability,
    InventoryLimits,
    InventoryProviderError,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
    validate_object_type_id,
)
from tests.inventory_fakes import FakePlatformServices

URL = "https://glpi.example/glpi"
TOKEN_REF = "{{ secret('vault://inventory/glpi/user-token') }}"
APP_TOKEN_REF = "{{ secret('vault://inventory/glpi/app-token') }}"
USER_TOKEN = "glpi-user-token-0123456789"
APP_TOKEN = "glpi-app-token-0123456789"
SESSION = "glpi-session-token-0123456789"
API = "/glpi/apirest.php"


def _provider(
    config: dict[str, Any] | None = None, *, max_pages: int = 100
) -> GlpiInventoryProvider:
    return GlpiInventoryProvider(
        provider_id="glpi:primary",
        config={
            "url": URL,
            "token_ref": TOKEN_REF,
            "app_token_ref": APP_TOKEN_REF,
            **(config or {}),
        },
        services=FakePlatformServices(
            token=USER_TOKEN,
            secrets={APP_TOKEN_REF: APP_TOKEN},
            provider_id="glpi:primary",
            provider_type="glpi",
            limits=InventoryLimits(
                max_provider_pages=max_pages, max_run_targets=1000, max_preview_devices=500
            ),
        ),
    )


def _ctx(operation: str = "op", **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id="glpi:primary", operation=operation, **extra)


def _device(item_id: int = 7, **overrides: Any) -> dict[str, Any]:
    record = {
        "id": item_id,
        "entities_id": 0,
        "is_recursive": 0,
        "name": f"edge-{item_id}",
        "serial": "S1",
        "otherserial": "AT1",
        "locations_id": 3,
        "states_id": 2,
        "manufacturers_id": 1,
        "networkequipmentmodels_id": 4,
        "networkequipmenttypes_id": 0,
        "users_id_tech": 0,
        "comment": None,
        "is_deleted": 0,
        "is_template": 0,
        "is_dynamic": 0,
        "date_mod": "2026-12-01 10:00:00",
        "_keys_names": {
            "entities_id": "Root entity",
            "locations_id": "Amsterdam DC",
            "states_id": "Production",
            "manufacturers_id": "Example",
            "networkequipmentmodels_id": "Router 1000",
            "networkequipmenttypes_id": "",
        },
        "_networkports": {
            "NetworkPortEthernet": [
                {
                    "netport_id": 11,
                    "logical_number": 2,
                    "NetworkName": {"IPAddress": [{"id": "5", "name": "192.0.2.9"}]},
                },
                {
                    "netport_id": 10,
                    "logical_number": 1,
                    "NetworkName": {
                        "IPAddress": [
                            {"id": "3", "name": "2001:db8::1"},
                            {"id": "4", "name": "192.0.2.1"},
                        ]
                    },
                },
            ],
            "NetworkPortWifi": [],
        },
    }
    record.update(overrides)
    return record


Answer = Callable[[httpx.Request], httpx.Response] | Any


class MockGlpi:
    """A mock GLPI: opens sessions, records each request and answers from ``routes``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Answer] = {}
        self.opened = 0
        self.closed = 0
        self.session_answer: Any = {"session_token": SESSION}
        self.kill_status = 200
        #: An answer initSession gives in place of a session, as (status, body).
        self.session_refusal: tuple[int, Any] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == f"{API}/initSession":
            if self.session_refusal is not None:
                return httpx.Response(self.session_refusal[0], json=self.session_refusal[1])
            if request.headers.get("Authorization") != f"user_token {USER_TOKEN}":
                return httpx.Response(401, json=["ERROR_GLPI_LOGIN_USER_TOKEN", "invalid"])
            if request.headers.get("App-Token") != APP_TOKEN:
                return httpx.Response(
                    400,
                    json=[
                        "ERROR_WRONG_APP_TOKEN_PARAMETER",
                        "parameter app_token seems wrong; view documentation in your browser "
                        "at https://glpi.example/api.php/v1/#ERROR_WRONG_APP_TOKEN_PARAMETER",
                    ],
                )
            self.opened += 1
            return httpx.Response(200, json=self.session_answer)
        if request.headers.get("Session-Token") != SESSION or "Authorization" in request.headers:
            return httpx.Response(401, json=["ERROR_SESSION_TOKEN_INVALID", "no session"])
        if path == f"{API}/killSession":
            self.closed += 1
            if self.kill_status != 200:
                return httpx.Response(self.kill_status, json=["ERROR", "cannot close"])
            return httpx.Response(200, json=True)
        answer = self.routes.get(path)
        if answer is None:
            return httpx.Response(404, json=["ERROR_ITEM_NOT_FOUND", "Item not found"])
        return answer(request) if callable(answer) else httpx.Response(200, json=answer)

    def data_requests(self) -> list[httpx.Request]:
        return [
            r for r in self.requests if not r.url.path.endswith(("/initSession", "/killSession"))
        ]

    def query(self, index: int = -1) -> dict[str, list[str]]:
        return parse_qs(urlsplit(str(self.data_requests()[index].url)).query)


def _rows(rows: list[dict[str, Any]], total: int | None = None) -> Answer:
    """A list answer for whatever range is asked, as GLPI pages it."""

    def answer(request: httpx.Request) -> httpx.Response:
        start, _, end = request.url.params["range"].partition("-")
        page = rows[int(start) : int(end) + 1]
        if not page:
            return httpx.Response(200, json=[])
        count = len(rows) if total is None else total
        content_range = f"{start}-{int(start) + len(page) - 1}/{count}"
        status = 206 if len(page) < count else 200
        return httpx.Response(status, json=page, headers={"Content-Range": content_range})

    return answer


@pytest.fixture
def glpi(monkeypatch) -> MockGlpi:
    mock = MockGlpi()
    real = httpx.AsyncClient

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(mock), **kwargs)

    monkeypatch.setattr(_http.httpx, "AsyncClient", factory)
    return mock


# -- catalogue ------------------------------------------------------------------------


def test_every_object_type_is_prefixed_and_valid():
    assert ALL_OBJECT_TYPE_IDS
    for type_id in ALL_OBJECT_TYPE_IDS:
        assert type_id.startswith(ID_PREFIX)
        validate_object_type_id(type_id)
    assert sorted(spec.id for spec in object_type_specs()) == sorted(ALL_OBJECT_TYPE_IDS)


def test_relationships_point_at_catalogued_families():
    for family in BY_ID.values():
        for relationship in family.mapping.relationships:
            assert relationship.target_object_type in BY_ID, (family.id, relationship)


def test_names_are_asked_for_every_dropdown_an_attribute_shows():
    for family in BY_ID.values():
        for attr in family.attributes.values():
            if attr.path.startswith("_keys_names."):
                assert attr.path.split(".", 1)[1] in family.keys_names, (family.id, attr)


def test_devices_and_sites_are_not_served_directly():
    provider = _provider()
    supported = {
        str(r.value if isinstance(r, ResourceType) else r) for r in provider.supported_resources
    }
    assert ResourceType.DEVICE.value not in supported
    assert ResourceType.SITE.value not in supported
    assert {Capability.READ, Capability.DISCOVER} <= set(provider.capabilities)
    # date_mod carries no time zone, so there is no safe delta marker.
    assert Capability.DELTA not in provider.capabilities


# -- config ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"url": URL, "token_ref": "plain-token"},
        {"url": URL, "token_ref": TOKEN_REF, "app_token_ref": "plain-app-token"},
        {"url": URL, "token_ref": TOKEN_REF, "field_map": {"unknown": "x"}},
        *(
            {
                "url": URL,
                "token_ref": TOKEN_REF,
                "inventory_filter": {"queries": {"glpi.network_equipment": [rule]}},
            }
            for rule in (
                {"field": "a&b", "value": "1"},
                {"field": "Name", "value": "1"},
                {"field": "name", "value": "a%"},
                {"field": "name", "value": "^a"},
                {"field": "name", "value": "a$"},
                {"field": "name", "value": "NULL"},
                {"field": "name", "value": "  "},
                {"field": "name", "lookup": "gt", "value": "1"},
                {"field": "name", "value": ["a", "b"]},
                {"field": "is_deleted", "value": "1"},
            )
        ),
    ],
)
def test_bad_config_is_refused(config):
    with pytest.raises(ValidationError):
        GlpiProviderConfig.model_validate(config)


def test_the_legacy_ssh_flag_cannot_be_mapped_to_a_glpi_attribute(caplog):
    """GLPI sends its flags as 0 or 1; the platform takes this flag only as a boolean.

    A mapped path would leave the flag unset on every device while the configuration
    said otherwise. Versions 0.9.0 and 0.10.0 accepted the mapping, so a stored config
    holding it must still load: the entry is dropped with a warning naming
    default_access_config, and the rest of the field_map is kept.
    """
    stored = GlpiProviderConfig.model_validate(
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "field_map": {
                "access_config.ssh.allow_legacy_ssh": "is_dynamic",
                "access_config.ssh.username_ref": "contact",
            },
        }
    )
    assert stored.field_map == {"access_config.ssh.username_ref": "contact"}
    assert "default_access_config" in caplog.text
    config = GlpiProviderConfig.model_validate(
        {
            "url": URL,
            "token_ref": TOKEN_REF,
            "default_access_config": {"ssh": {"allow_legacy_ssh": True}},
        }
    )
    device_binding = next(
        binding
        for binding in bindings_for(config, object_types=["glpi.network_equipment"])
        if binding.target == "device"
    )
    assert device_binding.access_flags == {}
    assert device_binding.default_access_config == {"ssh": {"allow_legacy_ssh": True}}


@pytest.mark.parametrize("key", ["network_equipment", "glpi.device", "nautobot.device"])
def test_a_filter_key_naming_no_family_is_refused(key):
    """Otherwise the rules would be ignored and the read would widen to everything."""
    with pytest.raises(ValidationError, match="glpi.network_equipment"):
        GlpiProviderConfig.model_validate(
            {
                "url": URL,
                "token_ref": TOKEN_REF,
                "inventory_filter": {"queries": {key: [{"field": "name", "value": "x"}]}},
            }
        )


def test_an_empty_app_token_ref_means_none_and_a_bare_uri_is_wrapped():
    config = GlpiProviderConfig.model_validate(
        {"url": URL, "token_ref": "vault://glpi/user", "app_token_ref": " "}
    )
    assert config.app_token_ref is None
    assert config.token_ref == "{{ secret('vault://glpi/user') }}"


def test_status_map_keys_are_lower_cased():
    config = GlpiProviderConfig.model_validate(
        {"url": URL, "token_ref": TOKEN_REF, "status_map": {"In Stock": "Maintenance"}}
    )
    assert config.status_map == {"in stock": "maintenance"}
    with pytest.raises(ValidationError):
        GlpiProviderConfig.model_validate(
            {"url": URL, "token_ref": TOKEN_REF, "status_map": {"x": "gone"}}
        )


@pytest.mark.parametrize(
    ("lookup", "expected"),
    [("exact", "^x$"), ("contains", "x"), ("starts_with", "^x"), ("ends_with", "x$")],
)
def test_lookups_anchor_the_search_text(lookup, expected):
    assert GlpiFilterRule(field="name", lookup=lookup, value=" x ").search_text == expected


# -- sessions and reads ---------------------------------------------------------------


async def test_a_list_opens_a_session_reads_under_it_and_closes_it(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = _rows([_device()])
    [obj] = await _provider({"page_size": 50}).list_objects(
        "glpi.network_equipment", context=_ctx()
    )
    init = glpi.requests[0]
    assert init.url.path == f"{API}/initSession"
    assert init.headers["Authorization"] == f"user_token {USER_TOKEN}"
    assert init.headers["App-Token"] == APP_TOKEN
    [read] = glpi.data_requests()
    assert read.headers["Session-Token"] == SESSION
    assert read.headers["App-Token"] == APP_TOKEN
    assert "Authorization" not in read.headers
    assert glpi.requests[-1].url.path == f"{API}/killSession"
    assert (glpi.opened, glpi.closed) == (1, 1)
    query = glpi.query()
    assert query["range"] == ["0-49"]
    assert query["sort"] == ["id"]
    assert query["order"] == ["ASC"]
    assert query["get_hateoas"] == ["false"]
    assert query["with_networkports"] == ["true"]
    assert query["searchText[is_template]"] == ["^0$"]
    assert "locations_id" in query["add_keys_names[]"]
    assert obj.external_id == "7"
    assert obj.name == "edge-7"


async def test_records_map_names_edges_addresses_and_links(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = _rows([_device()])
    [obj] = await _provider().list_objects("glpi.network_equipment", context=_ctx())
    attributes = obj.attributes
    assert attributes["status"] == "Production"
    assert attributes["location"] == "Amsterdam DC"
    assert attributes["entity"] == "Root entity"
    # GLPI's "" for a name it has none for is no name.
    assert attributes["type"] is None
    # Ports in their logical order: port 1 first, then port 2.
    assert attributes["primary_ip4"] == "192.0.2.1"
    assert attributes["primary_ip6"] == "2001:db8::1"
    assert attributes["ip_addresses"] == ["2001:db8::1", "192.0.2.1", "192.0.2.9"]
    edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
    # 0 is "none": no edge to a type. The root entity is a real row with id 0.
    assert edges == {
        "entity": "0",
        "location": "3",
        "status": "2",
        "manufacturer": "1",
        "model": "4",
    }
    assert obj.descriptive["provider_url"] == (
        "https://glpi.example/glpi/front/networkequipment.form.php?id=7"
    )


async def test_the_public_url_builds_the_link(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = _rows([_device()])
    provider = _provider({"public_url": "https://inventory.example/"})
    [obj] = await provider.list_objects("glpi.network_equipment", context=_ctx())
    assert obj.descriptive["provider_url"] == (
        "https://inventory.example/front/networkequipment.form.php?id=7"
    )


async def test_ports_and_addresses_link_to_the_family_of_their_item(glpi):
    glpi.routes[f"{API}/IPAddress"] = _rows(
        [
            {"id": 1, "name": "192.0.2.1", "mainitemtype": "NetworkEquipment", "mainitems_id": 7},
            {"id": 2, "name": "192.0.2.2", "mainitemtype": "Computer", "mainitems_id": 8},
            {"id": 3, "name": "192.0.2.3", "mainitemtype": "Printer", "mainitems_id": 9},
            {"id": 4, "name": "192.0.2.4", "mainitemtype": "Computer", "mainitems_id": 0},
        ]
    )
    objects = await _provider().list_objects("glpi.ip_address", context=_ctx())
    edges = [
        {e.rel: e.target_external_id for e in o.relationships if e.rel != "entity"} for o in objects
    ]
    assert edges == [{"network_equipment": "7"}, {"computer": "8"}, {}, {}]
    assert "provider_url" not in objects[0].descriptive  # no GLPI page of its own


async def test_pages_follow_content_range_until_it_is_used_up(glpi):
    rows = [{"id": n, "name": f"loc-{n}", "locations_id": 0} for n in range(1, 6)]
    glpi.routes[f"{API}/Location"] = _rows(rows)
    pages = [
        [o.external_id for o in page]
        async for page in _provider({"page_size": 2}).iter_object_pages(
            "glpi.location", context=_ctx()
        )
    ]
    assert pages == [["1", "2"], ["3", "4"], ["5"]]
    assert [q.url.params["range"] for q in glpi.data_requests()] == ["0-1", "2-3", "4-5"]
    assert (glpi.opened, glpi.closed) == (1, 1)


async def test_an_empty_family_is_one_request(glpi):
    glpi.routes[f"{API}/Vlan"] = []
    assert await _provider().list_objects("glpi.vlan", context=_ctx()) == []
    assert len(glpi.data_requests()) == 1


async def test_a_row_read_twice_is_kept_once(glpi):
    """A row deleted mid-read moves later rows up: the boundary row comes back again."""
    answers = iter(
        [
            ([{"id": 1}, {"id": 2}], "0-1/6"),
            ([{"id": 2}, {"id": 3}], "2-3/6"),
            ([{"id": 4}, {"id": 4}], "4-5/6"),
        ]
    )

    def answer(request: httpx.Request) -> httpx.Response:
        rows, content_range = next(answers)
        return httpx.Response(200, json=rows, headers={"Content-Range": content_range})

    glpi.routes[f"{API}/Manufacturer"] = answer
    objects = await _provider({"page_size": 2}).list_objects("glpi.manufacturer", context=_ctx())
    # Kept once whether it repeats across pages or on one page.
    assert [o.external_id for o in objects] == ["1", "2", "3", "4"]


@pytest.mark.parametrize(
    "content_range",
    [None, "0-1/\u00b2", pytest.param("0-1/" + "9" * 5000, id="5000-digits"), "0-1/x"],
)
async def test_a_full_page_without_content_range_is_refused(glpi, content_range):
    # Latin-1 bytes: a header GLPI could send that httpx will not build from text.
    headers = {"Content-Range": content_range.encode("latin-1")} if content_range else {}
    glpi.routes[f"{API}/Manufacturer"] = lambda request: httpx.Response(
        200, json=[{"id": 1}, {"id": 2}], headers=headers
    )
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 2}).list_objects("glpi.manufacturer", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED
    # A short page without one is the last page.
    glpi.routes[f"{API}/Manufacturer"] = lambda request: httpx.Response(200, json=[{"id": 1}])
    objects = await _provider({"page_size": 2}).list_objects("glpi.manufacturer", context=_ctx())
    assert [o.external_id for o in objects] == ["1"]


@pytest.mark.parametrize(
    "body", [{"id": 1}, [1, 2], "x", [{"name": "no id"}], [{"id": []}], [{"id": True}]]
)
async def test_a_list_that_is_not_a_list_of_objects_is_refused(glpi, body):
    glpi.routes[f"{API}/Manufacturer"] = body
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects("glpi.manufacturer", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED
    assert glpi.closed == 1


async def test_the_page_limit_raises_rather_than_truncating(glpi):
    glpi.routes[f"{API}/Location"] = _rows([{"id": n} for n in range(1, 10)])
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 2}, max_pages=2).list_objects("glpi.location", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_limit_reads_no_more_than_it_shows(glpi):
    glpi.routes[f"{API}/Location"] = _rows([{"id": n} for n in range(1, 10)])
    objects = await _provider().list_objects("glpi.location", limit=2, context=_ctx())
    assert [o.external_id for o in objects] == ["1", "2"]
    assert [q.url.params["range"] for q in glpi.data_requests()] == ["0-1"]
    assert glpi.closed == 1


async def test_configured_filters_and_the_query_reach_glpi(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = []
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {
                    "glpi.network_equipment": [
                        {"field": "name", "lookup": "starts_with", "value": "edge-"},
                        {"field": "states_id", "value": "2"},
                    ]
                }
            }
        }
    )
    await provider.list_objects(
        "glpi.network_equipment", {"locations_id": ["3"], "serial": None}, context=_ctx()
    )
    query = glpi.query()
    assert query["searchText[name]"] == ["^edge-"]
    assert query["searchText[states_id]"] == ["^2$"]
    assert query["searchText[locations_id]"] == ["^3$"]
    assert query["searchText[is_template]"] == ["^0$"]
    assert "searchText[serial]" not in query


@pytest.mark.parametrize(
    "query",
    [
        {"states_id": "3"},  # conflicts with the configured rule
        {"name": ["a", "b"]},  # GLPI matches one value per field
        {"name;drop": "x"},
        {"name": "a%"},
        {"is_deleted": "1"},  # the trash is never read
    ],
)
async def test_a_query_glpi_cannot_express_is_malformed(glpi, query):
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {"glpi.network_equipment": [{"field": "states_id", "value": "2"}]}
            }
        }
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects("glpi.network_equipment", query, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert glpi.requests == []


async def test_get_object_in_an_unscoped_family_reads_the_item_route(glpi):
    glpi.routes[f"{API}/Location/3"] = {"id": 3, "name": "Amsterdam DC", "locations_id": 1}
    obj = await _provider().get_object("glpi.location", "3", context=_ctx())
    assert obj.external_id == "3"
    assert {e.rel: e.target_external_id for e in obj.relationships}["parent"] == "1"
    assert glpi.query()["add_keys_names[]"] == ["entities_id", "locations_id"]
    assert glpi.closed == 1


async def test_get_object_does_not_serve_the_trash(glpi):
    glpi.routes[f"{API}/Location/3"] = {"id": 3, "name": "Gone", "is_deleted": 1}
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object("glpi.location", "3", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


async def test_get_object_in_a_scoped_family_goes_through_the_filters(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = _rows([_device()])
    obj = await _provider().get_object("glpi.network_equipment", "7", context=_ctx())
    assert obj.attributes["primary_ip4"] == "192.0.2.1"
    query = glpi.query()
    assert query["searchText[id]"] == ["^7$"]
    assert query["searchText[is_template]"] == ["^0$"]
    assert query["range"] == ["0-0"]
    glpi.routes[f"{API}/NetworkEquipment"] = []
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object("glpi.network_equipment", "8", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert "within this provider's filters" in raised.value.envelope.message


@pytest.mark.parametrize(
    ("lookup", "value", "inside", "outside"),
    [
        ("exact", "7", "7", "8"),
        ("starts_with", "1", "12", "21"),
        ("ends_with", "1", "21", "12"),
        ("contains", "2", "123", "13"),
    ],
)
async def test_a_configured_id_rule_still_scopes_a_single_read(
    glpi, lookup, value, inside, outside
):
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {"glpi.location": [{"field": "id", "lookup": lookup, "value": value}]}
            }
        }
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.get_object("glpi.location", outside, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert "within this provider's filters" in raised.value.envelope.message
    assert glpi.requests == []
    glpi.routes[f"{API}/Location"] = _rows([{"id": int(inside), "name": "Amsterdam DC"}])
    obj = await provider.get_object("glpi.location", inside, context=_ctx())
    assert obj.external_id == inside
    assert glpi.query()["searchText[id]"] == [f"^{inside}$"]


async def test_the_largest_glpi_id_is_asked_for(glpi):
    glpi.routes[f"{API}/Location/4294967295"] = {"id": 4294967295, "name": "Last"}
    obj = await _provider().get_object("glpi.location", "4294967295", context=_ctx())
    assert obj.external_id == "4294967295"


async def test_leading_zeros_name_the_same_object(glpi):
    glpi.routes[f"{API}/NetworkEquipment"] = _rows([_device()])
    obj = await _provider().get_object("glpi.network_equipment", "0007", context=_ctx())
    assert obj.external_id == "7"
    assert glpi.query()["searchText[id]"] == ["^7$"]


@pytest.mark.parametrize(
    "external_id",
    [
        "",
        "abc",
        "-1",
        "1.0",
        "../x",
        "٣",
        "12345678901",
        "4294967296",
        pytest.param("9" * 5000, id="5000-digits"),
    ],
)
async def test_an_id_that_is_not_a_number_is_not_found_without_asking(glpi, external_id):
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().get_object("glpi.location", external_id, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND
    assert glpi.requests == []


@pytest.mark.parametrize("call", ["query_devices", "list_sites", "list", "get"])
async def test_devices_and_sites_must_be_read_as_families(glpi, call):
    provider = _provider()
    with pytest.raises(InventoryProviderError) as raised:
        if call == "query_devices":
            await provider.query_devices("", context=_ctx())
        elif call == "list_sites":
            await provider.list_sites(context=_ctx())
        elif call == "list":
            await provider.list(ResourceType.DEVICE, context=_ctx())
        else:
            await provider.get(ResourceType.SITE, "1", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert "Discover" in raised.value.envelope.message
    assert glpi.requests == []


async def test_an_unknown_family_is_refused(glpi):
    with pytest.raises(InventoryProviderError):
        await _provider().list_objects("glpi.nothing", context=_ctx())
    assert glpi.requests == []


# -- credentials ----------------------------------------------------------------------


async def test_a_wrong_app_token_is_an_auth_failure_with_glpis_reason(glpi):
    provider = GlpiInventoryProvider(
        provider_id="glpi:primary",
        config={"url": URL, "token_ref": TOKEN_REF, "app_token_ref": APP_TOKEN_REF},
        services=FakePlatformServices(
            token=USER_TOKEN, secrets={APP_TOKEN_REF: "wrong-app-token-000000"}
        ),
    )
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects("glpi.location", context=_ctx())
    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.AUTH_FAILED
    assert envelope.safe_details["source_detail"] == (
        "ERROR_WRONG_APP_TOKEN_PARAMETER: parameter app_token seems wrong"
    )
    assert "wrong-app-token" not in str(envelope.to_dict())


async def test_token_login_switched_off_is_an_auth_failure(glpi):
    glpi.session_refusal = (
        400,
        ["ERROR_LOGIN_WITH_TOKEN_DISABLED", "Login with external token disabled"],
    )
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects("glpi.location", context=_ctx())
    envelope = raised.value.envelope
    assert envelope.code == ProviderErrorCode.AUTH_FAILED
    assert envelope.safe_details["source_detail"] == (
        "ERROR_LOGIN_WITH_TOKEN_DISABLED: Login with external token disabled"
    )


async def test_without_an_app_token_none_is_sent(glpi):
    glpi.routes[f"{API}/getGlpiConfig"] = {"cfg_glpi": {"version": "11.0.14"}}
    provider = GlpiInventoryProvider(
        provider_id="glpi:primary",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(token=USER_TOKEN),
    )
    result = await provider.test_connection(context=_ctx("test_connection"))
    assert "App-Token" not in glpi.requests[0].headers
    # The mock wants an app token, as a GLPI whose API client has one does.
    assert not result.ok
    assert result.error is not None
    assert result.error["code"] == ProviderErrorCode.AUTH_FAILED.value


async def test_a_session_glpi_does_not_open_is_refused(glpi):
    glpi.session_answer = {"session_token": ""}
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects("glpi.location", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert raised.value.envelope.message == "GLPI did not open a session"


async def test_a_failing_close_does_not_hide_the_result(glpi):
    glpi.routes[f"{API}/Vlan"] = _rows([{"id": 1, "name": "users", "tag": 120}])
    glpi.kill_status = 400
    objects = await _provider().list_objects("glpi.vlan", context=_ctx())
    assert [o.attributes["tag"] for o in objects] == [120]
    assert glpi.closed == 1


def test_glpi_reasons_are_read_without_the_documentation_link():
    assert _glpi_detail(["ERROR_X", "went wrong; view documentation in your browser at x"]) == (
        "ERROR_X: went wrong"
    )
    assert _glpi_detail(["ERROR_X"]) == "ERROR_X"
    assert _glpi_detail({"detail": "x"}) is None
    assert _glpi_detail([]) is None
    assert _glpi_detail([1, 2]) is None


def test_addresses_skip_what_is_not_an_address():
    assert _addresses(None) == {"primary_ip4": None, "primary_ip6": None, "all": []}
    blob = {
        "NetworkPortEthernet": [
            "not a port",
            {"logical_number": "x", "NetworkName": [{"IPAddress": [{"name": "nope"}, 5]}]},
            {"logical_number": 1, "NetworkName": {"IPAddress": [{"name": " 192.0.2.1 "}]}},
            {"logical_number": 2, "NetworkName": {"IPAddress": [{"name": "192.0.2.1"}]}},
        ],
        "NetworkPortWifi": "not a list",
    }
    assert _addresses(blob) == {
        "primary_ip4": "192.0.2.1",
        "primary_ip6": None,
        "all": ["192.0.2.1"],
    }


# -- connection test and discovery ----------------------------------------------------


async def test_connection_reports_the_release(glpi):
    glpi.routes[f"{API}/getGlpiConfig"] = {"cfg_glpi": {"version": "10.0.28"}}
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert result.ok
    assert result.safe_details == {"glpi_version": "10.0.28"}
    assert result.message == "GLPI 10.0.28 connection succeeded"
    assert glpi.closed == 1


async def test_connection_without_a_readable_release_still_succeeds(glpi):
    glpi.routes[f"{API}/getGlpiConfig"] = {"cfg_glpi": []}
    result = await _provider().test_connection(context=_ctx("test_connection"))
    assert result.ok
    assert result.message == "GLPI connection succeeded"


async def test_discovery_binds_devices_and_locations(glpi):
    glpi.routes[f"{API}/getGlpiConfig"] = {"cfg_glpi": {"version": "12.0.3"}}
    provider = _provider(
        {
            "status_map": {"Spare": "maintenance"},
            "field_map": {"access_config.ssh.username_ref": "comment"},
        }
    )
    discovery = await provider.discover(context=_ctx("discover"))
    assert discovery.source_version == "12.0.3"
    assert set(discovery.mappings) == set(ALL_OBJECT_TYPE_IDS)
    bindings = {binding.target: binding for binding in discovery.bindings}
    device, site = bindings["device"], bindings["site"]
    assert device.object_type == "glpi.network_equipment"
    assert site.object_type == "glpi.location"
    assert device.site_edge == "location"
    assert site.parent_edge == "parent"
    assert device.hostname == "primary_ip4"
    assert device.maintenance_state_map["spare"] == "maintenance"
    assert device.secret_refs == {"ssh.username_ref": "comment"}
    assert list(device.transforms["maintenance_state"]) == ["lower"]
    refreshed = provider.configured_projection_bindings(["glpi.location"])
    assert [b.object_type for b in refreshed] == ["glpi.location"]


def test_the_builder_makes_a_provider():
    """Registration itself is covered against the real registry in test_release_metadata."""
    provider = build_glpi_provider(
        provider_id="glpi:x",
        config={"url": URL, "token_ref": TOKEN_REF},
        services=FakePlatformServices(token="t", provider_id="glpi:x", provider_type="glpi"),
    )
    assert isinstance(provider, GlpiInventoryProvider)
