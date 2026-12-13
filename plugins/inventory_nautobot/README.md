<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-nautobot

Nautobot inventory provider for **Hegemony**. Reads **devices**, **locations** and other
Nautobot object families over Nautobot's REST API and feeds them into the core inventory.

It is an out-of-tree plugin: it depends only on
[`hegemony-inventory-sdk`](https://github.com/hegemony-sh/hegemony-inventory-plugins/tree/main/packages/inventory_sdk)
and is discovered at runtime via the `hegemony.inventory_plugins` entry-point group
(`nautobot = "hegemony_inventory_nautobot:register"`).

Tested against Nautobot 2.4 and 3.x; see [Tested releases](#tested-releases).

## Install

Provider wheels are **opt-in**: they are not bundled in the default images. See the root
[Install From A Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/blob/main/README.md#install-from-a-release)
guide.

## Configure

Create a `nautobot` inventory provider (Settings → Inventory Providers, or
`POST /inventory/providers`). The form is schema-driven, and `token_ref` gets a secret
picker.

| Field | Required | Default | Notes |
|---|---|---|---|
| `url` | yes | — | Nautobot base URL, e.g. `https://nautobot.example.com` |
| `token_ref` | yes | — | Secret **reference** to the API token, e.g. `{{ secret('vault://nautobot/token') }}` — never the raw token. Sent as `Authorization: Token <token>` |
| `verify_tls` | no | `true` | Verify the TLS certificate |
| `tag_key_prefix` | no | `tag:` | Prefix for Nautobot tag names surfaced as filterable device tags. Set to `""` for bare keys |
| `status_map` | no | built-in | Maps a device status name (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | built-in | Maps credential references (`access_config.*`) to custom-field paths |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `inventory_filter` | no | `{}` | A tenant and filters per object type; see [Scoping what is read](#scoping-what-is-read) |
| `public_url` | no | connection URL | Browser-accessible Nautobot base URL used for source links |
| `discover_app_models` | no | `false` | Also offer the models of installed Nautobot apps as families; see [Families from Nautobot apps](#families-from-nautobot-apps) |
| `page_size` | no | `100` | Records requested per API page (1–1000). Nautobot renders a large page slowly: a page of 1,000 devices can take longer than the default 10 s `timeout_seconds`, so raise the timeout with the page size |
| `delta_grace_seconds` | no | `300` | How far behind the recorded marker a delta read starts |
| `timeout_seconds` | no | `10` | Longest wait for each step of a request (connecting, each chunk of the answer). One attempt may take at most four times this in all, so an answer that keeps sending a little at a time still ends |
| `max_response_bytes` | no | `67108864` | Largest response body this provider will read |

Minimal config:

```json
{
  "url": "https://nautobot.example.com",
  "token_ref": "{{ secret('vault://nautobot/token') }}"
}
```

The token needs read access to the families the provider reads, and to `/api/status/`.

### Run Discover once, before the first sync

Devices and locations are object families, and the platform writes its devices and
sites tables from the rows a sync stores. Discovery is what tells the platform which
families those are, so a provider that has never discovered refuses the separate device
and site reads with an error saying to run **Discover**. Hegemony runs discovery
automatically when the object-type editor loads and before every sync.

## What is read

| Family | Nautobot endpoint | Becomes |
|---|---|---|
| `nautobot.device` | `/api/dcim/devices/` | platform **devices** |
| `nautobot.location` | `/api/dcim/locations/` | platform **sites**, nested by their parent |
| `nautobot.location_type`, `nautobot.interface`, `nautobot.platform`, `nautobot.device_type`, `nautobot.manufacturer`, `nautobot.rack`, `nautobot.virtual_chassis` | `/api/dcim/…` | objects |
| `nautobot.ip_address`, `nautobot.prefix`, `nautobot.vlan`, `nautobot.vlan_group`, `nautobot.vrf`, `nautobot.namespace` | `/api/ipam/…` | objects |
| `nautobot.tenant`, `nautobot.tenant_group` | `/api/tenancy/…` | objects |
| `nautobot.virtual_machine`, `nautobot.cluster`, `nautobot.vm_interface` | `/api/virtualization/…` | objects |
| `nautobot.circuit`, `nautobot.circuit_provider`, `nautobot.circuit_type` | `/api/circuits/…` | objects |

Which of them a provider reads is chosen in Hegemony, in the provider's *Object types to
sync* selection.

**Ids are prefixed `nautobot.`** because the platform keeps one registry of object types
for every installed plugin and refuses an id registered twice: a Nautobot `device` and a
NetBox `device` could not both be installed otherwise.

**Each family's edges cite UUIDs.** Every Nautobot object is keyed by a UUID, which is
also its external id here, so an edge and the row it reaches always agree on the key.

### Devices

| Platform column | From |
|---|---|
| name | `name` |
| management address | `primary_ip4`, else `primary_ip6`, without the prefix length |
| platform | the platform's `network_driver` (for example `cisco_ios`) |
| serial | `serial` |
| site | the device's `location` |
| maintenance state | the status name through `status_map` |
| tags | the device role as `role`, and every Nautobot tag as `<tag_key_prefix><name> = "true"` |

The credential references come from custom fields, as for NetBox:
`hegemony_ssh_username_ref`, `hegemony_ssh_password_ref`, `hegemony_ssh_private_key_ref`,
`hegemony_enable_password_ref`, and the boolean `hegemony_ssh_allow_legacy_ssh`. Point
`field_map` elsewhere to use other custom fields.

| Nautobot status | Maintenance state |
|---|---|
| `Offline`, `Decommissioning` | `disabled` |
| `Planned`, `Staged`, `Failed`, `Inventory` | `maintenance` |
| `Active`, anything unmapped | *(left alone)* |

### Locations become the site tree

Nautobot has no sites or regions. It has one tree of **locations**, whose levels are
location types an operator defines (region, site, building, room). The whole tree becomes
the platform's site tree: every location is a site, nested under its parent, and a device
hangs from the location it is in. The location type is kept as the site tag
`location_type`.

## Scoping what is read

Without filters a provider reads every record of the families it syncs. Add rules per
object type in `inventory_filter`:

```json
{
  "inventory_filter": {
    "queries": {
      "nautobot.device": [
        {"field": "status", "value": "Active"},
        {"field": "tags", "value": "managed"}
      ],
      "nautobot.location": [{"field": "location_type", "value": ["Region", "Site"]}]
    }
  }
}
```

Each rule is a Nautobot filter (`field`), a `lookup` (`exact` by default, or `not`,
`contains`, `not_contains`, `starts_with`, `ends_with`, `gt`, `gte`, `lt`, `lte`) and a
value or list of values. Rules apply to every read of the family, single-object reads
included, so an object outside the filter cannot be read by id either. Rules on one family
are ANDed; a caller's own query is ANDed with them, and a combination Nautobot cannot
express fails rather than widening the read. Nautobot rejects a filter it does not know,
so a misspelled field fails the sync instead of reading everything.

### Mapping a Nautobot tenant

Set `inventory_filter.tenant` to a Nautobot tenant name or UUID to read only that
tenant's inventory, as the NetBox provider's `tenant_slug` does:

```json
{
  "inventory_filter": {
    "tenant": "Contract",
    "tenant_scope_exemptions": ["nautobot.platform", "nautobot.device_type"]
  }
}
```

The tenant family is filtered to that tenant (`name=` or `id=`), and every family
Nautobot filters by tenant gets `tenant=<value>`: `nautobot.device`, `location`, `rack`,
`ip_address`, `prefix`, `vlan`, `vrf`, `virtual_machine`, `cluster` and `circuit`. Every
other family is not read at all (an empty listing, and not found by id), because
reading it would return every tenant's objects. List a family in
`tenant_scope_exemptions` to read it in full anyway; do that only for shared reference
data such as platforms and device types, or when the Nautobot token enforces the
boundary. Namespaces have a tenant but are not filtered by it: Nautobot 2.4 refuses
that filter. A rule on `tenant` naming another tenant conflicts and fails the read.

Devices carry the tenant name as the descriptive attribute `tenant`, and each family
with a tenant has a `tenant` edge to `nautobot.tenant`.

## Reading only what changed

The provider declares the `delta` capability. Nautobot stamps `last_updated` on every
object and filters on it, so a delta read asks for `last_updated__gte=<marker − grace>`.
`__gte` rather than `__gt`, because two objects saved in the same instant share a stamp.
As with NetBox, a delta read cannot see an edit to a nested object (a primary IP, a
location, a platform) that does not bump the record carrying it; the platform's periodic
full reconciliation bounds that.

Interfaces (`nautobot.interface`, `nautobot.vm_interface`) are the exception: Nautobot's
interface endpoints refuse a `last_updated` filter, so those two families carry no
marker and every sync reads them in full.

**Paging.** Every listing asks for `sort=created,id` (one parameter: Nautobot reads
only the last `sort` it is given). Nautobot pages by offset, and
its ids are random UUIDs, so ordering by id would let a record inserted during a listing
land on a page already read and shift a record onto the next page twice. `created` only
grows, so an insert lands on the last page; `id` orders the records one migration
created in the same instant.

## Reading depth

Nautobot serves a related object as its id alone unless asked for more, so every read
asks for `depth=1`: a device's status, role, platform and location arrive with their
names. A device type's manufacturer is two levels down and is not read; the device keeps
`device_type_display` (for example `Cisco C9300`), and the device type family has the
manufacturer.

## Families from Nautobot apps

Nautobot apps (plugins) add models of their own under `/api/plugins/<app>/<model>/`.
With `discover_app_models: true`, discovery offers each of them as a family
`nautobot.app.<app>.<model>`, for example `nautobot.app.floor-plan.floor-plans`, grouped
in the type picker as *Nautobot app <App>*. It is off by default, so a provider that does
not set it offers exactly the built-in families.

When `/api/status/` lists an installed app, discovery reads Nautobot's OpenAPI document
(`/api/swagger.json`). That document is 15–20 MB and takes Nautobot several seconds to
generate, so it gets a timeout of at least 120 seconds; it is not read when no app is
installed. If it cannot be read, discovery still returns every built-in family, with a
warning.

An app family is generic. Each scalar property (text, number, boolean) becomes an
attribute, a choice is stored as its value (typed as the value is), a related object as its display name (rows
are read at depth 1), and `tags`, `custom_fields` and `last_updated` are kept as on the
built-in families. OpenAPI 3.1 nullable types (`["integer", "null"]`) count as their
one real type; a property that may be two real types is skipped. The schema does not say which model a related object is, so app
families have no edges. A family whose endpoint filters on `last_updated` is read by
delta; one that filters on `tenant` is scoped by `inventory_filter.tenant`, and any
other is left out under a tenant unless listed in `tenant_scope_exemptions`.
`inventory_filter` rules and `tenant_scope_exemptions` may name app families by their
id. Such ids are checked only for their shape when the config is saved, since app
families exist only after discovery. Discovery warns about each one this Nautobot does
not serve: a misspelled id in `queries` would leave the real family unfiltered.

Reads go only to the app list endpoint discovery recorded; a stored mapping naming any
other path, including another app endpoint than the one its family id names, is refused. Turning `discover_app_models` off stops the reads of app
families, and the next discovery no longer offers them.

## Custom fields

Discovery reads `/api/extras/custom-fields/` and adds each custom field to the families
it applies to as an attribute of its own, `custom_field_<key>` (the same naming as the
NetBox provider), typed from the field's type: `integer`, `boolean`, `multi-select`
(array) and `json` (object) keep their type, every other type is a string. Every object
also keeps all of its custom fields packed in the `custom_fields` attribute, as before.

Viewing custom fields is a Nautobot permission of its own. A token without it still
discovers every family; the per-field attributes are left out and discovery returns a
warning saying so. A custom field added in Nautobot appears after the next discovery.

## Addresses and interfaces

Nautobot assigns an IP address to interfaces through a many-to-many table
(`/api/ipam/ip-address-to-interface/`), so one address can sit on several interfaces.
Each `nautobot.ip_address` carries one `interface` edge per device interface and one
`vm_interface` edge per VM interface it is assigned to; Hegemony shows the reverse
direction on the interface. The assignments are read inline with the address
(`exclude_m2m=false`, which Nautobot 3.x needs and 2.4 already defaults to), so no
extra request is made.

## Linking back to Nautobot

Every object carries `descriptive.provider_url`, the Nautobot UI page for it, built from
the record's API `url` and pinned to the configured origin. Set `public_url` when the
browser reaches Nautobot at a different address than the API connection.

## Not yet

- App families carry no edges, and custom fields are not split out on them (they
  stay in `custom_fields`).

## Tested releases

The integration tests run the provider through the shared provider contract, and
large-data tests over 2,000 devices (500 on a pull request), against real Nautobot
servers on every pull request that touches it, on `main` and nightly:
the newest patch of the long-term 2.4 line and of the two newest 3.x minor versions
(currently 2.4.48, 3.2.11 and 3.3.0). The nightly run also tries the newest Nautobot
release. See `CONTRIBUTING.md` in the repository root for running them locally.
