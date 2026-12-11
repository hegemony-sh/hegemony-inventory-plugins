# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fill a NetBox with known data through its REST API, as an operator's script would.

Everything is written through the public API with the run's token, so the data is
what NetBox itself stores and serves back: the provider under test reads exactly what
a real instance holds. Addresses are from documentation and private ranges, and
every name is plainly made up (CONTRIBUTING.md, "Development").
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("NETBOX_URL", "")
TOKEN = os.environ.get("NETBOX_TOKEN", "")


def auth_header(token: str = TOKEN) -> dict[str, str]:
    scheme = "Bearer" if token.startswith("nbt_") else "Token"
    return {"Authorization": f"{scheme} {token}"}


def client() -> httpx.Client:
    return httpx.Client(
        base_url=f"{URL}/api/",
        headers={**auth_header(), "Accept": "application/json"},
        timeout=120,
    )


def create(api: httpx.Client, path: str, payload: Mapping[str, Any] | list) -> Any:
    response = api.post(path, json=payload)
    if response.status_code >= 400:
        raise AssertionError(f"POST {path}: {response.status_code} {response.text[:2000]}")
    return response.json()


def delete_all(api: httpx.Client, path: str, ids: Iterable[int], *, chunk: int = 500) -> None:
    ids = list(ids)
    for start in range(0, len(ids), chunk):
        body = [{"id": i} for i in ids[start : start + chunk]]
        response = api.request("DELETE", path, json=body)
        if response.status_code >= 400:
            raise AssertionError(f"DELETE {path}: {response.status_code} {response.text[:2000]}")


@dataclass
class Seeded:
    """The ids NetBox gave what was created, by name."""

    regions: dict[str, int] = field(default_factory=dict)
    sites: dict[str, int] = field(default_factory=dict)
    devices: dict[str, int] = field(default_factory=dict)
    device_ips: dict[str, str] = field(default_factory=dict)
    ip_ids: list[int] = field(default_factory=list)
    vlans: dict[str, int] = field(default_factory=dict)
    prefixes: dict[str, int] = field(default_factory=dict)
    tenant: int = 0
    manufacturer: int = 0
    device_type: int = 0
    role: int = 0
    platform: int = 0


def seed_contract_data(api: httpx.Client) -> Seeded:
    """A small, complete inventory: a region tree, two sites, three devices, IPAM."""
    seeded = Seeded()
    emea = create(api, "dcim/regions/", {"name": "EMEA", "slug": "emea"})
    nl = create(api, "dcim/regions/", {"name": "Netherlands", "slug": "nl", "parent": emea["id"]})
    seeded.regions = {"emea": emea["id"], "nl": nl["id"]}
    seeded.tenant = create(api, "tenancy/tenants/", {"name": "Contract", "slug": "contract"})["id"]
    for slug, name, region in (("ams01", "Amsterdam DC", nl), ("lon01", "London DC", emea)):
        site = create(
            api,
            "dcim/sites/",
            {"name": name, "slug": slug, "status": "active", "region": region["id"]},
        )
        seeded.sites[slug] = site["id"]

    seeded.manufacturer = create(
        api, "dcim/manufacturers/", {"name": "Example", "slug": "example"}
    )["id"]
    seeded.device_type = create(
        api,
        "dcim/device-types/",
        {"manufacturer": seeded.manufacturer, "model": "Router 1000", "slug": "router-1000"},
    )["id"]
    seeded.role = create(
        api, "dcim/device-roles/", {"name": "Edge", "slug": "edge", "color": "ff0000"}
    )["id"]
    seeded.platform = create(api, "dcim/platforms/", {"name": "IOS XE", "slug": "ios-xe"})["id"]

    for name, site, address in (
        ("edge-router-1", "ams01", "10.0.0.1"),
        ("core-switch-1", "ams01", "10.0.0.2"),
        ("edge-router-2", "lon01", "10.0.1.1"),
    ):
        device = create(
            api,
            "dcim/devices/",
            {
                "name": name,
                "device_type": seeded.device_type,
                "role": seeded.role,
                "platform": seeded.platform,
                "site": seeded.sites[site],
                "status": "active",
                "tenant": seeded.tenant,
            },
        )
        interface = create(
            api,
            "dcim/interfaces/",
            {"device": device["id"], "name": "Management1", "type": "1000base-t"},
        )
        ip = create(
            api,
            "ipam/ip-addresses/",
            {
                "address": f"{address}/32",
                "status": "active",
                "assigned_object_type": "dcim.interface",
                "assigned_object_id": interface["id"],
            },
        )
        api.patch(
            f"dcim/devices/{device['id']}/", json={"primary_ip4": ip["id"]}
        ).raise_for_status()
        seeded.ip_ids.append(ip["id"])
        seeded.devices[name] = device["id"]
        seeded.device_ips[name] = address

    for name, vid in (("users", 120), ("voice", 130)):
        seeded.vlans[name] = create(
            api, "ipam/vlans/", {"name": name, "vid": vid, "status": "active"}
        )["id"]
    for prefix in ("10.10.0.0/24", "10.20.0.0/24"):
        seeded.prefixes[prefix] = create(
            api, "ipam/prefixes/", {"prefix": prefix, "status": "active"}
        )["id"]
    return seeded


def delete_seeded(api: httpx.Client, seeded: Seeded) -> None:
    """Remove what :func:`seed_contract_data` made, dependants first."""
    # Addresses first: deleting a device takes its interfaces, and on some releases
    # the addresses assigned to them with it.
    delete_all(api, "ipam/ip-addresses/", seeded.ip_ids)
    delete_all(api, "dcim/devices/", seeded.devices.values())
    delete_all(api, "ipam/vlans/", seeded.vlans.values())
    delete_all(api, "ipam/prefixes/", seeded.prefixes.values())
    delete_all(api, "dcim/device-types/", [seeded.device_type])
    delete_all(api, "dcim/manufacturers/", [seeded.manufacturer])
    delete_all(api, "dcim/device-roles/", [seeded.role])
    delete_all(api, "dcim/platforms/", [seeded.platform])
    delete_all(api, "dcim/sites/", seeded.sites.values())
    delete_all(api, "dcim/regions/", [seeded.regions["nl"]])
    delete_all(api, "dcim/regions/", [seeded.regions["emea"]])
    delete_all(api, "tenancy/tenants/", [seeded.tenant])
