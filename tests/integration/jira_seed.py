# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Synthetic network data in a Jira Assets schema, for the Jira contract tests.

Unlike the Docker-backed sources, Jira Cloud cannot be started for a run, so the data
lives in a real site and stays there. ``python -m tests.integration.jira_seed`` creates
whatever of it is missing (a schema, nine object types and 86 objects) and changes
nothing that is already there; run it once per site, and again when this seed gains
data. The tests only look the data up (:func:`load`), so a test run never writes to
the site.

Every name and address is from the documentation ranges (RFC 5737, RFC 3849) and the
example domains, so nothing here points at anything real.

Settings, from the environment:

- ``JIRA_URL``: the site, e.g. ``https://example.atlassian.net``.
- ``JIRA_EMAIL`` and ``JIRA_API_TOKEN``: an account that can read the schema (and
  create it, for the seeding command).
- ``JIRA_WORKSPACE_ID``: optional; read from the site when unset.
- ``JIRA_SCHEMA_KEY``: optional, ``HNET`` by default.
"""

from __future__ import annotations

import base64
import os
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

URL = os.environ.get("JIRA_URL", "").rstrip("/")
EMAIL = os.environ.get("JIRA_EMAIL", "")
TOKEN = os.environ.get("JIRA_API_TOKEN", "")
WORKSPACE_ID = os.environ.get("JIRA_WORKSPACE_ID", "")
SCHEMA_KEY = os.environ.get("JIRA_SCHEMA_KEY", "HNET")
SCHEMA_NAME = "Hegemony Network"
REFERENCE_TYPE = "Reference"

TEXT = {"type": 0, "defaultTypeId": 0}
INT = {"type": 0, "defaultTypeId": 1}
IP = {"type": 0, "defaultTypeId": 11}
ROLE = {"type": 0, "defaultTypeId": 10, "options": "router,switch,firewall"}

#: (code, name, parent code, address)
LOCATIONS = (
    ("emea", "EMEA", None, None),
    ("nl", "Netherlands", "emea", None),
    ("ams01", "Amsterdam DC", "nl", "Example street 1, Amsterdam"),
    ("lon01", "London DC", "emea", "Sample road 2, London"),
    ("amer", "AMER", None, None),
    ("nyc01", "New York DC", "amer", "Test avenue 3, New York"),
    ("lab01", "Lab", "emea", None),
)
MANUFACTURERS = ("Example Networks", "Sample Systems")
#: model name -> manufacturer
MODELS = {
    "Router 1000": "Example Networks",
    "Switch 48": "Example Networks",
    "Firewall 200": "Sample Systems",
}


@dataclass(frozen=True)
class Device:
    name: str
    site: str
    model: str
    role: str
    ipv4: str | None
    ipv6: str | None
    status: str
    platform: str | None


DEVICES = (
    Device(
        "edge-router-1",
        "ams01",
        "Router 1000",
        "router",
        "192.0.2.1",
        "2001:db8::1",
        "Active",
        "ios-xe",
    ),
    Device(
        "core-switch-1",
        "ams01",
        "Switch 48",
        "switch",
        "192.0.2.2",
        "2001:db8::2",
        "Active",
        "nx-os",
    ),
    Device(
        "edge-router-2", "lon01", "Router 1000", "router", "198.51.100.1", None, "Stopped", "ios-xe"
    ),
    Device(
        "fw-1", "nyc01", "Firewall 200", "firewall", "203.0.113.1", None, "Action Needed", "panos"
    ),
    Device("spare-switch-1", "lon01", "Switch 48", "switch", None, None, "Closed", None),
    # Enough lab switches to need several pages of results.
    *(
        Device(
            f"lab-sw-{n:02d}",
            "lab01",
            "Switch 48",
            "switch",
            f"192.0.2.{100 + n}",
            None,
            "Running",
            "eos",
        )
        for n in range(1, 61)
    ),
)
#: A parent object type with one child type, and a type whose reference attribute names
#: the parent: Assets lets that attribute hold an object of the child type as well.
FACILITY = "Example Facility 1"
CAGE = "Example Cage 1"
#: (patch panel name, the object it references: FACILITY or CAGE)
PATCH_PANELS = (("pp-1", CAGE), ("pp-2", FACILITY))

#: (name, VLAN ID, site)
VLANS = (("users", 120, "ams01"), ("voice", 130, "ams01"))
#: (name, prefix, gateway, site)
NETWORKS = (
    ("documentation-1", "192.0.2.0/24", "192.0.2.254", "ams01"),
    ("documentation-2", "198.51.100.0/24", "198.51.100.254", "lon01"),
    ("documentation-3", "203.0.113.0/24", "203.0.113.254", "nyc01"),
)


@dataclass
class Seeded:
    """Assets object ids, by the names above."""

    schema_id: str = ""
    locations: dict[str, str] = field(default_factory=dict)
    manufacturers: dict[str, str] = field(default_factory=dict)
    models: dict[str, str] = field(default_factory=dict)
    devices: dict[str, str] = field(default_factory=dict)
    vlans: dict[str, str] = field(default_factory=dict)
    networks: dict[str, str] = field(default_factory=dict)
    #: The Facility and Cage objects, by name.
    facilities: dict[str, str] = field(default_factory=dict)
    patch_panels: dict[str, str] = field(default_factory=dict)


class SeedError(RuntimeError):
    pass


def _redact(text: str) -> str:
    """The first 500 characters of a body, with the token and Basic pair masked."""
    basic = base64.b64encode(f"{EMAIL}:{TOKEN}".encode()).decode()
    for secret in (basic, TOKEN):
        if secret:
            text = text.replace(secret, "***")
    return text[:500]


class Assets:
    """A small Assets client: create what is missing, or only look it up."""

    def __init__(self, client: httpx.Client, *, create: bool) -> None:
        self.client = client
        self.create = create
        self.schema_id = ""

    def call(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.client.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise SeedError(f"{method} {path}: {response.status_code} {_redact(response.text)}")
        return response.json() if response.content else None

    def _missing(self, what: str) -> SeedError:
        return SeedError(
            f"{what} is missing from schema {SCHEMA_KEY}; run "
            "`uv run python -m tests.integration.jira_seed` once to create it"
        )

    def _find_schema(self) -> dict[str, Any] | None:
        start = 0
        while True:
            page = self.call(
                "GET", "objectschema/list", params={"startAt": start, "maxResults": 100}
            )
            values = page.get("values") or []
            found = next((s for s in values if s["objectSchemaKey"] == SCHEMA_KEY), None)
            start += len(values)
            if found or not values or page.get("isLast") or start >= page.get("total", 0):
                return found

    def schema(self) -> str:
        found = self._find_schema()
        if found is None:
            if not self.create:
                raise SeedError(f"schema {SCHEMA_KEY} is missing; run jira_seed once")
            found = self.call(
                "POST",
                "objectschema/create",
                json={
                    "name": SCHEMA_NAME,
                    "objectSchemaKey": SCHEMA_KEY,
                    "description": "Synthetic data for Hegemony tests",
                },
            )
        self.schema_id = str(found["id"])
        return self.schema_id

    def object_type(
        self,
        name: str,
        *icon_names: str,
        parent: str | None = None,
        inherited: bool = False,
    ) -> str:
        """The type's id, made if missing: under ``parent``, and passing its attributes
        on to child types when ``inherited``."""
        types = self.call("GET", f"objectschema/{self.schema_id}/objecttypes/flat")
        existing = {t["name"]: str(t["id"]) for t in types}
        if name in existing:
            return existing[name]
        if not self.create:
            raise self._missing(f"object type {name!r}")
        icons = {i["name"]: i["id"] for i in self.call("GET", "icon/global")}
        icon = next((icons[n] for n in icon_names if n in icons), next(iter(icons.values())))
        body: dict[str, Any] = {"name": name, "iconId": icon, "objectSchemaId": self.schema_id}
        if parent is not None:
            body["parentObjectTypeId"] = parent
        if inherited:
            body["inherited"] = True
        return str(self.call("POST", "objecttype/create", json=body)["id"])

    def attributes(self, type_id: str) -> dict[str, str]:
        return {
            a["name"]: str(a["id"]) for a in self.call("GET", f"objecttype/{type_id}/attributes")
        }

    def attribute(
        self, type_id: str, name: str, spec: Mapping[str, Any] | Callable[[], Mapping[str, Any]]
    ) -> None:
        """Create the attribute when missing. A callable spec is built only then, so a
        lookup it needs (the reference type) cannot fail a read-only load."""
        if name in self.attributes(type_id):
            return
        if not self.create:
            raise self._missing(f"attribute {name!r}")
        body = spec if isinstance(spec, Mapping) else spec()
        self.call("POST", f"objecttypeattribute/{type_id}", json={"name": name, **body})

    def reference(self, target: str, *, children: bool = False) -> Callable[[], dict[str, Any]]:
        """A reference to ``target``; with ``children``, to its child types' objects too."""

        def build() -> dict[str, Any]:
            kinds = self.call("GET", "config/referencetype")
            kind = next((str(r["id"]) for r in kinds if r["name"] == REFERENCE_TYPE), None)
            if kind is None:
                raise SeedError(f"the site has no {REFERENCE_TYPE!r} reference type")
            spec = {"type": 1, "typeValue": target, "additionalValue": kind}
            return {**spec, "includeChildObjectTypes": True} if children else spec

        return build

    def statuses(self) -> dict[str, str]:
        return {s["name"]: str(s["id"]) for s in self.call("GET", "config/statustype")}

    def find(self, type_id: str, name: str) -> dict[str, Any] | None:
        query = f'objectTypeId = {type_id} AND Name = "{name}"'
        hits = self.call("POST", "object/aql", params={"maxResults": 1}, json={"qlQuery": query})[
            "values"
        ]
        return hits[0] if hits else None

    def obj(self, type_id: str, name: str, **values: Any) -> tuple[str, str]:
        """(id, key) of the object of this type and name, made if missing."""
        hit = self.find(type_id, name)
        if hit is None:
            if not self.create:
                raise self._missing(f"object {name!r}")
            attrs = self.attributes(type_id)
            entries = [
                {"objectTypeAttributeId": attrs[key], "objectAttributeValues": [{"value": str(v)}]}
                for key, v in {"Name": name, **values}.items()
                if v is not None
            ]
            hit = self.call(
                "POST", "object/create", json={"objectTypeId": type_id, "attributes": entries}
            )
        return str(hit["id"]), str(hit["objectKey"])


def workspace(client: httpx.Client) -> str:
    if WORKSPACE_ID:
        return WORKSPACE_ID
    response = client.get(f"{URL}/rest/servicedeskapi/assets/workspace")
    response.raise_for_status()
    return str(response.json()["values"][0]["workspaceId"])


@contextmanager
def client() -> Iterator[httpx.Client]:
    if not URL.startswith("https://"):
        # Checked before any client opens: the credentials must not cross plain HTTP.
        raise SeedError("JIRA_URL must be an https:// URL")
    with httpx.Client(
        auth=(EMAIL, TOKEN), timeout=60, headers={"Accept": "application/json"}
    ) as plain:
        base = f"{URL}/gateway/api/jsm/assets/workspace/{workspace(plain)}/v1/"
    with httpx.Client(
        base_url=base, auth=(EMAIL, TOKEN), timeout=60, headers={"Accept": "application/json"}
    ) as api:
        yield api


def seed(api: httpx.Client, *, create: bool) -> Seeded:
    """Look the data up, creating what is missing when ``create`` is set."""
    assets = Assets(api, create=create)
    seeded = Seeded(schema_id=assets.schema())
    loc = assets.object_type("Location", "Location", "Building", "Office")
    assets.attribute(loc, "Code", TEXT)
    assets.attribute(loc, "Address", TEXT)
    assets.attribute(loc, "Parent", assets.reference(loc))
    man = assets.object_type("Manufacturer", "Factory", "Building")
    model = assets.object_type("Device Model", "Hardware", "Router", "Computer")
    assets.attribute(model, "Manufacturer", assets.reference(man))
    dev = assets.object_type("Network Device", "Router", "Network", "Switch", "Server")
    statuses = assets.statuses()
    for name, spec in (
        ("Hostname", TEXT),
        ("Management IPv4", IP),
        ("Management IPv6", TEXT),
        ("Serial Number", TEXT),
        ("Platform", TEXT),
        ("Role", ROLE),
        ("Status", {"type": 7, "typeValueMulti": list(statuses.values())}),
        ("Location", assets.reference(loc)),
        ("Model", assets.reference(model)),
    ):
        assets.attribute(dev, name, spec)
    vlan = assets.object_type("VLAN", "Network", "Link")
    assets.attribute(vlan, "VLAN ID", INT)
    assets.attribute(vlan, "Location", assets.reference(loc))
    net = assets.object_type("IP Network", "Network", "Link")
    assets.attribute(net, "Prefix", TEXT)
    assets.attribute(net, "Gateway", IP)
    assets.attribute(net, "Location", assets.reference(loc))

    keys: dict[str, str] = {}
    for code, name, parent, address in LOCATIONS:
        values = {"Code": code, "Address": address, "Parent": keys.get(parent or "")}
        seeded.locations[code], keys[code] = assets.obj(loc, name, **values)
    makers = {}
    for name in MANUFACTURERS:
        seeded.manufacturers[name], makers[name] = assets.obj(man, name)
    models = {}
    for name, maker in MODELS.items():
        seeded.models[name], models[name] = assets.obj(model, name, Manufacturer=makers[maker])
    for device in DEVICES:
        seeded.devices[device.name], _ = assets.obj(
            dev,
            device.name,
            **{
                "Hostname": f"{device.name}.example.net",
                "Management IPv4": device.ipv4,
                "Management IPv6": device.ipv6,
                "Serial Number": f"SN-{device.name}",
                "Platform": device.platform,
                "Role": device.role,
                "Status": statuses[device.status],
                "Location": keys[device.site],
                "Model": models[device.model],
            },
        )
    for name, vid, site in VLANS:
        seeded.vlans[name], _ = assets.obj(vlan, name, **{"VLAN ID": vid, "Location": keys[site]})
    for name, prefix, gateway, site in NETWORKS:
        seeded.networks[name], _ = assets.obj(
            net, name, Prefix=prefix, Gateway=gateway, Location=keys[site]
        )

    facility = assets.object_type("Facility", "Building", "Location", inherited=True)
    cage = assets.object_type("Cage", "Building", "Location", parent=facility)
    panel = assets.object_type("Patch Panel", "Network", "Link")
    assets.attribute(panel, "Facility", assets.reference(facility, children=True))
    held: dict[str, str] = {}
    for type_id, name in ((facility, FACILITY), (cage, CAGE)):
        seeded.facilities[name], held[name] = assets.obj(type_id, name)
    for name, target in PATCH_PANELS:
        seeded.patch_panels[name], _ = assets.obj(panel, name, Facility=held[target])
    return seeded


def load() -> Seeded:
    """The seeded ids, without writing anything."""
    with client() as api:
        return seed(api, create=False)


def main() -> int:
    if not (URL and EMAIL and TOKEN):
        print("set JIRA_URL, JIRA_EMAIL and JIRA_API_TOKEN", file=sys.stderr)
        return 2
    with client() as api:
        seeded = seed(api, create=True)
    print(
        f"schema {SCHEMA_KEY} (id {seeded.schema_id}): {len(seeded.locations)} locations, "
        f"{len(seeded.devices)} devices, {len(seeded.vlans)} VLANs, "
        f"{len(seeded.networks)} networks, {len(seeded.facilities)} facilities, "
        f"{len(seeded.patch_panels)} patch panels"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
