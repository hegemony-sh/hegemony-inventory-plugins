# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fill a Nautobot with known data through its REST API, as an operator's script would.

Everything is written through the public API with the run's token, so the provider
under test reads exactly what a real instance holds. Addresses are from private
ranges and every name is plainly made up (CONTRIBUTING.md, "Development").
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("NAUTOBOT_URL", "")
TOKEN = os.environ.get("NAUTOBOT_TOKEN", "")
#: The Nautobot apps the run enabled (run_nautobot_integration.py --app).
APPS = frozenset(filter(None, os.environ.get("NAUTOBOT_APPS", "").split(",")))


def client(token: str = TOKEN) -> httpx.Client:
    return httpx.Client(
        base_url=f"{URL}/api/",
        headers={"Authorization": f"Token {token}", "Accept": "application/json"},
        timeout=120,
    )


def create(api: httpx.Client, path: str, payload: Mapping[str, Any] | list) -> Any:
    """POST ``payload``: one object, or a list of them, which Nautobot creates in bulk."""
    response = api.post(path, json=payload)
    if response.status_code >= 400:
        raise AssertionError(f"POST {path}: {response.status_code} {response.text[:2000]}")
    return response.json()


def find(api: httpx.Client, path: str, **filters: str) -> dict[str, Any]:
    response = api.get(path, params=filters)
    response.raise_for_status()
    results = response.json()["results"]
    if len(results) != 1:
        raise AssertionError(f"GET {path} {filters}: {len(results)} results")
    return results[0]


def delete_all(api: httpx.Client, path: str, ids: Iterable[str], *, chunk: int = 500) -> None:
    ids = list(ids)
    for start in range(0, len(ids), chunk):
        body = [{"id": i} for i in ids[start : start + chunk]]
        response = api.request("DELETE", path, json=body)
        if response.status_code >= 400:
            raise AssertionError(f"DELETE {path}: {response.status_code} {response.text[:2000]}")


@dataclass
class Seeded:
    """The ids Nautobot gave what was created, by name."""

    location_types: dict[str, str] = field(default_factory=dict)
    locations: dict[str, str] = field(default_factory=dict)
    devices: dict[str, str] = field(default_factory=dict)
    #: Each device's management interface, and the address assigned to it.
    interfaces: dict[str, str] = field(default_factory=dict)
    interface_ips: dict[str, str] = field(default_factory=dict)
    device_ips: dict[str, str] = field(default_factory=dict)
    ip_ids: list[str] = field(default_factory=list)
    vlans: dict[str, str] = field(default_factory=dict)
    prefixes: dict[str, str] = field(default_factory=dict)
    tenant: str = ""
    namespace: str = ""
    manufacturer: str = ""
    device_type: str = ""
    role: str = ""
    platform: str = ""
    cluster_type: str = ""
    cluster: str = ""
    virtual_machine: str = ""
    vm_interface: str = ""
    vm_ip: str = ""
    custom_field: str = ""


def seed_contract_data(api: httpx.Client) -> Seeded:
    """A small, complete inventory: a location tree, two sites, three devices, IPAM."""
    seeded = Seeded()
    active = find(api, "extras/statuses/", name="Active")["id"]
    namespace = find(api, "ipam/namespaces/", name="Global")["id"]
    seeded.namespace = namespace

    region = create(api, "dcim/location-types/", {"name": "Region", "nestable": True})
    site = create(
        api,
        "dcim/location-types/",
        {
            "name": "Site",
            "parent": region["id"],
            "content_types": ["dcim.device", "ipam.prefix", "ipam.vlan"],
        },
    )
    seeded.location_types = {"region": region["id"], "site": site["id"]}

    def location(name: str, kind: dict[str, Any], parent: str | None) -> str:
        payload = {"name": name, "location_type": kind["id"], "status": active}
        if parent:
            payload["parent"] = parent
        return create(api, "dcim/locations/", payload)["id"]

    emea = location("EMEA", region, None)
    nl = location("Netherlands", region, emea)
    seeded.locations = {
        "emea": emea,
        "nl": nl,
        "ams01": location("Amsterdam DC", site, nl),
        "lon01": location("London DC", site, emea),
    }
    seeded.tenant = create(api, "tenancy/tenants/", {"name": "Contract"})["id"]
    # Defined before the devices, which then carry a value for it.
    seeded.custom_field = create(
        api,
        "extras/custom-fields/",
        {
            "label": "Owner team",
            "key": "owner_team",
            "type": "text",
            "content_types": ["dcim.device"],
        },
    )["id"]
    seeded.manufacturer = create(api, "dcim/manufacturers/", {"name": "Example"})["id"]
    seeded.device_type = create(
        api, "dcim/device-types/", {"manufacturer": seeded.manufacturer, "model": "Router 1000"}
    )["id"]
    seeded.role = create(api, "extras/roles/", {"name": "Edge", "content_types": ["dcim.device"]})[
        "id"
    ]
    seeded.platform = create(
        api, "dcim/platforms/", {"name": "IOS XE", "network_driver": "cisco_xe"}
    )["id"]

    # Nautobot places every address in a parent prefix of its namespace.
    for prefix in ("10.0.0.0/16", "10.10.0.0/24", "10.20.0.0/24"):
        seeded.prefixes[prefix] = create(
            api,
            "ipam/prefixes/",
            {"prefix": prefix, "namespace": namespace, "status": active, "type": "network"},
        )["id"]

    for name, where, address in (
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
                "location": seeded.locations[where],
                "status": active,
                "tenant": seeded.tenant,
                "custom_fields": {"owner_team": f"team-{where}"},
            },
        )
        interface = create(
            api,
            "dcim/interfaces/",
            {"device": device["id"], "name": "Management1", "type": "1000base-t", "status": active},
        )
        ip = create(
            api,
            "ipam/ip-addresses/",
            {"address": f"{address}/32", "namespace": namespace, "status": active},
        )
        create(
            api,
            "ipam/ip-address-to-interface/",
            {"ip_address": ip["id"], "interface": interface["id"]},
        )
        api.patch(
            f"dcim/devices/{device['id']}/", json={"primary_ip4": ip["id"]}
        ).raise_for_status()
        seeded.ip_ids.append(ip["id"])
        seeded.interfaces[name] = interface["id"]
        seeded.interface_ips[interface["id"]] = ip["id"]
        seeded.devices[name] = device["id"]
        seeded.device_ips[name] = address

    # A virtual machine whose interface holds an address: the other side of the
    # address-to-interface table.
    seeded.cluster_type = create(api, "virtualization/cluster-types/", {"name": "Lab"})["id"]
    seeded.cluster = create(
        api,
        "virtualization/clusters/",
        {"name": "lab-cluster", "cluster_type": seeded.cluster_type},
    )["id"]
    seeded.virtual_machine = create(
        api,
        "virtualization/virtual-machines/",
        {"name": "vm-1", "cluster": seeded.cluster, "status": active},
    )["id"]
    seeded.vm_interface = create(
        api,
        "virtualization/interfaces/",
        {"virtual_machine": seeded.virtual_machine, "name": "eth0", "status": active},
    )["id"]
    seeded.vm_ip = create(
        api,
        "ipam/ip-addresses/",
        {"address": "10.0.2.1/32", "namespace": namespace, "status": active},
    )["id"]
    create(
        api,
        "ipam/ip-address-to-interface/",
        {"ip_address": seeded.vm_ip, "vm_interface": seeded.vm_interface},
    )
    seeded.ip_ids.append(seeded.vm_ip)

    for name, vid in (("users", 120), ("voice", 130)):
        seeded.vlans[name] = create(
            api, "ipam/vlans/", {"name": name, "vid": vid, "status": active}
        )["id"]
    return seeded


def delete_seeded(api: httpx.Client, seeded: Seeded) -> None:
    """Remove what :func:`seed_contract_data` made, dependants first."""
    delete_all(api, "dcim/devices/", seeded.devices.values())
    delete_all(api, "virtualization/virtual-machines/", [seeded.virtual_machine])
    delete_all(api, "virtualization/clusters/", [seeded.cluster])
    delete_all(api, "virtualization/cluster-types/", [seeded.cluster_type])
    delete_all(api, "ipam/ip-addresses/", seeded.ip_ids)
    delete_all(api, "ipam/vlans/", seeded.vlans.values())
    delete_all(api, "ipam/prefixes/", seeded.prefixes.values())
    delete_all(api, "dcim/device-types/", [seeded.device_type])
    delete_all(api, "dcim/manufacturers/", [seeded.manufacturer])
    delete_all(api, "extras/roles/", [seeded.role])
    delete_all(api, "dcim/platforms/", [seeded.platform])
    for key in ("ams01", "lon01", "nl", "emea"):
        delete_all(api, "dcim/locations/", [seeded.locations[key]])
    delete_all(api, "dcim/location-types/", [seeded.location_types["site"]])
    delete_all(api, "dcim/location-types/", [seeded.location_types["region"]])
    delete_all(api, "tenancy/tenants/", [seeded.tenant])
    delete_all(api, "extras/custom-fields/", [seeded.custom_field])
