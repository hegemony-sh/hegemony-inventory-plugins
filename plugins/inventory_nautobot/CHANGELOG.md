# Changelog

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
