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

- add a rack family (b38d3af)
- read CI relationships as edges, opt-in (45888f8)
- link a network adapter to its CI by the CI's class (cdb632c)

### Bug fixes

- share one deadline across an attempt's auth fallbacks (cdcb9d2)
- bound each attempt in time and keep no blank token (b84eeee)
- cap markers before the first request, and drop them without a clock (04537fa)
- keep relationship changes made during a read ahead of the marker (600092a)
- name relationship edges from the type's stored name, accents folded (31efaf0)
- catch every changed relationship and move the marker past it (cd2d43a)
- refuse a legacy SSH mapping and correct ServiceNow paging docs (3a0e5fc)


## 0.10.0 (2026-12-12)

### Features

- add a ServiceNow CMDB inventory provider (70e09bf)

### Bug fixes

- widen ACL-hidden windows and tighten config checks (a36d9f2)
- bound a refusal's wire bytes and retry an unset secret (7edfd14)
- keep Basic passwords and guard ACL offset steps (b68a1ad)
- mask a whole secret however short it is (81c7681)
- refuse javascript: values and reads without a total (2594b6e)
