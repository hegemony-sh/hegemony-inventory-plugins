# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Git provider over a real repository: commits land, files go, branches differ.

The unit tests hand the provider a fixed directory. These commit to a real repository
between reads, as an operator does, and read it through a fetcher that clones the
configured branch the way the platform does, so the commit the provider reports is
the one Git has.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hegemony_inventory_git import GitInventoryProvider
from hegemony_inventory_sdk import (
    DeviceDescriptor,
    InventoryProviderError,
    ProviderCallContext,
    ProviderErrorCode,
    ResourceType,
)
from tests.git_repo import CloningGitFetcher, LocalGitRepo
from tests.inventory_fakes import FakePlatformServices

PROVIDER_ID = "git:real"
REPO_ID = "00000000-0000-4000-8000-000000000002"
DEVICE = "inventory/devices/edge-router-1.yaml"


@pytest.fixture
def repo(tmp_path: Path) -> LocalGitRepo:
    repo = LocalGitRepo(tmp_path / "origin")
    repo.seed_examples()
    return repo


@pytest.fixture
def fetcher(repo: LocalGitRepo, tmp_path: Path) -> CloningGitFetcher:
    return CloningGitFetcher(repo, tmp_path / "clones")


def _provider(fetcher: CloningGitFetcher, *, branch: str = "main") -> GitInventoryProvider:
    return GitInventoryProvider(
        provider_id=PROVIDER_ID,
        config={"git_repo_id": REPO_ID, "branch": branch, "path": "inventory"},
        services=FakePlatformServices(provider_id=PROVIDER_ID, provider_type="git", git=fetcher),
    )


def _ctx(operation: str = "query_devices") -> ProviderCallContext:
    return ProviderCallContext(provider_id=PROVIDER_ID, operation=operation)


def _device(name: str, mgmt_host: str, site: str | None = "emea/nl/ams01") -> dict:
    payload = {
        "schema_version": 1,
        "kind": "device",
        "external_id": name,
        "name": name,
        "mgmt_host": mgmt_host,
    }
    if site:
        payload["site"] = site
    return payload


async def _devices(fetcher: CloningGitFetcher, **kwargs) -> dict[str, DeviceDescriptor]:
    found = await _provider(fetcher, **kwargs).query_devices("", context=_ctx())
    return {d.external_id or "": d for d in found}


async def test_descriptors_carry_the_commit_git_has(repo, fetcher):
    devices = await _devices(fetcher)
    head = repo.head()
    for device in devices.values():
        assert device.source_version["head_sha"] == head
        assert device.source_version["branch"] == "main"


async def test_a_new_commit_is_read_on_the_next_read(repo, fetcher):
    before = await _devices(fetcher)
    repo.write(DEVICE, _device("edge-router-1", "10.0.0.99"))
    repo.write("inventory/devices/leaf-1.yaml", _device("leaf-1", "10.0.0.3"))
    new_head = repo.commit("move edge-router-1, add leaf-1")

    after = await _devices(fetcher)

    assert before["edge-router-1"].mgmt_host == "10.0.0.1"
    assert after["edge-router-1"].mgmt_host == "10.0.0.99"
    assert set(after) == set(before) | {"leaf-1"}
    assert {d.source_version["head_sha"] for d in after.values()} == {new_head}


async def test_a_deleted_file_is_gone_on_the_next_read(repo, fetcher):
    repo.remove("inventory/devices/core-switch-1.yaml")
    repo.commit("retire core-switch-1")

    devices = await _devices(fetcher)

    assert set(devices) == {"edge-router-1"}
    with pytest.raises(InventoryProviderError) as raised:
        await _provider(fetcher).get(ResourceType.DEVICE, "core-switch-1", context=_ctx())
    assert raised.value.envelope.code == ProviderErrorCode.NOT_FOUND


async def test_a_deleted_site_tree_takes_its_sites_away(repo, fetcher):
    for device in ("edge-router-1", "core-switch-1"):
        repo.write(f"inventory/devices/{device}.yaml", _device(device, "10.0.0.1", site=None))
    repo.remove("inventory/sites/emea/nl")
    repo.commit("close the Netherlands")

    provider = _provider(fetcher)
    sites = await provider.list_sites(context=_ctx("list_sites"))

    assert [site.external_id for site in sites] == ["emea"]


async def test_the_configured_branch_is_read_not_the_default(repo, fetcher):
    main_head = repo.head()
    repo.branch("staging")
    repo.write("inventory/devices/lab-1.yaml", _device("lab-1", "10.0.9.1"))
    staging_head = repo.commit("lab device on staging only")
    repo.switch("main")

    on_main = await _devices(fetcher)
    on_staging = await _devices(fetcher, branch="staging")

    assert "lab-1" not in on_main
    assert "lab-1" in on_staging
    assert {d.source_version["head_sha"] for d in on_main.values()} == {main_head}
    assert {d.source_version["head_sha"] for d in on_staging.values()} == {staging_head}


async def test_a_sync_reads_one_snapshot_even_when_a_commit_lands_mid_sync(repo, fetcher):
    """Discovery and the reads after it see one commit, so families stay consistent."""
    provider = _provider(fetcher)
    first_head = repo.head()
    await provider.discover(context=_ctx("discover_cached"))
    clones = fetcher.clones

    repo.write("inventory/devices/leaf-1.yaml", _device("leaf-1", "10.0.0.3"))
    repo.commit("lands while the sync runs")

    devices = await provider.query_devices("", context=_ctx("auto_sync_devices"))
    sites = await provider.list_sites(context=_ctx("auto_sync_sites"))

    assert "leaf-1" not in {d.external_id for d in devices}
    assert {d.source_version["head_sha"] for d in devices} == {first_head}
    assert sites
    assert fetcher.clones == clones, "the sync re-cloned instead of reading its snapshot"

    # The next sync builds a fresh provider and sees the new commit.
    assert "leaf-1" in await _devices(fetcher)


async def test_a_committed_symlink_is_refused(repo, fetcher):
    repo.symlink("inventory/devices/escape.yaml", "/etc/hostname")
    repo.commit("a symlink pointing out of the repository")

    provider = _provider(fetcher)
    result = await provider.test_connection(context=_ctx("test_connection"))
    assert not result.ok
    assert result.error is not None
    assert result.error["code"] == ProviderErrorCode.SCHEMA_VALIDATION_FAILED.value
    assert "symlink" in str(result.safe_details).lower()

    with pytest.raises(InventoryProviderError):
        await provider.query_devices("", context=_ctx())


async def test_a_broken_file_is_reported_with_its_path(repo, fetcher):
    repo.write(DEVICE, "schema_version: 1\nkind: device\nname: [unclosed\n")
    repo.commit("break a device file")

    result = await _provider(fetcher).test_connection(context=_ctx("test_connection"))

    assert not result.ok
    assert "edge-router-1.yaml" in str(result.safe_details)


async def test_a_new_object_type_is_discovered_after_its_commit(repo, fetcher):
    before = await _provider(fetcher).discover(context=_ctx("discover"))
    repo.write(
        "inventory/object-types/example.rack.yaml",
        {
            "schema_version": 1,
            "kind": "object_type",
            "id": "example.rack",
            "display_name": "Rack",
            "field_schema": {
                "type": "object",
                "properties": {"units": {"type": "integer"}},
                "additionalProperties": False,
            },
            "filters": ["units"],
            "relationships": [],
            "ui": {"columns": ["name", "units"], "search_fields": []},
        },
    )
    repo.write(
        "inventory/objects/example.rack/r1.yaml",
        {
            "schema_version": 1,
            "kind": "object",
            "object_type": "example.rack",
            "external_id": "r1",
            "name": "Rack 1",
            "attributes": {"units": 42},
            "relationships": [],
        },
    )
    repo.commit("add racks")

    provider = _provider(fetcher)
    after = await provider.discover(context=_ctx("discover"))
    racks = await provider.list_objects("example.rack", context=_ctx("list_objects"))

    assert "example.rack" not in {spec.id for spec in before.object_types}
    assert "example.rack" in {spec.id for spec in after.object_types}
    assert before.source_version != after.source_version
    assert [(rack.external_id, rack.attributes) for rack in racks] == [("r1", {"units": 42})]
    assert racks[0].source_version == {"commit": repo.head()}
