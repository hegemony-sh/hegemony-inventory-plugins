<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Hegemony Inventory Plugins

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue.svg)](LICENSE)
[![CI](https://github.com/hegemony-sh/hegemony-inventory-plugins/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/hegemony-sh/hegemony-inventory-plugins/actions/workflows/ci.yml)
[![REUSE status](https://api.reuse.software/badge/github.com/hegemony-sh/hegemony-inventory-plugins)](https://api.reuse.software/info/github.com/hegemony-sh/hegemony-inventory-plugins)
[![Latest release](https://img.shields.io/github/v/release/hegemony-sh/hegemony-inventory-plugins?label=Release)](https://github.com/hegemony-sh/hegemony-inventory-plugins/releases)
[![PyPI](https://img.shields.io/pypi/v/hegemony-inventory-sdk?label=PyPI)](https://pypi.org/project/hegemony-inventory-sdk/)
[![FOSSA license scan](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins.svg?type=shield&issueType=license)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins?ref=badge_shield&issueType=license)
[![FOSSA security scan](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins.svg?type=shield&issueType=security)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins?ref=badge_shield&issueType=security)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/hegemony-sh/hegemony-inventory-plugins/badge)](https://scorecard.dev/viewer/?uri=github.com/hegemony-sh/hegemony-inventory-plugins)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/16378/badge)](https://www.bestpractices.dev/projects/16378)

Inventory SDK and provider plugin wheels for
[Hegemony](https://github.com/hegemony-sh/hegemony), the self-hosted,
[Temporal](https://temporal.io/)-based orchestration platform for long-running
infrastructure changes.

An inventory provider connects Hegemony to an external source of truth and
brings its devices and sites into the inventory, next to what you create by hand
(the built-in `local` source). Providers are optional plugins, so the provider
types an instance offers depend on which wheels are installed. This repository
holds the SDK that providers are written against and the providers Hegemony
ships as opt-in wheels:

| Package | Directory | What it is |
| --- | --- | --- |
| [`hegemony-inventory-sdk`](https://pypi.org/project/hegemony-inventory-sdk/) | [`packages/inventory_sdk`](packages/inventory_sdk) | The public, dependency-light SDK (pydantic only): the provider base class, value objects, error envelopes, the object-type declaration API and the registration protocol. Hegemony's images include it. |
| [`hegemony-inventory-netbox`](https://pypi.org/project/hegemony-inventory-netbox/) | [`plugins/inventory_netbox`](plugins/inventory_netbox) | Reads devices, sites and other object families from a NetBox instance over its REST API. |
| [`hegemony-inventory-git`](https://pypi.org/project/hegemony-inventory-git/) | [`plugins/inventory_git`](plugins/inventory_git) | Reads devices and sites from YAML files in a Git repository you already manage. |
| [`hegemony-inventory-nautobot`](https://pypi.org/project/hegemony-inventory-nautobot/) | [`plugins/inventory_nautobot`](plugins/inventory_nautobot) | Reads devices, locations and other object families from a Nautobot instance over its REST API. |
| [`hegemony-inventory-glpi`](https://pypi.org/project/hegemony-inventory-glpi/) | [`plugins/inventory_glpi`](plugins/inventory_glpi) | Reads network devices, locations and other object families from a GLPI instance over its REST API. |
| [`hegemony-inventory-jira`](https://pypi.org/project/hegemony-inventory-jira/) | [`plugins/inventory_jira`](plugins/inventory_jira) | Reads the object types of Jira Assets schemas as object families, with devices and sites from the types you name, and delta reads. |
| [`hegemony-inventory-servicenow`](https://pypi.org/project/hegemony-inventory-servicenow/) | [`plugins/inventory_servicenow`](plugins/inventory_servicenow) | Reads network gear, servers, locations and other CMDB tables over the ServiceNow Table API, with delta reads. |
| [`hegemony-inventory-infrahub`](https://pypi.org/project/hegemony-inventory-infrahub/) | [`plugins/inventory_infrahub`](plugins/inventory_infrahub) | Reads every node kind of an Infrahub branch as an object family over GraphQL, with devices and sites from the kinds you bind, and delta reads. |

Each release is one semver tag, `vX.Y.Z`, started by a maintainer. It bumps and
publishes only the packages with a releasable change since the last release, and
every provider when the SDK changes, so a package's versions can skip numbers.
Each provider depends on the exact SDK version it was built with.

The tag and a package's version are two different things. The tag names a
snapshot of the whole repository, the one the platform pins. A package's version
is the tag of the release that last published it, so `hegemony-inventory-git`
0.6.3 is in Release v0.6.3 even when a later tag left it unchanged. From the
first release that bumps only the changed packages, each Release's notes end
with a table of every package and its version at that tag, marking the ones that
Release published; for an older tag, read the versions from its `pyproject.toml`
files. The packages are `0.x`: while the major version is 0, a breaking change releases a
new minor version (see [Contributing](CONTRIBUTING.md#releasing)).

## How this repository relates to Hegemony

- **The platform is a separate repository.**
  [`hegemony-sh/hegemony`](https://github.com/hegemony-sh/hegemony) is the
  application: API, worker, scheduler and UI. It does not contain the SDK or the
  providers; this repository is their source of truth.
- **Hegemony images carry the SDK only.** Provider wheels are installed on top,
  into each API container that should serve that provider type (see
  [Install From A Release](#install-from-a-release)).
- **The platform pins a release of this repository.** Its
  `.github/plugin-pins.json` records the release tag it is built and tested
  against and the commit that tag resolves to. The tag's version is the highest
  package version at that tag: every release publishes at least one package at
  the tag's version, while a package the release left out, the SDK included,
  keeps its older one.
- **The platform builds from a sibling checkout during development.** See
  [Local checkout layout](#local-checkout-layout).

## Documentation

- The documentation site, [hegemony.sh](https://hegemony.sh), covers the
  platform.
- [Inventory Providers](https://github.com/hegemony-sh/hegemony/blob/main/docs/guides/inventory-providers.md)
  in the platform documentation is the operator's guide: adding a provider,
  testing the connection, discovery and syncs.
- [Inventory Plugin Development](https://github.com/hegemony-sh/hegemony/blob/main/docs/development/inventory-plugins.md)
  in the platform documentation describes the sibling layout, the pinned
  revisions and the Docker install model that this README also describes.
- Each package has its own README: [SDK](packages/inventory_sdk/README.md),
  [NetBox](plugins/inventory_netbox/README.md),
  [Nautobot](plugins/inventory_nautobot/README.md),
  [GLPI](plugins/inventory_glpi/README.md),
  [Jira Assets](plugins/inventory_jira/README.md),
  [ServiceNow](plugins/inventory_servicenow/README.md),
  [Infrahub](plugins/inventory_infrahub/README.md) and
  [Git](plugins/inventory_git/README.md).

## Install From A Release

Provider wheels are opt-in. Hegemony images already include the matching
`hegemony-inventory-sdk` in `/opt/venv`, while provider wheels are installed only in
deployments that need them. Install the release that the Hegemony version you run
pins in its `.github/plugin-pins.json` (see [Compatibility](#compatibility)).

The API process discovers provider entry points and runs inventory syncs, so install
providers into each API container that should serve those providers. Restart the API after
installing so the registry reloads entry points. Do not use `--system`; Hegemony runs from
`/opt/venv`.

The packages are on PyPI: `hegemony-inventory-sdk`, `hegemony-inventory-netbox` and
`hegemony-inventory-git`, from release 0.6.0 on; each version of a package is
on PyPI and in the Release of the same tag. The release workflow uploads each new
release with trusted publishing and PEP 740 attestations, which PyPI shows next to each
file. Outside Docker, install a provider with
`uv pip install hegemony-inventory-netbox==X.Y.Z` or
`pip install hegemony-inventory-netbox==X.Y.Z`. In a Hegemony API container, install into
`/opt/venv` with `--no-deps`, so that the image's own `hegemony-inventory-sdk` and other
dependencies stay as the image ships them. The example installs all providers; remove any
package names for providers that deployment should not enable.

```bash
NETBOX_VERSION=X.Y.Z   # each package's own version, not the release tag; see Compatibility
GIT_VERSION=X.Y.Z
API_CONTAINER=<your API container name>

docker exec -u root -it "${API_CONTAINER}" \
  uv pip install --python /opt/venv/bin/python --no-deps \
    "hegemony-inventory-netbox==${NETBOX_VERSION}" \
    "hegemony-inventory-git==${GIT_VERSION}"

docker restart "${API_CONTAINER}"
```

### From the GitHub Release

Every release also carries the same wheels on its
[GitHub Release](https://github.com/hegemony-sh/hegemony-inventory-plugins/releases), next
to the sdists, a `SHA256SUMS` file covering both, and the SLSA provenance bundle
`hegemony-inventory-plugins-X.Y.Z.intoto.jsonl`. Releases before 0.6.0 are only there.
A package's wheel is in the Release of its own version, `v<version>`. Verify
downloaded wheels against that Release's `SHA256SUMS` before installing them:

```bash
NETBOX_VERSION=X.Y.Z   # each package's own version; its wheel is in Release v<version>
GIT_VERSION=X.Y.Z
API_CONTAINER=<your API container name>

docker exec -u root -it "${API_CONTAINER}" bash -lc "
set -euo pipefail
releases=https://github.com/hegemony-sh/hegemony-inventory-plugins/releases/download
tmp=\$(mktemp -d)
cd \"\${tmp}\"
for wheel in \
  hegemony_inventory_netbox-${NETBOX_VERSION}-py3-none-any.whl \
  hegemony_inventory_git-${GIT_VERSION}-py3-none-any.whl
do
  version=\${wheel#*-}
  version=\${version%%-*}
  curl -fsSL -o SHA256SUMS \"\${releases}/v\${version}/SHA256SUMS\"
  curl -fsSLO \"\${releases}/v\${version}/\${wheel}\"
  grep \"  \${wheel}$\" SHA256SUMS | sha256sum -c -
done
uv pip install --python /opt/venv/bin/python --no-deps ./*.whl
rm -rf \"\${tmp}\"
"

docker restart "${API_CONTAINER}"
```

`SHA256SUMS` is published in the same release as the files it lists, so it checks
integrity but not provenance. To check provenance, verify a downloaded wheel or sdist
against its attestation with the GitHub CLI:

```bash
gh attestation verify hegemony_inventory_netbox-X.Y.Z-py3-none-any.whl \
  --repo hegemony-sh/hegemony-inventory-plugins \
  --signer-workflow hegemony-sh/hegemony-github-workflows/.github/workflows/plugin-release.yml
```

To verify offline, add
`--bundle hegemony-inventory-plugins-X.Y.Z.intoto.jsonl --custom-trusted-root trusted_root.jsonl`,
with the bundle from the Release that published the file and a trusted root fetched earlier on a connected machine
with `gh attestation trusted-root > trusted_root.jsonl`. Releases cut while this repository
was private have no attestation, only `SHA256SUMS`.

For development, use the same release install against the dev API container:

```bash
NETBOX_VERSION=X.Y.Z
GIT_VERSION=X.Y.Z
API_CONTAINER=hegemony-dev-api-1
# then run one of the docker exec install blocks above
```

Or build local wheels from this repository and copy them into the running dev API
container (run this from the Hegemony checkout, with this repository beside it as
described in [Local checkout layout](#local-checkout-layout)):

```bash
cd ../hegemony-inventory-plugins
task build

API_CONTAINER=hegemony-dev-api-1
docker exec -u root "${API_CONTAINER}" mkdir -p /tmp/inventory-wheels
docker cp dist/. "${API_CONTAINER}:/tmp/inventory-wheels/"
docker exec -u root -it "${API_CONTAINER}" bash -lc '
uv pip install --python /opt/venv/bin/python --no-deps \
  /tmp/inventory-wheels/hegemony_inventory_sdk-*.whl \
  /tmp/inventory-wheels/hegemony_inventory_netbox-*.whl \
  /tmp/inventory-wheels/hegemony_inventory_git-*.whl
'
docker restart "${API_CONTAINER}"
```

These Docker-command installs are runtime changes. Re-run them after recreating the API
container or replacing the image.

## Compatibility

Each Hegemony release pins one release of this repository in its
`.github/plugin-pins.json` and is built and tested against exactly that
release. Install the packages at the versions that release holds; the newest
release is on the
[Releases page](https://github.com/hegemony-sh/hegemony-inventory-plugins/releases).

A release bumps only the packages that changed in it, so a package's version is
the one in its `pyproject.toml` at the pinned tag, which can be older than the
tag. That version was published as Release `v<version>`, and on PyPI from 0.6.0
on. The notes of a Release made since packages are bumped one by one list every
package's version at that tag; to read one directly, for example for `hegemony-inventory-git` at `v0.6.3`:

```bash
curl -fsSL https://raw.githubusercontent.com/hegemony-sh/hegemony-inventory-plugins/v0.6.3/plugins/inventory_git/pyproject.toml \
  | grep -m1 '^version'
```

[hegemony.sh/docs/compatibility](https://hegemony.sh/docs/compatibility) shows,
for the current stable Hegemony release, the release of this repository it
pins and every package at its tested version, marked bundled in the
platform images or optional. It is generated from that release's
`hegemony-release.json`. The table below lists the first public pin.

| Hegemony | hegemony-inventory-plugins |
| --- | --- |
| 1.0.0 | 0.4.2 |

Hegemony versions before 1.0.0 were not released publicly.

## Develop a provider

A provider is an ordinary Python wheel that depends only on
`hegemony-inventory-sdk` and registers itself under the
`hegemony.inventory_plugins` entry-point group. The SDK never imports
Hegemony internals, so a provider can be developed and tested without the
platform.

1. Depend on the SDK, which is on PyPI, and declare the entry point in your
   `pyproject.toml`. The SDK is 0.x, where a breaking change releases a new
   minor version, so depend on one minor at a time:

   ```toml
   [project]
   dependencies = ["hegemony-inventory-sdk>=0.6.0,<0.7"]

   [project.entry-points."hegemony.inventory_plugins"]
   my_plugin = "my_plugin:register"
   ```

2. Subclass `InventoryProvider` and expose
   `register(registry: InventoryPluginRegistry)`, which registers the provider
   type, its configuration model and the object types it can read. The
   [SDK README](packages/inventory_sdk/README.md) shows the shape and explains
   discovery, for providers whose object types depend on the instance they talk
   to.
3. Use the two providers here as references.
   [`plugins/inventory_git`](plugins/inventory_git) is the smaller one;
   [`plugins/inventory_netbox`](plugins/inventory_netbox) shows a remote API,
   secret references and schema-driven object types. Their tests, under
   [`tests/api`](tests/api), use the fakes in
   [`tests/inventory_fakes.py`](tests/inventory_fakes.py), and credentials in
   tests are synthetic.
4. Build the wheel, install it into a development API container as shown in
   [Install From A Release](#install-from-a-release) and restart the API. The
   provider type then appears under **Settings → Inventory Providers**.

Keep Hegemony integration and parity tests in the platform repository, and
provider unit tests and release smoke tests here.

## Local checkout layout

Clone this repository and the platform as siblings for a full development
checkout, and whenever you work on inventory providers or run platform checks
that install provider packages:

```bash
mkdir -p ~/work/hegemony
cd ~/work/hegemony
git clone https://github.com/hegemony-sh/hegemony.git Hegemony
git clone https://github.com/hegemony-sh/hegemony-inventory-plugins.git
```

```text
hegemony/
  Hegemony/
  hegemony-inventory-plugins/
```

During local development Hegemony resolves the inventory packages from the
sibling checkout:

```text
../hegemony-inventory-plugins/packages/inventory_sdk
../hegemony-inventory-plugins/plugins/inventory_netbox
../hegemony-inventory-plugins/plugins/inventory_git
```

Its source-built images receive this repository as the Docker named build context
`inventory_plugins` and copy only `packages/inventory_sdk` from it, so the SDK is
in the base API, worker and scheduler images and the providers are not.

Keep this checkout at the commit pinned in the platform's
`.github/plugin-pins.json` when you run the platform's release-train checks
(`task release:manifest:check`): they stand down or fail on a checkout that is
somewhere else, because the versions it reports would not be the pinned ones.
Make provider implementation changes here.

## Development

```bash
uv sync --all-packages
uv run pre-commit install --install-hooks
```

If you have [Task](https://taskfile.dev/) installed, the common workflow is:

```bash
task setup
task lint
task test
task build
task smoke
```

The hook set mirrors Hegemony where applicable for this package-only repo:
general file hygiene, pyproject validation, typos, Zizmor, workflow schema checks,
REUSE, Ruff, typecheck, tests, Gitleaks, and commitlint. UI, Docker, OpenAPI, and
task-runner hooks stay in Hegemony because those surfaces are not present here.

Run the same checks locally:

```bash
task ci
```

Run every configured pre-commit hook manually:

```bash
task precommit
```

A maintainer starts a release with `task release:run`; it bumps and publishes
only the packages with a releasable change since the last one (`task
release:scope` lists them). See [Contributing](CONTRIBUTING.md#releasing). Do
not bump versions or push tags by hand.

## Contributing, security and licence

- Every commit needs a DCO sign-off (`git commit -s`) and follows Conventional
  Commits, because commits drive releases: a `feat`, `fix` or `perf` commit, or
  a `git revert` (with its `This reverts commit <sha>.` line), touching a
  package publishes a new version of it at the next release. See
  [Contributing](CONTRIBUTING.md).
- Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).
- Report vulnerabilities privately, as described in
  [Security](SECURITY.md); do not open a public issue for them.
- Licensed under `AGPL-3.0-or-later`. See [Licensing](LICENSING.md).

[![FOSSA license report](https://app.fossa.com/api/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins.svg?type=large&issueType=license)](https://app.fossa.com/projects/git%2Bgithub.com%2Fhegemony-sh%2Fhegemony-inventory-plugins?ref=badge_large&issueType=license)
