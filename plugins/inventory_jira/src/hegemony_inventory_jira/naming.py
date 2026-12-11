# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How Assets names become family ids and attribute keys.

Assets lets an operator name object types and attributes freely: "Network Device",
"Serial Number", "IPv4 (mgmt)". The platform needs ids it can store and dotted paths it
can follow, so both are turned into keys the same way every time: lower case, every run
of anything else as one ``_``. Discovery and every later read derive them from the same
names with the same function, so a key means the same attribute on both sides.

Two names can make one key ("IP-Address" and "IP Address"). The first, by Assets id,
keeps the plain key; each later one gets its id appended, so every key stays unique and
none moves when another is added later.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

__all__ = [
    "RESERVED_KEYS",
    "assign_keys",
    "family_id",
    "slug",
]

_RUN = re.compile(r"[^a-z0-9]+")
#: Descriptor attributes every family carries, which no Assets attribute may shadow.
RESERVED_KEYS = frozenset({"object_key", "object_id", "created", "updated"})
#: A family id is at most 100 characters; an attribute key is kept shorter as well.
_MAX_SLUG = 60


def slug(name: str) -> str:
    """``name`` as a key: ``"Serial Number"`` becomes ``serial_number``."""
    text = _RUN.sub("_", name.casefold()).strip("_")
    return text[:_MAX_SLUG].rstrip("_")


def _numeric(value: Any) -> tuple[int, str]:
    text = str(value)
    return (int(text), text) if text.isascii() and text.isdigit() else (1 << 62, text)


def _retry(stem: str, ident: str, tries: int) -> str:
    """The ``tries``-th candidate for a taken key, always new and always fitting.

    The id once, then repeated, which keeps the keys short collisions always had; once
    a repeat would leave too little room, the id and the try number instead. The stem
    is cut so the suffix survives slug()'s length limit: a binding naming this key
    reads it back through slug().
    """
    suffix = f"_{ident}" * tries
    if len(suffix) > _MAX_SLUG // 2:
        suffix = f"_{ident}_{tries}"
    return f"{stem[: _MAX_SLUG - len(suffix)].rstrip('_')}{suffix}"


def assign_keys(
    items: Iterable[Mapping[str, Any]], *, reserved: Iterable[str] = (), prefix: str = "a"
) -> dict[str, str]:
    """A unique key per item id, from each item's ``name``, oldest id first.

    An item whose name makes no key at all ("---") gets ``<prefix>_<id>``.
    """
    taken = set(reserved)
    keys: dict[str, str] = {}
    for item in sorted(items, key=lambda entry: _numeric(entry.get("id"))):
        ident = str(item.get("id"))
        base = slug(str(item.get("name") or ""))
        key = base if base and base[0].isalnum() else f"{prefix}_{slug(ident)}"
        stem, tries = key, 0
        while key in taken:
            key = _retry(stem, slug(ident), tries := tries + 1)
        taken.add(key)
        keys[ident] = key
    return keys


def family_id(schema_key: str, type_key: str) -> str:
    """``jira.<schema key>.<type key>``: ``jira.hnet.network_device``."""
    return f"jira.{slug(schema_key)}.{type_key}"
