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

- add an Infrahub inventory provider (37f1134)

### Bug fixes

- share one deadline across an attempt's auth fallbacks (cdcb9d2)
- bound each attempt in time and keep no blank token (b84eeee)
- give unusual attribute names a reversible key (b764d58)
- keep hashed attribute keys apart (f4dd092)
- address review of keys, scope and paging (93c3730)
- hold ids for one page, not the whole read (d44ed86)
- keep colliding field names and hold stored mappings to includes (cf73cae)
