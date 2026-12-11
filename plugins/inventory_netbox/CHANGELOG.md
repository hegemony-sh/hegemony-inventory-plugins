# Changelog

## 0.9.0 (2026-12-11)

### Bug fixes

- cap the bytes read off the wire, not only the inflated ones (981cb0f)


## 0.8.0 (2026-12-11)

### Bug fixes

- let a request header replace a provider header in any case (93fd582)


## 0.7.0 (2026-12-11)

### Bug fixes

- refuse a compressed answer cut off before its end (32c7320)
- close three gaps in the shared reader's byte cap (3e949c9)
- read NetBox through the shared hardened HTTP reader (f179e76)
