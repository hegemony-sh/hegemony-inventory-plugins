#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""The Git provider loads an inventory directory whose files the fuzzer writes.

Seeds hold files, each introduced by a header line ``### <path>``, relative to the
inventory directory, followed by the file's content. ``### <path> -> <target>`` makes a
symbolic link instead, as a repository can carry one; a target of ``outside`` or
``outside/<path>`` points out of the repository, at a valid inventory there. A header
ending in `` +secret`` plants a credential into the document under that header, in a
field that holds data, not a name. Text before the first header is ``devices/fuzz.yaml``.

Everything in the repository is untrusted: whoever can push to the branch writes it.
The oracle: loading never raises, and fails closed, returning no devices or objects
when anything is wrong; what it does load came from regular files inside the
repository, filed where their identity says; and error messages, which reach the UI and
logs, name repository paths only and never repeat a planted credential.
"""

import atexit
import dataclasses
import os
import re
import shutil
import sys
import tempfile
import zlib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

import atheris
import yaml
from pydantic import BaseModel

with atheris.instrument_imports(include=["hegemony_inventory_git", "hegemony_inventory_sdk"]):
    from hegemony_inventory_git.loader import load_git_inventory

# Private-use characters, removed from fuzzed text, so only the harness can write these.
SECRET = "planted-credential"
OUTSIDE_MARK = "outside"
_MARK_ESCAPE = re.compile(
    "|".join(rf"\\(?:u|U0000){ord(mark[0]):04x}" for mark in (SECRET, OUTSIDE_MARK)),
    re.IGNORECASE,
)
SECRET_SLOTS = (
    ("custom_fields", "password"),
    ("attributes", "password"),
    ("access_config", "ssh", "password_ref"),
    ("access_config", "jump_host", "password_ref"),
    ("tags", "password"),
    ("mgmt_port",),
    ("description",),
    ("display_name",),
)
MAX_FILES, MAX_DEPTH = 32, 8

_base = Path(tempfile.mkdtemp(prefix="git-inventory-fuzz-", dir=os.environ.get("TMPDIR")))
atexit.register(shutil.rmtree, _base, ignore_errors=True)
ROOT = _base / "repo"
OUTSIDE = _base / "outside"
OUTSIDE_FILES = {
    "devices/escape.yaml": "schema_version: 1\nkind: device\nexternal_id: escape\n"
    f"name: '{OUTSIDE_MARK}'\nmgmt_host: 192.0.2.1\n",
    "sites/escape.yaml": f"schema_version: 1\nkind: site\nexternal_id: escape\nname: '{OUTSIDE_MARK}'\n",
    "object-types/escape.yaml": "schema_version: 1\nkind: object_type\nid: escape\n"
    "display_name: Escape\nfield_schema: {type: object}\n",
    "objects/escape/escape.yaml": "schema_version: 1\nkind: object\nobject_type: escape\n"
    f"external_id: escape\nname: '{OUTSIDE_MARK}'\n",
}
for relative, text in OUTSIDE_FILES.items():
    (OUTSIDE / relative).parent.mkdir(parents=True, exist_ok=True)
    (OUTSIDE / relative).write_text(text, encoding="utf-8")


def _parts(path: str) -> list[str]:
    parts = [part[:64] for part in path.replace("\x00", "").split("/")]
    return [part for part in parts if part not in {"", ".", ".."}][:MAX_DEPTH]


def _plant(content: str) -> str | None:
    """``content`` with :data:`SECRET` in one data field, or ``None`` if it is no mapping."""
    try:
        document = yaml.safe_load(content)
    except (yaml.YAMLError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        # The same set the loader turns into a load error: SafeLoader's scalar
        # constructors raise AttributeError for "!!timestamp x" and OverflowError
        # for a huge sexagesimal float.
        return None
    if not isinstance(document, dict):
        return None
    *parents, leaf = SECRET_SLOTS[zlib.crc32(content.encode()) % len(SECRET_SLOTS)]
    node: Any = document
    for key in parents:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[leaf] = SECRET
    try:
        return yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
    except (yaml.YAMLError, RecursionError):
        return None


def _write(header: str, content: str, inventory: Path) -> bool:
    """Create one file or link; ``True`` if it carries :data:`SECRET`."""
    header, planted, _ = header.partition(" +secret")
    path, arrow, target = header.partition(" -> ")
    parts = _parts(path)
    if not parts:
        return False
    destination = inventory.joinpath(*parts)
    try:
        # Never write through a link: the harness must not change what lies
        # outside. is_symlink() raises for a name too long in bytes.
        for parent in (destination, *destination.parents):
            if parent == inventory:
                break
            if parent.is_symlink():
                return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        if arrow:
            target_parts = _parts(target)
            if target_parts[:1] == ["outside"]:
                destination.symlink_to(OUTSIDE.joinpath(*target_parts[1:]))
            else:
                destination.symlink_to(inventory.joinpath(*target_parts))
            return False
        text = _plant(content) if planted else None
        destination.write_text(content if text is None else text, encoding="utf-8")
        return text is not None
    except (OSError, ValueError):
        return False


def _build(data: bytes) -> bool:
    """Lay out the fuzzed repository; ``True`` if any file carries :data:`SECRET`."""
    if ROOT.exists():
        shutil.rmtree(ROOT)
    inventory = ROOT / "inventory"
    inventory.mkdir(parents=True)
    text = data.decode("utf-8", errors="replace")
    for mark in (SECRET[0], OUTSIDE_MARK[0]):
        text = text.replace(mark, "")
    # A YAML "\ue001" escape writes the same character, so drop those escapes too.
    while (cleaned := _MARK_ESCAPE.sub("", text)) != text:
        text = cleaned
    head, *sections = text.split("\n### ")
    if head.startswith("### "):
        sections.insert(0, head[4:])
    else:
        sections.insert(0, "devices/fuzz.yaml\n" + head)
    planted = False
    for section in sections[:MAX_FILES]:
        header, _, content = section.partition("\n")
        planted |= _write(header, content, inventory)
    return planted


def _strings(value: Any) -> Iterator[str]:
    """Every string in ``value``, a loaded inventory, at any depth."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, BaseModel):
        yield from _strings(value.model_dump())
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            yield from _strings(getattr(value, field.name))


def _inside(relative: str, directory: PurePosixPath) -> bool:
    """A regular file in the repository, below ``directory``, reached without a link."""
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.is_relative_to(directory):
        return False
    real = ROOT / relative
    return (
        real.is_file() and not real.is_symlink() and real.resolve().is_relative_to(ROOT.resolve())
    )


@atheris.instrument_func
def test_one_input(data: bytes) -> None:
    planted = _build(data[:16384])
    loaded = load_git_inventory(ROOT, "inventory", max_files=MAX_FILES, max_file_bytes=65536)
    inventory = PurePosixPath("inventory")
    for error in loaded.errors:
        path = PurePosixPath(error.file_path)
        assert not path.is_absolute() and ".." not in path.parts, error
        assert str(_base) not in error.message, "a host path in an error message"
        assert not planted or SECRET not in error.message, "a credential in an error message"
    assert not any(OUTSIDE_MARK in text for text in _strings(loaded)), "read out of the repo"
    if loaded.errors:
        assert not loaded.devices and not loaded.device_files and not loaded.generic.records
        return
    for device in loaded.devices:
        relative = loaded.device_files[device.external_id]
        assert _inside(relative, inventory / "devices"), relative
        assert PurePosixPath(relative).stem == device.external_id
        assert device.site is None or device.site in loaded.sites
    for external_id, site in loaded.sites.items():
        assert site.external_id == external_id and _inside(site.file_path, inventory / "sites")
        assert external_id.rsplit("/", 1)[-1] == site.model.external_id
        assert site.parent_external_id is None or site.parent_external_id in loaded.sites
    generic = loaded.generic
    assert set(generic.records) == set(generic.definitions) == set(generic.specs)
    for (object_type, external_id), relative in generic.files.items():
        assert _inside(relative, inventory / "objects" / object_type), relative
        record = generic.records[object_type][external_id]
        for edge in record.relationships:
            assert edge.target_external_id in generic.records[edge.target_object_type]


if __name__ == "__main__":
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()
