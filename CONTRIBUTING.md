<!--
SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Contributing

This repository is part of the Hegemony project. Its source is licensed under
`AGPL-3.0-or-later`. Your contribution is licensed under the same terms, and
contributing it transfers no copyright to the project. There is no Contributor
License Agreement.

The project's own files name Rexonix s.r.o. as the copyright holder, and those
with an SPDX header also name Jakub Trávník as the author (see
[LICENSING.md](LICENSING.md)). If you do not write on behalf of Rexonix s.r.o.,
you keep the copyright in your contribution and may add your own
`SPDX-FileCopyrightText` line to the header of a file you change, as REUSE
recommends.

Every commit must be signed off under the
[Developer Certificate of Origin](https://developercertificate.org/) (DCO),
version 1.1. A `Signed-off-by:` line certifies that you wrote the change, or
otherwise have the right to submit it under the project licence. Sign off with
`git commit -s`. The DCO GitHub App checks every commit in a pull request: the
sign-off's name and email must match the commit's author. Merge
commits and commits by GitHub bot accounts are skipped. To add a missing
sign-off to every commit on your branch, run
`git rebase --signoff origin/main` and force-push the branch.

A commit written by an AI coding agent is signed off by the person who directs
the agent and submits the work, as its author; the agent is credited in a
`Co-authored-by:` trailer and never signs off in its own name. See the
platform's
[CONTRIBUTING.md](https://github.com/hegemony-sh/hegemony/blob/main/CONTRIBUTING.md#licensing-and-dco).

## Code of conduct

Everyone taking part in this project is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md). This adapted third-party document retains
CC-BY-4.0; preserve its attribution and license when editing it. The code
licensing and contribution rules above continue to apply to code.

## Reporting security issues

Do not open a public issue for a vulnerability, a suspected vulnerability or a
leaked secret. Report it privately, as [SECURITY.md](SECURITY.md) describes.

## Development

The [README](README.md#development) sets up the workspace and the pre-commit
hooks, and [Local checkout layout](README.md#local-checkout-layout) places this
repository beside the platform. [Task](https://taskfile.dev/) is optional; these
are the commands of the `Lint, Test, Build Wheels` CI job, in this order:

```bash
uv sync --frozen --all-packages
uv run ruff check packages plugins tests scripts fuzz
uv run ruff format --check packages plugins tests scripts fuzz
uv run reuse lint
uv run ty check
uv run python scripts/generate_catalogue.py --check
uv run pytest -v --tb=short -m "not integration" --cov --cov-report=term
uv run python scripts/build_wheels.py
uv run python scripts/smoke_install_wheels.py
```

A new file carries an SPDX copyright and licence header, copied from an existing
file, so that `reuse lint` passes; see [LICENSING.md](LICENSING.md). Test fixtures
use example hosts (`netbox.example`, `192.0.2.0/24`, RFC 1918 addresses) and
synthetic tokens, never real hosts, addresses or credentials.

### Coverage

`task test:coverage` (the CI command above) measures line and branch coverage of
`packages/` and `plugins/` by the unit tests (it deselects the integration
tests, so a NetBox server in the environment does not move the number) and fails
below `fail_under` in `pyproject.toml`.
When a change raises coverage, raise the floor with it; a pull request that
lowers the floor says why.

### The SDK's public surface

`tests/test_sdk_contract.py` compares everything `hegemony_inventory_sdk`
exports (names, signatures, dataclass fields, enum values) with
`tests/fixtures/sdk_public_surface.json`, and fails when they differ. If the
change is intended, rewrite the snapshot and commit it with the change:

```bash
uv run python -m tests.sdk_surface --write
```

The snapshot's diff is what a reviewer reads. A removed or changed entry breaks
providers built against the released SDK: release it as a breaking change
(`feat!`), and bump `SDK_ABI_VERSION` when it changes what a plugin's
`register` receives or calls. The same file also loads every shipped plugin
through its entry point and checks what it registers.

A first-party file with an SPDX header names Rexonix s.r.o. as the copyright
holder and Jakub Trávník as the author, in the file's own comment syntax:

<!-- REUSE-IgnoreStart -->

```python
# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
```

<!-- REUSE-IgnoreEnd -->


### Testing a provider

Every provider runs the shared contract in
[`tests/contract/inventory_contract.py`](tests/contract/inventory_contract.py).
It replays what the platform does with a provider, in the same order and with
the same checks: a scheduled sync (discovery, sites, devices, then every object
family page by page), single reads, the connection test, discovery, and delta
reads for a provider that declares `delta`. It also checks that a broken
configuration is reported as a provider error and that no secret reaches
anything the provider returns.

A provider's contract module subclasses `InventoryProviderContract` and
provides two fixtures: `make_provider`, which builds a fresh provider over
seeded data, and `expected`, an `ExpectedInventory` describing that data.
Optional fixtures add a `broken_provider` and the `secret_values` to look for.
[`tests/contract/test_git_contract.py`](tests/contract/test_git_contract.py)
is the smallest example. Tests that only make sense for one provider stay in
that provider's own module.

The Git provider's contract and
[`tests/api/test_git_real_repo.py`](tests/api/test_git_real_repo.py) read a
real Git repository, cloned per read by `tests/git_repo.py` the way the
platform clones a remote, so they need `git` on the `PATH`.

### NetBox integration tests

[`tests/integration/`](tests/integration) runs the NetBox provider against a
real NetBox: the shared contract over a small seeded inventory, and
large-data tests over 2,000 devices (`NETBOX_LARGE_DEVICES` changes the
number) that check paging, the page limit, delta reads and memory. A plain
`uv run pytest` skips them. The
[Integration (NetBox) workflow](.github/workflows/integration-netbox.yml) runs them against
the newest patch of every supported NetBox minor version (4.3 to 4.7), and
nightly also against the newest NetBox release.

[`scripts/run_netbox_integration.py`](scripts/run_netbox_integration.py) does
the work in CI and locally. It runs NetBox from a source checkout, with
PostgreSQL and Redis from the environment. To run it on a laptop with a local
PostgreSQL and Redis:

```bash
git clone --depth 1 --branch v4.7.7 https://github.com/netbox-community/netbox ~/src/netbox
sed -E -i 's/^psycopg\[c([],])/psycopg[binary\1/' ~/src/netbox/requirements.txt
python3.12 -m venv ~/src/netbox-venv
~/src/netbox-venv/bin/pip install -r ~/src/netbox/requirements.txt
createdb -O netbox netbox_it   # a database for the tests alone
task test:integration:netbox NETBOX=~/src/netbox NETBOX_PYTHON=~/src/netbox-venv/bin/python DB=netbox_it
```

The script **empties the database** it is given (owned by `netbox`, password
`netbox`; see the script for the variables that change it), so give it one made
for the tests. It refuses to start unless `--empty-database` (the task's `DB`)
names that database, so a local NetBox on the default names is not flushed by
accident. At least 400 devices (`NETBOX_LARGE_DEVICES`) are needed for the
paging and streaming checks to mean anything. Migrations only go
forward: to test an older NetBox after a newer one, drop and recreate the database
first.

### Nautobot integration tests

[`tests/integration/test_nautobot_contract.py`](tests/integration/test_nautobot_contract.py)
runs the Nautobot provider through the same shared contract against a real
Nautobot, over a small inventory seeded through its REST API, and
[`test_nautobot_large.py`](tests/integration/test_nautobot_large.py) runs the same
large-data checks as NetBox's over 2,000 devices (`NAUTOBOT_LARGE_DEVICES` changes
the number; CI seeds 500 on a pull request). A plain `uv run pytest` skips them. The
[Integration (Nautobot) workflow](.github/workflows/integration-nautobot.yml)
runs it against the long-term 2.4 line and the two newest 3.x minor versions,
and nightly also against the newest Nautobot release.

[`scripts/run_nautobot_integration.py`](scripts/run_nautobot_integration.py)
does the work in CI and locally. Nautobot is installed from PyPI into an
interpreter of its own; PostgreSQL and Redis come from the environment:

```bash
python3.12 -m venv ~/venvs/nautobot
~/venvs/nautobot/bin/pip install nautobot==3.3.0
createdb -O nautobot nautobot_it   # a database for the tests alone
task test:integration:nautobot NAUTOBOT_SERVER=~/venvs/nautobot/bin/nautobot-server DB=nautobot_it
```

As with NetBox, the script **empties the database** it is given (owned by
`nautobot`, password `nautobot`; Nautobot's own `NAUTOBOT_DB_*` variables change
that) and refuses to start unless `--empty-database` (the task's `DB`) names it.
Every run drops the database schema and applies all of Nautobot's migrations
again, which takes a few minutes; a run therefore also works after an older or
newer Nautobot. Seeding the large-data devices is the slowest part (several minutes
for 2,000); at least 400 are needed for the paging and streaming checks.

The app-model discovery test needs a Nautobot app: CI installs
`nautobot-floor-plan` beside Nautobot (2.9.1 for 2.4, 3.0.2 for 3.x) and enables it
with `--app nautobot_floor_plan` (the task's `APP`). Without it that one test is
skipped.

### GLPI integration tests

[`tests/integration/test_glpi_contract.py`](tests/integration/test_glpi_contract.py)
runs the GLPI provider through the same shared contract against a real GLPI, over
a small inventory seeded through its REST API, and
[`tests/integration/test_glpi_large.py`](tests/integration/test_glpi_large.py)
checks paging, the page limit, delta reads, deletions during a read and memory over
2,000 network devices created in bulk (`GLPI_LARGE_DEVICES` changes the number; at
least 400). A plain `uv run pytest` skips them.
The [Integration (GLPI) workflow](.github/workflows/integration-glpi.yml) runs them
against the newest patch of GLPI 10.0, 11.0 and 12.0, with GLPI in the
`Asia/Kathmandu` time zone and 500 devices on a pull request.

[`scripts/run_glpi_integration.py`](scripts/run_glpi_integration.py) does the work
in CI and locally. It needs Docker, and nothing else: it starts GLPI's official
image and MariaDB on a network of their own, lets GLPI install itself, turns on
the REST API with a fresh user token and app token, runs the tests and removes
the containers.

```bash
task test:integration:glpi GLPI_IMAGE=ghcr.io/glpi-project/glpi:11.0.14
```

GLPI installs itself on its first start, which takes a minute or two. Pass
`MARIADB_IMAGE=...` to pull MariaDB from another registry. To leave the containers
running afterwards for a look, run the script itself with `--keep`. The script's
`--php-timezone` (or `GLPI_IT_TIMEZONE`) runs GLPI in another time zone,
`--name-prefix` (`GLPI_IT_NAME_PREFIX`) names the containers and their network, and
`--port` (`GLPI_IT_PORT`) publishes GLPI on a fixed loopback port instead of one Docker
picks, for running beside other containers.

### Infrahub integration tests

[`tests/integration/test_infrahub_contract.py`](tests/integration/test_infrahub_contract.py)
runs the Infrahub provider through the same shared contract against a real Infrahub,
over a small schema and inventory loaded through its API by
[`tests/integration/infrahub_seed.py`](tests/integration/infrahub_seed.py), and also
reads a branch. [`tests/integration/test_infrahub_large.py`](tests/integration/test_infrahub_large.py)
checks paging, the page limit, delta reads, deletions during a read and memory over
2,000 devices created in bulk (`INFRAHUB_LARGE_DEVICES` changes the number; at least
400). A plain `uv run pytest` skips them.
The [Integration (Infrahub) workflow](.github/workflows/integration-infrahub.yml) runs
them against the newest patch of Infrahub 1.11 and 1.12, with 500 devices on a pull
request.

[`scripts/run_infrahub_integration.py`](scripts/run_infrahub_integration.py) does the
work in CI and locally. It needs Docker with the compose plugin: it starts Infrahub
with Neo4j, RabbitMQ, Redis and its task manager from
[`tests/integration/infrahub-compose.yml`](tests/integration/infrahub-compose.yml)
(derived from Infrahub's own compose file, Apache-2.0), with a fresh admin token,
runs the tests and removes the project with its volumes.

```bash
task test:integration:infrahub INFRAHUB_IMAGE=registry.opsmill.io/opsmill/infrahub:1.12.5
```

Infrahub takes a minute or two to start. `RABBITMQ_IMAGE`, `REDIS_IMAGE`,
`NEO4J_IMAGE` and `POSTGRES_IMAGE` pull the other services from another registry
(Docker Hub's names are the default), and `INFRAHUB_IMAGE` can name a mirror of
Infrahub's. To leave the stack running afterwards for a look, run the script itself
with `--keep`. Its `--project-prefix` (`INFRAHUB_IT_PROJECT_PREFIX`) names the compose
project and `--port` (`INFRAHUB_IT_PORT`) publishes Infrahub on a fixed loopback port
instead of a free one it picks.

### Jira Assets integration tests

[`tests/integration/test_jira_contract.py`](tests/integration/test_jira_contract.py)
runs the Jira Assets provider through the same shared contract against a real Jira
Cloud site. Jira Cloud cannot run in a container, so the data lives in the site: a
schema (`HNET` by default) with nine object types and 86 synthetic objects, made once
by [`tests/integration/jira_seed.py`](tests/integration/jira_seed.py). A test run
only reads it. A plain `uv run pytest` skips these tests.

The [Integration (Jira Assets) workflow](.github/workflows/integration-jira.yml) runs
them nightly and by hand, on `main` only, because its credentials (`JIRA_EMAIL` and
`JIRA_API_TOKEN`) live in the `integration-saas` environment, which pull requests
cannot use. The variables `JIRA_URL` and `JIRA_SCHEMA_KEY` there point it at another
site or schema.

Locally, with an Atlassian account's email and [API
token](https://id.atlassian.com/manage-profile/security/api-tokens) (a token without
scopes) in the environment. The seed creates the schema, its object types, attributes
and objects, so run it once with an account that is an Assets administrator, or a
manager of an existing `HNET` schema. The contract tests only read: an account with
the **Object schema users** role on the seeded schema is enough for them. The seed
only adds what is missing, so run it again when it gains data: a site seeded before the
Facility, Cage and Patch Panel types (six object types) fails the tests until it is.

```bash
export JIRA_URL=https://example.atlassian.net JIRA_EMAIL=you@example.com JIRA_API_TOKEN=...
```

```bash
task test:integration:jira:seed
```

```bash
task test:integration:jira
```

The seed task is needed once per site; it creates only what is missing.

[`tests/integration/test_servicenow_contract.py`](tests/integration/test_servicenow_contract.py)
runs the ServiceNow provider through the shared contract against a real instance, such
as a free [personal developer instance](https://developer.servicenow.com). The data
lives in the instance: 26 network gear CIs (configuration items) named `hgm-…`, with
adapters, addresses and networks, put there by
[`tests/integration/servicenow_seed.py`](tests/integration/servicenow_seed.py). They sit
under ServiceNow's own demo locations (Apac/Japan/Tokyo) and use its demo manufacturer
and models, which every developer instance ships, because creating those needs more
than the `itil` role. The tests scope the provider to that data with filters.

The [Integration (ServiceNow) workflow](.github/workflows/integration-servicenow.yml)
runs nightly and by hand, on `main` only, because its credentials
(`SERVICENOW_USERNAME` and `SERVICENOW_PASSWORD`) live in the `integration-saas`
environment. The variable `SERVICENOW_URL` there points it at another instance. It runs
the seed first, which puts back anything missing or changed: a developer instance is
wiped when it is reclaimed. A developer instance also sleeps when idle; the seed step
then fails with a message to wake it at developer.servicenow.com. Without both
credentials it seeds and tests nothing: the run passes with a notice saying so, so a
green run is a passed contract only when that notice is absent.

Locally, with a user that has `itil` (to seed) or `cmdb_read` (to test):

```bash
export SERVICENOW_URL=https://dev12345.service-now.com SERVICENOW_USERNAME=... SERVICENOW_PASSWORD=...
```

```bash
task test:integration:servicenow:seed
```

```bash
task test:integration:servicenow
```

## Commit messages and pull requests

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/),
checked by commitlint (`commitlint.config.mjs`) on every pull request. A scope is
optional and free-form: lower-case letters, digits and single dashes, at most 20
characters, comma-separated without spaces (`netbox`, `sdk,docs`).

Open pull requests against `main`, one change each. Commits decide releases: at
the next release, a `feat`, `fix` or `perf` commit, or a revert, publishes a new
version of each package whose directory it touches, and the other types publish
nothing (see [Releasing](#releasing) below), so write its subject for the
changelog. A revert counts only when its message carries the
`This reverts commit <sha>.` line that `git revert` writes; a bare `revert:`
header releases nothing. Use `docs`, `ci`, `test`, `refactor` and `chore` for
changes that must not ship, and `fix` or `feat` only for a change to the
packages themselves.

## Releasing

A maintainer starts a release with `task release:run` (the `Release` workflow
on `main`); merges collect on `main` until then. `task release:scope` shows
beforehand what a release would bump.

The workflow first lists the packages to release (`scripts/release_scope.py`):
those with a releasable commit (see the table below) that touches the
package's directory since the last tag, plus both providers when the SDK is one
of them, because each provider pins the SDK's exact version. The SDK is the only
package another package here depends on; a test in `tests/test_release_scope.py`
fails if that changes, so a new internal dependency gets the same rule. The
paths decide, not the scope: a commit that changes only files outside the
package directories, such as a `fix(ci)` touching only workflows or a change to
`scripts/`, releases nothing; a regenerated NetBox catalogue is inside
`plugins/inventory_netbox` and releases that provider under its commit's type.
When no package qualifies the run stops there. Otherwise it calls the shared
[`plugin-release.yml`](https://github.com/hegemony-sh/hegemony-github-workflows)
workflow, pinned by commit in `.github/workflows/release.yml`, which runs
[semantic-release](https://semantic-release.gitbook.io/):
it reads the Conventional Commits since the last tag, derives the next
version from them, sets it on the packages to release and moves each
provider's SDK pin to the SDK's version (`scripts/set_version.py --since`),
refreshes `uv.lock`, prepends each released package's own `CHANGELOG.md`
(`scripts/package_changelog.py`) and the repository's, builds and
smoke-installs every package together, keeps only the released packages'
wheels and sdists (`scripts/prune_dist.py`), commits
`chore(release): X.Y.Z [skip ci]`, tags `vX.Y.Z` and publishes those files and
`SHA256SUMS` as the GitHub Release. The release notes end with a table of
every package and its version at the tag, marking the ones the release
publishes (`scripts/release_scope.py --notes`): the tag names a snapshot of the
repository, and each package's version is the tag that last published it. A
package left out keeps its version, so versions can skip numbers (a provider
can go from 0.6.3 to 0.8.0); every release publishes at least one package at
the tag's version, so the tag is always the highest package version at it,
and the Hegemony platform pins the tag. Once that Release is published, the `pypi` job in
`release.yml` uploads the same wheels and sdists to PyPI with trusted
publishing and PEP 740 attestations, after checking them against
`SHA256SUMS` and the released version. It runs in the `pypi` environment,
which is limited to `main` and the maintenance branches and waits for a required reviewer; it lives in
`release.yml` rather than the shared workflow because trusted publishing
does not work inside a reusable workflow. Do not bump versions or push `v*`
tags by hand.

| Commits since the last tag (touching a package) | Release |
|---|---|
| `fix`, `perf`, a revert with its `This reverts commit <sha>.` line | patch |
| `feat` | minor |
| breaking change (any type with `!`, such as `feat!:` or `refactor!:`, or a `BREAKING CHANGE:` footer) | **minor, while the major is 0** |
| `chore`, `docs`, `ci`, `test`, `refactor`, `build`, `style` | none |

The 0.x rule is the `"breaking": true` entry in `.releaserc.json`'s
`releaseRules`; once the packages reach 1.0, change its `release` to
`major`. Deleting it is not enough: the analyzer applies every matching
rule and keeps the largest, so a breaking `feat` would still release a minor
through the `feat` rule. The list has no `"release": false` rules, because a
matching one overrides all the others: a breaking `refactor!:` would release
nothing.

Releases are immutable. The pipeline refuses to run when a GitHub Release for
the next tag already exists and never replaces published assets: fix forward
with a new commit, which becomes the next release. Attestations are created
only for public repositories, so a release cut while this repository was private
has no attestation, only `SHA256SUMS`. That file is published in the same
release as the wheels and sdists, so it checks integrity but not provenance.
A PyPI upload cannot be replaced either, only yanked, which is why the `pypi`
job waits for the published GitHub Release.

One failure a re-run cannot repair: semantic-release pushes the release
commit and the `vX.Y.Z` tag before it publishes the GitHub Release, so if
publication fails after that push the tag exists without a Release, and the
next run reads the tag as the last release. Publish that tag's assets by hand
from a checkout of the tag, as the shared workflow's
[README](https://github.com/hegemony-sh/hegemony-github-workflows#recovering-a-tag-without-a-release)
describes (`gh release create vX.Y.Z --verify-tag ... dist/*.whl
dist/*.tar.gz dist/SHA256SUMS` after rebuilding the wheels and sdists at that
tag and keeping only that release's packages with
`uv run python scripts/prune_dist.py X.Y.Z`, with `SHA256SUMS` covering
`*.whl *.tar.gz`). That recovery does not reach PyPI: the `pypi` job runs only in a
`Release` run that published the Release itself, so a release recovered by
hand is on GitHub but not on PyPI.

When the `pypi` job cannot do the upload, a maintainer uploads that Release's
files to PyPI by hand. This covers a tag recovered by hand (the job does not
run for it), a Release cut while the repository was private (it has no
attestations, and the job refuses files without one), and a failed `pypi` job
whose run is older than 30 days (GitHub no longer re-runs it):

```bash
(
  set -euo pipefail
  mkdir pypi-upload
  cd pypi-upload
  gh release download vX.Y.Z --repo hegemony-sh/hegemony-inventory-plugins \
    --pattern '*.whl' --pattern '*.tar.gz' --pattern SHA256SUMS
  sha256sum --check --strict SHA256SUMS
  shopt -s nullglob
  files=(*.whl *.tar.gz)
  for file in "${files[@]}"; do
    awk -v f="$file" '$2 == f {found = 1} END {exit !found}' SHA256SUMS || { echo "${file} is not in SHA256SUMS" >&2; exit 1; }
  done
  TWINE_USERNAME=__token__ uvx twine upload --skip-existing "${files[@]}"
)
```

The subshell stops at the first failed step, so nothing is uploaded unless
every file downloaded, matched `SHA256SUMS` and is listed there.

Check the files with `gh attestation verify` first when the Release has
attestations. A PyPI token scoped to one project can upload only that
project, and the command above uploads every project in the Release. So
either create a short-lived account-wide token, paste it when twine asks for
the password and delete it right after, or keep project tokens and run the
upload once per project with only that project's files. A hand upload
carries no PEP 740 attestations.

After the upload, the release workflow's `pypi-verify` job checks what PyPI
serves, with `pypi-verify.yml` from hegemony-github-workflows: every wheel and
sdist in the Release's `SHA256SUMS` must be on PyPI under its project and
version with the same sha256, or the job fails. A file without PEP 740
provenance is a warning. After a hand upload, run the same check from a
checkout of
[hegemony-github-workflows](https://github.com/hegemony-sh/hegemony-github-workflows):

```bash
gh release download vX.Y.Z --repo hegemony-sh/hegemony-inventory-plugins \
  --pattern SHA256SUMS --dir /tmp/vX.Y.Z
python3 pypi-check/verify_pypi_release.py /tmp/vX.Y.Z/SHA256SUMS
```

The shared workflow is pinned by commit in `.github/workflows/release.yml`;
a change merged to it reaches this repository through a pull request that
bumps that SHA.

### Maintenance branches

Fixes are released from `main`. A maintenance branch, named `X.Y.x` (`0.13.x`
for the 0.13 releases), is created only when it is needed: a Hegemony
long-term-support line needs a security fix, and it cannot move to the newest
release of this repository. The platform's
[security policy](https://github.com/hegemony-sh/hegemony/blob/main/SECURITY.md#supported-versions)
says which lines are supported.

A maintenance branch takes the security fix, what the fix needs to work, and
repairs that keep the branch buildable. It releases patch versions only:
semantic-release refuses a `feat` or a breaking change there, because the
version would leave the `X.Y` range.

1. Check that `main` has already released a newer minor version. Until it has,
   semantic-release refuses to release from the branch, and the fix belongs on
   `main`.
2. Create the branch from the last tag of that minor version (`v0.13.1` here):

   ```bash
   git fetch origin --tags
   git push origin 'refs/tags/v0.13.1^{commit}:refs/heads/0.13.x'
   ```

3. A repository admin protects the branch with the same rules and required
   checks as `main`, keeps the release GitHub App as a bypass actor, and
   allows the branch in the `pypi` environment. Rules for the pattern `*.*.x`
   cover every later branch too.
4. Open a pull request into the branch with the fix, cherry-picked with
   `git cherry-pick -x`. When the tag is older than this section, first
   cherry-pick the commit that added it: the workflows and `.releaserc.json`
   run as they are on the branch.
5. Start the release on the branch:

   ```bash
   gh workflow run release.yml --ref 0.13.x
   ```

6. Check that the newest release still has GitHub's "Latest" mark, and set it
   back if it moved: `gh release edit <newest tag> --latest`.
7. Move the plugin pin on the platform's `N.x` branch to the new tag.

## Fuzzing

Atheris targets in `fuzz/` exercise what an inventory source controls:
`netbox_filters_fuzzer` combines NetBox scope filters with caller queries,
`netbox_responses_fuzzer` has the NetBox provider read hostile API pages,
refusals and pagination links, and `git_inventory_fuzzer` has the Git provider
load a hostile inventory repository, symbolic links included.
Each target combines malformed raw inputs with generated valid cases and
checks semantic properties. Targets use only synthetic data and perform no
network requests, secret lookups or notification delivery: NetBox answers
through a mock transport, and the Git target writes only below a temporary
directory.

```bash
uv sync --frozen --all-packages --group fuzz
uv run --frozen --group fuzz python fuzz/run_campaign.py --seconds 60
```

On Python 3.14 the `fuzz` group installs Atheris 3.1.0, which publishes wheels
for Linux x86-64 only and no source archive. Below 3.14 it installs Atheris
3.0.0, which builds from source where no wheel fits (that needs Clang with
libFuzzer).

On macOS, or on Linux on another processor, fuzz with Python 3.13 instead, with
Clang and libFuzzer installed (Apple's Clang does not include libFuzzer).
Atheris does not support Windows.

```bash
export UV_PYTHON=3.13
uv sync --frozen --all-packages --group fuzz
uv run --frozen --group fuzz python fuzz/run_campaign.py --seconds 60
```

`--seconds 0` replays all corpus inputs, reports each failing filename and
fails after completing replay. CI replays the deterministic seed corpus on
every change. A PR that changes `fuzz/`, `.clusterfuzzlite/`, `.dockerignore` or the workflow
also runs ClusterFuzzLite, for one minute shared by all targets.
`fuzz/seed_corpus.py` generates readable UTF-8 seeds, including boundary cases.
When fixing a discovered bug, add both a seed and a unit regression.

The default-branch nightly workflow spends ten minutes per target, minimizes
the accumulated corpus and caches successful results. PR builds restore it
read-only and add it to their seed archives. No extra credentials or storage
repository are needed. Cache eviction is safe: seed recipes remain in git.
The schedule becomes active after merge.

Nightly `fuzz-results` artifacts contain crash reproducers and Python branch
coverage reports. Local reports are in `build/fuzz-coverage/html/index.html`.
They cover the target modules, including functions outside the fuzzed entry
points; use missing branches to guide target improvements, not as a whole
project coverage claim. Replay a crash with
`uv run --group fuzz python fuzz/<target>_fuzzer.py <crash-file>`.
Bump the workflow corpus cache prefix if changing the input encoding.

To verify the packaged targets used by ClusterFuzzLite:

```bash
docker build -t cflite -f .clusterfuzzlite/Dockerfile .
docker run --rm -e SANITIZER=address -e FUZZING_LANGUAGE=python \
  -v "$PWD/build/fuzz:/out" cflite compile
```
