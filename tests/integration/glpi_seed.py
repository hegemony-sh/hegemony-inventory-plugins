# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Fill a GLPI with known data through its REST API, as an operator's script would.

Everything is written through the public API under a session opened with the run's
tokens, so the provider under test reads exactly what a real instance holds. Addresses
are from documentation ranges and every name is plainly made up (CONTRIBUTING.md,
"Development").
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("GLPI_URL", "")
USER_TOKEN = os.environ.get("GLPI_USER_TOKEN", "")
APP_TOKEN = os.environ.get("GLPI_APP_TOKEN", "")


@contextmanager
def client() -> Iterator[httpx.Client]:
    """A client under a fresh GLPI session, closed on the way out."""
    headers = {"App-Token": APP_TOKEN}
    with httpx.Client(base_url=f"{URL}/apirest.php/", headers=headers, timeout=120) as api:
        opened = api.get("initSession", headers={"Authorization": f"user_token {USER_TOKEN}"})
        opened.raise_for_status()
        api.headers["Session-Token"] = opened.json()["session_token"]
        try:
            yield api
        except BaseException:
            # A failure to close must not replace the error that ended the block.
            with suppress(httpx.HTTPError):
                api.get("killSession")
            raise
        api.get("killSession").raise_for_status()


def bulk_entries(body: Any) -> list[Any]:
    """The per-item entries of a bulk create's answer, one for each item sent.

    A full success is the list itself. A partial one (207) wraps it in GLPI's error
    envelope, ``["ERROR_GLPI_PARTIAL_ADD", [{"id": 12}, {"id": false}]]``. Anything
    else holds no entries.
    """
    if not isinstance(body, list):
        return []
    if len(body) == 2 and isinstance(body[0], str) and isinstance(body[1], list):
        return body[1]
    return body


def create(api: httpx.Client, itemtype: str, payload: Mapping[str, Any]) -> str:
    response = api.post(itemtype, json={"input": payload})
    if response.status_code >= 400:
        raise AssertionError(f"POST {itemtype}: {response.status_code} {response.text[:2000]}")
    return str(response.json()["id"])


def purge(api: httpx.Client, itemtype: str, ids: list[str]) -> None:
    """Delete for good, not to the trash. An empty id, never created, is skipped."""
    for item_id in filter(None, ids):
        response = api.delete(f"{itemtype}/{item_id}", params={"force_purge": "true"})
        if response.status_code >= 400 and response.status_code != 404:
            raise AssertionError(
                f"DELETE {itemtype}/{item_id}: {response.status_code} {response.text[:2000]}"
            )


@dataclass
class Seeded:
    """The ids GLPI gave what was created, by name."""

    locations: dict[str, str] = field(default_factory=dict)
    devices: dict[str, str] = field(default_factory=dict)
    device_ips: dict[str, str] = field(default_factory=dict)
    computers: dict[str, str] = field(default_factory=dict)
    vlans: dict[str, str] = field(default_factory=dict)
    networks: dict[str, str] = field(default_factory=dict)
    template: str = ""
    trashed: str = ""
    state: str = ""
    retired: str = ""
    manufacturer: str = ""
    model: str = ""
    kind: str = ""
    #: A sub-entity of the root entity, holding one network device of its own.
    branch: str = ""
    phones: dict[str, str] = field(default_factory=dict)
    printers: dict[str, str] = field(default_factory=dict)
    racks: dict[str, str] = field(default_factory=dict)
    #: Rack items (Item_Rack rows), by the name of the item in the rack.
    rack_items: dict[str, str] = field(default_factory=dict)
    #: Model and type dropdowns of phones, printers and racks, by GLPI item type.
    dropdowns: dict[str, str] = field(default_factory=dict)


def _with_address(
    api: httpx.Client, itemtype: str, item_id: str, address: str, *, number: int
) -> None:
    """A port on the item with one network name holding ``address``."""
    create(
        api,
        "NetworkPort",
        {
            "itemtype": itemtype,
            "items_id": int(item_id),
            "instantiation_type": "NetworkPortEthernet",
            "name": f"port{number}",
            "logical_number": number,
            "NetworkName_name": f"{itemtype.lower()}-{item_id}-{number}",
            "NetworkName__ipaddresses": {"-1": address},
            "_create_children": 1,
        },
    )


def seed_contract_data(api: httpx.Client, seeded: Seeded) -> Seeded:
    """A small, complete inventory: a location tree, network devices, assets, networking.

    Three network devices are in the root entity and one in a sub-entity, ``Branch``.

    Each id is recorded in ``seeded`` as soon as GLPI gives it, so a seed that fails
    part-way leaves a record :func:`delete_seeded` can clean up from.
    """

    def location(key: str, name: str, parent: str | None) -> str:
        payload: dict[str, Any] = {"name": name, "address": f"{name} street 1"}
        if parent:
            payload["locations_id"] = int(seeded.locations[parent])
        seeded.locations[key] = create(api, "Location", payload)
        return seeded.locations[key]

    location("emea", "EMEA", None)
    location("nl", "Netherlands", "emea")
    location("ams01", "Amsterdam DC", "nl")
    location("lon01", "London DC", "emea")
    seeded.state = create(api, "State", {"name": "Production"})
    seeded.retired = create(api, "State", {"name": "Retired"})
    seeded.manufacturer = create(api, "Manufacturer", {"name": "Example"})
    seeded.model = create(api, "NetworkEquipmentModel", {"name": "Router 1000"})
    seeded.kind = create(api, "NetworkEquipmentType", {"name": "Router"})

    seeded.branch = create(api, "Entity", {"name": "Branch", "entities_id": 0})
    # A session knows the entities that existed when it opened: take the new one in.
    api.post("changeActiveEntities", json={"entities_id": 0, "is_recursive": True})

    for name, where, address, state, entity in (
        ("edge-router-1", "ams01", "192.0.2.1", seeded.state, "0"),
        ("core-switch-1", "ams01", "192.0.2.2", seeded.state, "0"),
        ("edge-router-2", "lon01", "198.51.100.1", seeded.retired, "0"),
        ("branch-switch-1", "lon01", "198.51.100.2", seeded.state, seeded.branch),
    ):
        device = seeded.devices[name] = create(
            api,
            "NetworkEquipment",
            {
                "name": name,
                "entities_id": int(entity),
                "serial": f"SN-{name}",
                "otherserial": f"AT-{name}",
                "locations_id": int(seeded.locations[where]),
                "states_id": int(state),
                "manufacturers_id": int(seeded.manufacturer),
                "networkequipmentmodels_id": int(seeded.model),
                "networkequipmenttypes_id": int(seeded.kind),
            },
        )
        # The management address on the first port; a second address on a later port,
        # which must not become the device's management address.
        _with_address(api, "NetworkEquipment", device, address, number=0)
        _with_address(api, "NetworkEquipment", device, "2001:db8::" + device, number=1)
        seeded.device_ips[name] = address

    seeded.computers["app-server-1"] = create(
        api, "Computer", {"name": "app-server-1", "locations_id": int(seeded.locations["ams01"])}
    )
    _with_address(api, "Computer", seeded.computers["app-server-1"], "192.0.2.50", number=1)

    # Neither is read: a template is a form to fill, the trash is on its way out.
    seeded.template = create(
        api,
        "NetworkEquipment",
        {"name": "template-router", "is_template": 1, "template_name": "Router template"},
    )
    # Purged by its id from the trash too, so recorded before it moves there.
    seeded.trashed = create(api, "NetworkEquipment", {"name": "trashed-router"})
    response = api.delete(f"NetworkEquipment/{seeded.trashed}")
    if response.status_code >= 400:
        raise AssertionError(f"trash: {response.status_code} {response.text[:2000]}")

    seed_assets(api, seeded)

    for name, tag in (("users", 120), ("voice", 130)):
        seeded.vlans[name] = create(api, "Vlan", {"name": name, "tag": tag})
    seeded.networks["documentation"] = create(
        api,
        "IPNetwork",
        {"name": "documentation", "network": "192.0.2.0/24", "gateway": "192.0.2.254"},
    )
    return seeded


def seed_assets(api: httpx.Client, seeded: Seeded) -> None:
    """A phone and a printer, each with an address, and a rack with a router in it."""
    for itemtype, name in (
        ("PhoneModel", "Desk 100"),
        ("PhoneType", "Desk"),
        ("PrinterModel", "Laser 200"),
        ("PrinterType", "Laser"),
        ("RackModel", "Cabinet 42U"),
        ("RackType", "Cabinet"),
    ):
        seeded.dropdowns[itemtype] = create(api, itemtype, {"name": name})
    common = {
        "locations_id": int(seeded.locations["ams01"]),
        "states_id": int(seeded.state),
        "manufacturers_id": int(seeded.manufacturer),
    }
    seeded.phones["desk-phone-1"] = create(
        api,
        "Phone",
        {
            "name": "desk-phone-1",
            "serial": "SN-desk-phone-1",
            "phonemodels_id": int(seeded.dropdowns["PhoneModel"]),
            "phonetypes_id": int(seeded.dropdowns["PhoneType"]),
            **common,
        },
    )
    _with_address(api, "Phone", seeded.phones["desk-phone-1"], "192.0.2.60", number=1)
    seeded.printers["printer-1"] = create(
        api,
        "Printer",
        {
            "name": "printer-1",
            "serial": "SN-printer-1",
            "printermodels_id": int(seeded.dropdowns["PrinterModel"]),
            "printertypes_id": int(seeded.dropdowns["PrinterType"]),
            **common,
        },
    )
    _with_address(api, "Printer", seeded.printers["printer-1"], "192.0.2.70", number=1)
    seeded.racks["rack-a1"] = create(
        api,
        "Rack",
        {
            "name": "rack-a1",
            "serial": "SN-rack-a1",
            "number_units": 42,
            "rackmodels_id": int(seeded.dropdowns["RackModel"]),
            "racktypes_id": int(seeded.dropdowns["RackType"]),
            **common,
        },
    )
    seeded.rack_items["edge-router-1"] = create(
        api,
        "Item_Rack",
        {
            "racks_id": int(seeded.racks["rack-a1"]),
            "itemtype": "NetworkEquipment",
            "items_id": int(seeded.devices["edge-router-1"]),
            "position": 40,
            "orientation": 0,
        },
    )


def delete_seeded(api: httpx.Client, seeded: Seeded) -> None:
    """Remove what :func:`seed_contract_data` made, dependants first."""
    purge(api, "Item_Rack", list(seeded.rack_items.values()))
    purge(api, "Rack", list(seeded.racks.values()))
    purge(api, "Phone", list(seeded.phones.values()))
    purge(api, "Printer", list(seeded.printers.values()))
    for itemtype, item_id in seeded.dropdowns.items():
        purge(api, itemtype, [item_id])
    purge(
        api,
        "NetworkEquipment",
        [*seeded.devices.values(), seeded.template, seeded.trashed],
    )
    purge(api, "Computer", list(seeded.computers.values()))
    purge(api, "Vlan", list(seeded.vlans.values()))
    purge(api, "IPNetwork", list(seeded.networks.values()))
    purge(api, "NetworkEquipmentModel", [seeded.model])
    purge(api, "NetworkEquipmentType", [seeded.kind])
    purge(api, "Manufacturer", [seeded.manufacturer])
    purge(api, "State", [seeded.state, seeded.retired])
    for key in ("ams01", "lon01", "nl", "emea"):
        purge(api, "Location", [seeded.locations.get(key, "")])
    purge(api, "Entity", [seeded.branch])
