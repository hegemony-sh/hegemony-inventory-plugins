# Changelog

## 0.13.1 (2026-12-23)

### Bug fixes

- give up on a Retry-After too long for a float (55442e6)
- survive an unreadable Retry-After date (5a9f31f)
- wait as Retry-After asks before retrying a busy source (c7c80c4)


## 0.13.0 (2026-12-18)

### Dependencies

- hegemony-inventory-sdk 0.13.0


## 0.12.0 (2026-12-16)

### Dependencies

- hegemony-inventory-sdk 0.12.0


## 0.11.0 (2026-12-13)

### Features

- delta reads, entity scoping, phones, printers and racks (d453a03)

### Bug fixes

- share one deadline across an attempt's auth fallbacks (cdcb9d2)
- bound each attempt in time and keep no blank token (b84eeee)
- hold a page of ids, not the family, on a full read (3de414e)
- refuse a page that cannot move on at offset 0 too (b480033)
- page by Content-Range, and read without markers if the clock fails (0ce42de)
- drop a stored legacy SSH mapping with a warning instead of refusing it (5f5f211)
- refuse a legacy SSH mapping and correct ServiceNow paging docs (3a0e5fc)


## 0.10.0 (2026-12-12)

### Bug fixes

- bound a refusal's wire bytes and retry an unset secret (7edfd14)
- mask a whole secret however short it is (81c7681)


## 0.9.0 (2026-12-11)

### Bug fixes

- cap the bytes read off the wire, not only the inflated ones (981cb0f)


## 0.8.0 (2026-12-11)

### Features

- add a GLPI inventory provider (bbedc8e)

### Bug fixes

- treat an id above the unsigned 32-bit maximum as not found (9643ed3)
- refuse unreadable ids and totals, and classify token login switched off (5cb7aee)
- let a request header replace a provider header in any case (93fd582)
- refuse a filter on is_deleted (7b896f4)
- keep a configured id rule when reading one object (d75ebda)
