<!--
SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# hegemony-inventory-infrahub

[Infrahub](https://github.com/opsmill/infrahub) inventory provider for **Hegemony**.
Reads every node kind of an Infrahub branch as an object family over GraphQL, and
projects devices and sites from the kinds you bind.

It is an out-of-tree plugin: it depends only on
[`hegemony-inventory-sdk`](https://github.com/hegemony-sh/hegemony-inventory-plugins/tree/main/packages/inventory_sdk)
and is discovered at runtime via the `hegemony.inventory_plugins` entry-point group
(`infrahub = "hegemony_inventory_infrahub:register"`).

Tested against Infrahub 1.11 and 1.12; see [Tested releases](#tested-releases).

## Install

Provider wheels are **opt-in**: they are not bundled in the default images. See the root
[Install From A Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/blob/main/README.md#install-from-a-release)
guide.

## Prepare Infrahub

The provider reads with an API token:

1. Pick the account the provider reads as. It only reads: give it a role that can
   read the schema and the kinds to read, and nothing more.
2. Create an **API token** for that account in Infrahub's account settings.
3. Store the token in a secret backend Hegemony can read.

The token is sent as the `X-INFRAHUB-KEY` header, to the server you configure only.

## Configure

Create an `infrahub` inventory provider (Settings → Inventory Providers, or
`POST /inventory/providers`). The form is schema-driven, and the token field gets a
secret picker.

| Field | Required | Default | Notes |
|---|---|---|---|
| `url` | yes | — | The Infrahub server, e.g. `https://infrahub.example.com`. Must be `https://` unless `allow_insecure_auth` is set |
| `token_ref` | yes | — | Secret **reference** to the API token, e.g. `{{ secret('vault://infrahub/token') }}` — never the raw token |
| `allow_insecure_auth` | no | `false` | Allow sending the token over plain `http://` |
| `branch` | no | `main` | The branch to read. The schema and every object come from it |
| `kinds` | no | every kind users can edit | `include` and `exclude` lists of kinds; see [What is read](#what-is-read) |
| `device` | no | see [Devices](#devices) | Which kind becomes devices, and from which attributes |
| `sites` | no | continent, country and site | Which kinds become sites; see [Sites](#sites) |
| `verify_tls` | no | `true` | Verify the TLS certificate |
| `status_map` | no | built-in | Maps a status (compared in lower case) to a maintenance state: `active`, `maintenance` or `disabled` |
| `field_map` | no | `{}` | Maps credential references (`access_config.*`) to attribute names on the device kind |
| `default_access_config` | no | `{}` | Access-config defaults applied to every device |
| `public_url` | no | `url` | Browser-accessible Infrahub URL used for source links |
| `page_size` | no | `100` | Objects requested per page (1–1000) |
| `delta_grace_seconds` | no | `300` | How far before the last marker a delta read starts (0–86400); see [Delta reads](#delta-reads) |
| `timeout_seconds` | no | `30` | Longest wait for each step of a request (connecting, each chunk of the answer), at most 300. One attempt may take at most four times this in all, so an answer that keeps sending a little at a time still ends |
| `max_response_bytes` | no | `67108864` | Largest response body this provider will read |

Minimal config:

```json
{
  "url": "https://infrahub.example.com",
  "token_ref": "{{ secret('vault://infrahub/token') }}"
}
```

### Run Discover once, before the first sync

Every Infrahub runs its operator's own schema, so this provider ships no list of
families. **Discover** reads the branch's schema (`GET /api/schema`) and makes every
node kind in scope a family; the platform keeps what it found, offers the families in
its catalogue, and builds the device and site bindings from them. Until then nothing
is projected as a device or a site. A read of one family by its id
(`infrahub.infra.device`) works without it. Hegemony runs discovery automatically when
the object-type editor loads and before every sync. Run it again after a schema change.

## What is read

Every node kind becomes a family with the id `infrahub.<namespace>.<name>`, both in
lower case with every run of other characters as one `_`: `InfraDevice` is
`infrahub.infra.device`, `IpamIPAddress` is `infrahub.ipam.ipaddress`. Generics are
not families of their own; the nodes that use them are.

By default every node kind in a namespace users can edit is read. Infrahub's own
namespaces (Core, Builtin, Internal, Lineage, Profile, Template) are left out. List
kinds in `kinds.include` to read only those, whatever their namespace (`BuiltinTag`,
say); a kind a device or site binding names is read too. `kinds.exclude` names kinds
never read. Discovery warns about an included kind the branch does not have.

**External ids are Infrahub object ids** (UUIDs), which stay the same across renames
and branches. Each object also carries `object_id`, `kind`, `display_label`, `hfid`
(the human-friendly id, a list), `created_at` and `updated_at`.

| Schema element | Stored as |
|---|---|
| Text, Dropdown, IP and other text attributes | the value |
| Number, Bandwidth, Boolean | a number or `true`/`false` |
| JSON and List attributes | the value as Infrahub sends it |
| Password and HashedPassword attributes | **never read** |
| Relationship to one peer | the peer's display label, and an edge to its id |
| Relationship to many peers, of kind Attribute (tags, say) | a list of the peers' labels |
| Other relationships to many peers (components, children) | left out: the far side holds the edge |
| Group, Profile and Template relationships | left out |

An attribute is stored under its own name. A name that would shadow one of the keys
above gets an `attr__` prefix (`attr__kind`). A name that is not a plain key, such as
one that starts with a digit or an underscore or holds two underscores in a row, gets
an `attrx__` prefix and the name with each `_` written as `_u` (`attrx__9lives`,
`attrx__a_u_ub` for `a__b`). The key reads back to exactly one name, so no two names
share a key.

An edge names the family of the peer's own kind (its `__typename`), so a relationship
to a generic, like `IpamIPAddress.interface` to `InfraInterface`, makes an edge into
the family of whatever node it holds (`infrahub.infra.interfacel3`).

### Devices

`device` names the kinds whose objects become devices, and their attributes. A name is
an attribute or a relationship to one peer; a relationship reads the peer's display
label, so `primary_address` reads `192.0.2.10/24` and the host part is used. The
defaults follow Infrahub's demo schema:

| Setting | Default | Platform column |
|---|---|---|
| `kinds` | `["InfraDevice", "DcimDevice"]` | the first one discovered becomes devices |
| `management_address` | `primary_address` | management address |
| `management_address_fallbacks` | `[]` | tried in order when it is empty |
| `hostname` | `null` | DNS name |
| `site` | `site` | site (a relationship; the schema library calls it `location`) |
| `status` | `status` | maintenance state, through `status_map` |
| `platform` | `platform` | platform (network driver) |
| `serial` | `serial_number` | serial |
| `role` | `role` | the `role` tag |

Set a field to `null` to leave its column empty, and `kinds` to `[]` to project no
devices. A device with no management address is not projected. Discover checks every
name here, in `sites` and in `field_map` against the kind, and warns about a name the
kind lacks or a site relationship whose peer no site binding projects.

The default `status_map`:

| Status | Maintenance state |
|---|---|
| `maintenance`, `drained`, `provisioning` | `maintenance` |
| `reserved`, `deprecated` | `disabled` |
| anything else, or no status | `active` |

### Sites

Each entry in `sites` names a kind whose objects become sites, with `parent` (the
relationship to the parent site, `parent` by default, which every hierarchical kind
has) and `address` (none by default). The defaults are the demo schema's location
tree: `LocationContinent`, `LocationCountry` and `LocationSite` (with `address`). A
default kind the schema lacks is skipped without a warning; one you configure
yourself warns. A site's external id is the family id and the object id,
`infrahub.location.site:18f0ac50-…`, and its parent is the site the parent
relationship holds, in whichever bound family that is. A device hangs from the site
its `site` relationship holds.

## Scoping what is read

A caller's query names attribute keys and is applied by Infrahub:
`{"role": "edge"}` reads `role__value: "edge"`, and a list (`{"status": ["active",
"drained"]}`) reads any of the values. A key the kind lacks, or a value of the wrong
type for a number or boolean attribute, fails the read.

To read only part of an Infrahub, list kinds in `kinds.include`, exclude the rest, or
point `branch` at a branch that holds what you want.

## Delta reads

The provider declares the `delta` capability. Every object carries
`node_metadata.updated_at`, the time Infrahub last saved it, and that time, in UTC to
the microsecond with `Z` (`2026-12-13T01:37:53.496144Z`), is the object's marker. The
platform keeps the newest marker a sync saw and hands it back; the next read of the
family asks only for objects updated after it, less `delta_grace_seconds` (300 by
default), with `node_metadata__updated_at__after`. The window catches an object saved
in a transaction that committed after the previous read.

An Infrahub without that filter is read in full, with a warning in the log; one without
node metadata also gives its objects no marker.

A delta read cannot see:

- a deletion; the platform's scheduled full sync does.
- a peer's new label. Changing an object's own relationships moves its `updated_at`,
  but renaming the peer (a site, a platform) does not, so the label stored on the
  object stays old until a full sync. The edge, by object id, is unaffected.

**Paging.** Objects are read in id order (`order: {disable: true}`, which drops the
kind's own `order_by`). Every page after the first asks for one object more and starts
on the last one read; when it does not, objects in front of it were deleted during the
read, and the read steps back until it finds its place, so a deletion during a read
never hides a live object. An object read twice is kept once. If Infrahub ever sends
objects out of id order, the read fails rather than leave a gap.

**Long reads.** An object on an early page that changes while later pages are read is
not read again, but a later page may hold an object saved after that change. Its marker
would carry the next delta read past the change. So no marker of a paged read is later
than the moment the read began, by Infrahub's own clock: the `Date` header of the first
page's answer, less the time the request took rounded up, less one second. An answer
without a readable `Date` header gives no object a marker. Reading one object by id has
no earlier page to miss, and keeps its own marker.

## Branches

Every read, the schema included, comes from `branch`. Source links to an object on a
branch other than `main` carry `?branch=<name>`. **Test connection** reports a branch
Infrahub does not have, and lists the ones it does.

## Linking back to Infrahub

Every object carries `descriptive.provider_url`, for example
`https://infrahub.example.com/objects/InfraDevice/18f0ac52-…`. Set `public_url` when
the browser reaches Infrahub at a different address than the provider.

## Not yet

- No writes back to Infrahub.
- Delta reads miss deletions and renamed peers (see [Delta reads](#delta-reads)).
- Relationships to many peers are stored only as labels (Attribute kind) or not at
  all; only relationships to one peer make edges.
- Infrahub's own namespaces are read only when a kind in them is included by name.

## Tested releases

The integration tests run the provider through the shared provider contract, and over
2,000 devices, against Infrahub 1.11.12 and 1.12.5 started for each run. See
`CONTRIBUTING.md` in the repository root for running them locally.
