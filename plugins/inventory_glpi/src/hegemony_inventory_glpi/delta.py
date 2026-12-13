# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Delta reads over GLPI's ``date_mod``, which carries no time zone.

GLPI writes ``date_mod`` as ``YYYY-MM-DD HH:MM:SS`` in the time zone of the session
that reads it (the API user's, or the server's default), and says nothing about which
zone that is. Two things are needed to read "what changed since" safely: a marker the
platform can compare as text across syncs, and a way to ask GLPI for the rows after it.

**GLPI's own clock, never ours.** Every read asks GLPI for its session
(``getFullSession``). Its ``glpi_currenttime`` is GLPI's "now" in the zone ``date_mod``
is written in; the response's HTTP ``Date`` header is the same server's "now" in UTC.
Their difference, rounded to a quarter of an hour (every zone's offset is a multiple of
one), is the zone's current offset. The provider's own clock and zone play no part.

**Markers are UTC.** A row's marker is its ``date_mod`` less that offset, spelled
``YYYY-MM-DDTHH:MM:SSZ``, which sorts as text in time order whatever zone GLPI runs in,
and survives GLPI's zone being changed between two syncs. It is never later than GLPI's
"now": a row added with a ``date_mod`` in the future (the API accepts one on add) must
not carry the platform's highest marker past every change still to come.

**Asking for what changed.** GLPI's list route filters a column only with ``LIKE``, so
"at or after" is asked as a few prefixes of ``date_mod`` (``2026-12-1``,
``2026-12-2``...) that together cover every local time from the marker, less the
look-back below, to a day past GLPI's "now". A prefix covers whole hours, days, months
or years, so a delta read re-reads some rows before the boundary, never fewer.

**Why it cannot miss a change.** Every read takes GLPI's clock before its first page,
and no marker it hands out is later than that moment ``r`` (in UTC, from the ``Date``
header). The platform's ``since`` is the highest of them, so ``since <= r``. A change
that read did not see was committed after the read reached its row, so GLPI stamped it
no earlier than ``r`` less the time a write may take between stamping ``date_mod`` and
committing (``delta_grace_seconds``): at UTC time ``t >= since - grace``. The next read
converts ``since`` back to local time with today's offset, and the change was stamped
with the offset of its own moment; the two differ by at most one daylight-saving shift
(local time repeats when clocks go back). The look-back adds the largest shift any
zone uses, two hours (``Antarctica/Troll``): :data:`CLOCK_ALLOWANCE`. A zone that
changes between syncs moves every ``date_mod`` GLPI reads with it (MariaDB converts its
timestamps to the session's zone), and the offset with them. A marker later than
GLPI's "now" means GLPI's clock went back since; then nothing about it can be trusted,
and the read is a full one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

#: How GLPI spells ``date_mod`` and ``glpi_currenttime``.
STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
#: How this provider spells a marker: UTC, sortable as text.
MARKER_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
#: The largest daylight-saving shift any time zone uses; see the module doc.
CLOCK_ALLOWANCE = timedelta(hours=2)
#: How far past GLPI's "now" a delta read still looks, for web servers whose clocks
#: run slightly apart.
FUTURE_ALLOWANCE = timedelta(days=1)
#: The most ``date_mod`` prefixes one delta read asks for; past it they get coarser.
MAX_PREFIXES = 12
#: Every time zone's offset from UTC is a whole number of these.
_OFFSET_STEP = timedelta(minutes=15)
#: ``date_mod`` as a pattern: ``d`` is a digit, anything else stands for itself.
_TEMPLATE = "dddd-dd-dd dd:dd:dd"
#: The greatest digit each place of a real date can hold (no month 20, no hour 30).
#: A place whose limit depends on the one before (month 1x, day 3x, hour 2x) is
#: narrowed in :func:`_choices`.
_HIGHEST = "9999-19-39 29:59:59"
#: Such a place, the digit before it that narrows it, and the limit it then has.
_NARROWED = {6: ("1", "2"), 9: ("3", "1"), 12: ("2", "3")}
#: Prefix lengths tried, finest first: the hour, the day, the month, the year.
_GRAINS = (13, 10, 7, 4)


def parse_stamp(value: Any) -> datetime | None:
    """A GLPI ``YYYY-MM-DD HH:MM:SS`` as a naive datetime, or ``None``."""
    if not isinstance(value, str) or len(value) != len(_TEMPLATE):
        return None
    try:
        return datetime.strptime(value, STAMP_FORMAT)
    except ValueError:
        return None


def parse_marker(value: Any) -> datetime | None:
    """A marker this provider wrote, as a naive UTC datetime, or ``None``."""
    if not isinstance(value, str) or len(value) != len(_TEMPLATE) + 1:
        return None
    try:
        return datetime.strptime(value, MARKER_FORMAT)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class GlpiClock:
    """GLPI's "now", in its own zone, and that zone's current offset from UTC."""

    now_local: datetime
    offset: timedelta

    @classmethod
    def read(cls, current_time: Any, date_header: str | None) -> GlpiClock | None:
        """The clock from ``glpi_currenttime`` and the HTTP ``Date`` of one response."""
        now_local = parse_stamp(current_time)
        if now_local is None or not date_header:
            return None
        try:
            now_utc = parsedate_to_datetime(date_header)
        except (TypeError, ValueError, IndexError):
            return None
        if now_utc.tzinfo is None:
            return None
        now_utc = now_utc.astimezone(UTC).replace(tzinfo=None)
        steps = round((now_local - now_utc) / _OFFSET_STEP)
        # No zone is more than 14 hours from UTC; anything else is a broken clock.
        if abs(steps) > 14 * 4:
            return None
        return cls(now_local=now_local, offset=steps * _OFFSET_STEP)

    @property
    def now_utc(self) -> datetime:
        return self.now_local - self.offset

    def marker(self, date_mod: Any) -> str | None:
        """The marker of a row with this ``date_mod``: UTC, and never past "now"."""
        stamp = parse_stamp(date_mod)
        if stamp is None:
            return None
        try:
            utc = stamp - self.offset
        except OverflowError:
            return None
        return min(utc, self.now_utc).strftime(MARKER_FORMAT)

    def prefixes_since(self, since: str, grace_seconds: int) -> tuple[str, ...] | None:
        """``date_mod`` prefixes covering every change at or after ``since``.

        ``None`` means read everything: a marker this provider did not write, one GLPI's
        clock has not reached (it went back), or one too old to bound in a few prefixes.
        """
        marker = parse_marker(since)
        if marker is None or marker > self.now_utc:
            return None
        try:
            lower = (
                marker - timedelta(seconds=grace_seconds) - CLOCK_ALLOWANCE + self.offset
            ).strftime(STAMP_FORMAT)
            upper = (self.now_local + FUTURE_ALLOWANCE).strftime(STAMP_FORMAT)
        except (OverflowError, ValueError):
            return None
        return covering_prefixes(lower, upper)


def _choices(prefix: str) -> str:
    """The characters a real ``date_mod`` can hold after ``prefix``."""
    place = len(prefix)
    if _TEMPLATE[place] != "d":
        return _TEMPLATE[place]
    highest = _HIGHEST[place]
    narrowed = _NARROWED.get(place)
    if narrowed and prefix[-1] == narrowed[0]:
        highest = narrowed[1]
    return "0123456789"[: int(highest) + 1]


def _least(prefix: str, length: int) -> str:
    return prefix + _TEMPLATE[len(prefix) : length].replace("d", "0")


def _greatest(prefix: str, length: int) -> str:
    while len(prefix) < length:
        prefix += _choices(prefix)[-1]
    return prefix


def _cover(prefix: str, low: str, high: str, out: list[str], limit: int) -> None:
    """Prefixes under ``prefix`` whose matches include every key in ``[low, high]``.

    Only the lower bound is kept exactly. Keys past ``high`` are later than GLPI's
    "now" and a day, so a prefix that starts in range is taken whole.
    """
    length = len(low)
    least = _least(prefix, length)
    if least > high or len(out) > limit:
        return
    if least >= low:
        out.append(prefix)
        return
    if _greatest(prefix, length) < low:
        return
    for char in _choices(prefix):
        _cover(prefix + char, low, high, out, limit)


def covering_prefixes(lower: str, upper: str) -> tuple[str, ...] | None:
    """At most :data:`MAX_PREFIXES` prefixes whose matches include ``[lower, upper]``.

    Both bounds are ``YYYY-MM-DD HH:MM:SS``. Each grain cuts them to a prefix length and
    covers the keys between exactly; a coarser grain covers more with fewer prefixes.
    ``None`` when even whole years need more.
    """
    if lower > upper:
        return None
    for grain in _GRAINS:
        found: list[str] = []
        _cover("", lower[:grain], upper[:grain], found, MAX_PREFIXES)
        if len(found) <= MAX_PREFIXES:
            return tuple(found)
    return None
