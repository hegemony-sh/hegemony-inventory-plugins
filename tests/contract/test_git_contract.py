# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Git provider through the shared contract, over a real repository it clones."""

from __future__ import annotations

from pathlib import Path

import pytest

from hegemony_inventory_git import GitInventoryProvider
from tests.contract.inventory_contract import (
    ExpectedDevice,
    ExpectedInventory,
    ExpectedSite,
    InventoryProviderContract,
)
from tests.git_repo import CloningGitFetcher, LocalGitRepo
from tests.inventory_fakes import FakePlatformServices

PROVIDER_ID = "git:contract"
REPO_ID = "00000000-0000-4000-8000-000000000001"

EXPECTED = ExpectedInventory(
    devices={
        "edge-router-1": ExpectedDevice("edge-router-1", "10.0.0.1", "emea/nl/ams01"),
        "core-switch-1": ExpectedDevice("core-switch-1", "10.0.0.2", "emea/nl/ams01"),
    },
    sites={
        "emea": ExpectedSite("EMEA"),
        "emea/nl": ExpectedSite("Netherlands", "emea"),
        "emea/nl/ams01": ExpectedSite("Amsterdam DC", "emea/nl"),
    },
    objects={
        "example.scope": frozenset({"east", "west"}),
        "example.vlan": frozenset({"users"}),
        "example.prefix": frozenset({"users"}),
        "example.service": frozenset({"portal"}),
    },
)


def _provider(fetcher: CloningGitFetcher, *, path: str = "inventory") -> GitInventoryProvider:
    return GitInventoryProvider(
        provider_id=PROVIDER_ID,
        config={"git_repo_id": REPO_ID, "branch": "main", "path": path},
        services=FakePlatformServices(provider_id=PROVIDER_ID, provider_type="git", git=fetcher),
    )


class TestGitProviderContract(InventoryProviderContract):
    @pytest.fixture
    def fetcher(self, tmp_path: Path) -> CloningGitFetcher:
        repo = LocalGitRepo(tmp_path / "origin")
        repo.seed_examples()
        return CloningGitFetcher(repo, tmp_path / "clones")

    @pytest.fixture
    def make_provider(self, fetcher):
        return lambda: _provider(fetcher)

    @pytest.fixture
    def expected(self) -> ExpectedInventory:
        return EXPECTED

    @pytest.fixture
    def broken_provider(self, fetcher) -> GitInventoryProvider:
        return _provider(fetcher, path="no-such-inventory")
