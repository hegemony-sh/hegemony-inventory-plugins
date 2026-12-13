<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-jira

Jira Assets inventory provider for **Hegemony**. Reads the object types of Jira Assets
schemas as object families, and projects devices and sites from the object types you
name.

It is an out-of-tree plugin: it depends only on
[`hegemony-inventory-sdk`](https://github.com/hegemony-sh/hegemony-inventory-plugins/tree/main/packages/inventory_sdk)
and is discovered at runtime via the `hegemony.inventory_plugins` entry-point group
(`jira = "hegemony_inventory_jira:register"`).

Tested against Jira Cloud; see [Tested releases](#tested-releases).

## Install

Provider wheels are **opt-in**: they are not bundled in the default images. See the root
[Install From A Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/blob/main/README.md#install-from-a-release)
guide.

## Prepare Jira

Assets is part of Jira Service Management, and of Jira plans that include it (Standard
and above). The provider reads it with an Atlassian account:

1. Pick the account the provider reads as. In Assets, give it the **Object schema
   users** role (read only) on each schema to read.
2. Create an **API token** for it at
   [id.atlassian.com → Security → API tokens](https://id.atlassian.com/manage-profile/security/api-tokens).
   Choose **Create API token**, not **Create API token with scopes**: a scoped token
   works only through `api.atlassian.com`, which this provider does not use.
3. Store the token in a secret backend Hegemony can read.

The provider talks only to the site you configure. Assets is read through the site's own
gateway (`<site>/gateway/api/jsm/assets/workspace/<id>/v1/`), so `api.atlassian.com` is
never contacted.

## Configure

Create a `jira` inventory provider (Settings → Inventory Providers, or
`POST /inventory/providers`). The form is schema-driven, and the token field gets a
secret picker. The connection fields match the Jira steps in `hegemony-step-plugins`.

| Field | Required | Default | Notes |
|---|---|---|---|
| `url` | yes | — | The Jira site, e.g. `https://example.atlassian.net`. Must be `https://` unless `allow_insecure_auth` is set |
| `auth_type` | no | `basic` | `basic`: email and API token. `bearer`: a token sent as `Authorization: Bearer` |
| `username` | for `basic` | — | The account's email |
| `api_token_ref` | yes | — | Secret **reference** to the API token, e.g. `{{ secret('vault://jira/api-token') }}` — never the raw token |
| `allow_insecure_auth` | no | `false` | Allow credentials over plain `http://` |
| `workspace_id` | no | read from the site | The Assets workspace id |
| `schemas` | no | every schema | Keys of the object schemas to read, e.g. `["HNET"]` |
| `device` | no | see [Devices](#devices) | Which object type becomes devices, and from which attributes |
| `sites` | no | `[{"object_type": "Location"}]` | Which object types become sites |
| `verify_tls` | no | `true` | Verify the TLS certificate |
| `status_map` | no | built-in | Maps a status name (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | `{}` | Maps credential references (`access_config.*`) to attribute names on the device type |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `inventory_filter` | no | `{}` | AQL filters per object type; see [Scoping what is read](#scoping-what-is-read) |
| `public_url` | no | `url` | Browser-accessible site URL used for source links |
| `page_size` | no | `100` | Objects requested per page (1–1000) |
| `delta_grace_seconds` | no | `300` | How far before the last marker a delta read starts (0–86400); see [Delta reads](#delta-reads) |
| `timeout_seconds` | no | `10` | Longest wait for each step of a request (connecting, each chunk of the answer). One attempt may take at most four times this in all, so an answer that keeps sending a little at a time still ends |
| `max_response_bytes` | no | `67108864` | Largest response body this provider will read |

Minimal config:

```json
{
  "url": "https://example.atlassian.net",
  "username": "inventory@example.com",
  "api_token_ref": "{{ secret('vault://jira/api-token') }}",
  "schemas": ["HNET"]
}
```

### Run Discover once, before the first sync

Assets has no fixed data model: every site builds its own schemas and object types. So
this provider ships no list of families. **Discover** reads the configured schemas and
makes every object type in them a family; the platform keeps what it found, offers the
families in its catalogue, and builds the device and site bindings from them. Until
then nothing is projected as a device or a site. A read of one family by its id
(`jira.hnet.network_device`) works without it; the plain device and site reads never
do, as devices and sites come only through the bindings. Hegemony runs discovery
automatically when the object-type editor loads and before every sync. Run it again after adding object types or
attributes in Assets.

## What is read

Every object type in the configured schemas becomes a family with the id
`jira.<schema key>.<object type>`, in lower case with every run of other characters as
one `_`: the type *Network Device* in schema *HNET* is `jira.hnet.network_device`.
Abstract object types hold no objects of their own and are left out.

An object's attributes are stored under keys made the same way: *Serial Number* is
`serial_number`. When two attribute names make one key, the older attribute keeps it
and the newer gets its Assets id appended. Each object also carries `object_key`
(`HNET-13`), `object_id`, `created` and `updated`.

| Attribute kind | Stored as |
|---|---|
| Text, URL, email, IP address, select | the text |
| Integer, float, boolean | a number or `true`/`false` |
| Status | the status name |
| Object reference | the referenced object's label, and an edge to its id |
| User, group and other kinds | the value Assets displays |
| Several values allowed | a list |

**External ids are Assets object ids** (`13`), which stay the same when a schema's key
changes. A reference attribute makes an edge to the referenced object, also into a
schema the provider does not read. For a reference that holds several objects, only the
first makes an edge; the attribute lists every label.

The edge names the family of the referenced object's own type. A reference attribute
names one object type, but with **Include child object types** set it can also hold an
object of a child type, which is in the child type's family, not the parent's: a
*Facility* attribute holding a *Cage* makes an edge into `jira.hnet.cage`. A parent
type's family holds only the parent type's own objects. When Assets does not say which
type a referenced object has, or that type is in a schema the account cannot see, the
edge names the attribute's type.

### Devices

`device` names the object type whose objects become devices, and its attributes. The
defaults are the names in the test schema:

| Setting | Default | Platform column |
|---|---|---|
| `object_type` | `Network Device` | — |
| `management_address` | `Management IPv4` | management address |
| `management_address_fallbacks` | `["Management IPv6"]` | tried in order when it is empty |
| `hostname` | `Hostname` | DNS name |
| `site` | `Location` | site (a reference attribute) |
| `status` | `Status` | maintenance state, through `status_map` |
| `platform` | `Platform` | platform (network driver) |
| `serial` | `Serial Number` | serial |
| `role` | `Role` | the `role` tag |

Set a field to `null` to leave its column empty, and `object_type` to `null` to project
no devices. A device with no management address is not projected. When more than one
configured schema has an object type of that name, write `SCHEMAKEY/Network Device`;
discovery warns and binds none until it is unambiguous. A type, like an attribute,
may be written by its key (`HNET/network_device_40`), and Discover warns when a type's
name reads another family because its key got its id appended.

An attribute may also be written as its key (`management_ipv4_31`). Bindings are
rebuilt from the config on every sync and read the key the name makes, so Discover
checks every attribute named here, in `sites` and in `field_map` against the object
type. It warns about a name the type lacks, and about a name whose attribute got its
id appended (see above), with the key to write instead.

The default `status_map` uses Assets' global statuses:

| Status name | Maintenance state |
|---|---|
| `Closed`, `Stopped` | `disabled` |
| `Action Needed`, `Support Requested` | `maintenance` |
| anything else, or no status | *(left alone)* |

### Sites

Each entry in `sites` names an object type whose objects become sites, with `parent`
(a reference attribute to the parent site, `Parent` by default) and `address` (`Address`
by default). A site's external id is the family id and the object id,
`jira.hnet.location:3`. A device hangs from the site its `site` attribute references. A
name that matches a type in more than one schema binds none of them, with a warning:
write `SCHEMAKEY/Location`, or list one entry per schema.

## Scoping what is read

Without filters a provider reads every object of the families it syncs. Add an AQL
(Assets Query Language) filter per family in `inventory_filter`:

```json
{
  "inventory_filter": {
    "queries": {
      "jira.hnet.network_device": "Status = \"Active\" AND Platform IS NOT EMPTY"
    }
  }
}
```

The provider reads `objectTypeId = <type> AND (<filter>)`, so a filter only narrows its
family. A filter whose parentheses do not balance, or that has `ORDER BY`, is refused.
Filters apply to single-object reads too, so an object outside the filter cannot be
read by id either. Assets rejects an attribute it does not know, so a misspelled filter
fails the sync instead of reading everything. Likewise, a filter for a family Discover
did not find (its type renamed, or its schema no longer configured) fails discovery,
and with it the sync, until the filter is renamed or removed.

A caller's own query names attribute keys (`{"status": "Active"}`, or a list for any of
several values); a value may not contain `"` or `\`.

## Delta reads

The provider declares the `delta` capability. Every object carries `updated`, the time
Assets last saved it, and that time is the object's marker. The platform keeps the
newest marker a sync saw and hands it back; the next read of the family asks only for
objects whose `Updated` time is at or after it, less `delta_grace_seconds` (300 by
default). The window catches an object saved in a transaction that committed after the
previous read.

**Time zones.** A marker is always written in UTC to the millisecond, with `Z`
(`2026-12-11T19:34:07.097Z`), whatever zone Assets writes `updated` in, so comparing two
markers as text, as the platform does, puts them in time order. The read sends the same
form: `Updated >= "2026-12-11T19:29:07.097Z"`. AQL reads a time that names no zone in a
zone the provider cannot see, so none is ever sent. On a Jira Cloud site whose account
profile and server time were Europe/Prague, `"2026-12-11 19:34"` was read as UTC, and
`"2026-12-11 19:34:05"` matched no object at all, without an error. A `Z` time, or one
with an offset such as `+01:00`, was read as that instant, to the millisecond. An object
whose `updated` names no zone gets no marker, and a marker the provider cannot read (one
it did not write) makes the read a full one.

A delta read cannot see:

- a deletion; the platform's scheduled full sync does.
- a referenced object's new label. Renaming an object does not change `updated` on the
  objects that reference it, so their stored label stays old until a full sync. The
  edge, by object id, is unaffected.

**Paging.** Objects are read in key order, which follows the object id. Each page asks
for the objects after the last id already read, so an object created or deleted during a
read never hides a live one. If Assets ever sends objects out of id order, the read
fails rather than leave a gap.

**Long reads.** An object on an early page that changes while later pages are read is
not read again, but a later page may hold an object saved after that change. Its marker
would carry the next delta read past the change. So no marker of a paged read is later
than the moment the read began, by Jira's own clock: the `Date` header of the first
page's answer, less the time the request took rounded up, less one second. The next
read then starts `delta_grace_seconds` before that. Objects saved after the read began
are read again next time, which costs at most one read's worth of changes. An answer
without a readable `Date` header gives no object a marker. The platform then keeps the
marker it saved before, so the next read starts where this one did (a full read if there
was none). Reading one object by id has no earlier page to miss, and keeps its own marker.

## Linking back to Jira

Every object carries `descriptive.provider_url`, for example
`https://example.atlassian.net/jira/assets/object/13`. Set `public_url` when the
browser reaches the site at a different address than the provider.

## Not yet

- No writes back to Assets.
- Delta reads miss deletions and renamed referenced objects (see
  [Delta reads](#delta-reads)).
- Discovery describes a reference attribute's relationship with the family of the type
  it names only; an edge to a child type's object names the child's family (see
  [What is read](#what-is-read)).
- Jira Data Center's Assets (Insight) REST API is not supported; only Jira Cloud.

## Tested releases

The integration tests run the provider through the shared provider contract against a
real Jira Cloud site, nightly and by hand on `main`, over a synthetic schema with 86
objects. See `CONTRIBUTING.md` in the repository root for running them locally.
