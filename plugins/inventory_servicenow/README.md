<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-servicenow

ServiceNow CMDB (configuration management database) inventory provider for
**Hegemony**. Reads **network gear**, **locations**, servers and the CMDB's networking
tables over the ServiceNow Table API and feeds them into the core inventory.

It is an out-of-tree plugin: it depends only on
[`hegemony-inventory-sdk`](https://github.com/hegemony-sh/hegemony-inventory-plugins/tree/main/packages/inventory_sdk)
and is discovered at runtime via the `hegemony.inventory_plugins` entry-point group
(`servicenow = "hegemony_inventory_servicenow:register"`).

Tested nightly against a ServiceNow personal developer instance; see
[Tested releases](#tested-releases).

## Install

Provider wheels are **opt-in**: they are not bundled in the default images. See the root
[Install From A Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/blob/main/README.md#install-from-a-release)
guide.

## Prepare ServiceNow

Create a user for Hegemony, or use an integration user, and give it read access:

- `cmdb_read` to read configuration items (network gear, servers, adapters, addresses,
  networks, racks), models and companies;
- read access to `cmn_location`, which most roles have (the test user has it through
  `itil`);
- with `ci_relationships`, read access to `cmdb_rel_ci` and to `cmdb_rel_type`, whose
  names the edges are named after.

Tick **Web service access only** on the user so it cannot sign in to the UI. Store its
password, an OAuth access token or a REST API key in a secret backend Hegemony can read.

The provider sees what the user's roles and ACLs (access control rules) allow. A record
an ACL hides is left out of a page and not read; it does not stop the read.

## Configure

Create a `servicenow` inventory provider (Settings → Inventory Providers, or
`POST /inventory/providers`). The form is schema-driven, and the secret field gets a
secret picker.

| Field | Required | Default | Notes |
|---|---|---|---|
| `url` | yes | — | The instance, e.g. `https://example.service-now.com`. Must be `https://` unless `allow_insecure_auth` is set |
| `auth_type` | no | `basic` | `basic`: user name and password. `bearer`: an OAuth access token, sent as `Authorization: Bearer`. `api_key`: a REST API key, sent as `x-sn-apikey` |
| `username` | for `basic` | — | The user's name |
| `secret_ref` | yes | — | Secret **reference** to the password, token or key, e.g. `{{ secret('vault://servicenow/password') }}` — never the raw value |
| `verify_tls` | no | `true` | Verify the TLS certificate |
| `status_map` | no | built-in | Maps an install status label (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | `{}` | Maps credential references (`access_config.*_ref`) to attribute paths. `access_config.ssh.allow_legacy_ssh` is refused: ServiceNow sends every column as text and the flag needs a boolean, so set it in `default_access_config` |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `inventory_filter` | no | `{}` | Filters per object type; see [Scoping what is read](#scoping-what-is-read) |
| `public_url` | no | `url` | Browser-accessible instance URL used for source links |
| `page_size` | no | `100` | Records requested per page (1–1000) |
| `ci_relationships` | no | `false` | Read CI relationships (`cmdb_rel_ci`) as edges; see [CI relationships](#ci-relationships) |
| `delta_grace_seconds` | no | `300` | How far before the last marker a delta read starts; see [Delta reads](#delta-reads) |
| `timeout_seconds` | no | `10` | Longest wait for each step of a request (connecting, each chunk of the answer). One attempt may take at most four times this in all, so an answer that keeps sending a little at a time still ends |
| `max_response_bytes` | no | `67108864` | Largest response body this provider will read |

Minimal config:

```json
{
  "url": "https://example.service-now.com",
  "username": "svc.hegemony",
  "secret_ref": "{{ secret('vault://servicenow/password') }}"
}
```

### Run Discover once, before the first sync

Network gear and locations are object families, and the platform writes its devices and
sites tables from the rows a sync stores. Discovery is what tells the platform which
families those are, so a provider that has never discovered refuses the separate device
and site reads with an error saying to run **Discover**. Hegemony runs discovery
automatically when the object-type editor loads and before every sync.

## What is read

| Family | Table | Becomes |
|---|---|---|
| `servicenow.network_gear` | `cmdb_ci_netgear`, with routers, switches and firewalls | platform **devices** |
| `servicenow.location` | `cmn_location` | platform **sites**, nested by their parent |
| `servicenow.server` | `cmdb_ci_server`, with its Linux, Windows and other children | objects |
| `servicenow.network_adapter` | `cmdb_ci_network_adapter` | objects, with an edge to the network gear or server each belongs to |
| `servicenow.ip_address` | `cmdb_ci_ip_address` | objects, with a `nic` edge to their adapter |
| `servicenow.ip_network` | `cmdb_ci_ip_network` | objects, with a `router` edge |
| `servicenow.rack` | `cmdb_ci_rack` | objects, with their height (`rack_units`) and units in use |
| `servicenow.company` | `core_company` | objects: manufacturers, vendors, customers |
| `servicenow.model` | `cmdb_model`, hardware models included | objects |

Which of them a provider reads is chosen in Hegemony, in the provider's *Object types to
sync* selection.

**Ids are prefixed `servicenow.`** because the platform keeps one registry of object
types for every installed plugin and refuses an id registered twice.

**Values and labels.** Each column is read with its stored value and the label
ServiceNow shows for it. An attribute holds the label: `status` is `Installed`,
`location` is the location's name, `class` is `IP Router`. An edge holds the value, the
referenced record's sys_id, which is also every object's external id. ServiceNow writes
an empty string for "none"; such a column is read as empty, and no edge is made.

**A table includes its child classes.** `cmdb_ci_netgear` answers with routers,
switches, firewalls and every other kind of network gear; `class` says which each is,
and the link back to ServiceNow opens the record's own class form.

**A network adapter's CI.** An adapter's `cmdb_ci` can name a CI of any class, and an
edge names one family, so the edge depends on that CI's class: a `network_gear` edge
when the class is network gear or below it (a router, a switch), a `server` edge when it
is a server or below it. A CI of any other class, such as a desktop computer, gives no
edge; `ci` and `ci_sys_id` still name it. The class is read with the adapter, and which
family holds it is asked of ServiceNow once per class in each read: at most one small
request to each of `cmdb_ci_netgear` and `cmdb_ci_server` for a class that is neither.

### CI relationships

With `ci_relationships` set, each CI gets an edge to every CI it is the **parent** of
in `cmdb_rel_ci`, when the child is in one of the CI families (network gear, servers,
adapters, IP addresses, IP networks, racks). The edge is named after the relationship type's
parent side in snake case: `Depends on::Used by` becomes `depends_on`, `Connects
to::Connected by` becomes `connects_to`. Two types that read the same from the parent
(`Located in::Houses`, `Located In::Contains Room`) share a name. The name comes from
the type's stored name (`type.name`), not its label, so the integration user's language
never renames an edge; accents are folded (`Hängt ab von` becomes `hangt_ab_von`). The
label is used only when the stored name cannot be read. The child keeps no
edge back; the platform shows incoming edges. A type named like an attribute edge of
the family (`location`, `model`) would share that edge's name; ServiceNow ships none.
These edges are not declared in the families' schemas, because the types are each
instance's own.

**Rack membership is a relationship.** ServiceNow keeps no rack column on network gear
or servers; a CI in a rack is the parent of an `In Rack::Rack contains` relationship to
it. With `ci_relationships`, such a CI has an `in_rack` edge to the `servicenow.rack`
object.

It is off by default because it costs requests and needs the read access above. For
each page of CIs the provider reads the relationships whose parent is on the page,
100 parents to a request, paged like any other read (by sys_id), and only those whose
child is of a CI family's class (`INSTANCEOF`), so application or service relationships
are not transferred. A full read therefore asks for about one extra request per 100
CIs, plus one per further page of their relationships. Which family a child's class
belongs to is asked once per class per read, as for adapters. Enabling it on a provider
that already syncs changes nothing stored until the next read, which adds the edges.

### Devices

| Platform column | From |
|---|---|
| name | `name` |
| management address | `ip_address`, else `fqdn`; a device with neither is not projected |
| serial | `serial_number` |
| site | the device's location |
| maintenance state | the install status label through `status_map` |
| tags | `manufacturer`, `model`, `class` and `company`, by name |

ServiceNow has no platform (network driver) for a device, so projected devices carry
none; set it in Hegemony. No CMDB column holds a credential reference out of the box:
point `field_map` at a stored attribute to read one.

The default `status_map`, by install status label:

| Install status | Maintenance state |
|---|---|
| `Retired`, `Absent`, `Stolen` | `disabled` |
| `In Maintenance`, `In Stock`, `On Order`, `Pending Install`, `Pending Repair` | `maintenance` |
| any other label, such as `Installed` | `active` |
| no status at all | *(left alone)* |

### Locations become the site tree

`cmn_location` is one tree. Every location becomes a site, nested under its parent, and
a device hangs from the location it is in. The site's location text is the location's
`street`; its full path (`Apac/Japan/Tokyo`) is kept as `full_name`.

## Scoping what is read

Without filters a provider reads every record of the families it syncs. Add rules per
object type in `inventory_filter`:

```json
{
  "inventory_filter": {
    "queries": {
      "servicenow.network_gear": [
        {"field": "install_status", "lookup": "one_of", "value": ["1", "3"]},
        {"field": "name", "lookup": "starts_with", "value": "sw-"}
      ],
      "servicenow.location": [
        {"field": "full_name", "lookup": "starts_with", "value": "Europe/"}
      ]
    }
  }
}
```

Each rule names a column (`field`), a `lookup` (`exact` by default, or `contains`,
`starts_with`, `ends_with`, `one_of`) and a value, or a list of values for `one_of`.
Rules on one family are ANDed into one encoded query. They compare the column's
**stored value**, not its label: a reference by the sys_id it points to, a choice by
its value (`install_status` `7` is Retired). Text compares without regard to case.

Rules apply to every read of the family, single-object reads included, so a record
outside the filter cannot be read by id either. A caller's own query is ANDed the same
way; it may name an attribute or a column.

Two things are refused, because either would widen the read without a word:

- a column the family does not read. ServiceNow drops a condition on a column it does
  not know and returns every record, so a misspelled field would read everything.
- a `^` in a value (it joins conditions, so it could start an `OR` or a new query), a
  line break, or a comma inside a `one_of` value.

## Delta reads

The provider declares the `delta` capability. Every record carries `sys_updated_on`,
which is its marker; the platform keeps the newest marker a sync saw and hands it back,
and the next read asks only for records changed at or after it, less
`delta_grace_seconds` (300 by default). The window catches a record saved in a
transaction that committed after the previous read. A delta read cannot see a deletion;
the platform's scheduled full sync does.

What else a delta read misses until the next full sync:

- A deleted CI relationship. Saving a relationship does not change either CI's
  `sys_updated_on`, so with `ci_relationships` a delta read also reads the
  relationships changed since the marker (whatever their child is now) and reads their
  parents again, each with the newest such change as its marker, so the next delta read
  starts past it. With `ci_relationships`, no CI's marker is later than the moment
  the read's first request reached the instance (its own clock: the answer's `Date`
  header less the time the request took), so a relationship saved during a read,
  after its parent was read, is still ahead of the next delta. An answer with no
  readable `Date` header gives the CIs no marker, and the next delta starts where
  this one did. A deleted one leaves nothing to find, and its edge stays until the next full sync (or until the
  parent is read again for another reason). Each delta read of a CI family makes that
  one extra read of `cmdb_rel_ci`.
- An edge to a CI of any class (an adapter's CI, a relationship's child) names the
  family of the CI's class. A CI moved to a class in another family (a switch
  reclassified as a server) keeps the old edge on its adapters and parents until they
  are read again.

**Paging.** Pages are keyed by sys_id: each asks for the records after the last sys_id
read, so a record created or deleted during a read never hides a live one. A page can
come back short when ACLs hide records in it; the read goes on while `X-Total-Count`
says more records match. A window the ACLs hide entirely is asked for again after the
same sys_id, four times as wide, up to 10,000 records; if the ACLs hide more than that in
a row, the read fails (`PAGINATION_FAILED`). No offset is ever sent, so a record created
or deleted meanwhile cannot shift a readable one out of the read. Without that header a
short page cannot tell the end from hidden records, so the read fails
(`PAGINATION_FAILED`) rather than end early.

## Linking back to ServiceNow

Every object carries `descriptive.provider_url`, for example
`https://example.service-now.com/cmdb_ci_ip_router.do?sys_id=<sys_id>`. Set
`public_url` when the browser reaches the instance at a different address than the
provider.

## Not yet

- VLANs are not offered. The developer instance the provider is tested against has no
  `cmdb_ci_vlan` table, only `cmdb_ci_lb_vlan`, a load balancer's VLAN, so no VLAN
  family could be tested.
- Other CI classes are not offered.
- No domain separation handling: the provider reads in the user's own domain.

## Tested releases

The integration tests run the provider through the shared provider contract against a
ServiceNow personal developer instance, nightly and by hand on `main`. They create
synthetic configuration items (named `hgm-…`) under ServiceNow's own demo locations
and read them back. See `CONTRIBUTING.md` in the repository root for running them
locally.
