# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fill an Infrahub with a small schema and known data, as an operator's script would.

The schema is loaded through ``POST /api/schema/load`` and every object is created
through GraphQL mutations with the run's API token, so the provider under test reads
exactly what a real instance holds. The schema follows the shape of Infrahub's demo
schema (InfraDevice, LocationCountry and LocationSite in a hierarchy, IpamIPAddress),
so the provider's default bindings apply. Addresses are from documentation ranges and
every name is plainly made up (CONTRIBUTING.md, "Development").
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("INFRAHUB_URL", "")
TOKEN = os.environ.get("INFRAHUB_TOKEN", "")
#: The release under test, as the runner names it; informational.
VERSION = os.environ.get("INFRAHUB_VERSION", "")


def _attr(name: str, kind: str = "Text", **extra: Any) -> dict[str, Any]:
    return {"name": name, "kind": kind, "optional": True, **extra}


def _one(name: str, peer: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "peer": peer,
        "cardinality": "one",
        "kind": "Attribute",
        "optional": True,
        **extra,
    }


SCHEMA: dict[str, Any] = {
    "version": "1.0",
    "generics": [
        {
            "name": "Generic",
            "namespace": "Location",
            "hierarchical": True,
            "human_friendly_id": ["name__value"],
            "display_labels": ["name__value"],
            "attributes": [_attr("name", unique=True, optional=False), _attr("description")],
        },
        {
            "name": "Interface",
            "namespace": "Infra",
            "human_friendly_id": ["device__name__value", "name__value"],
            "display_labels": ["name__value"],
            "attributes": [
                _attr("name", optional=False),
                _attr("speed", "Number"),
                _attr("enabled", "Boolean", default_value=True),
            ],
            "relationships": [
                {
                    "name": "device",
                    "peer": "InfraDevice",
                    "identifier": "device__interface",
                    "optional": False,
                    "cardinality": "one",
                    "kind": "Parent",
                }
            ],
        },
    ],
    "nodes": [
        {
            "name": "Country",
            "namespace": "Location",
            "inherit_from": ["LocationGeneric"],
            "parent": "",
            "children": "LocationSite",
            "display_labels": ["name__value"],
        },
        {
            "name": "Site",
            "namespace": "Location",
            "inherit_from": ["LocationGeneric"],
            "parent": "LocationCountry",
            "children": "",
            "display_labels": ["name__value"],
            "attributes": [_attr("address"), _attr("city")],
        },
        {
            "name": "Manufacturer",
            "namespace": "Organization",
            "human_friendly_id": ["name__value"],
            "display_labels": ["name__value"],
            "attributes": [_attr("name", unique=True, optional=False)],
        },
        {
            "name": "Platform",
            "namespace": "Infra",
            "human_friendly_id": ["name__value"],
            "display_labels": ["name__value"],
            "attributes": [_attr("name", unique=True, optional=False), _attr("napalm_driver")],
            "relationships": [_one("manufacturer", "OrganizationManufacturer")],
        },
        {
            "name": "Device",
            "namespace": "Infra",
            "human_friendly_id": ["name__value"],
            "display_labels": ["name__value"],
            # Infrahub orders by this unless told otherwise: the provider reads by id.
            "order_by": ["name__value"],
            "attributes": [
                _attr("name", unique=True, optional=False),
                _attr("description"),
                _attr("serial_number"),
                _attr(
                    "status",
                    "Dropdown",
                    choices=[
                        {"name": "active"},
                        {"name": "provisioning"},
                        {"name": "maintenance"},
                        {"name": "drained"},
                    ],
                ),
                _attr("role", "Dropdown", choices=[{"name": "core"}, {"name": "edge"}]),
                _attr("rack_units", "Number"),
                _attr("monitored", "Boolean"),
                # Where the large-data tests reach a device: one address object per
                # device would take minutes to create.
                _attr("management_ip", "IPHost"),
                # Never read: a provider has no business with a password.
                _attr("enable_password", "Password"),
            ],
            "relationships": [
                _one("site", "LocationSite"),
                _one("primary_address", "IpamIPAddress", identifier="device__primary_address"),
                _one("platform", "InfraPlatform"),
                {
                    "name": "interfaces",
                    "peer": "InfraInterface",
                    "identifier": "device__interface",
                    "cardinality": "many",
                    "kind": "Component",
                    "optional": True,
                },
                {
                    "name": "tags",
                    "peer": "BuiltinTag",
                    "cardinality": "many",
                    "kind": "Attribute",
                    "optional": True,
                },
            ],
        },
        {
            "name": "InterfaceL3",
            "namespace": "Infra",
            "inherit_from": ["InfraInterface"],
            "display_labels": ["name__value"],
            "relationships": [
                {
                    "name": "ip_addresses",
                    "peer": "IpamIPAddress",
                    "identifier": "interface__ip",
                    "cardinality": "many",
                    "kind": "Attribute",
                    "optional": True,
                }
            ],
        },
        {
            "name": "IPAddress",
            "namespace": "Ipam",
            "inherit_from": ["BuiltinIPAddress"],
            "display_labels": ["address__value"],
            # To the generic: the provider finds the node's family by its own kind.
            "relationships": [_one("interface", "InfraInterface", identifier="interface__ip")],
        },
        {
            "name": "VLAN",
            "namespace": "Infra",
            "human_friendly_id": ["name__value"],
            "display_labels": ["name__value"],
            "attributes": [_attr("name", unique=True, optional=False), _attr("vlan_id", "Number")],
            "relationships": [_one("site", "LocationSite")],
        },
    ],
}


@contextmanager
def client() -> Iterator[httpx.Client]:
    with httpx.Client(base_url=URL, headers={"X-INFRAHUB-KEY": TOKEN}, timeout=300) as api:
        yield api


def gql(
    api: httpx.Client,
    query: str,
    variables: Mapping[str, Any] | None = None,
    *,
    branch: str = "main",
) -> dict[str, Any]:
    response = api.post(f"/graphql/{branch}", json={"query": query, "variables": variables or {}})
    if response.status_code >= 400:
        raise AssertionError(f"GraphQL: {response.status_code} {response.text[:2000]}")
    body = response.json()
    if body.get("errors"):
        raise AssertionError(f"GraphQL: {json.dumps(body['errors'])[:2000]}")
    return body["data"]


def load_schema(api: httpx.Client) -> None:
    """Load :data:`SCHEMA` and wait until GraphQL serves it. Loading it again is a no-op."""
    response = api.post("/api/schema/load", params={"branch": "main"}, json={"schemas": [SCHEMA]})
    if response.status_code >= 400:
        raise AssertionError(f"schema load: {response.status_code} {response.text[:2000]}")
    deadline = time.monotonic() + 120
    while True:
        try:
            response = api.post(
                "/graphql/main", json={"query": "{ InfraDevice(limit: 1) { count } }"}
            )
            probe = response.json() if response.is_success else None
        except (httpx.TransportError, ValueError) as error:
            response, probe = None, {"errors": [repr(error)]}
        if isinstance(probe, dict) and not probe.get("errors") and probe.get("data"):
            return
        if time.monotonic() > deadline:
            seen = probe if probe is not None else f"HTTP {response and response.status_code}"
            raise AssertionError(f"the schema was not served: {seen}")
        time.sleep(1)


def _literal(value: Any) -> str:
    """A Python value as a GraphQL input literal: an attribute or a relationship."""
    if isinstance(value, Ref):
        return f'{{id: "{value.id}"}}'
    if isinstance(value, list):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    return f"{{value: {json.dumps(value)}}}"


@dataclass(frozen=True)
class Ref:
    """A relationship to the object with this id."""

    id: str


def _data(fields: Mapping[str, Any]) -> str:
    return ", ".join(f"{name}: {_literal(value)}" for name, value in fields.items())


def create(api: httpx.Client, kind: str, fields: Mapping[str, Any], *, branch: str = "main") -> str:
    data = gql(
        api, f"mutation {{ {kind}Create(data: {{{_data(fields)}}}) {{ ok object {{ id }} }} }}",
        branch=branch,
    )  # fmt: skip
    return str(data[f"{kind}Create"]["object"]["id"])


def create_many(api: httpx.Client, kind: str, items: list[Mapping[str, Any]]) -> list[str]:
    """Create many objects in one request: one aliased mutation each, run in order."""
    body = " ".join(
        f"m{index}: {kind}Create(data: {{{_data(fields)}}}) {{ ok object {{ id }} }}"
        for index, fields in enumerate(items)
    )
    data = gql(api, f"mutation {{ {body} }}")
    return [str(data[f"m{index}"]["object"]["id"]) for index in range(len(items))]


def update(api: httpx.Client, kind: str, ident: str, fields: Mapping[str, Any]) -> None:
    gql(api, f'mutation {{ {kind}Update(data: {{id: "{ident}", {_data(fields)}}}) {{ ok }} }}')


def update_many(
    api: httpx.Client, kind: str, changes: Iterable[tuple[str, Mapping[str, Any]]]
) -> None:
    body = " ".join(
        f'm{index}: {kind}Update(data: {{id: "{ident}", {_data(fields)}}}) {{ ok }}'
        for index, (ident, fields) in enumerate(changes)
    )
    gql(api, f"mutation {{ {body} }}")


def _delete_errors(api: httpx.Client, kind: str, ids: list[str]) -> list[Any]:
    """Delete ``ids`` in one mutation; the GraphQL errors it answered with."""
    body = " ".join(
        f'm{index}: {kind}Delete(data: {{id: "{ident}"}}) {{ ok }}'
        for index, ident in enumerate(ids)
    )
    response = api.post("/graphql/main", json={"query": f"mutation {{ {body} }}"})
    try:
        payload = response.json()
    except ValueError:
        payload = None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    # Only a GraphQL answer counts; a proxy's 503 or an HTML page deleted nothing.
    if not isinstance(payload, dict) or (response.status_code >= 400 and not errors):
        raise AssertionError(f"delete {kind}: {response.status_code} {response.text[:2000]}")
    if errors:
        return list(errors)
    # No errors: every delete in the mutation must say it is done.
    data = payload.get("data")
    results = [
        data.get(f"m{index}") if isinstance(data, dict) else None for index in range(len(ids))
    ]
    if not all(isinstance(result, dict) and result.get("ok") is True for result in results):
        raise AssertionError(f"delete {kind}: {response.status_code} {response.text[:2000]}")
    return []


def delete(api: httpx.Client, kind: str, ids: Iterable[str], *, chunk: int = 100) -> None:
    """Delete the objects; one already gone is not an error.

    A batch that answers with any error says nothing of the other ids in it, so its
    ids are then deleted one at a time, and only "Unable to find the node" for that
    one id counts as deleted.
    """
    ids = [ident for ident in ids if ident]
    for start in range(0, len(ids), chunk):
        part = ids[start : start + chunk]
        if not _delete_errors(api, kind, part):
            continue
        for ident in part:
            for error in _delete_errors(api, kind, [ident]):
                if "Unable to find the node" not in str(error.get("message")):
                    raise AssertionError(f"delete {kind} {ident}: {error}")


@dataclass
class Seeded:
    """The ids Infrahub gave what was created, by name."""

    countries: dict[str, str] = field(default_factory=dict)
    sites: dict[str, str] = field(default_factory=dict)
    devices: dict[str, str] = field(default_factory=dict)
    addresses: dict[str, str] = field(default_factory=dict)
    interfaces: dict[str, str] = field(default_factory=dict)
    vlans: dict[str, str] = field(default_factory=dict)
    platforms: dict[str, str] = field(default_factory=dict)
    manufacturers: dict[str, str] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)


#: name, site, primary address, status, role, platform
DEVICES = [
    ("edge-router-1", "ams01", "192.0.2.1/24", "active", "edge", "eos"),
    ("core-switch-1", "ams01", "192.0.2.2/24", "maintenance", "core", "eos"),
    ("edge-router-2", "lon01", "198.51.100.1/24", "drained", "edge", "junos"),
    # No address: read as an object, not projected as a device.
    ("branch-switch-1", "lon01", None, "provisioning", "core", None),
]
#: code, name, country
SITES = [("ams01", "Amsterdam DC", "nl"), ("lon01", "London DC", "uk")]
COUNTRIES = [("nl", "Netherlands"), ("uk", "United Kingdom")]


def seed_contract_data(api: httpx.Client, seeded: Seeded) -> None:
    for code, name in COUNTRIES:
        seeded.countries[code] = create(api, "LocationCountry", {"name": name})
    for code, name, country in SITES:
        seeded.sites[code] = create(
            api,
            "LocationSite",
            {"name": name, "address": f"1 {name} Street", "parent": Ref(seeded.countries[country])},
        )
    seeded.manufacturers["Example"] = create(api, "OrganizationManufacturer", {"name": "Example"})
    for name in ("eos", "junos"):
        seeded.platforms[name] = create(
            api,
            "InfraPlatform",
            {"name": name, "manufacturer": Ref(seeded.manufacturers["Example"])},
        )
    for name in ("blue", "red"):
        seeded.tags[name] = create(api, "BuiltinTag", {"name": f"hgm-{name}"})
    for name, site, address, status, role, platform in DEVICES:
        fields: dict[str, Any] = {
            "name": name,
            "serial_number": f"SN-{name}",
            "status": status,
            "role": role,
            "rack_units": 1,
            "monitored": True,
            "enable_password": "not-for-inventory",
            "site": Ref(seeded.sites[site]),
            "tags": [Ref(seeded.tags["blue"]), Ref(seeded.tags["red"])],
        }
        if address:
            seeded.addresses[name] = create(api, "IpamIPAddress", {"address": address})
            fields["primary_address"] = Ref(seeded.addresses[name])
        if platform:
            fields["platform"] = Ref(seeded.platforms[platform])
        seeded.devices[name] = create(api, "InfraDevice", fields)
    seeded.interfaces["edge-router-1"] = create(
        api,
        "InfraInterfaceL3",
        {
            "name": "eth0",
            "speed": 1000,
            "device": Ref(seeded.devices["edge-router-1"]),
            "ip_addresses": [Ref(seeded.addresses["edge-router-1"])],
        },
    )
    for name, vlan_id, site in (("users", 10, "ams01"), ("voice", 20, "lon01")):
        seeded.vlans[name] = create(
            api, "InfraVLAN", {"name": name, "vlan_id": vlan_id, "site": Ref(seeded.sites[site])}
        )


def delete_seeded(api: httpx.Client, seeded: Seeded) -> None:
    """Delete what was seeded, dependents first."""
    delete(api, "InfraVLAN", seeded.vlans.values())
    delete(api, "InfraInterfaceL3", seeded.interfaces.values())
    delete(api, "InfraDevice", seeded.devices.values())
    delete(api, "IpamIPAddress", seeded.addresses.values())
    delete(api, "BuiltinTag", seeded.tags.values())
    delete(api, "InfraPlatform", seeded.platforms.values())
    delete(api, "OrganizationManufacturer", seeded.manufacturers.values())
    delete(api, "LocationSite", seeded.sites.values())
    delete(api, "LocationCountry", seeded.countries.values())
