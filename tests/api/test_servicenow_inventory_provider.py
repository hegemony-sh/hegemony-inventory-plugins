# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""ServiceNow inventory provider: credentials, queries, paging, mapping and config.

The HTTP hardening (caps, retries, origin pinning) is tested once for every provider
in ``test_http_sources.py``; this module covers what is ServiceNow's own. ``MockTable``
answers encoded queries the way the Table API does, for the operators the provider
sends.
"""

from __future__ import annotations

import base64
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import ValidationError

from hegemony_inventory_sdk import (
    Capability,
    InventoryLimits,
    InventoryProviderError,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
    validate_object_type_id,
)
from hegemony_inventory_servicenow import (
    _http,
    build_servicenow_provider,
    provider as provider_module,
)
from hegemony_inventory_servicenow.bindings import bindings_for
from hegemony_inventory_servicenow.catalogue import (
    ALL_OBJECT_TYPE_IDS,
    BY_ID,
    CI_LINKS,
    DISPLAY,
    ID_PREFIX,
    object_type_specs,
)
from hegemony_inventory_servicenow.config import (
    ServiceNowFilterRule,
    ServiceNowProviderConfig,
)
from hegemony_inventory_servicenow.provider import (
    ServiceNowInventoryProvider,
    _earlier,
    _rel_name,
    _servicenow_detail,
)
from tests.inventory_fakes import FakePlatformServices

URL = "https://example.service-now.com"
SECRET_REF = "{{ secret('vault://inventory/servicenow/password') }}"
USERNAME = "inventory"
PASSWORD = "servicenow-password-0123456789"
BASIC = "Basic " + base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()
GEAR = f"{ID_PREFIX}network_gear"
LOCATION = f"{ID_PREFIX}location"
SERVER = f"{ID_PREFIX}server"
ADAPTER = f"{ID_PREFIX}network_adapter"
RACK = f"{ID_PREFIX}rack"
#: Each class's parent class, as an instance's class hierarchy has it (for INSTANCEOF).
SUPER_CLASS = {
    "cmdb_ci_ip_router": "cmdb_ci_netgear",
    "cmdb_ci_ip_switch": "cmdb_ci_netgear",
    "cmdb_ci_netgear": "cmdb_ci_hardware",
    "cmdb_ci_linux_server": "cmdb_ci_server",
    "cmdb_ci_server": "cmdb_ci_computer",
    "cmdb_ci_computer": "cmdb_ci_hardware",
    "cmdb_ci_hardware": "cmdb_ci",
    "cmdb_ci_rack": "cmdb_ci",
    "cmdb_ci_appl": "cmdb_ci",
    "cmdb_ci_network_adapter": "cmdb_ci",
}


def _sid(n: int) -> str:
    return f"{n:032x}"


def _provider(
    config: dict[str, Any] | None = None, *, max_pages: int = 100, secret: str = PASSWORD
) -> ServiceNowInventoryProvider:
    return ServiceNowInventoryProvider(
        provider_id="servicenow:primary",
        config={"url": URL, "username": USERNAME, "secret_ref": SECRET_REF, **(config or {})},
        services=FakePlatformServices(
            token=secret,
            provider_id="servicenow:primary",
            provider_type="servicenow",
            limits=InventoryLimits(
                max_provider_pages=max_pages, max_run_targets=1000, max_preview_devices=500
            ),
        ),
    )


def _ctx(operation: str = "op", **extra: Any) -> ProviderCallContext:
    return ProviderCallContext(provider_id="servicenow:primary", operation=operation, **extra)


def _gear(n: int, **overrides: Any) -> dict[str, Any]:
    """A network gear row: each column as (value, label), or one string for both."""
    row: dict[str, Any] = {
        "sys_id": _sid(n),
        "name": f"edge-{n}",
        "sys_class_name": ("cmdb_ci_ip_router", "IP Router"),
        "install_status": ("1", "Installed"),
        "operational_status": ("1", "Operational"),
        "location": (_sid(900), "Amsterdam DC"),
        "company": ("", ""),
        "manufacturer": (_sid(800), "Example Networks"),
        "model_id": (_sid(700), "Router 1000"),
        "ip_address": f"192.0.2.{n % 250}",
        "fqdn": "",
        "serial_number": f"SN-{n}",
        "asset_tag": "",
        "sys_updated_on": ("2026-12-01 10:00:00", "2026-12-01 02:00:00"),
    }
    row.update(overrides)
    return row


_CONDITION = re.compile(r"^([a-z_.]+)(>=|=|>|STARTSWITH|ENDSWITH|LIKE|INSTANCEOF|IN)(.*)$")


def _instance_of(class_name: str, table: str) -> bool:
    current: str | None = class_name
    while current:
        if current == table:
            return True
        current = SUPER_CLASS.get(current)
    return False


def _matches(row: dict[str, Any], condition: str) -> bool:
    found = _CONDITION.match(condition)
    assert found, f"the mock does not read {condition!r}"
    column, operator, wanted = found.groups()
    value = row.get(column, "")
    value = value[0] if isinstance(value, tuple) else value
    value = str(value)
    if operator == "=":
        return value.casefold() == wanted.casefold()
    if operator == ">":
        return value > wanted
    if operator == ">=":
        return value >= wanted
    if operator == "STARTSWITH":
        return value.casefold().startswith(wanted.casefold())
    if operator == "ENDSWITH":
        return value.casefold().endswith(wanted.casefold())
    if operator == "LIKE":
        return wanted.casefold() in value.casefold()
    if operator == "INSTANCEOF":
        return _instance_of(value, wanted)
    return value in wanted.split(",")


def _matches_query(row: dict[str, Any], query: str) -> bool:
    """An encoded query: ``^`` is AND, and ``^OR`` joins a condition to the one before."""
    groups: list[list[str]] = []
    for condition in query.split("^"):
        if not condition or condition.startswith("ORDERBY"):
            continue
        if condition.startswith("OR") and groups:
            groups[-1].append(condition.removeprefix("OR"))
        else:
            groups.append([condition])
    return all(any(_matches(row, c) for c in group) for group in groups)


class MockTable:
    """A mock Table API: checks credentials and answers encoded queries from ``tables``."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.tables: dict[str, list[dict[str, Any]]] = {}
        #: sys_ids the user's ACLs hide: counted in X-Total-Count, never returned.
        self.hidden: set[str] = set()
        self.expected_auth: tuple[str, str] = ("Authorization", BASIC)
        self.send_total = True
        self.sort = True
        #: Called with each query before it is answered, to change data mid-read.
        self.on_query: Any = None
        self.override: Any = None
        #: The ``Date`` header of every answer, the instance's clock; none by default.
        self.date: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        header, value = self.expected_auth
        if request.headers.get(header) != value:
            return httpx.Response(
                401,
                json={
                    "error": {
                        "message": "User Not Authenticated",
                        "detail": f"Required to provide Auth information {request.headers}",
                    },
                    "status": "failure",
                },
            )
        if self.override is not None:
            return self.override(request)
        table = request.url.path.removeprefix("/api/now/table/")
        if table not in self.tables:
            return httpx.Response(
                400, json={"error": {"message": f"Invalid table {table}"}, "status": "failure"}
            )
        params = request.url.params
        query = params.get("sysparm_query", "")
        if self.on_query is not None:
            self.on_query(query)
        rows = [r for r in self.tables[table] if _matches_query(r, query)]
        if self.sort:
            rows.sort(key=lambda r: r["sys_id"])
        offset = int(params.get("sysparm_offset", "0"))
        limit = int(params.get("sysparm_limit", "10000"))
        window = [r for r in rows[offset : offset + limit] if r["sys_id"] not in self.hidden]
        fields = params.get("sysparm_fields", "").split(",")
        result = []
        for row in window:
            shaped = {}
            for column in fields:
                cell = row.get(column, "")
                cell_value, label = cell if isinstance(cell, tuple) else (cell, cell)
                shaped[column] = {"value": cell_value, "display_value": label}
            result.append(shaped)
        headers = {"X-Total-Count": str(len(rows))} if self.send_total else {}
        if self.date:
            headers["Date"] = self.date
        return httpx.Response(200, json={"result": result}, headers=headers)

    def queries(self) -> list[str]:
        return [r.url.params.get("sysparm_query", "") for r in self.requests]

    def offsets(self) -> list[int]:
        return [int(r.url.params.get("sysparm_offset", "0")) for r in self.requests]

    def limits(self) -> list[int]:
        return [int(r.url.params["sysparm_limit"]) for r in self.requests]


@pytest.fixture
def servicenow(monkeypatch) -> MockTable:
    mock = MockTable()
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


def test_relationships_point_at_catalogued_families_and_read_columns():
    for family in BY_ID.values():
        for relationship in family.mapping.relationships:
            assert relationship.target_object_type in BY_ID, (family.id, relationship)
            if relationship.source.startswith(f"{CI_LINKS}."):
                # A CI reference split by class: one edge per family it may name.
                assert family.ci_reference in family.columns_read, (family.id, relationship)
                target = relationship.source.removeprefix(f"{CI_LINKS}.")
                assert target in family.ci_targets, (family.id, relationship)
                assert relationship.target_object_type == ID_PREFIX + target
            else:
                assert relationship.source in family.columns_read, (family.id, relationship)


def test_every_attribute_path_reads_a_column_the_family_asks_for():
    for family in BY_ID.values():
        for path in family.mapping.field_map.values():
            assert path.removeprefix(f"{DISPLAY}.") in family.columns_read, (family.id, path)


def test_devices_and_sites_are_families_and_delta_is_declared():
    provider = _provider()
    supported = {
        str(r.value if isinstance(r, ResourceType) else r) for r in provider.supported_resources
    }
    assert ResourceType.DEVICE.value not in supported
    assert ResourceType.SITE.value not in supported
    assert Capability.DELTA in provider.capabilities


# -- config ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"url": URL, "username": USERNAME, "secret_ref": "plain-password"},
        {"url": URL, "secret_ref": SECRET_REF},
        {"url": "http://example.service-now.com", "username": USERNAME, "secret_ref": SECRET_REF},
        {"url": URL, "username": "a:b", "secret_ref": SECRET_REF},
        {"url": URL, "username": USERNAME, "secret_ref": SECRET_REF, "field_map": {"x": "y"}},
        {"url": URL, "username": USERNAME, "secret_ref": SECRET_REF, "status_map": {"a": "b"}},
        {
            "url": URL,
            "username": USERNAME,
            "secret_ref": SECRET_REF,
            "inventory_filter": {
                "queries": {"servicenow.nothing": [{"field": "name", "value": "x"}]}
            },
        },
        {
            "url": URL,
            "username": USERNAME,
            "secret_ref": SECRET_REF,
            "inventory_filter": {"queries": {GEAR: [{"field": "nmae", "value": "x"}]}},
        },
    ],
)
def test_bad_config_is_refused(config):
    with pytest.raises(ValidationError):
        ServiceNowProviderConfig.model_validate(config)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"url": "https://admin:pw@sn.example.com"}, "url may not hold"),
        ({"public_url": "https://admin@sn.example.com"}, "public_url may not hold"),
        ({"field_map": {"access_config.ssh.allow_legacy_ssh": "flag"}}, "needs a boolean"),
        (
            {
                "inventory_filter": {
                    "queries": {
                        GEAR: [{"field": "name", "lookup": "starts_with", "value": "hgm-"}],
                        f"{GEAR} ": [{"field": "install_status", "value": "1"}],
                    }
                }
            },
            "more than once",
        ),
    ],
)
def test_config_that_would_leak_or_drop_a_rule_is_refused(extra, message):
    config = {"url": URL, "username": USERNAME, "secret_ref": SECRET_REF, **extra}
    with pytest.raises(ValidationError, match=message):
        ServiceNowProviderConfig.model_validate(config)


def test_bearer_and_api_key_need_no_username_and_http_can_be_allowed():
    for auth_type in ("bearer", "api_key"):
        ServiceNowProviderConfig.model_validate(
            {"url": URL, "auth_type": auth_type, "secret_ref": SECRET_REF}
        )
    ServiceNowProviderConfig.model_validate(
        {
            "url": "http://servicenow.lab",
            "username": USERNAME,
            "secret_ref": SECRET_REF,
            "allow_insecure_auth": True,
        }
    )


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ({"field": "name", "value": "a^ORname=b"}, "joins query conditions"),
        ({"field": "name", "value": "a^NQname=b"}, "joins query conditions"),
        ({"field": "name", "value": "a\nb"}, "control characters"),
        ({"field": "name", "value": " JavaScript:gs.getUserID()"}, "as a script"),
        ({"field": "name", "lookup": "one_of", "value": ["a", "javascript:x"]}, "as a script"),
        ({"field": "name", "value": "  "}, "required"),
        ({"field": "name", "lookup": "one_of", "value": ["a,b"]}, "commas"),
        ({"field": "name", "lookup": "one_of", "value": []}, "between 1 and 500"),
        ({"field": "name", "value": ["a", "b"]}, "needs lookup one_of"),
        ({"field": "name", "value": "x" * 2049}, "at most 2048"),
        ({"field": "Name", "value": "x"}, "pattern"),
    ],
)
def test_a_rule_that_could_widen_or_break_the_query_is_refused(rule, message):
    with pytest.raises(ValidationError, match=message):
        ServiceNowFilterRule.model_validate(rule)


@pytest.mark.parametrize(
    ("rule", "condition"),
    [
        ({"field": "name", "value": " edge "}, "name=edge"),
        ({"field": "name", "lookup": "contains", "value": "rtr"}, "nameLIKErtr"),
        ({"field": "name", "lookup": "starts_with", "value": "hgm-"}, "nameSTARTSWITHhgm-"),
        ({"field": "name", "lookup": "ends_with", "value": "-1"}, "nameENDSWITH-1"),
        (
            {"field": "install_status", "lookup": "one_of", "value": ["1", "3"]},
            "install_statusIN1,3",
        ),
        ({"field": "install_status", "lookup": "one_of", "value": "7"}, "install_statusIN7"),
    ],
)
def test_a_rule_becomes_one_condition(rule, condition):
    assert ServiceNowFilterRule.model_validate(rule).condition == condition


def test_status_map_is_lower_cased_and_safe_config_has_no_secret():
    config = ServiceNowProviderConfig.model_validate(
        {
            "url": URL,
            "username": USERNAME,
            "secret_ref": SECRET_REF,
            "status_map": {" Retired ": "Disabled", "": "active"},
        }
    )
    assert config.status_map == {"retired": "disabled"}
    assert PASSWORD not in str(config.safe_config())


# -- credentials ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("auth_type", "header"),
    [
        ("basic", ("Authorization", BASIC)),
        ("bearer", ("Authorization", f"Bearer {PASSWORD}")),
        ("api_key", ("x-sn-apikey", PASSWORD)),
    ],
)
async def test_each_auth_type_sends_its_header(servicenow, auth_type, header):
    servicenow.expected_auth = header
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    provider = _provider({"auth_type": auth_type})
    found = await provider.list_objects(GEAR, context=_ctx())
    assert [o.name for o in found] == ["edge-1"]


async def test_a_refusal_is_auth_failed_and_never_echoes_the_secret(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    provider = _provider(secret="wrong-password-0123456789")
    with pytest.raises(InventoryProviderError) as raised:
        await provider.list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.AUTH_FAILED
    text = str(raised.value.envelope.to_dict())
    assert "wrong-password-0123456789" not in text
    wrong = base64.b64encode(f"{USERNAME}:wrong-password-0123456789".encode()).decode()
    assert wrong not in text


async def test_a_basic_password_keeps_its_spaces_but_not_a_trailing_line_break(servicenow):
    password = " pass word "
    pair = base64.b64encode(f"{USERNAME}:{password}".encode()).decode()
    servicenow.expected_auth = ("Authorization", f"Basic {pair}")
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    found = await _provider(secret=password + "\n").list_objects(GEAR, context=_ctx())
    assert [o.name for o in found] == ["edge-1"]


async def test_an_empty_secret_is_refused_before_any_request(servicenow):
    with pytest.raises(InventoryProviderError) as raised:
        await _provider(secret="  ").list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.AUTH_FAILED
    assert servicenow.requests == []


def test_servicenow_detail_reads_message_and_detail():
    assert _servicenow_detail({"error": {"message": "No", "detail": "because"}}) == "No: because"
    assert _servicenow_detail({"error": {"message": "No", "detail": None}}) == "No"
    assert _servicenow_detail({"error": "flat"}) is None
    assert _servicenow_detail(["x"]) is None


# -- queries --------------------------------------------------------------------------


async def test_filters_and_query_are_anded_and_sent_as_one_encoded_query(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, name="hgm-a"),
        _gear(2, name="hgm-b", install_status=("7", "Retired")),
        _gear(3, name="other"),
    ]
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {GEAR: [{"field": "name", "lookup": "starts_with", "value": "hgm-"}]}
            }
        }
    )
    found = await provider.list_objects(GEAR, {"status": ["1", "3"]}, context=_ctx())
    assert [o.name for o in found] == ["hgm-a"]
    assert servicenow.queries()[0] == "nameSTARTSWITHhgm-^install_statusIN1,3^ORDERBYsys_id"


async def test_a_query_names_an_attribute_or_a_column(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1), _gear(2, model_id=(_sid(701), "Other"))]
    provider = _provider()
    by_attribute = await provider.list_objects(GEAR, {"model": _sid(700)}, context=_ctx())
    by_column = await provider.list_objects(GEAR, {"model_id": _sid(700)}, context=_ctx())
    assert [o.name for o in by_attribute] == [o.name for o in by_column] == ["edge-1"]


@pytest.mark.parametrize(
    "query", [{"nmae": "x"}, {"name": "a^NQname=b"}, {"name": ["a,b"]}, {"name": "javascript:1"}]
)
async def test_a_query_that_could_widen_the_read_is_refused(servicenow, query):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(GEAR, query, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY
    assert servicenow.requests == []


async def test_a_delta_read_starts_a_grace_window_before_the_marker(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, sys_updated_on="2026-12-01 09:54:59"),
        _gear(2, sys_updated_on="2026-12-01 09:55:00"),
        _gear(3, sys_updated_on="2026-12-01 10:00:00"),
    ]
    found = await _provider().list_objects(GEAR, context=_ctx(since="2026-12-01 10:00:00"))
    assert [o.name for o in found] == ["edge-2", "edge-3"]
    assert "sys_updated_on>=2026-12-01 09:55:00" in servicenow.queries()[0]
    exact = await _provider({"delta_grace_seconds": 0}).list_objects(
        GEAR, context=_ctx(since="2026-12-01 10:00:00")
    )
    assert [o.name for o in exact] == ["edge-3"]
    assert [o.source_version["marker"] for o in exact] == ["2026-12-01 10:00:00"]


@pytest.mark.parametrize(
    "since", ["2026-12-01T10:00:00Z", "x^NQname=y", "yesterday", "2026-02-30 10:00:00"]
)
async def test_a_marker_it_did_not_write_reads_everything(servicenow, since):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1), _gear(2)]
    found = await _provider().list_objects(GEAR, context=_ctx(since=since))
    assert len(found) == 2
    assert "sys_updated_on" not in servicenow.queries()[0]


def test_the_grace_window_stops_at_the_first_second_there_is():
    assert _earlier("0001-01-01 00:00:10", 300) == "0001-01-01 00:00:00"
    assert _earlier("2026-12-01 10:00:00", 0) == "2026-12-01 10:00:00"


# -- paging ---------------------------------------------------------------------------


async def test_pages_are_keyed_by_the_last_sys_id(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in (5, 1, 4, 2, 3)]
    pages = [
        [o.name for o in page]
        async for page in _provider({"page_size": 2}).iter_object_pages(GEAR, context=_ctx())
    ]
    assert pages == [["edge-1", "edge-2"], ["edge-3", "edge-4"], ["edge-5"]]
    assert servicenow.offsets() == [0, 0, 0]
    keys = [re.findall(r"sys_id>(\w+)", q) for q in servicenow.queries()]
    assert keys == [[], [_sid(2)], [_sid(4)]]


async def test_a_record_deleted_during_a_read_does_not_hide_a_live_one(servicenow):
    """With offsets, deleting the first record after page one moved the third out of reach."""
    rows = [_gear(n) for n in range(1, 6)]
    servicenow.tables["cmdb_ci_netgear"] = rows

    def delete_first(query: str) -> None:
        if "sys_id>" in query and rows and rows[0]["sys_id"] == _sid(1):
            rows.pop(0)

    servicenow.on_query = delete_first
    found = await _provider({"page_size": 2}).list_objects(GEAR, context=_ctx())
    assert [o.name for o in found] == [f"edge-{n}" for n in range(1, 6)]


async def test_a_short_page_hidden_by_acls_does_not_end_the_read(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 7)]
    servicenow.hidden = {_sid(2)}
    found = await _provider({"page_size": 2}).list_objects(GEAR, context=_ctx())
    assert [o.name for o in found] == ["edge-1", "edge-3", "edge-4", "edge-5", "edge-6"]


async def test_a_window_the_acls_empty_is_asked_for_again_wider(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 8)]
    servicenow.hidden = {_sid(3), _sid(4)}
    found = await _provider({"page_size": 2}).list_objects(GEAR, context=_ctx())
    assert [o.name for o in found] == ["edge-1", "edge-2", "edge-5", "edge-6", "edge-7"]
    assert servicenow.offsets() == [0, 0, 0]
    assert servicenow.limits() == [2, 2, 8]


@pytest.mark.parametrize("created", [False, True], ids=["deleted", "deleted-and-created"])
async def test_records_changed_behind_hidden_ones_never_hide_a_readable_one(servicenow, created):
    """1-2 are hidden; 1 goes (and 6 comes) before the next request: 3 must still be read."""
    rows = [_gear(n) for n in range(1, 6)]
    servicenow.tables["cmdb_ci_netgear"] = rows
    servicenow.hidden = {_sid(1), _sid(2)}
    seen: list[str] = []

    def change_after_page_one(query: str) -> None:
        seen.append(query)
        if len(seen) == 2:
            rows.pop(0)
            if created:
                rows.append(_gear(6))

    servicenow.on_query = change_after_page_one
    found = await _provider({"page_size": 2}).list_objects(GEAR, context=_ctx())
    expected = [3, 4, 5, 6] if created else [3, 4, 5]
    assert [o.name for o in found] == [f"edge-{n}" for n in expected]
    assert set(servicenow.offsets()) == {0}


async def test_acls_hiding_more_than_the_widest_window_fail_the_read(servicenow, monkeypatch):
    monkeypatch.setattr(provider_module, "MAX_WINDOW", 8)
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 21)]
    servicenow.hidden = {_sid(n) for n in range(1, 20)}
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 2}).list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED
    assert servicenow.limits() == [2, 8]


async def test_records_out_of_sys_id_order_fail_the_read(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in (1, 3, 2)]
    servicenow.sort = False
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 3}).list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


@pytest.mark.parametrize("page_size", [2, 5])
async def test_without_a_total_a_read_fails_short_page_or_full(servicenow, page_size):
    """A short page without a total may be rows the ACLs hid, not the end."""
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 4)]
    servicenow.send_total = False
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": page_size}).list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_without_a_total_a_limited_preview_still_reads(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 4)]
    servicenow.send_total = False
    found = await _provider({"page_size": 5}).list_objects(GEAR, limit=2, context=_ctx())
    assert len(found) == 2


async def test_the_page_limit_raises_rather_than_returning_a_short_answer(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 10)]
    with pytest.raises(InventoryProviderError) as raised:
        await _provider({"page_size": 2}, max_pages=2).list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED


async def test_a_limit_reads_no_more_than_it_shows(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 10)]
    found = await _provider().list_objects(GEAR, limit=2, context=_ctx())
    assert len(found) == 2
    assert len(servicenow.requests) == 1
    assert servicenow.requests[0].url.params["sysparm_limit"] == "2"


@pytest.mark.parametrize(
    "body",
    [
        {"result": {"sys_id": "x"}},
        ["not", "an", "object"],
        {"result": ["row"]},
        {"result": [{"name": {"value": "no sys_id"}}]},
        {"result": [{"sys_id": {"value": "NOT-A-SYS-ID"}}]},
    ],
)
async def test_a_malformed_list_fails_the_read(servicenow, body):
    # With a total that ends the read, only the shape of the answer can fail it.
    headers = {"X-Total-Count": "0"}
    servicenow.override = lambda request: httpx.Response(200, json=body, headers=headers)
    with pytest.raises(InventoryProviderError) as raised:
        await _provider().list_objects(GEAR, context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.PAGINATION_FAILED
    assert "X-Total-Count" not in raised.value.envelope.message


async def test_an_empty_list_with_a_total_is_an_empty_read(servicenow):
    servicenow.override = lambda request: httpx.Response(
        200, json={"result": []}, headers={"X-Total-Count": "0"}
    )
    assert await _provider().list_objects(GEAR, context=_ctx()) == []


# -- mapping and single reads ---------------------------------------------------------


async def test_a_record_maps_values_labels_edges_link_and_marker(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    [obj] = await _provider().list_objects(GEAR, context=_ctx())
    assert obj.external_id == _sid(1)
    assert obj.attributes["class"] == "IP Router"
    assert obj.attributes["status"] == "Installed"
    assert obj.attributes["location"] == "Amsterdam DC"
    assert obj.attributes["model"] == "Router 1000"
    # ServiceNow's "" is no value.
    assert obj.attributes["fqdn"] is None
    assert obj.attributes["company"] is None
    edges = {edge.rel: edge.target_external_id for edge in obj.relationships}
    assert edges == {"location": _sid(900), "manufacturer": _sid(800), "model": _sid(700)}
    assert obj.descriptive["provider_url"] == f"{URL}/cmdb_ci_ip_router.do?sys_id={_sid(1)}"
    assert obj.source_version == {"marker": "2026-12-01 10:00:00"}


async def test_a_link_uses_the_family_table_without_a_usable_class(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, sys_class_name=("x.y/../z", "Odd"), sys_updated_on="not a stamp")
    ]
    [obj] = await _provider({"public_url": "https://sn.example"}).list_objects(GEAR, context=_ctx())
    assert (
        obj.descriptive["provider_url"] == f"https://sn.example/cmdb_ci_netgear.do?sys_id={_sid(1)}"
    )
    assert "marker" not in obj.source_version


async def test_get_object_reads_one_record_through_the_filters(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1, name="hgm-a"), _gear(2, name="other")]
    provider = _provider(
        {
            "inventory_filter": {
                "queries": {GEAR: [{"field": "name", "lookup": "starts_with", "value": "hgm-"}]}
            }
        }
    )
    obj = await provider.get_object(GEAR, _sid(1), context=_ctx())
    assert obj.name == "hgm-a"
    assert servicenow.queries()[-1] == (f"nameSTARTSWITHhgm-^sys_id={_sid(1)}^ORDERBYsys_id")
    for missing in (_sid(2), _sid(3), "987654321", _sid(0xABC).upper()):
        with pytest.raises(InventoryProviderError) as raised:
            await provider.get_object(GEAR, missing, context=_ctx())
        assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


def _adapter(n: int, ci: int | None, ci_class: str, **overrides: Any) -> dict[str, Any]:
    """A network adapter on CI ``ci`` (none when ``None``) of class ``ci_class``."""
    row: dict[str, Any] = {
        "sys_id": _sid(n),
        "name": f"nic-{n}",
        "sys_class_name": ("cmdb_ci_network_adapter", "Network Adapter"),
        "cmdb_ci": (_sid(ci), f"ci-{ci}") if ci is not None else ("", ""),
        "cmdb_ci.sys_class_name": (ci_class, ci_class) if ci is not None else ("", ""),
        "sys_updated_on": "2026-12-01 10:00:00",
    }
    row.update(overrides)
    return row


def _ci_edges(obj: Any) -> dict[str, tuple[str, str]]:
    return {
        e.rel: (e.target_object_type, e.target_external_id)
        for e in obj.relationships
        if e.rel in ("network_gear", "server")
    }


async def test_an_adapter_has_an_edge_to_its_ci_in_the_family_its_class_is_in(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1), _gear(2, sys_class_name="cmdb_ci_netgear")]
    servicenow.tables["cmdb_ci_server"] = [
        _gear(3, sys_class_name=("cmdb_ci_linux_server", "Linux Server"))
    ]
    servicenow.tables["cmdb_ci_network_adapter"] = [
        _adapter(10, 1, "cmdb_ci_ip_router"),
        _adapter(11, 3, "cmdb_ci_linux_server"),
        _adapter(12, 2, "cmdb_ci_netgear"),
        # A PC is in neither family's table, and an adapter on no CI has nothing to link.
        _adapter(13, 4, "cmdb_ci_computer"),
        _adapter(14, None, ""),
        _adapter(15, 5, "cmdb_ci_ip_router"),
    ]
    found = await _provider().list_objects(ADAPTER, context=_ctx())
    assert [_ci_edges(o) for o in found] == [
        {"network_gear": (GEAR, _sid(1))},
        {"server": (SERVER, _sid(3))},
        {"network_gear": (GEAR, _sid(2))},
        {},
        {},
        {"network_gear": (GEAR, _sid(5))},
    ]
    assert found[0].attributes["ci_sys_id"] == _sid(1)
    [listing] = [r for r in servicenow.requests if "network_adapter" in r.url.path]
    assert "cmdb_ci.sys_class_name" in listing.url.params["sysparm_fields"].split(",")
    # One question per class and table, for the whole read; a class named like its
    # family's table needs none.
    probes = sorted(
        (r.url.path.rsplit("/", 1)[1], r.url.params["sysparm_query"])
        for r in servicenow.requests
        if "network_adapter" not in r.url.path
    )
    assert probes == [
        ("cmdb_ci_netgear", "sys_class_name=cmdb_ci_computer"),
        ("cmdb_ci_netgear", "sys_class_name=cmdb_ci_ip_router"),
        ("cmdb_ci_netgear", "sys_class_name=cmdb_ci_linux_server"),
        ("cmdb_ci_server", "sys_class_name=cmdb_ci_computer"),
        ("cmdb_ci_server", "sys_class_name=cmdb_ci_linux_server"),
    ]


async def test_a_class_the_acls_hide_entirely_still_finds_its_family(servicenow):
    """X-Total-Count counts records before ACLs, so hidden ones still say where a class is."""
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    servicenow.tables["cmdb_ci_server"] = []
    servicenow.tables["cmdb_ci_network_adapter"] = [_adapter(10, 1, "cmdb_ci_ip_router")]
    servicenow.hidden = {_sid(1)}
    obj = await _provider().get_object(ADAPTER, _sid(10), context=_ctx())
    assert _ci_edges(obj) == {"network_gear": (GEAR, _sid(1))}


async def test_an_unusable_class_name_is_never_sent(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = []
    servicenow.tables["cmdb_ci_server"] = []
    servicenow.tables["cmdb_ci_network_adapter"] = [_adapter(10, 1, "x^NQname=y")]
    [obj] = await _provider().list_objects(ADAPTER, context=_ctx())
    assert _ci_edges(obj) == {}
    assert len(servicenow.requests) == 1


# -- CI relationships -----------------------------------------------------------------

DEPENDS_ON = (_sid(0xD1), "Depends on::Used by")
CONNECTS_TO = (_sid(0xD2), "Connects to::Connected by")
RUNS_ON = (_sid(0xD3), "Runs on::Runs")
RELATED = {"ci_relationships": True}


def _relation(
    n: int,
    parent: int,
    child: int,
    child_class: str,
    kind: tuple[str, str],
    updated: str = "2026-12-01 10:00:00",
    parent_class: str = "cmdb_ci_ip_router",
) -> dict[str, Any]:
    return {
        "sys_id": _sid(0x5000 + n),
        "parent": (_sid(parent), f"ci-{parent}"),
        "parent.sys_class_name": (parent_class, parent_class),
        "child": (_sid(child), f"ci-{child}"),
        "child.sys_class_name": (child_class, child_class),
        "type": kind,
        "type.name": (kind[1], kind[1]),
        "sys_updated_on": updated,
    }


def _related_cmdb(servicenow: MockTable) -> None:
    """Gear 1 and 2, server 3, an application 4, and relationships among them."""
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1),
        _gear(2, sys_class_name=("cmdb_ci_ip_switch", "IP Switch")),
    ]
    servicenow.tables["cmdb_ci_server"] = [
        _gear(3, sys_class_name=("cmdb_ci_linux_server", "Linux Server"))
    ]
    servicenow.tables["cmdb_rel_ci"] = [
        _relation(1, 1, 2, "cmdb_ci_ip_switch", CONNECTS_TO),
        _relation(2, 1, 3, "cmdb_ci_linux_server", DEPENDS_ON),
        # An application is in no family: no edge.
        _relation(3, 1, 4, "cmdb_ci_appl", RUNS_ON),
        _relation(4, 2, 3, "cmdb_ci_linux_server", DEPENDS_ON),
        # The server's own relationship: not gear's.
        _relation(5, 3, 1, "cmdb_ci_ip_router", DEPENDS_ON, parent_class="cmdb_ci_linux_server"),
    ]


def _edges(obj: Any) -> list[tuple[str, str, str]]:
    static = {"location", "company", "manufacturer", "model", "network_gear", "server"}
    return [
        (e.rel, e.target_object_type, e.target_external_id)
        for e in obj.relationships
        if e.rel not in static
    ]


def _relationship_queries(servicenow: MockTable) -> list[str]:
    return [
        r.url.params["sysparm_query"] for r in servicenow.requests if r.url.path.endswith("rel_ci")
    ]


@pytest.mark.parametrize(
    ("label", "rel"),
    [
        ("Depends on::Used by", "depends_on"),
        ("In Rack::Rack contains", "in_rack"),
        ("Exchanges data with::Exchanges data with", "exchanges_data_with"),
        ("IP Connection::IP Connection", "ip_connection"),
        ("Located In::Contains Room", "located_in"),
        ("Custom", "custom"),
        ("Hängt ab von::Wird verwendet von", "hangt_ab_von"),
        ("Ｆｅｅｄｓ::Fed by", "feeds"),
        ("::Used by", None),
        ("", None),
        (None, None),
    ],
)
def test_a_relationship_type_is_named_after_its_parent_side(label, rel):
    assert _rel_name(label) == rel


async def test_an_edge_is_named_after_the_types_stored_name_not_its_label(servicenow):
    """A label in the integration user's language must not rename the edge."""
    _related_cmdb(servicenow)
    translated = (DEPENDS_ON[0], "Hängt ab von::Wird verwendet von")
    servicenow.tables["cmdb_rel_ci"] = [
        {
            **_relation(1, 1, 3, "cmdb_ci_linux_server", translated),
            "type.name": (DEPENDS_ON[1], DEPENDS_ON[1]),
        },
        # No stored name to read (a type the ACLs hide): the label it is.
        {**_relation(2, 2, 3, "cmdb_ci_linux_server", translated), "type.name": ("", "")},
    ]
    found = await _provider(RELATED).list_objects(GEAR, context=_ctx())
    assert [_edges(o) for o in found] == [
        [("depends_on", SERVER, _sid(3))],
        [("hangt_ab_von", SERVER, _sid(3))],
    ]


async def test_ci_relationships_are_not_read_unless_asked_for(servicenow):
    _related_cmdb(servicenow)
    found = await _provider().list_objects(GEAR, context=_ctx())
    assert [_edges(o) for o in found] == [[], []]
    assert _relationship_queries(servicenow) == []


async def test_ci_relationships_become_edges_on_the_parent(servicenow):
    _related_cmdb(servicenow)
    found = await _provider(RELATED).list_objects(GEAR, context=_ctx())
    assert [_edges(o) for o in found] == [
        [("connects_to", GEAR, _sid(2)), ("depends_on", SERVER, _sid(3))],
        [("depends_on", SERVER, _sid(3))],
    ]
    # Static edges stay.
    assert {e.rel for e in found[0].relationships} >= {"location", "model"}
    [query] = _relationship_queries(servicenow)
    children = "^OR".join(
        f"child.sys_class_nameINSTANCEOF{t}"
        for t in (
            "cmdb_ci_netgear",
            "cmdb_ci_server",
            "cmdb_ci_network_adapter",
            "cmdb_ci_ip_address",
            "cmdb_ci_ip_network",
            "cmdb_ci_rack",
        )
    )
    assert query == f"parentIN{_sid(1)},{_sid(2)}^{children}^ORDERBYsys_id"


async def test_ci_relationships_are_read_in_chunks_and_pages(servicenow, monkeypatch):
    monkeypatch.setattr(provider_module, "_IN_CHUNK", 2)
    servicenow.tables["cmdb_ci_netgear"] = [_gear(n) for n in range(1, 6)]
    servicenow.tables["cmdb_ci_server"] = []
    servicenow.tables["cmdb_rel_ci"] = [
        _relation(n * 10 + k, n, 100 + k, "cmdb_ci_ip_router", CONNECTS_TO)
        for n in range(1, 6)
        for k in range(3)
    ]
    pages = [
        page
        async for page in _provider({**RELATED, "page_size": 4}).iter_object_pages(
            GEAR, context=_ctx()
        )
    ]
    found = [o for page in pages for o in page]
    assert [len(_edges(o)) for o in found] == [3] * 5
    assert {target for o in found for _, _, target in _edges(o)} == {
        _sid(100 + k) for k in range(3)
    }
    parents = [re.findall(r"parentIN([0-9a-f,]+)", q)[0] for q in _relationship_queries(servicenow)]
    # Page one (1-4) in two chunks of two, page two (5) in one; each read keyed in pages.
    assert sorted(set(parents)) == sorted({f"{_sid(1)},{_sid(2)}", f"{_sid(3)},{_sid(4)}", _sid(5)})
    assert any("sys_id>" in q for q in _relationship_queries(servicenow))


IN_RACK = (_sid(0xD4), "In Rack::Rack contains")


def _rack(n: int, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "sys_id": _sid(n),
        "name": f"rack-{n}",
        "sys_class_name": ("cmdb_ci_rack", "Rack"),
        "install_status": ("1", "Installed"),
        "location": (_sid(900), "Amsterdam DC"),
        "company": (_sid(801), "Example Corp"),
        "manufacturer": (_sid(800), "Example Racks"),
        "model_id": (_sid(702), "42U"),
        "serial_number": "RK-1",
        "asset_tag": "",
        "rack_units": "42",
        "rack_units_in_use": "7",
        "sys_updated_on": "2026-12-01 10:00:00",
    }
    row.update(overrides)
    return row


async def test_a_rack_maps_its_size_and_edges(servicenow):
    servicenow.tables["cmdb_ci_rack"] = [_rack(50)]
    [rack] = await _provider().list_objects(RACK, context=_ctx())
    assert rack.name == "rack-50"
    assert rack.attributes["rack_units"] == "42"
    assert rack.attributes["rack_units_in_use"] == "7"
    assert rack.attributes["class"] == "Rack"
    assert rack.attributes["location"] == "Amsterdam DC"
    assert {e.rel: e.target_external_id for e in rack.relationships} == {
        "location": _sid(900),
        "company": _sid(801),
        "manufacturer": _sid(800),
        "model": _sid(702),
    }
    assert rack.descriptive["provider_url"] == f"{URL}/cmdb_ci_rack.do?sys_id={_sid(50)}"


async def test_gear_in_a_rack_has_an_in_rack_edge_to_it(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    servicenow.tables["cmdb_ci_server"] = []
    servicenow.tables["cmdb_ci_rack"] = [_rack(50)]
    servicenow.tables["cmdb_rel_ci"] = [_relation(1, 1, 50, "cmdb_ci_rack", IN_RACK)]
    [gear] = await _provider(RELATED).list_objects(GEAR, context=_ctx())
    assert _edges(gear) == [("in_rack", RACK, _sid(50))]


async def test_get_object_carries_its_ci_relationships(servicenow):
    _related_cmdb(servicenow)
    obj = await _provider(RELATED).get_object(SERVER, _sid(3), context=_ctx())
    assert _edges(obj) == [("depends_on", GEAR, _sid(1))]


async def test_a_family_that_is_no_ci_reads_no_relationships(servicenow):
    _related_cmdb(servicenow)
    servicenow.tables["cmn_location"] = [{"sys_id": _sid(900), "name": "Amsterdam DC"}]
    await _provider(RELATED).list_objects(LOCATION, context=_ctx())
    assert _relationship_queries(servicenow) == []


async def test_a_delta_read_reads_again_the_cis_whose_relationships_changed(servicenow):
    """A relationship saved after the marker does not touch its parent's sys_updated_on."""
    _related_cmdb(servicenow)
    old, new = "2026-11-01 10:00:00", "2026-12-01 10:00:00"
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, sys_updated_on=old),
        _gear(2, sys_class_name=("cmdb_ci_ip_switch", "IP Switch"), sys_updated_on=new),
        _gear(6, name="out-of-scope", sys_updated_on=old),
        _gear(7, sys_updated_on=old),
    ]
    servicenow.tables["cmdb_rel_ci"] = [
        _relation(1, 1, 2, "cmdb_ci_ip_switch", CONNECTS_TO, updated=new),
        _relation(2, 1, 3, "cmdb_ci_linux_server", DEPENDS_ON, updated=old),
        _relation(3, 2, 3, "cmdb_ci_linux_server", DEPENDS_ON, updated=new),
        _relation(4, 6, 3, "cmdb_ci_linux_server", DEPENDS_ON, updated=new),
        # A server's changed relationship is not gear's to read again.
        _relation(
            5,
            3,
            7,
            "cmdb_ci_ip_router",
            DEPENDS_ON,
            updated=new,
            parent_class="cmdb_ci_linux_server",
        ),
    ]
    provider = _provider(
        {
            **RELATED,
            "delta_grace_seconds": 0,
            "inventory_filter": {
                "queries": {GEAR: [{"field": "name", "lookup": "starts_with", "value": "edge-"}]}
            },
        }
    )
    found = await provider.list_objects(GEAR, context=_ctx(since=new))
    assert [(o.name, _edges(o)) for o in found] == [
        ("edge-2", [("depends_on", SERVER, _sid(3))]),
        # Unchanged itself, read again for its new relationship, with all of them.
        ("edge-1", [("connects_to", GEAR, _sid(2)), ("depends_on", SERVER, _sid(3))]),
    ]
    queries = _relationship_queries(servicenow)
    assert queries[0] == (
        f"sys_updated_on>={new}^parent.sys_class_nameINSTANCEOFcmdb_ci_netgear^ORDERBYsys_id"
    )
    reread = [q for q in servicenow.queries() if "sys_idIN" in q and "parentIN" not in q]
    assert reread == [f"nameSTARTSWITHedge-^sys_idIN{_sid(1)},{_sid(6)}^ORDERBYsys_id"]


async def test_a_relationship_whose_child_left_every_family_drops_its_edge(servicenow):
    """Its child is now an application: the parent is read again, without the edge."""
    _related_cmdb(servicenow)
    old, new = "2026-11-01 10:00:00", "2026-12-01 10:00:00"
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1, sys_updated_on=old)]
    servicenow.tables["cmdb_rel_ci"] = [
        _relation(1, 1, 4, "cmdb_ci_appl", DEPENDS_ON, updated=new),
    ]
    provider = _provider({**RELATED, "delta_grace_seconds": 0})
    found = await provider.list_objects(GEAR, context=_ctx(since=new))
    assert [(o.name, _edges(o)) for o in found] == [("edge-1", [])]


async def test_a_relationship_change_moves_its_parents_marker_past_it(servicenow):
    """Else the platform's marker stays behind and every delta reads the change again."""
    _related_cmdb(servicenow)
    old, since, new = "2026-11-01 10:00:00", "2026-12-01 10:00:00", "2026-12-02 08:30:00"
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, sys_updated_on=old),
        _gear(2, sys_class_name=("cmdb_ci_ip_switch", "IP Switch"), sys_updated_on=new),
    ]
    servicenow.tables["cmdb_rel_ci"] = [
        _relation(1, 1, 3, "cmdb_ci_linux_server", DEPENDS_ON, updated=since),
        _relation(2, 1, 2, "cmdb_ci_ip_switch", CONNECTS_TO, updated=new),
        # Older than the CI itself: the CI's own time stays its marker.
        _relation(3, 2, 3, "cmdb_ci_linux_server", DEPENDS_ON, updated=since),
    ]
    # The read starts after every change here, so no marker is capped.
    servicenow.date = "Wed, 02 Dec 2026 12:00:00 GMT"
    provider = _provider({**RELATED, "delta_grace_seconds": 0})
    found = await provider.list_objects(GEAR, context=_ctx(since=since))
    assert {o.name: o.source_version["marker"] for o in found} == {
        "edge-1": new,
        "edge-2": new,
    }
    # A full read does not look for changed relationships: each CI keeps its own time.
    full = await provider.list_objects(GEAR, context=_ctx())
    assert {o.name: o.source_version["marker"] for o in full} == {"edge-1": old, "edge-2": new}


@pytest.mark.parametrize("since", [None, "2026-11-01 00:00:00"])
async def test_with_relationships_no_marker_is_later_than_the_reads_start(
    servicenow, monkeypatch, since
):
    """A relationship saved mid-read after its parent was read stays ahead of the marker.

    The cap is when the first request reached ServiceNow: the ``Date`` of its answer,
    less the 30 s it took, less the second ``Date`` drops.
    """
    _related_cmdb(servicenow)
    servicenow.tables["cmdb_ci_netgear"] = [
        _gear(1, sys_updated_on="2026-12-01 09:00:00"),
        # Saved while the read ran, after it started.
        _gear(
            2,
            sys_class_name=("cmdb_ci_ip_switch", "IP Switch"),
            sys_updated_on="2026-12-01 10:30:00",
        ),
    ]
    for relation in servicenow.tables["cmdb_rel_ci"]:
        relation["sys_updated_on"] = "2026-10-01 00:00:00"
    servicenow.date = "Tue, 01 Dec 2026 10:00:00 GMT"
    ticks = iter(float(n) * 30 for n in range(1000))
    monkeypatch.setattr(provider_module, "monotonic", lambda: next(ticks))
    found = await _provider({**RELATED, "delta_grace_seconds": 0}).list_objects(
        GEAR, context=_ctx(since=since)
    )
    assert {o.name: o.source_version["marker"] for o in found} == {
        "edge-1": "2026-12-01 09:00:00",
        "edge-2": "2026-12-01 09:59:29",
    }
    # Without relationships nothing is read but the CIs: their own times stand.
    found = await _provider().list_objects(GEAR, context=_ctx(since=since))
    assert found[1].source_version["marker"] == "2026-12-01 10:30:00"


@pytest.mark.parametrize("date", [None, "", "not a date", "Tue, 01 Dec 2026 10:00:00"])
async def test_without_a_readable_clock_no_ci_carries_a_marker(servicenow, date):
    """No moment to cap at: the platform's marker must stay where it was."""
    _related_cmdb(servicenow)
    servicenow.date = date
    found = await _provider(RELATED).list_objects(GEAR, context=_ctx())
    assert found and all("marker" not in o.source_version for o in found)
    # Without relationships, nothing needs the clock.
    found = await _provider().list_objects(GEAR, context=_ctx())
    assert all("marker" in o.source_version for o in found)


async def test_a_full_read_does_not_look_for_changed_relationships(servicenow):
    _related_cmdb(servicenow)
    await _provider(RELATED).list_objects(GEAR, context=_ctx(since="not a stamp"))
    assert all(q.startswith("parentIN") for q in _relationship_queries(servicenow))


def test_an_unknown_family_is_refused():
    with pytest.raises(InventoryProviderError) as raised:
        _provider()._family("servicenow.nothing", "op")
    assert raised.value.envelope.code == ProviderErrorCode.MALFORMED_QUERY


async def test_devices_and_sites_are_read_as_families(servicenow):
    provider = _provider()
    for call in (
        provider.list(ResourceType.DEVICE, context=_ctx()),
        provider.get(ResourceType.SITE, "x", context=_ctx()),
        provider.query_devices("", context=_ctx()),
        provider.list_sites(context=_ctx()),
    ):
        with pytest.raises(InventoryProviderError) as raised:
            await call
        assert raised.value.envelope.code == ProviderErrorCode.SCHEMA_VALIDATION_FAILED
    assert await provider.list(ResourceType.VLAN, context=_ctx()) == []
    with pytest.raises(InventoryProviderError):
        await provider.get(ResourceType.VLAN, "x", context=_ctx())


# -- connection test, discovery and bindings ------------------------------------------


async def test_connection_and_discovery_read_one_record(servicenow):
    servicenow.tables["cmdb_ci_netgear"] = [_gear(1)]
    provider = _provider()
    result = await provider.test_connection(context=_ctx("test_connection"))
    assert result.ok, result
    discovery = await provider.discover(context=_ctx("discover"))
    assert {spec.id for spec in discovery.object_types} == set(ALL_OBJECT_TYPE_IDS)
    assert {(b.target, b.object_type) for b in discovery.bindings} == {
        ("device", GEAR),
        ("site", LOCATION),
    }


async def test_a_failed_connection_is_reported_not_raised(servicenow):
    result = await _provider(secret="wrong-password-0123456789").test_connection(
        context=_ctx("test_connection")
    )
    assert not result.ok
    assert result.error is not None
    assert result.error["code"] == ProviderErrorCode.AUTH_FAILED.value


def test_bindings_carry_the_status_map_and_credential_paths():
    config = ServiceNowProviderConfig.model_validate(
        {
            "url": URL,
            "username": USERNAME,
            "secret_ref": SECRET_REF,
            "status_map": {"retired": "disabled"},
            "field_map": {"access_config.ssh.username_ref": "short_description"},
        }
    )
    device, site = bindings_for(config, object_types=[GEAR, LOCATION])
    assert device.maintenance_state_map == {"*": "active", "retired": "disabled"}
    assert device.secret_refs == {"ssh.username_ref": "short_description"}
    assert site.object_type == LOCATION
    assert bindings_for(config, object_types=[LOCATION]) == (site,)


def test_the_factory_builds_a_provider():
    provider = build_servicenow_provider(
        provider_id="servicenow:x",
        config={"url": URL, "username": USERNAME, "secret_ref": SECRET_REF},
        services=FakePlatformServices(token=PASSWORD, provider_id="servicenow:x"),
    )
    assert provider.provider_type == "servicenow"


def test_the_mock_reads_only_what_it_knows():
    with pytest.raises(AssertionError):
        _matches({"name": "x"}, "name!=x")
    assert parse_qs(urlsplit("https://x/?a=1").query) == {"a": ["1"]}
