## [0.13.1](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.13.0...v0.13.1) (2026-12-23)

### Bug Fixes

* **inventory:** give up on a Retry-After too long for a float ([55442e6](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/55442e66c3c3d79657ec067b8ab8a9253d9f4144))
* **inventory:** survive an unreadable Retry-After date ([5a9f31f](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/5a9f31fb4a882fc3d5ae8992bb1743a3a412f2cb))
* **inventory:** wait as Retry-After asks before retrying a busy source ([c7c80c4](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c7c80c4d485bc707ff89d55398ce7a1c6ec8484b))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.13.0 |  |
| `hegemony-inventory-netbox` | 0.13.1 | yes |
| `hegemony-inventory-git` | 0.13.0 |  |
| `hegemony-inventory-nautobot` | 0.13.1 | yes |
| `hegemony-inventory-glpi` | 0.13.1 | yes |
| `hegemony-inventory-jira` | 0.13.1 | yes |
| `hegemony-inventory-servicenow` | 0.13.1 | yes |
| `hegemony-inventory-infrahub` | 0.13.1 | yes |

## [0.13.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.12.1...v0.13.0) (2026-12-18)

### Features

* **sdk,git:** add a gnmi access scope for a device's gNMI port ([bec7a97](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/bec7a97b5ade64dda1aa0c4080a90d7200642e3b))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.13.0 | yes |
| `hegemony-inventory-netbox` | 0.13.0 | yes, for the new SDK version |
| `hegemony-inventory-git` | 0.13.0 | yes |
| `hegemony-inventory-nautobot` | 0.13.0 | yes, for the new SDK version |
| `hegemony-inventory-glpi` | 0.13.0 | yes, for the new SDK version |
| `hegemony-inventory-jira` | 0.13.0 | yes, for the new SDK version |
| `hegemony-inventory-servicenow` | 0.13.0 | yes, for the new SDK version |
| `hegemony-inventory-infrahub` | 0.13.0 | yes, for the new SDK version |

## [0.12.1](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.12.0...v0.12.1) (2026-12-16)

### Bug Fixes

* **netbox,nautobot:** write acronyms in object-type names as people do ([844cfe6](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/844cfe61f48269acbb4f42d0758349895c62e426))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.12.0 |  |
| `hegemony-inventory-netbox` | 0.12.1 | yes |
| `hegemony-inventory-git` | 0.12.0 |  |
| `hegemony-inventory-nautobot` | 0.12.1 | yes |
| `hegemony-inventory-glpi` | 0.12.0 |  |
| `hegemony-inventory-jira` | 0.12.0 |  |
| `hegemony-inventory-servicenow` | 0.12.0 |  |
| `hegemony-inventory-infrahub` | 0.12.0 |  |

## [0.12.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.11.1...v0.12.0) (2026-12-16)

### Features

* **sdk,git:** add a winrm access scope for Windows devices ([092c7e0](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/092c7e0a969628e914293cd330af051e68303e55))

### Bug Fixes

* **git:** keep an empty winrm block so the platform can refuse it ([020e408](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/020e4082010b41acb7057280b8f4a21e0ba2009d))
* **sdk:** drop ca_cert_ref from the winrm scope ([f658fe8](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f658fe81c4f96164b9c705e25cd1a6d5e3f1f207))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.12.0 | yes |
| `hegemony-inventory-netbox` | 0.12.0 | yes, for the new SDK version |
| `hegemony-inventory-git` | 0.12.0 | yes |
| `hegemony-inventory-nautobot` | 0.12.0 | yes, for the new SDK version |
| `hegemony-inventory-glpi` | 0.12.0 | yes, for the new SDK version |
| `hegemony-inventory-jira` | 0.12.0 | yes, for the new SDK version |
| `hegemony-inventory-servicenow` | 0.12.0 | yes, for the new SDK version |
| `hegemony-inventory-infrahub` | 0.12.0 | yes, for the new SDK version |

## [0.11.1](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.11.0...v0.11.1) (2026-12-14)

### Bug Fixes

* **git:** label the generic objects guide AGPL-3.0-or-later ([0cf83c6](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/0cf83c62bf770cf265a538f725e7e2184e29fafa))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.11.0 |  |
| `hegemony-inventory-git` | 0.11.1 | yes |
| `hegemony-inventory-nautobot` | 0.11.0 |  |
| `hegemony-inventory-glpi` | 0.11.0 |  |
| `hegemony-inventory-jira` | 0.11.0 |  |
| `hegemony-inventory-servicenow` | 0.11.0 |  |
| `hegemony-inventory-infrahub` | 0.11.0 |  |

## [0.11.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.10.0...v0.11.0) (2026-12-13)

### Features

* **glpi:** delta reads, entity scoping, phones, printers and racks ([d453a03](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d453a03017757771e15e4a4f227feee326bb720f))
* **infrahub:** add an Infrahub inventory provider ([37f1134](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/37f113475253ef5717a41898fccd35e9d3aac26b))
* **jira:** read only what changed since the last sync ([83c3860](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/83c3860980f43a5b1f562f85deb52c06ccfb72aa))
* **nautobot:** link IP addresses to the interfaces they are assigned to ([114c20b](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/114c20bcd0df9baca3f1dca4197b4a57ba1e9006))
* **nautobot:** offer each custom field as an attribute of its own ([e965997](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/e965997ccde058d99ce822a92ab03e716e441516))
* **nautobot:** offer the models of installed Nautobot apps as families ([19d79b1](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/19d79b1f6d9c351baa4fe0006abb930148b41fe8))
* **nautobot:** scope a provider to one Nautobot tenant ([6a30617](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/6a306174647e73437f244eb10c5f12e8e0884fda))
* **servicenow:** add a rack family ([b38d3af](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b38d3af460e96a856b0eb558f63c132265419c7e))
* **servicenow:** link a network adapter to its CI by the CI's class ([cdb632c](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/cdb632c1d2c26e9d68a97301363ec4286788c3c3))
* **servicenow:** read CI relationships as edges, opt-in ([45888f8](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/45888f823bf56198bc2aa8853a53035a27ff713e))

### Bug Fixes

* **glpi:** drop a stored legacy SSH mapping with a warning instead of refusing it ([5f5f211](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/5f5f2112a077127edf7d1094797e3c6a26fd5930))
* **glpi:** hold a page of ids, not the family, on a full read ([3de414e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3de414ebc9ecdc882208e809c2a51a198b9e9fe3))
* **glpi:** page by Content-Range, and read without markers if the clock fails ([0ce42de](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/0ce42dea166ace111b83f3bd6b8c66dd7b169b6e))
* **glpi:** refuse a legacy SSH mapping and correct ServiceNow paging docs ([3a0e5fc](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3a0e5fce75766b733b696af0d11d87d73e85c9e7))
* **glpi:** refuse a page that cannot move on at offset 0 too ([b480033](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b48003308da16d113fad85c00d7ff9aa34bb81ce))
* **http:** bound each attempt in time and keep no blank token ([b84eeee](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b84eeee097fb8a3a9a0d34c4bc3d25320e90ba46))
* **http:** share one deadline across an attempt's auth fallbacks ([cdcb9d2](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/cdcb9d2b4d6c6a8a3f661dcc686941610faf8bdd))
* **infrahub:** address review of keys, scope and paging ([93c3730](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/93c3730f6945400ba56c007486f85e26d9da0769))
* **infrahub:** give unusual attribute names a reversible key ([b764d58](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b764d58bcb6be8c0ec70356ea008cc865df8cdfe))
* **infrahub:** hold ids for one page, not the whole read ([d44ed86](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d44ed868abd93d6cab191796b1221adb2af1266e))
* **infrahub:** keep colliding field names and hold stored mappings to includes ([cf73cae](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/cf73caea41e5164ec406d3ca964533f1cc14a103))
* **infrahub:** keep hashed attribute keys apart ([f4dd092](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f4dd092d878392a5f6033b8c92d96bc78ce8287a))
* **jira:** cap a paged read's markers at the moment the read began ([dec3561](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/dec35612427e6a30e9d84fc13779f3b7934c5778))
* **jira:** point an edge to a child type's object into the child's family ([7e13ef4](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/7e13ef44c7e5d75a9f8a6377d0baef9cc5a56a02))
* **nautobot:** harden app schema reading and tenant-scoped get_object ([3ad0732](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3ad0732eaedafd0eef3d0331c56432af8fa00300))
* **nautobot:** warn when a filter key names an app family not served ([5d11c57](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/5d11c572ff00662165214aa8c2abbca0c97d762b))
* **servicenow:** cap markers before the first request, and drop them without a clock ([04537fa](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/04537fab0980f2ebdb3bcc01b81d26d5deede125))
* **servicenow:** catch every changed relationship and move the marker past it ([cd2d43a](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/cd2d43a6e238d2c5d4c30bc717c3f5205ef6d791))
* **servicenow:** keep relationship changes made during a read ahead of the marker ([600092a](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/600092a66acaa25bd73af12c9dc6566192defad8))
* **servicenow:** name relationship edges from the type's stored name, accents folded ([31efaf0](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/31efaf01d1057bed84dad25fe2068d52c041f877))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.11.0 | yes |
| `hegemony-inventory-git` | 0.6.3 |  |
| `hegemony-inventory-nautobot` | 0.11.0 | yes |
| `hegemony-inventory-glpi` | 0.11.0 | yes |
| `hegemony-inventory-jira` | 0.11.0 | yes |
| `hegemony-inventory-servicenow` | 0.11.0 | yes |
| `hegemony-inventory-infrahub` | 0.11.0 | yes |

## [0.10.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.9.0...v0.10.0) (2026-12-12)

### Features

* **servicenow:** add a ServiceNow CMDB inventory provider ([70e09bf](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/70e09bfac9f3bda37543be858de7438be70fa145))

### Bug Fixes

* **http:** bound a refusal's wire bytes and retry an unset secret ([7edfd14](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/7edfd141a4e3a29788830c0de90217423e0079ad))
* **http:** mask a whole secret however short it is ([81c7681](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/81c7681d298ddb31b2380cc05f431b21563a431e))
* **servicenow:** keep Basic passwords and guard ACL offset steps ([b68a1ad](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b68a1ad45bc8cf19c45925df4ddabe711cccfcbf))
* **servicenow:** refuse javascript: values and reads without a total ([2594b6e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/2594b6e494db78c47938521283761ae1b634cd6d))
* **servicenow:** widen ACL-hidden windows and tighten config checks ([a36d9f2](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/a36d9f2d1e869fc94c6c6dd076e728df2da7a073))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.10.0 | yes |
| `hegemony-inventory-git` | 0.6.3 |  |
| `hegemony-inventory-nautobot` | 0.10.0 | yes |
| `hegemony-inventory-glpi` | 0.10.0 | yes |
| `hegemony-inventory-jira` | 0.10.0 | yes |
| `hegemony-inventory-servicenow` | 0.10.0 | yes |

## [0.9.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.8.0...v0.9.0) (2026-12-11)

### Features

* **jira:** add a Jira Assets inventory provider ([ffecde5](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/ffecde5a947afe56d833b03b6b439e70d2ca7e67))

### Bug Fixes

* **http:** cap the bytes read off the wire, not only the inflated ones ([981cb0f](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/981cb0f540cd0773a067b860b882aa4f13c31362))
* **jira:** address review findings on paging, names and the seeder ([8503181](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/850318137038a14261c5fc929059cda26c62d56a))
* **jira:** fail discovery when a filter names a family it did not find ([aa82c22](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/aa82c228e157f807c7ab4973498cb03a3d4824fb))
* **jira:** keep collision retry keys within the length limit ([e0c63d0](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/e0c63d0fbd8fd6b90ea6825638195336ce550e3a))
* **jira:** make every collision retry try a new key ([0b87816](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/0b878169ba4e2c4ab15a7b49e05602c45e17972f))
* **jira:** page by object id so a deletion cannot skip an object ([42bbed3](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/42bbed3511be2d185363683e7fbfdb941829991f))
* **jira:** refuse ambiguous site names and warn on type key clashes ([742eb35](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/742eb35a99f388a74000e07f106f51be584632b2))
* **jira:** warn when a binding names an attribute that reads another key ([f7b6e99](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f7b6e992cbf64a09055f4453b9cb7db2f765344c))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.9.0 | yes |
| `hegemony-inventory-git` | 0.6.3 |  |
| `hegemony-inventory-nautobot` | 0.9.0 | yes |
| `hegemony-inventory-glpi` | 0.9.0 | yes |
| `hegemony-inventory-jira` | 0.9.0 | yes |

## [0.8.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.7.0...v0.8.0) (2026-12-11)

### Features

* **glpi:** add a GLPI inventory provider ([bbedc8e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/bbedc8e2f66501fca3113d389b45bd4c7adc2b85))

### Bug Fixes

* **glpi,nautobot,netbox:** let a request header replace a provider header in any case ([93fd582](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/93fd582cd09ddb8213bb1f499e08fb8c92dd1397))
* **glpi:** keep a configured id rule when reading one object ([d75ebda](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d75ebda855879827d973b596c7a929196c7015fd))
* **glpi:** refuse a filter on is_deleted ([7b896f4](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/7b896f4ebb9deecb546513e4a27bc05ffb64bfc7))
* **glpi:** refuse unreadable ids and totals, and classify token login switched off ([5cb7aee](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/5cb7aee867531baf429ec615cd072cbcc5775aa5))
* **glpi:** treat an id above the unsigned 32-bit maximum as not found ([9643ed3](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/9643ed3f7e1ffb886941034e667e0da80cb72c08))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.8.0 | yes |
| `hegemony-inventory-git` | 0.6.3 |  |
| `hegemony-inventory-nautobot` | 0.8.0 | yes |
| `hegemony-inventory-glpi` | 0.8.0 | yes |

## [0.7.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.6.3...v0.7.0) (2026-12-11)

### Features

* **nautobot:** add a Nautobot inventory provider ([c5f0812](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c5f0812a98c470336d186b6c7512273223303315))

### Bug Fixes

* **nautobot,netbox:** close three gaps in the shared reader's byte cap ([3e949c9](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3e949c936e12bfc4d85cb08d20da2366c77ccd04)), closes [#58](https://github.com/hegemony-sh/hegemony-inventory-plugins/issues/58)
* **nautobot,netbox:** refuse a compressed answer cut off before its end ([32c7320](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/32c7320a29c6a44718b2510147ae98d0e2e9bb1c))
* **nautobot:** inflate bodies under the cap, refuse redirects ([543f1a1](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/543f1a1d32005a0708005c4d27a8ca293fb7adce))
* **nautobot:** sort by created,id, refuse unknown filter keys, read namespaces ([598caa0](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/598caa07723732b069a8deaa81916a646a0d4a0a))
* **netbox:** read NetBox through the shared hardened HTTP reader ([f179e76](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f179e76f0a20b0177f88181f59c7e3cd12ba3ec9))


### Package versions at this tag

| Package | Version | Published by this release |
| --- | --- | --- |
| `hegemony-inventory-sdk` | 0.6.3 |  |
| `hegemony-inventory-netbox` | 0.7.0 | yes |
| `hegemony-inventory-git` | 0.6.3 |  |
| `hegemony-inventory-nautobot` | 0.7.0 | yes |

## [0.6.3](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.6.2...v0.6.3) (2026-12-03)

### Bug Fixes

* **git-inventory:** report bad YAML and non-text fields as load errors ([494e794](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/494e794d397a9263f4e1a3d7a36902f2c4450d06))
* **netbox:** keep malformed links and early markers from failing a read ([187f09e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/187f09e70f299d3f15d57b7438a2076de0880a06))
* **netbox:** leave the host out of the off-origin next-link error ([2b16898](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/2b16898ef584571591351a57e68d83c3d6c8ab89))
* **netbox:** report a deeply nested reply as invalid JSON ([b8224fc](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/b8224fc98fe5daad0e5bae8dce8414d2b0c491c5))
* **netbox:** start a grace window that reaches before year 1 at year 1 ([c632cfb](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c632cfbc35d610aa4dcf51a2b098aab9c51e2e2f))

## [0.6.2](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.6.1...v0.6.2) (2026-12-03)

### Bug Fixes

* **netbox:** check a next link's origin on the URL that is sent ([1396448](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/139644813f20d82cbb97c404ad4030e0f2f013c6))

## [0.6.1](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.6.0...v0.6.1) (2026-11-29)

### Bug Fixes

* match release files against SHA256SUMS exactly ([d40554e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d40554e051f1c5c78006db623f783be8c74cd14c))

## [0.6.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.5.0...v0.6.0) (2026-11-10)

### Features

* **access:** let a device or jump host allow legacy SSH ([0163353](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/01633539e95db00fac4dfb4f33472e9347423f3b))
* **netbox:** read the legacy SSH flag from a boolean custom field ([96599f4](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/96599f46bb89832f2a8b4cbcb6c330d46cfd63f8))

## [0.5.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.4.3...v0.5.0) (2026-11-06)

### Features

* **git:** ingest declarative generic inventory objects ([e1d5fad](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/e1d5fad92fa29f6ccc4ecdb9ced8d47879613f8d))

## [0.4.3](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.4.2...v0.4.3) (2026-11-06)

### Bug Fixes

* **netbox:** refuse NaN and Infinity as filter bounds ([988beda](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/988bedad37f544da5e7b43bdb6d624de77923a26))

## [0.4.2](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.4.1...v0.4.2) (2026-10-25)

### Bug Fixes

* **deps:** upgrade virtualenv to 21.14.13 for GHSA-cx6f-vjhg-g3cc ([d170da5](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d170da5961a701b0b915a5be2ab95ec647238a5f))
* **packaging:** ship the AGPL-3.0 text in every wheel ([113a8b9](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/113a8b927b3384f4b5191432828a06e346b4feb3))
* **release:** stop release comments from failing a published release ([2f133f3](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/2f133f35d39157689507936c1d255d9ada6c604d))

## [0.4.1](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.4.0...v0.4.1) (2026-09-25)

### Bug Fixes

* **netbox:** mask the token before cutting a refusal reason, and bound its read ([bd25df2](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/bd25df24a34f58cc7508c3074fe361638227700b))
* **netbox:** name an object by display when its name field holds content ([84c6f1c](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/84c6f1c46aef0c533d45629c524c30ac5fe2d7c1))
* **netbox:** never offer or read credential-store plugins ([2430730](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/24307304aa3131a3ea81179618e9ab526bcf02a6))
* **netbox:** say why NetBox refused the token ([88d9e81](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/88d9e81611b004cc7744c49b1d04b7e6431fdbb6))

### Performance Improvements

* **netbox:** look the API token up once per provider, not per request ([8a1239b](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/8a1239bb207b6b62a1fb6bf06462624ffb80d82c))

## [0.4.0](https://github.com/hegemony-sh/hegemony-inventory-plugins/compare/v0.3.0...v0.4.0) (2026-09-23)

### ⚠ BREAKING CHANGES

* **netbox:** a NetBox provider upgraded from an earlier release must be
discovered once before it syncs devices or sites.

The separate device and site reads are gone. `query_devices` and `list_sites`
were one of two reads of the same NetBox -- devices with their site nested
inside them keyed by slug, and the site listing keyed by numeric id -- and
keeping them as a fallback kept the disagreement that made one NetBox site into
two platform rows. They are abstract on the SDK base so they cannot be deleted;
they refuse instead, with one error naming the fix.

Failing is the point. Declining to serve devices at all would let a sync succeed
while refreshing nothing, and the first anyone would know is a run targeting a
device whose address changed weeks earlier. One loud failure that says "run
Discover" is the kinder one.

**Every provider setting still means what it meant.** That is most of this
change. The bindings were frozen constants, so removing the old path would have
silently stopped honouring six per-provider options -- including the `field_map`
paths that say which custom field holds an SSH credential reference. An operator
who had remapped one would have got devices whose credentials pointed at a field
nobody populates, with nothing to say so. Bindings are now composed from the
provider's own config in `discover()`: `status_map`, `tag_key_prefix`,
`default_access_config`, the four credential paths, and `site_tree_source`, which
picks which real family is bound beside sites rather than which nodes to invent.
`device_query` folds into the device family's scope, or a provider scoped to
three hundred devices would quietly widen to fifty thousand.

What cannot travel is reported rather than dropped. A `field_map` entry that
reaches into NetBox's raw payload in a way a stored attribute cannot express --
`vendor` is two levels down, a site is reached by an edge -- becomes a discovery
warning naming the key.

Also fixes a regression this branch introduced. A binding's `tags` is one path to
one key, and NetBox tags are a list, so projecting a device kept only `role` and
a curated NetBox tag silently stopped being selectable. `ProjectionBinding` gains
`tag_list` and `tag_prefix`, and `default_access_config` so a provider-wide
setting has somewhere to live.

One behaviour genuinely moves: a device's asset tag, rack, position, tenant and
location were copied onto the device row's `descriptive` and are attributes of
the `device` object now, where they are searchable like any other family's.

597 passed. The tests of the retired path are gone; the ones that used it only as
a vehicle -- auth headers, the retry ladder, off-origin pagination, error mapping
-- are rewritten against a family that still reads, because those guarantees did
not go anywhere.


### Features

* **netbox:** add schema-aware inventory scopes ([1ea534d](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/1ea534d41fbaa25c2aea3fb7373d3871fbc5974c))
* **netbox:** answer what changed since a marker, not only what is there ([71b954b](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/71b954b5f9f51f8dbc4dbc1fcaeee370ffc76b9d))
* **netbox:** bound how much a response may return, not only how long ([6472fe5](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/6472fe5cef12ba29f565ab432411ed3ca28f4d4e))
* **netbox:** derive the object-type catalogue from a NetBox OpenAPI schema ([c36b84d](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c36b84d4fb35d7415455b04c6149f98cf4909ca1))
* **netbox:** generate the shipped catalogue instead of writing it by hand ([2b95d85](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/2b95d85777f4128ee4da040027a861535550d0ca))
* **netbox:** let the connection test ask an instance what it serves ([c21a7ce](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c21a7cea85466c3946d59f8b491b255a49454a06))
* **netbox:** read any NetBox object family, and choose which in the config ([f97fa4a](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f97fa4a1fdec9e46af3fe3a3b5d8e1cabf603b99))
* **netbox:** read devices and sites only as object families ([ed642bf](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/ed642bf5d3d7b72b352390397871656df649a53e))
* **netbox:** report the NetBox release and plugins from the connection test ([92bb606](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/92bb606b6e6d888be698463caac64e58f8b5ccf7))
* **netbox:** serve devices and sites as families, and bind them for projection ([1ce3cea](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/1ce3cea8f27d08df7274d8c04de01cdbe9a52f7b))
* **sdk:** carry device facts as generic attributes ([4ae051c](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/4ae051c1c4cabd0601d96503538717ac78b454ea))
* **sdk:** let a provider describe the instance it is configured against ([a2c5ee8](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/a2c5ee8da0232ee1bec9eb4db3bb5ef0c868b4f6))
* **sdk:** let a provider name the conversion a projected column needs ([d0b365b](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d0b365beea53fab64609c4d697d6a1465c137627))
* **sdk:** let an object type name the family it belongs to ([e72933c](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/e72933c2002b2f991e85d20696cd3fe3f8165374))
* **sdk:** let the platform hand a provider the family it discovered ([d21defa](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d21defac7fd5eb4abae6b9aa5ad733aaa73eb9e6))

### Bug Fixes

* **ci:** skip attestation while the repository is private ([#9](https://github.com/hegemony-sh/hegemony-inventory-plugins/issues/9)) ([30e751d](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/30e751d56aa9684cee9986508a2a2963c2e2c4bb))
* **git:** keep rejected input out of validation errors ([9cf7ebf](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/9cf7ebfce43f7b0d9933bfa7172817b508fc131b))
* **netbox:** conjoin scope filters by NetBox lookup family ([4d1e451](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/4d1e45156451bb73582e0028a8e85ce0490e62e6))
* **netbox:** drop the config's own object-type setting, leaving one control ([2af47e7](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/2af47e7cd694db370d5c9b7bd013b999205e4b59))
* **netbox:** enforce scoped and complete inventory reads ([ebeb6e2](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/ebeb6e2f6f8d03b21d52b2590abb64726ac84ac1))
* **netbox:** harden NetBox projection and sync ([0f2e9c6](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/0f2e9c6ccfd0c1f4c208f1f2d66b64f891e904fc))
* **netbox:** key sites consistently, finish the IPAM contract, and read more of NetBox ([#10](https://github.com/hegemony-sh/hegemony-inventory-plugins/issues/10)) ([d6e003e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/d6e003ea6e08f8c04c498a6d6e085a4a80bfd59f))
* **netbox:** let a pre-4.2 circuit termination reach its provider network ([383c91e](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/383c91eef1a31266a13fefc7f3dff35bc4003815))
* **netbox:** make derived edges resolve, and keep both spellings searchable ([1f123ab](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/1f123ab9ebf92e54ad7360cd5c0587c309847d42))
* **netbox:** map the relations NetBox made generic, and scope single reads ([e3254af](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/e3254afb93ef3868f17c2ee359e0c32b36c55ffc))
* **netbox:** offer every family, so the platform's selection is the choice ([cc984d3](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/cc984d3206abd092267a75ab11b144dbfe9d82dc))
* **netbox:** overlay remapped credential refs onto the defaults ([3836e67](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3836e67f1042e788f416fb9ece6033c052c4adde))
* **netbox:** page NetBox listings ordered by id ([5a1e52b](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/5a1e52b96d27c551e51e8b9b2106e74dc22b2866))
* **netbox:** preserve complete projected inventory ([0d0bb60](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/0d0bb60864ce3d519f34001054969db72f02eeb5))
* **netbox:** read every custom field, and let discovery complete a shipped mapping ([3ad0a49](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/3ad0a4965c4922022c3a414330076d6215c45848))
* **netbox:** reject malformed legacy scope containers ([7fa2199](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/7fa2199e9b7a22fbc2f779aa321ae4ed1e22beaa))
* **netbox:** request JSON when validating shared schema access ([8584192](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/858419285b784446e92227af93d27d658f1b3abb))
* **netbox:** say that discovery has not run when a rule cannot be validated ([c9a3399](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c9a33993d53fd3002bb5ff13d8146fa23bbdd1fe))
* **netbox:** start delta reads a grace window behind the marker ([f687e05](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/f687e05cce9900230505ec10b66ed8b05aa3d511))
* **netbox:** stop naming spellings a current NetBox does not serve ([c7a50e6](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/c7a50e625d76e78f3452cda4309c1ebf4231ca58))
* **netbox:** unify inventory filters and share schema discovery ([27c313c](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/27c313c91c7fbbdf3442cf9fedb817d8ccef0602))
* **netbox:** use NetBox's own content-type label for VM interfaces ([a385f02](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/a385f02c140aa1fa3dca671f5882edfc30089ffe))
* **netbox:** validate projections and normalize scope errors ([9b5f13f](https://github.com/hegemony-sh/hegemony-inventory-plugins/commit/9b5f13f7b4d1fdf3a76614ba42495ec66dc4bcd2))

# Changelog

Generated by semantic-release on every release; do not edit by hand.
