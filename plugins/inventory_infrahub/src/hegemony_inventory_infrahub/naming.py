# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""How Infrahub kinds become family ids, and attribute names become keys.

Infrahub names every node kind ``<Namespace><Name>``: ``InfraDevice``, ``LocationSite``,
``IpamIPAddress``. The namespace is one capital and then lower-case letters and digits,
so a kind splits after it without the schema: ``Infra`` + ``Device``. The family id is
``infrahub.<namespace>.<name>``, both lower-cased, every run of anything else as one
``_``: ``infrahub.infra.device``.

Attribute and relationship names are already lower-case snake case in Infrahub, so they
are used as keys as they are, except where one would shadow a descriptor key every
family carries (see :data:`RESERVED_KEYS`).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

__all__ = [
    "KIND",
    "RESERVED_KEYS",
    "attribute_key",
    "field_keys",
    "family_id",
    "slug",
    "split_kind",
]

_RUN = re.compile(r"[^a-z0-9]+")
#: A kind as Infrahub spells one: a namespace (a capital, then lower case and digits)
#: and a name starting with a capital.
KIND = re.compile(r"^([A-Z][a-z0-9]+)([A-Z][A-Za-z0-9]*)$")
#: Descriptor keys every family carries, which no attribute or relationship may shadow.
RESERVED_KEYS = frozenset(
    {"object_id", "kind", "display_label", "hfid", "created_at", "updated_at"}
)
#: A family id is at most 100 characters; each part is kept well inside that.
_MAX_SLUG = 45


def slug(name: str) -> str:
    """``name`` as a key: ``"IPAddress"`` becomes ``ipaddress``."""
    text = _RUN.sub("_", name.casefold()).strip("_")
    return text[:_MAX_SLUG].rstrip("_")


def split_kind(kind: str) -> tuple[str, str] | None:
    """``("Infra", "Device")`` for ``InfraDevice``; ``None`` for anything else."""
    match = KIND.match(kind)
    return (match.group(1), match.group(2)) if match else None


def family_id(kind: str) -> str | None:
    """``infrahub.<namespace>.<name>``: ``infrahub.infra.device``; ``None`` if not a kind."""
    parts = split_kind(kind)
    if parts is None:
        return None
    namespace, name = (slug(part) for part in parts)
    if not namespace or not name:
        return None
    return f"infrahub.{namespace}.{name}"


def attribute_key(name: str) -> str:
    """The key an attribute or relationship is stored under.

    Its own name, made a key; a name that would shadow a descriptor key, or that makes
    no key at all, gets an ``attr_`` prefix.
    """
    key = slug(name)
    if not key or key in RESERVED_KEYS or not key[0].isalpha():
        return f"attr_{key}" if key else "attr_"
    return key


def _suffixed(key: str, suffix: str) -> str:
    return f"{key[: _MAX_SLUG - len(suffix) - 1].rstrip('_')}_{suffix}"


def field_keys(names: Iterable[str]) -> dict[str, str]:
    """A distinct key for each of a kind's attribute and relationship names.

    Each name gets :func:`attribute_key` unless another name makes the same key, as
    ``kind`` and ``attr_kind`` do, or two long names that share their first characters.
    Then the name that is already its own key keeps it (else the first in sorted
    order), and each other one gets a suffix from a hash of its name. The choice does
    not depend on the order the schema lists the names in, so a stored mapping's keys
    stay put.
    """
    groups: dict[str, list[str]] = {}
    for name in dict.fromkeys(names):
        groups.setdefault(attribute_key(name), []).append(name)
    taken = set(groups)
    keys: dict[str, str] = {}
    for key, group in groups.items():
        ordered = sorted(group, key=lambda name: (name != key, name))
        keys[ordered[0]] = key
        for name in ordered[1:]:
            digest = hashlib.sha256(name.encode()).hexdigest()
            size = 8
            candidate = _suffixed(key, digest[:size])
            while candidate in taken and size < len(digest):
                size += 1
                candidate = _suffixed(key, digest[:size])
            taken.add(candidate)
            keys[name] = candidate
    return keys
