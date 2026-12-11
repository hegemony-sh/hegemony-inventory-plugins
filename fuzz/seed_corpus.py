# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Generate deterministic raw UTF-8 seed inputs; no external data or credentials."""

import hashlib
import sys
from pathlib import Path

SOURCES = {
    "git_inventory_fuzzer": (
        "hegemony_inventory_git.loader,hegemony_inventory_git.generic,"
        "hegemony_inventory_git.inventory_schema"
    ),
    "netbox_filters_fuzzer": "hegemony_inventory_netbox.filters",
    "netbox_responses_fuzzer": (
        "hegemony_inventory_netbox.provider,hegemony_inventory_netbox._http,"
        "hegemony_inventory_sdk.mapping"
    ),
}

SEEDS = {
    "git_inventory_fuzzer": [
        (
            "### sites/emea/emea.yaml\nschema_version: 1\nkind: site\nexternal_id: emea\nname: EMEA\n"
            "### sites/emea/nl/nl.yaml\nschema_version: 1\nkind: site\nexternal_id: nl\nname: NL\n"
            "### sites/emea/nl/ams01.yaml\nschema_version: 1\nkind: site\nexternal_id: ams01\n"
            "name: AMS01\ntags: {tier: '1'}\n"
            "### devices/edge-router-1.yaml\nschema_version: 1\nkind: device\n"
            "external_id: edge-router-1\nname: edge-router-1\nmgmt_host: 10.0.0.1\nmgmt_port: 22\n"
            "site: emea/nl/ams01\nrole: edge-router\ntags: [edge, production]\naccess_config:\n"
            "  ssh: {password_ref: \"{{ secret('vault://devices/ssh-password') }}\"}\n"
            "  jump_host: {host: bastion.example, port: 2222}\n"
        ),
        "schema_version: 1\nkind: device\nexternal_id: fuzz\nname: fuzz\nmgmt_host: h\n",
        (
            "### object-types/example.scope.yaml\nschema_version: 1\nkind: object_type\n"
            "id: example.scope\ndisplay_name: Scope\nfield_schema:\n  type: object\n"
            "  properties: {region: {type: string}}\n  additionalProperties: false\n"
            "filters: [region]\nui: {columns: [name, region], default_sort: -region}\n"
            "### object-types/example.vlan.yaml\nschema_version: 1\nkind: object_type\n"
            "id: example.vlan\ndisplay_name: VLAN\nfield_schema:\n  type: object\n"
            "  properties: {vid: {type: integer, minimum: 1, maximum: 4094}}\n"
            "relationships: [{rel: scope, target_object_type: example.scope, required: true}]\n"
            "### objects/example.scope/east.yaml\nschema_version: 1\nkind: object\n"
            "object_type: example.scope\nexternal_id: east\nname: East\nattributes: {region: e}\n"
            "### objects/example.vlan/users.yaml\nschema_version: 1\nkind: object\n"
            "object_type: example.vlan\nexternal_id: users\nname: Users\nattributes: {vid: 10}\n"
            "relationships:\n- {rel: scope, target_object_type: example.scope, target_external_id: east}\n"
        ),
        "### devices/escape.yaml -> outside/devices/escape.yaml\n",
        "### devices -> outside/devices\n",
        "### sites/emea -> outside/sites\n",
        "### object-types -> outside/object-types\n### objects/escape -> outside/objects/escape\n",
        "### devices/loop.yaml -> devices/loop.yaml\n",
        (
            "### devices/r1.yaml +secret\nschema_version: 1\nkind: device\nexternal_id: r1\n"
            "name: r1\nmgmt_host: 10.0.0.1\n"
        ),
        (
            "### devices/r2.yaml +secret\nschema_version: 1\nkind: device\nexternal_id: r2\n"
            "name: r2\nmgmt_host: 10.0.0.2\nmgmt_port: 22\n"
        ),
        (
            "### sites/s1.yaml +secret\nschema_version: 1\nkind: site\nexternal_id: s1\nname: S1\n"
            "### sites/s2.yaml +secret\nschema_version: 1\nkind: site\nexternal_id: s2\nname: S2\n"
            "location: here\n"
        ),
        (
            "### devices/d.yaml\nschema_version: 1\nkind: device\nexternal_id: d\nname: d\n"
            "mgmt_host: h\nname: again\n"
        ),
        (
            "### devices/d.yaml\nschema_version: 1\nkind: device\nexternal_id: other\nname: d\n"
            "mgmt_host: h\nsite: nowhere\nmgmt_port: 70000\ncustom_fields: {when: 2026-01-01}\n"
        ),
        (
            "### object-types/t.yaml\nschema_version: 1\nkind: object_type\nid: t\n"
            "display_name: T\nfield_schema: {type: object, properties: {a: {$ref: '#'}}}\n"
        ),
        (
            "### object-types/t.yaml\nschema_version: 1\nkind: object_type\nid: t\n"
            "display_name: T\nfield_schema: {type: object}\n"
            "### objects/t/x.yaml\n" + "[" * 1100 + "]" * 1100 + "\n"
        ),
        # Scalars SafeLoader cannot construct, in a file the harness plants into.
        "### devices/t.yaml +secret\nschema_version: 1\ncustom_fields: {when: !!timestamp x}\n",
        "### devices/f.yaml +secret\nschema_version: 1\nx: !!float 1" + ":0" * 400 + "\n",
        # The marker characters written as YAML escapes, which the harness drops.
        '### devices/m.yaml\nschema_version: 1\nname: "\\ue001outside\\U0000E001"\n',
        # A name that is short in characters but too long in bytes for a file.
        "### devices/" + "\U0001f600" * 64 + "\nschema_version: 1\n",
    ],
    "netbox_filters_fuzzer": [
        "status=1&status=2\nstatus=2",
        "tag=a\ntag=b",
        "id__gt=1\nid__gt=NaN",
        "id__lt=Infinity\nid__lt=5",
        "id__gt=sNaN\nid__gt=1",
        "id__gte=2026-01-01\nid__gte=2026-02-01",
        "id__gt=2026-01-01\nid__gt=2026-01-01T00:00:00%2B00:00",
        "name__ic=core\nname__ic=edge",
        "status=a%26b\nstatus=a%26b",
        # The tightest of each query's loosest bound, and a lone bound kept as it is.
        "id__gt=1.5&id__gt=5.5\nid__gt=3.5",
        "id__lte=4.0\nstatus=active",
    ],
    "netbox_responses_fuzzer": [
        # A next link whose host is the token, which NetBox has seen.
        'device\n200 {"results":[],"next":"https://$TOKEN.example/api/"}',
        # A reply nested deeper than json can parse.
        "device\n200 " + "[" * 16000,
        # A status of three Unicode digits that int() does not accept.
        "device\n\u00b200 {}",
        (
            "interface\n"
            '200 {"results":[{"id":1,"name":"eth0","display":"eth0","device":{"id":7,"name":"r1"},'
            '"display_url":"https://netbox.example/netbox/dcim/interfaces/1/",'
            '"last_updated":"2026-01-01T00:00:00Z"}],'
            '"next":"https://netbox.example/netbox/api/dcim/interfaces/?limit=100&offset=100"}\n'
            '200 {"results":[{"id":2,"name":"eth1",'
            '"url":"https://netbox.example/netbox/api/dcim/interfaces/2/"}],"next":null}'
        ),
        (
            "ip_address\n"
            '200 {"results":[{"id":5,"address":"10.0.0.1/24","assigned_object_type":"dcim.interface",'
            '"assigned_object":{"id":1,"name":"eth0","device":{"id":7,"name":"r1"}},'
            '"display_url":"https://evil.example/ipam/ip-addresses/5/"}],"next":null}'
        ),
        'device\n200 {"results":[],"next":"https://evil.example/api/dcim/devices/?offset=50"}',
        'device\n200 {"results":[],"next":"https://netbox.example.evil.example/api/"}',
        'device\n200 {"results":[],"next":"http://netbox.example/netbox/api/dcim/devices/"}',
        'device\n200 {"results":[],"next":"/netbox/api/plugins/%73ecrets/secrets/"}',
        (
            "site\n"
            '403 {"detail":"Invalid token Bearer $TOKEN"}\n'
            '403gz {"detail":"Token $TOKEN expired\\nsee \\u0000 logs"}'
        ),
        'site\n401 {"detail":"' + "x" * 400 + '"}\n401 <html>login</html>',
        (
            "vlan\n"
            "503 upstream down\n"
            '200 {"results":[{"id":9,"name":"users\\nmore","display":"users"}],"next":null}'
        ),
        (
            "device 2026-01-01T00:00:00.000000Z\n"
            '200 {"results":[{"id":3,"name":"r3","last_updated":"2026-02-01T00:00:00Z"}],"next":null}'
        ),
        'device not-a-timestamp\n200 {"results":[]}',
        "rack\n200 <html>proxy login</html>",
        'ip_prefix\n200 {"results":[1,2],"next":null}',
        'cable\n200 {"results":[{"id":{"a":[1]},"name":null,"display":"x"}],"next":7}',
        'device\n302 {"results":[{"id":1,"name":"r"}],"next":null}',
        'device\n200 {"results":' + "[" * 2000 + "]" * 2000 + "}",
        "unknown.type\n404 {}",
    ],
}


def seed_corpus(root: Path) -> None:
    for name, seeds in SEEDS.items():
        directory = root / name
        directory.mkdir(parents=True, exist_ok=True)
        for seed in seeds:
            data = seed.encode("utf-8")
            (directory / hashlib.sha256(data).hexdigest()).write_bytes(data)


if __name__ == "__main__":
    seed_corpus(Path(sys.argv[1]))
