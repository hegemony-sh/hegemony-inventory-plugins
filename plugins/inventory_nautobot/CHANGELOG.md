# Changelog

## 0.13.1 (2026-12-23)

### Bug fixes

- give up on a Retry-After too long for a float (55442e6)
- survive an unreadable Retry-After date (5a9f31f)
- wait as Retry-After asks before retrying a busy source (c7c80c4)


## 0.13.0 (2026-12-18)

### Dependencies

- hegemony-inventory-sdk 0.13.0


## 0.12.1 (2026-12-16)

### Bug fixes

- write acronyms in object-type names as people do (844cfe6)


## 0.12.0 (2026-12-16)

### Dependencies

- hegemony-inventory-sdk 0.12.0


## 0.11.0 (2026-12-13)

### Features

- offer the models of installed Nautobot apps as families (19d79b1)
- scope a provider to one Nautobot tenant (6a30617)
- offer each custom field as an attribute of its own (e965997)
- link IP addresses to the interfaces they are assigned to (114c20b)

### Bug fixes

- share one deadline across an attempt's auth fallbacks (cdcb9d2)
- bound each attempt in time and keep no blank token (b84eeee)
- harden app schema reading and tenant-scoped get_object (3ad0732)
- warn when a filter key names an app family not served (5d11c57)


## 0.10.0 (2026-12-12)

### Bug fixes

- bound a refusal's wire bytes and retry an unset secret (7edfd14)
- mask a whole secret however short it is (81c7681)


## 0.9.0 (2026-12-11)

### Bug fixes

- cap the bytes read off the wire, not only the inflated ones (981cb0f)


## 0.8.0 (2026-12-11)

### Bug fixes

- let a request header replace a provider header in any case (93fd582)


## 0.7.0 (2026-12-11)

### Features

- add a Nautobot inventory provider (c5f0812)

### Bug fixes

- refuse a compressed answer cut off before its end (32c7320)
- close three gaps in the shared reader's byte cap (3e949c9)
- inflate bodies under the cap, refuse redirects (543f1a1)
- sort by created,id, refuse unknown filter keys, read namespaces (598caa0)
