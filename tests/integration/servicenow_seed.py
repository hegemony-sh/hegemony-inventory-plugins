# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Synthetic network data in a ServiceNow instance, for the ServiceNow contract tests.

ServiceNow cannot be started for a run, so the data lives in a real instance (a
personal developer instance will do) and stays there. ``python -m
tests.integration.servicenow_seed`` creates whatever of it is missing and puts back any
field that drifted; the tests only look it up (:func:`load`).

The configuration items are synthetic: their names start with ``hgm-`` (an IP address
record is named after its address) and every
address is from the documentation ranges (RFC 5737, RFC 3849) and the example domains.
The locations, the manufacturer and the models are ServiceNow's own demo data, which
every developer instance ships: creating a location needs more than the ``itil`` role
the seeding account has, and a model a model manager. They are looked up by name.

Settings, from the environment:

- ``SERVICENOW_URL``: the instance, e.g. ``https://dev12345.service-now.com``.
- ``SERVICENOW_USERNAME`` and ``SERVICENOW_PASSWORD``: a user that can read the CMDB
  and the locations (``cmdb_read``), and, to seed, create configuration items
  (``itil``).
"""

from __future__ import annotations

import base64
import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("SERVICENOW_URL", "").rstrip("/")
USERNAME = os.environ.get("SERVICENOW_USERNAME", "")
PASSWORD = os.environ.get("SERVICENOW_PASSWORD", "")
PREFIX = "hgm-"

#: (code, full_name) of the demo locations the devices sit in: one branch of the demo
#: tree, from its root, so every parent of a site is a site too.
LOCATIONS = (
    ("apac", "Apac"),
    ("japan", "Apac/Japan"),
    ("tokyo", "Apac/Japan/Tokyo"),
    ("yurakucho", "Apac/Japan/Tokyo/2-10-1 Yurakucho, Chiyoda-ku, Tokyo"),
    ("ookayama", "Apac/Japan/Tokyo/2-12-1 Ookayama, Meguro-ku, Tokyo"),
)
MANUFACTURER = "Cisco"
#: Demo models, by the short name used below.
MODELS = {"catalyst": "Catalyst 6500", "adtran": "Total Access 924e"}

#: install_status values: Installed, In Maintenance, In Stock, Retired.
INSTALLED, IN_MAINTENANCE, IN_STOCK, RETIRED = "1", "3", "6", "7"


@dataclass(frozen=True)
class Device:
    name: str
    table: str
    site: str
    ip: str | None
    fqdn: str | None
    status: str
    model: str

    @property
    def mgmt_host(self) -> str | None:
        return self.ip or self.fqdn


DEVICES = (
    Device(
        "hgm-edge-rtr-1",
        "cmdb_ci_ip_router",
        "yurakucho",
        "192.0.2.1",
        "hgm-edge-rtr-1.example.net",
        INSTALLED,
        "adtran",
    ),
    Device(
        "hgm-edge-rtr-2",
        "cmdb_ci_ip_router",
        "ookayama",
        "198.51.100.1",
        None,
        IN_MAINTENANCE,
        "adtran",
    ),
    Device(
        "hgm-core-sw-1",
        "cmdb_ci_ip_switch",
        "yurakucho",
        "2001:db8::2",
        "hgm-core-sw-1.example.net",
        INSTALLED,
        "catalyst",
    ),
    Device("hgm-fw-1", "cmdb_ci_ip_firewall", "tokyo", "203.0.113.1", None, RETIRED, "catalyst"),
    # Reached by name: no address recorded.
    Device(
        "hgm-oob-1", "cmdb_ci_netgear", "tokyo", None, "hgm-oob-1.example.net", INSTALLED, "adtran"
    ),
    # Neither: stored, but never a platform device.
    Device("hgm-spare-sw-1", "cmdb_ci_ip_switch", "ookayama", None, None, IN_STOCK, "catalyst"),
    # Enough lab switches to need several pages of results.
    *(
        Device(
            f"hgm-lab-sw-{n:02d}",
            "cmdb_ci_ip_switch",
            "ookayama",
            f"192.0.2.{100 + n}",
            None,
            INSTALLED,
            "catalyst",
        )
        for n in range(1, 21)
    ),
)

#: (adapter name, device, MAC, address) for the devices with an adapter.
ADAPTERS = (
    ("hgm-edge-rtr-1-ge0", "hgm-edge-rtr-1", "00:00:5e:00:53:01", "192.0.2.1"),
    ("hgm-edge-rtr-2-ge0", "hgm-edge-rtr-2", "00:00:5e:00:53:02", "198.51.100.1"),
    ("hgm-core-sw-1-mgmt0", "hgm-core-sw-1", "00:00:5e:00:53:03", "2001:db8::2"),
)
#: (rack name, location, height in units)
RACKS = (("hgm-rack-1", "yurakucho", "42"), ("hgm-rack-2", "ookayama", "24"))
#: CI relationships, (parent, type, child): ServiceNow's own relationship types, by name.
CONNECTS_TO = "Connects to::Connected by"
DEPENDS_ON = "Depends on::Used by"
IN_RACK = "In Rack::Rack contains"
RELATIONSHIPS = (
    ("hgm-edge-rtr-1", CONNECTS_TO, "hgm-core-sw-1"),
    ("hgm-edge-rtr-2", CONNECTS_TO, "hgm-core-sw-1"),
    ("hgm-fw-1", DEPENDS_ON, "hgm-core-sw-1"),
    ("hgm-edge-rtr-1", IN_RACK, "hgm-rack-1"),
    ("hgm-core-sw-1", IN_RACK, "hgm-rack-1"),
    ("hgm-edge-rtr-2", IN_RACK, "hgm-rack-2"),
)
#: (network name, subnet, router, location)
NETWORKS = (
    ("hgm-net-yurakucho", "192.0.2.0/24", "hgm-edge-rtr-1", "yurakucho"),
    ("hgm-net-ookayama", "198.51.100.0/24", "hgm-edge-rtr-2", "ookayama"),
)


@dataclass
class Seeded:
    """sys_ids, by the names above."""

    locations: dict[str, str] = field(default_factory=dict)
    manufacturer: str = ""
    models: dict[str, str] = field(default_factory=dict)
    devices: dict[str, str] = field(default_factory=dict)
    adapters: dict[str, str] = field(default_factory=dict)
    addresses: dict[str, str] = field(default_factory=dict)
    networks: dict[str, str] = field(default_factory=dict)
    racks: dict[str, str] = field(default_factory=dict)
    relationship_types: dict[str, str] = field(default_factory=dict)
    #: By (parent, type, child) names.
    relationships: dict[tuple[str, str, str], str] = field(default_factory=dict)


class SeedError(RuntimeError):
    pass


def _redact(text: str) -> str:
    """The first 500 characters of a body, with the password and Basic pair masked."""
    basic = base64.b64encode(f"{USERNAME}:{PASSWORD}".encode()).decode()
    for secret in (basic, PASSWORD):
        if secret:
            text = text.replace(secret, "***")
    return text[:500]


class Table:
    """A small Table API client: look a record up by name, create or correct it."""

    def __init__(self, client: httpx.Client, *, create: bool) -> None:
        self.client = client
        self.create = create

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise SeedError(f"{method} {path}: {response.status_code} {_redact(response.text)}")
        try:
            return response.json()
        except ValueError as exc:
            # A developer instance that is asleep answers with a web page.
            raise SeedError(
                f"{method} {path}: not JSON; wake the instance at developer.servicenow.com"
            ) from exc

    def find(self, table: str, column: str, value: str) -> dict[str, Any] | None:
        return self.find_where(table, f"{column}={value}")

    def find_where(self, table: str, query: str) -> dict[str, Any] | None:
        rows = self.call(
            "GET",
            table,
            params={
                "sysparm_query": query,
                "sysparm_exclude_reference_link": "true",
                "sysparm_limit": 2,
            },
        )["result"]
        if len(rows) > 1:
            raise SeedError(f"{table}: {query!r} matches more than one record")
        return rows[0] if rows else None

    def ensure_relationship(self, parent: str, kind: str, child: str) -> str:
        """The relationship of type ``kind`` from ``parent`` to ``child``, created if missing."""
        body = {"parent": parent, "type": kind, "child": child}
        row = self.find_where("cmdb_rel_ci", f"parent={parent}^type={kind}^child={child}")
        if row is not None:
            return str(row["sys_id"])
        if not self.create:
            raise SeedError(f"cmdb_rel_ci: {body} is missing; run the seed")
        return str(self.call("POST", "cmdb_rel_ci", json=body)["result"]["sys_id"])

    def existing(self, table: str, column: str, value: str) -> str:
        row = self.find(table, column, value)
        if row is None:
            raise SeedError(f"{table}: no record with {column}={value!r} (demo data missing?)")
        return str(row["sys_id"])

    def ensure(self, table: str, name: str, values: Mapping[str, Any], *, key: str = "name") -> str:
        """The record whose ``key`` is ``name`` in ``table``, created or corrected."""
        body = {key: name, **{column: value or "" for column, value in values.items()}}
        row = self.find(table, key, name)
        if row is None:
            if not self.create:
                raise SeedError(f"{table}: {name!r} is missing; run the seed")
            return str(self.call("POST", table, json=body)["result"]["sys_id"])
        if row.get("sys_class_name", table) != table:
            raise SeedError(f"{name!r} is a {row.get('sys_class_name')}, not a {table}")
        drifted = {key: value for key, value in body.items() if str(row.get(key, "")) != value}
        if drifted and self.create:
            self.call("PATCH", f"{table}/{row['sys_id']}", json=drifted)
        elif drifted:
            raise SeedError(f"{table}: {name!r} differs in {sorted(drifted)}; run the seed")
        return str(row["sys_id"])


@contextmanager
def client() -> Iterator[httpx.Client]:
    if not URL.startswith("https://"):
        # Checked before any client opens: the credentials must not cross plain HTTP.
        raise SeedError("SERVICENOW_URL must be an https:// URL")
    with httpx.Client(
        base_url=f"{URL}/api/now/table/",
        auth=(USERNAME, PASSWORD),
        timeout=60,
        headers={"Accept": "application/json"},
    ) as api:
        yield api


def seed(api: httpx.Client, *, create: bool) -> Seeded:
    """Look the data up, creating or correcting it when ``create`` is set."""
    table = Table(api, create=create)
    seeded = Seeded()
    for code, full_name in LOCATIONS:
        seeded.locations[code] = table.existing("cmn_location", "full_name", full_name)
    seeded.manufacturer = table.existing("core_company", "name", MANUFACTURER)
    for key, name in MODELS.items():
        seeded.models[key] = table.existing("cmdb_model", "name", name)
    for device in DEVICES:
        seeded.devices[device.name] = table.ensure(
            device.table,
            device.name,
            {
                "ip_address": device.ip,
                "fqdn": device.fqdn,
                "serial_number": f"SN-{device.name}",
                "asset_tag": f"AT-{device.name}",
                "install_status": device.status,
                "location": seeded.locations[device.site],
                "manufacturer": seeded.manufacturer,
                "model_id": seeded.models[device.model],
            },
        )
    sites = {device.name: device.site for device in DEVICES}
    for name, owner, mac, address in ADAPTERS:
        seeded.adapters[name] = table.ensure(
            "cmdb_ci_network_adapter",
            name,
            {
                "cmdb_ci": seeded.devices[owner],
                "mac_address": mac,
                "ip_address": address,
                "location": seeded.locations[sites[owner]],
            },
        )
        # ServiceNow names an address record after its address, so it is found by that.
        seeded.addresses[address] = table.ensure(
            "cmdb_ci_ip_address",
            address,
            {
                "ip_version": "6" if ":" in address else "4",
                "nic": seeded.adapters[name],
                "location": seeded.locations[sites[owner]],
            },
            key="ip_address",
        )
    for name, site, units in RACKS:
        seeded.racks[name] = table.ensure(
            "cmdb_ci_rack",
            name,
            {
                "rack_units": units,
                "serial_number": f"SN-{name}",
                "asset_tag": f"AT-{name}",
                "install_status": INSTALLED,
                "location": seeded.locations[site],
            },
        )
    cis = {**seeded.devices, **seeded.racks}
    for parent, kind, child in RELATIONSHIPS:
        if kind not in seeded.relationship_types:
            seeded.relationship_types[kind] = table.existing("cmdb_rel_type", "name", kind)
        seeded.relationships[parent, kind, child] = table.ensure_relationship(
            cis[parent], seeded.relationship_types[kind], cis[child]
        )
    for name, subnet, router, site in NETWORKS:
        seeded.networks[name] = table.ensure(
            "cmdb_ci_ip_network",
            name,
            {
                "subnet": subnet,
                "router": seeded.devices[router],
                "location": seeded.locations[site],
            },
        )
    return seeded


def load() -> Seeded:
    """The seeded ids, without writing anything."""
    with client() as api:
        return seed(api, create=False)


def main() -> int:
    if not (URL and USERNAME and PASSWORD):
        print("set SERVICENOW_URL, SERVICENOW_USERNAME and SERVICENOW_PASSWORD", file=sys.stderr)
        return 2
    with client() as api:
        seeded = seed(api, create=True)
    print(
        f"{len(seeded.devices)} devices, {len(seeded.adapters)} adapters, "
        f"{len(seeded.addresses)} addresses, {len(seeded.networks)} networks, "
        f"{len(seeded.racks)} racks and {len(seeded.relationships)} relationships "
        f"in {len(seeded.locations)} demo locations"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
