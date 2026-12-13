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

__all__ = [
    "KIND",
    "RESERVED_KEYS",
    "attribute_key",
    "family_id",
    "slug",
    "split_kind",
]

_RUN = re.compile(r"[^a-z0-9]+")
#: A name that is a key as it stands: Infrahub's longest name, and never two
#: underscores in a row, which :func:`attribute_key` keeps for the keys it makes.
_PLAIN = re.compile(r"^(?=.{1,64}$)[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
#: A kind as Infrahub spells one: a namespace (a capital, then lower case and digits)
#: and a name starting with a capital.
KIND = re.compile(r"^([A-Z][a-z0-9]+)([A-Z][A-Za-z0-9]*)$")
#: Descriptor keys every family carries, which no attribute or relationship may shadow.
RESERVED_KEYS = frozenset(
    {"object_id", "kind", "display_label", "hfid", "created_at", "updated_at"}
)
#: A family id is at most 100 characters; each part is kept well inside that.
_MAX_SLUG = 45
#: Hex digits of a name's SHA-256 a hashed key carries: 128 bits, so no two names a
#: schema can hold share one by chance, and the key stays within 100 characters.
_DIGEST = 32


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

    The name itself when it is a plain key: a letter, then letters and digits in runs
    joined by single underscores. A plain name that would shadow a descriptor key gets
    an ``attr__`` prefix. Any other name (``_x``, ``a__b``, ``9lives``) gets the prefix,
    its slug and a 128-bit hash of the name: ``attr__9lives__1a2b…`` (32 hex digits).

    The key depends on the name alone, so discovery and the bindings always agree, and
    no two names share one: a plain key has no double underscore, a prefixed plain name
    has one, and a hashed key has two. Two hashed keys could share one only through a
    128-bit hash collision; the provider leaves the second name out should that happen.
    """
    if _PLAIN.match(name):
        return f"attr__{name}" if name in RESERVED_KEYS else name
    digest = hashlib.sha256(name.encode()).hexdigest()[:_DIGEST]
    return f"attr__{slug(name) or 'x'}__{digest}"
