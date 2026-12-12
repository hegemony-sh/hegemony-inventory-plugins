<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-glpi

GLPI inventory provider for **Hegemony**. Reads **network devices**, **locations**,
computers and GLPI's networking families over GLPI's REST API and feeds them into the
core inventory.

It is an out-of-tree plugin: it depends only on
[`hegemony-inventory-sdk`](https://github.com/hegemony-sh/hegemony-inventory-plugins/tree/main/packages/inventory_sdk)
and is discovered at runtime via the `hegemony.inventory_plugins` entry-point group
(`glpi = "hegemony_inventory_glpi:register"`).

Tested against GLPI 10, 11 and 12; see [Tested releases](#tested-releases).

## Install

Provider wheels are **opt-in**: they are not bundled in the default images. See the root
[Install From A Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/blob/main/README.md#install-from-a-release)
guide.

## Prepare GLPI

The provider reads GLPI's REST API (`apirest.php`), which every supported release
serves. In GLPI:

1. **Setup → General → API**: turn on *Enable Rest API* and *Enable login with
   external token*.
2. On the same page, add an **API client** for Hegemony (or edit the default one):
   limit its IPv4 range to the addresses Hegemony connects from, and regenerate its
   **app token**.
3. Pick the GLPI user the provider reads as. Its default profile and entities decide
   what the provider sees, so give it a read-only profile. In that user's preferences
   (**My settings → Remote access keys**), regenerate the **API token**.

Store both tokens in a secret backend Hegemony can read.

GLPI's newer high-level API (`/api.php/v2`) is not used: it reads only under a user's
password, which a sync would have to store.

## Configure

Create a `glpi` inventory provider (Settings → Inventory Providers, or
`POST /inventory/providers`). The form is schema-driven, and both token fields get a
secret picker.

| Field | Required | Default | Notes |
|---|---|---|---|
| `url` | yes | — | GLPI base URL, where its login page is, e.g. `https://glpi.example.com` or `https://intranet.example.com/glpi` |
| `token_ref` | yes | — | Secret **reference** to the user's API token, e.g. `{{ secret('vault://glpi/user-token') }}` — never the raw token. Sent as `Authorization: user_token <token>` to open a session |
| `app_token_ref` | no | — | Secret reference to the API client's app token, sent as `App-Token`. Needed unless the matching API client has none |
| `verify_tls` | no | `true` | Verify the TLS certificate |
| `status_map` | no | built-in | Maps a status name (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | `{}` | Maps credential references (`access_config.*_ref`) to attribute paths. `access_config.ssh.allow_legacy_ssh` is dropped with a warning (0.9.0 and 0.10.0 accepted it, but it never took effect): GLPI sends its flags as 0 or 1 and the flag needs a boolean, so set it in `default_access_config` |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `inventory_filter` | no | `{}` | Filters per object type; see [Scoping what is read](#scoping-what-is-read) |
| `public_url` | no | `url` | Browser-accessible GLPI base URL used for source links |
| `page_size` | no | `100` | Records requested per API page (1–1000) |
| `timeout_seconds` | no | `10` | Per-request timeout |
| `max_response_bytes` | no | `67108864` | Largest response body this provider will read |

Minimal config:

```json
{
  "url": "https://glpi.example.com",
  "token_ref": "{{ secret('vault://glpi/user-token') }}",
  "app_token_ref": "{{ secret('vault://glpi/app-token') }}"
}
```

Every operation (a sync of one family, a preview, a connection test) opens a GLPI
session with the two tokens, reads under it, and closes it.

### Run Discover once, before the first sync

Network devices and locations are object families, and the platform writes its devices
and sites tables from the rows a sync stores. Discovery is what tells the platform which
families those are, so a provider that has never discovered refuses the separate device
and site reads with an error saying to run **Discover**. Hegemony runs discovery
automatically when the object-type editor loads and before every sync.

## What is read

| Family | GLPI item type | Becomes |
|---|---|---|
| `glpi.network_equipment` | `NetworkEquipment` (Assets → Network devices) | platform **devices** |
| `glpi.location` | `Location` | platform **sites**, nested by their parent |
| `glpi.computer` | `Computer` | objects |
| `glpi.entity`, `glpi.state`, `glpi.manufacturer` | `Entity`, `State`, `Manufacturer` | objects |
| `glpi.network_equipment_model`, `glpi.network_equipment_type`, `glpi.computer_model`, `glpi.computer_type` | the matching dropdowns | objects |
| `glpi.network_port`, `glpi.ip_address`, `glpi.ip_network`, `glpi.vlan` | `NetworkPort`, `IPAddress`, `IPNetwork`, `Vlan` | objects |

Which of them a provider reads is chosen in Hegemony, in the provider's *Object types to
sync* selection. Templates and items in GLPI's trash are not read, and a filter on `is_deleted` is refused.

**Ids are prefixed `glpi.`** because the platform keeps one registry of object types for
every installed plugin and refuses an id registered twice.

**Edges cite GLPI's numeric ids**, which are also the external ids. GLPI writes `0` for
"none" (no location, no status); such a column is read as empty, and no edge is made.
The root entity is the exception: its id really is `0`.

A network port or an IP address belongs to an item of one of several types. When that
item is a network device or a computer, the object has a `network_equipment` or a
`computer` edge to it.

### Devices

| Platform column | From |
|---|---|
| name | `name` |
| management address | the device's first IPv4 address, else its first IPv6 address |
| serial | `serial` |
| site | the device's location |
| maintenance state | the status name through `status_map` |
| tags | `manufacturer`, `model`, `type` and `entity`, by name |

GLPI keeps a device's addresses on its network ports, not on the device. The provider
reads them with the device (`with_networkports`): ports in their logical-number order,
the addresses of each port's network name. The device's stored object keeps them all in
`ip_addresses`, and the first IPv4 and IPv6 address in `primary_ip4` and `primary_ip6`.
GLPI's native inventory puts the management address on port 0, so it comes first.

GLPI has no platform (network driver) for a device, so projected devices carry none;
set it in Hegemony. Core GLPI has no custom fields either, so no credential reference
is read by default: point `field_map` at a stored attribute to read one.

GLPI ships no statuses; each install names its own. The default `status_map`:

| Status name | Maintenance state |
|---|---|
| `Retired`, `Decommissioned`, `Out of order` | `disabled` |
| `Broken`, `In stock`, `Stock`, `Maintenance`, `In maintenance`, `Planned` | `maintenance` |
| anything else, or no status | *(left alone)* |

### Locations become the site tree

GLPI has one tree of locations. Every location becomes a site, nested under its parent,
and a device hangs from the location it is in. The site's location text is the
location's `address`; its full path (`Prague > Room A`) is kept as `full_name`.

## Scoping what is read

Without filters a provider reads every record of the families it syncs. Add rules per
object type in `inventory_filter`:

```json
{
  "inventory_filter": {
    "queries": {
      "glpi.network_equipment": [
        {"field": "states_id", "value": "1"},
        {"field": "name", "lookup": "starts_with", "value": "sw-"}
      ]
    }
  }
}
```

Each rule names a column of the GLPI item (`field`), a `lookup` (`exact` by default, or
`contains`, `starts_with`, `ends_with`) and one value. They are sent as GLPI's
`searchText`, which compares without regard to case, and compares a number as text:
`exact` `1` on `states_id` matches status 1 and not 10. A value may not contain `%`,
which GLPI reads as a wildcard.

Rules apply to every read of the family, single-object reads included, so an object
outside the filter cannot be read by id either. Rules on one family are ANDed, and two
rules on one column must be the same rule: GLPI takes one match per column. A caller's
own query is ANDed with them the same way. GLPI rejects a column it does not know, so a
misspelled field fails the sync instead of reading everything.

## No delta reads

The provider does not declare the `delta` capability: every sync reads each family in
full. GLPI's change stamp (`date_mod`) is written in the GLPI server's own time zone
without saying which, so a marker taken from it cannot be compared safely.

**Paging.** GLPI pages by offset (`range`) and reports the row count in
`Content-Range`. Rows are read in id order, so a row created during a read lands on the
last page. A row deleted during a read moves every later row up by one, so the row that
crosses a page boundary is missed by that sync and read by the next one.

## Linking back to GLPI

Every object with a GLPI page carries `descriptive.provider_url`, for example
`https://glpi.example.com/front/networkequipment.form.php?id=7`. Set `public_url` when
the browser reaches GLPI at a different address than the provider.

## Not yet

- No delta reads (see above).
- Phones, printers, peripherals, racks and software are not offered.
- No entity switching: the provider reads in the user's default entities. Use a user
  whose profile covers exactly the entities to read, or an `inventory_filter` rule on
  `entities_id`.

## Tested releases

The integration tests run the provider through the shared provider contract against
real GLPI servers on every pull request that touches it, on `main` and nightly: the
newest patch of GLPI 10.0, 11.0 and 12.0 (currently 10.0.28, 11.0.14 and 12.0.3), from
GLPI's official images. See `CONTRIBUTING.md` in the repository root for running them
locally.
