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

- read only what changed since the last sync (83c3860)

### Bug fixes

- share one deadline across an attempt's auth fallbacks (cdcb9d2)
- bound each attempt in time and keep no blank token (b84eeee)
- cap a paged read's markers at the moment the read began (dec3561)
- point an edge to a child type's object into the child's family (7e13ef4)


## 0.10.0 (2026-12-12)

### Bug fixes

- bound a refusal's wire bytes and retry an unset secret (7edfd14)
- mask a whole secret however short it is (81c7681)


## 0.9.0 (2026-12-11)

### Features

- add a Jira Assets inventory provider (ffecde5)

### Bug fixes

- page by object id so a deletion cannot skip an object (42bbed3)
- keep collision retry keys within the length limit (e0c63d0)
- make every collision retry try a new key (0b87816)
- fail discovery when a filter names a family it did not find (aa82c22)
- address review findings on paging, names and the seeder (8503181)
- cap the bytes read off the wire, not only the inflated ones (981cb0f)
- refuse ambiguous site names and warn on type key clashes (742eb35)
- warn when a binding names an attribute that reads another key (f7b6e99)
