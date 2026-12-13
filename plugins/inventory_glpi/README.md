<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-glpi

GLPI inventory provider for **Hegemony**. Reads **network devices**, **locations**,
computers, phones, printers, racks and GLPI's networking families over GLPI's REST API
and feeds them into the core inventory.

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
   what the provider sees (unless `entity_id` picks one), so give it a read-only
   profile. In that user's preferences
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
| `entity_id` | no | — | The GLPI entity to read (0 is the root entity); see [Entities](#entities). Empty reads what the user's default entity shows |
| `entity_recursive` | no | `true` | With `entity_id`, also read the entities below it |
| `status_map` | no | built-in | Maps a status name (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | `{}` | Maps credential references (`access_config.*_ref`) to attribute paths. `access_config.ssh.allow_legacy_ssh` is dropped with a warning (0.9.0 and 0.10.0 accepted it, but it never took effect): GLPI sends its flags as 0 or 1 and the flag needs a boolean, so set it in `default_access_config` |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `inventory_filter` | no | `{}` | Filters per object type; see [Scoping what is read](#scoping-what-is-read) |
| `public_url` | no | `url` | Browser-accessible GLPI base URL used for source links |
| `page_size` | no | `100` | Records requested per API page (1–1000) |
| `delta_grace_seconds` | no | `300` | How far before the recorded marker a delta read starts, on top of its two-hour allowance; see [Delta reads](#delta-reads) |
| `timeout_seconds` | no | `10` | Longest wait for each step of a request (connecting, each chunk of the answer). One attempt may take at most four times this in all, so an answer that keeps sending a little at a time still ends |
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
| `glpi.phone`, `glpi.printer`, `glpi.rack` | `Phone`, `Printer`, `Rack` (Assets) | objects |
| `glpi.rack_item` | `Item_Rack`: what is mounted in a rack, at which unit | objects |
| `glpi.entity`, `glpi.state`, `glpi.manufacturer` | `Entity`, `State`, `Manufacturer` | objects |
| `glpi.network_equipment_model`, `glpi.network_equipment_type`, `glpi.computer_model`, `glpi.computer_type`, `glpi.phone_model`, `glpi.phone_type`, `glpi.printer_model`, `glpi.printer_type`, `glpi.rack_model`, `glpi.rack_type` | the matching dropdowns | objects |
| `glpi.network_port`, `glpi.ip_address`, `glpi.ip_network`, `glpi.vlan` | `NetworkPort`, `IPAddress`, `IPNetwork`, `Vlan` | objects |

Which of them a provider reads is chosen in Hegemony, in the provider's *Object types to
sync* selection; a provider saved before phones, printers and racks were added reads
them only once they are selected there. Templates and items in GLPI's trash are not read, and a filter on `is_deleted` is refused.

**Ids are prefixed `glpi.`** because the platform keeps one registry of object types for
every installed plugin and refuses an id registered twice.

**Edges cite GLPI's numeric ids**, which are also the external ids. GLPI writes `0` for
"none" (no location, no status); such a column is read as empty, and no edge is made.
The root entity is the exception: its id really is `0`.

Phones, printers and racks carry the same attributes as network devices where GLPI has
them (`name`, `serial`, `asset_tag`, `status`, `location`, `manufacturer`, `model`,
`type`, `entity`) and edges to their location, status, manufacturer, model, type and
entity. Phones and printers also carry their addresses, read from their ports as for
devices.

A network port, an IP address or a rack item belongs to an item of one of several
types. When that item is a network device, a computer, a phone or a printer, the object
has a `network_equipment`, `computer`, `phone` or `printer` edge to it. A rack item
also has a `rack` edge to its rack, and keeps its `position` (lowest unit) and
`orientation`; an item of another type (a PDU, an enclosure) keeps its `itemtype` and
`items_id` and has no edge.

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

## Entities

GLPI splits its data by entity, and a session sees what its user's default entity and
profile allow. Set `entity_id` to read one entity instead: before reading anything, the
provider makes it the session's active entity (`changeActiveEntities`), with the
entities below it when `entity_recursive` is on (the default). Items a parent entity
shares with its children (recursive items) are read too, as GLPI shows them. The user
must have a profile in that entity; GLPI refuses an entity it has not got, or one the
user cannot see, and the read fails with a `not_found` error naming the entity id.
Leaving `entity_id` empty keeps the user's default, as before.

Entities themselves are the `glpi.entity` family, with a `parent` edge, and every item
GLPI assigns to an entity has an `entity` edge to it.

## Delta reads

The provider declares the `delta` capability. GLPI's change stamp, `date_mod`, is
written in the time zone of the session that reads it (the API user's, or the server's
default), and GLPI does not say which zone that is. So:

- **GLPI's own clock, never Hegemony's.** Every read of a dated family asks GLPI for its
  session first: its `glpi_currenttime` is GLPI's "now" in that zone, and the same
  response's HTTP `Date` header is GLPI's "now" in UTC. Their difference, to the
  quarter hour, is the zone's current offset.
- **Markers are UTC.** Each row's marker is its `date_mod` less that offset, as
  `YYYY-MM-DDTHH:MM:SSZ`, and never later than GLPI's "now" (GLPI accepts a `date_mod`
  in the future when an item is added).
- **A delta read** asks GLPI's list route for a few `date_mod` prefixes (`LIKE`, the only
  match it offers) that cover every local time from the marker, less
  `delta_grace_seconds` and two hours, to a day past GLPI's "now".

The two hours are the largest daylight-saving shift any time zone uses: when clocks go
back, a change can carry an earlier local time than the marker it follows. A marker is
never later than the read that produced it, and a change the read missed was stamped no
earlier than that read less the time a write takes, so the look-back covers it. A
marker later than GLPI's "now" (GLPI's clock went back) or one the provider did not
write reads the family in full. If GLPI's clock cannot be read, rows carry no marker
and every read is full.

A delta read re-reads a little before the boundary on purpose. It cannot see a
deletion, or an edit to a port or an address that leaves the device carrying it alone.
Nor can it see an item added with a `date_mod` of the caller's own outside the window,
such as an import that keeps an old date or one far in the future: GLPI stamps the
given date, so no prefix matches it. Every later edit stamps GLPI's own time, which a
delta read sees. The platform's scheduled full reconciliation covers all three. `glpi.ip_address` and
`glpi.rack_item` have no `date_mod` in GLPI and are always read in full. If GLPI's time
zone is changed on an instance whose dates were never migrated to timestamps
(`php bin/console migration:timestamps`), run one full sync afterwards.

**Paging.** GLPI pages by offset (`range`) and reports the row count in
`Content-Range`. Rows are read in id order, and every page after the first starts on
the last row already read. If a row before it was deleted during the read (or left
the provider's filters), every later row moved up and the page starts too late; the
provider then steps back until the page starts at or before that row again, so no row
slips past a page boundary unread. A row created during a read lands on the last page,
and no row is returned twice.

## Linking back to GLPI

Every object with a GLPI page carries `descriptive.provider_url`, for example
`https://glpi.example.com/front/networkequipment.form.php?id=7`. Set `public_url` when
the browser reaches GLPI at a different address than the provider.

## Not yet

- Peripherals, monitors, enclosures, PDUs and software are not offered.

## Tested releases

The integration tests run the provider through the shared provider contract against
real GLPI servers on every pull request that touches it, on `main` and nightly: the
newest patch of GLPI 10.0, 11.0 and 12.0 (currently 10.0.28, 11.0.14 and 12.0.3), from
GLPI's official images, with GLPI running in a time zone off UTC (`Asia/Kathmandu`,
+05:45). Besides the shared contract over a small seeded inventory (with a sub-entity,
a phone, a printer and a rack), large-data tests read 2,000 network devices (500 on a
pull request) and check paging, the page limit, delta reads, deletions during a read
and memory. See `CONTRIBUTING.md` in the repository root for running them
locally.
