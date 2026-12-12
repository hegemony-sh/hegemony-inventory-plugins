# Changelog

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
