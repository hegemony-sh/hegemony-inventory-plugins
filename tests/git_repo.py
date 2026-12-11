# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""A real Git repository and a fetcher that clones it the way the platform does.

``FakeGitFetcher`` hands the provider a directory and a made-up commit; it cannot show
what happens when a commit lands, a file is deleted or the configured branch moves.
:class:`LocalGitRepo` is an ordinary repository on disk, and :class:`CloningGitFetcher`
shallow-clones its configured branch afresh for every read and reports the real
``HEAD``, as the platform's Git transport (``apps/api/services/sync/transport/git.py``)
does for a remote.

Git runs with the user's and the system's configuration switched off, so a signing
key or a hook on the machine running the tests cannot change the result.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml

from hegemony_inventory_sdk import GitWorkdir

EXAMPLES = Path(__file__).resolve().parents[1] / "plugins" / "inventory_git" / "examples"

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Inventory Tests",
    "GIT_AUTHOR_EMAIL": "tests@example.com",
    "GIT_COMMITTER_NAME": "Inventory Tests",
    "GIT_COMMITTER_EMAIL": "tests@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


# Inherited from a caller such as a git hook, these point git at the caller's repository
# whatever ``cwd`` says, and a fixture would commit there.
_GIT_LOCATION_VARS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CEILING_DIRECTORIES",
    }
)


def git_env() -> dict[str, str]:
    """The caller's environment without repository overrides, plus the test identity."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION_VARS}
    return {**env, **_GIT_ENV}


def git(*args: str, cwd: Path) -> str:
    env = git_env()
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


class LocalGitRepo:
    """A repository with a working tree, to commit inventory changes into."""

    def __init__(self, root: Path, *, branch: str = "main") -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        git("init", "--quiet", f"--initial-branch={branch}", cwd=root)

    @property
    def url(self) -> str:
        return self.root.as_uri()

    def write(self, path: str, payload: Mapping[str, Any] | str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else yaml.safe_dump(dict(payload))
        target.write_text(text, encoding="utf-8")

    def remove(self, path: str) -> None:
        git("rm", "-r", "--quiet", path, cwd=self.root)

    def symlink(self, path: str, points_to: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(points_to)

    def commit(self, message: str = "change inventory") -> str:
        git("add", "--all", cwd=self.root)
        git("commit", "--quiet", "--allow-empty", "-m", message, cwd=self.root)
        return self.head()

    def head(self, ref: str = "HEAD") -> str:
        return git("rev-parse", ref, cwd=self.root)

    def branch(self, name: str) -> None:
        git("switch", "--quiet", "-c", name, cwd=self.root)

    def switch(self, name: str) -> None:
        git("switch", "--quiet", name, cwd=self.root)

    def seed_examples(self, inventory_path: str = "inventory") -> str:
        """Commit the plugin's examples: sites, devices and the generic object families."""
        base = self.root / inventory_path
        shutil.copytree(EXAMPLES / "sites", base / "sites")
        shutil.copytree(EXAMPLES / "devices", base / "devices")
        generic = EXAMPLES / "generic-objects" / "inventory"
        shutil.copytree(generic / "object-types", base / "object-types")
        shutil.copytree(generic / "objects", base / "objects")
        return self.commit("seed the example inventory")


class CloningGitFetcher:
    """Shallow-clones the configured branch for every read, like the platform's cache miss."""

    def __init__(self, repo: LocalGitRepo, scratch: Path) -> None:
        self._repo = repo
        self._scratch = scratch
        self.clones = 0

    async def get_workdir(
        self, *, git_repo_id: str, branch: str | None, operation: str
    ) -> GitWorkdir:
        self._scratch.mkdir(parents=True, exist_ok=True)
        dest = Path(tempfile.mkdtemp(prefix="clone-", dir=self._scratch))
        args = ["clone", "--quiet", "--depth", "1", "--no-tags"]
        if branch:
            args += ["--branch", branch]
        git(*args, self._repo.url, str(dest), cwd=self._scratch)
        self.clones += 1
        return GitWorkdir(path=str(dest), head_sha=git("rev-parse", "HEAD", cwd=dest))

    @asynccontextmanager
    async def locked_workdir(
        self, *, git_repo_id: str, branch: str | None, operation: str
    ) -> AsyncIterator[GitWorkdir]:
        yield await self.get_workdir(git_repo_id=git_repo_id, branch=branch, operation=operation)
