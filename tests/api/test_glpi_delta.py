# SPDX-FileCopyrightText: 2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""GLPI delta reads: GLPI's clock, UTC markers and the ``date_mod`` prefixes.

The provider-level tests (requests, markers on descriptors) are in
``test_glpi_inventory_provider.py``; these check the reasoning in ``delta.py``: that a
change written after a marker always falls under one of the prefixes a later read asks
for, whatever zone GLPI runs in and across daylight-saving changes.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from zoneinfo import ZoneInfo

import pytest

from hegemony_inventory_glpi import delta
from hegemony_inventory_glpi.delta import (
    MAX_PREFIXES,
    STAMP_FORMAT,
    GlpiClock,
    covering_prefixes,
    parse_marker,
)

GRACE = 300


def _date_header(utc: datetime) -> str:
    return format_datetime(utc.replace(tzinfo=UTC), usegmt=True)


def _local(utc: datetime, zone: ZoneInfo) -> str:
    """The ``date_mod`` GLPI writes at ``utc`` in ``zone``: wall-clock time, no zone."""
    return utc.replace(tzinfo=UTC).astimezone(zone).strftime(STAMP_FORMAT)


def _clock(utc: datetime, zone: ZoneInfo) -> GlpiClock:
    """GLPI's clock at ``utc``, read the way the provider reads it."""
    clock = GlpiClock.read(_local(utc, zone), _date_header(utc))
    assert clock is not None
    return clock


def _covered(stamp: str, prefixes: tuple[str, ...] | None) -> bool:
    return prefixes is None or any(stamp.startswith(prefix) for prefix in prefixes)


# -- GLPI's clock ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "date", "offset"),
    [
        ("2026-12-12 13:00:00", "Sat, 12 Dec 2026 13:00:00 GMT", timedelta(0)),
        ("2026-12-12 14:00:00", "Sat, 12 Dec 2026 13:00:00 GMT", timedelta(hours=1)),
        # Kathmandu, +05:45; Newfoundland, -03:30.
        ("2026-12-12 18:45:00", "Sat, 12 Dec 2026 13:00:00 GMT", timedelta(hours=5, minutes=45)),
        ("2026-12-12 09:30:00", "Sat, 12 Dec 2026 13:00:00 GMT", -timedelta(hours=3, minutes=30)),
        # The Date header is written a moment after glpi_currenttime: rounded away.
        ("2026-12-12 14:00:00", "Sat, 12 Dec 2026 13:00:41 GMT", timedelta(hours=1)),
        # Kiribati, +14, across the date line.
        ("2026-12-13 03:00:00", "Sat, 12 Dec 2026 13:00:00 GMT", timedelta(hours=14)),
    ],
)
def test_the_offset_comes_from_glpis_own_two_clocks(current, date, offset):
    clock = GlpiClock.read(current, date)
    assert clock is not None
    assert clock.offset == offset
    assert clock.now_utc == datetime(2026, 12, 12, 13, 0)


@pytest.mark.parametrize(
    ("current", "date"),
    [
        (None, "Sat, 12 Dec 2026 13:00:00 GMT"),
        ("2026-12-12T13:00:00", "Sat, 12 Dec 2026 13:00:00 GMT"),
        ("2026-02-30 13:00:00", "Sat, 12 Dec 2026 13:00:00 GMT"),
        ("2026-12-12 13:00:00", None),
        ("2026-12-12 13:00:00", "yesterday"),
        # A Date with no zone cannot be UTC for certain.
        ("2026-12-12 13:00:00", "Sat, 12 Dec 2026 13:00:00 -0000"),
        # Further from UTC than any zone: a broken clock, not an offset.
        ("2026-12-14 13:00:00", "Sat, 12 Dec 2026 13:00:00 GMT"),
    ],
)
def test_a_clock_that_cannot_be_read_is_none(current, date):
    assert GlpiClock.read(current, date) is None


def test_markers_are_utc_and_never_past_glpis_now():
    clock = GlpiClock.read("2026-12-12 14:00:00", "Sat, 12 Dec 2026 13:00:00 GMT")
    assert clock is not None
    assert clock.marker("2026-12-01 10:00:00") == "2026-12-01T09:00:00Z"
    # A date_mod in the future (the API takes one on add) does not carry the marker
    # past every change still to come.
    assert clock.marker("2099-01-01 00:00:00") == "2026-12-12T13:00:00Z"
    for unreadable in (None, "", "2026-12-01", "2026-12-01 25:00:00", 20261201):
        assert clock.marker(unreadable) is None
    # Markers sort as text in time order.
    assert parse_marker(clock.marker("2026-12-01 10:00:00")) == datetime(2026, 12, 1, 9, 0)


def test_a_marker_glpis_clock_has_not_reached_reads_everything():
    """GLPI's clock went back since the marker was written: nothing can be bounded."""
    clock = GlpiClock.read("2026-12-12 14:00:00", "Sat, 12 Dec 2026 13:00:00 GMT")
    assert clock is not None
    assert clock.prefixes_since("2026-12-12T13:00:01Z", GRACE) is None
    assert clock.prefixes_since("2026-12-12T13:00:00Z", GRACE) is not None
    for foreign in ("2026-12-12 13:00:00", "2026-12-12T13:00:00+00:00", "x", ""):
        assert clock.prefixes_since(foreign, GRACE) is None


def test_the_look_back_covers_grace_and_daylight_saving():
    clock = GlpiClock.read("2026-12-12 14:00:00", "Sat, 12 Dec 2026 13:00:00 GMT")
    assert clock is not None
    prefixes = clock.prefixes_since("2026-12-12T12:00:00Z", 0)
    # 12:00 UTC is 13:00 local; two hours before it is 11:00.
    assert prefixes is not None
    assert _covered("2026-12-12 11:00:00", prefixes)
    assert not _covered("2026-12-12 10:59:59", prefixes)
    # Up to a day past GLPI's now, for web servers whose clocks run apart.
    assert _covered("2026-12-13 14:00:00", prefixes)


# -- Prefixes -------------------------------------------------------------------------


def _stamps_between(lower: datetime, upper: datetime, count: int, rng: random.Random):
    span = int((upper - lower).total_seconds())
    yield lower
    yield upper
    for _ in range(count):
        yield lower + timedelta(seconds=rng.randint(0, span))


@pytest.mark.parametrize(
    ("lower", "upper"),
    [
        ("2026-12-10 08:41:07", "2026-12-11 09:00:00"),
        ("2026-12-31 22:41:07", "2028-01-01 23:00:00"),
        ("2028-02-28 23:59:59", "2028-03-01 00:00:00"),
        ("2026-03-29 00:41:07", "2026-03-30 23:00:00"),
        ("2026-09-30 23:00:00", "2026-10-02 01:00:00"),
        ("1999-12-31 23:59:59", "2026-12-13 09:00:00"),
        ("2026-12-12 09:00:00", "2026-12-12 09:00:00"),
    ],
)
def test_prefixes_cover_every_time_in_the_range(lower, upper):
    prefixes = covering_prefixes(lower, upper)
    assert prefixes is not None
    assert len(prefixes) <= MAX_PREFIXES
    low = datetime.strptime(lower, STAMP_FORMAT)
    high = datetime.strptime(upper, STAMP_FORMAT)
    for stamp in _stamps_between(low, high, 2000, random.Random(lower)):
        assert _covered(stamp.strftime(STAMP_FORMAT), prefixes), (stamp, prefixes)


def test_prefixes_leave_out_what_is_well_before_the_range():
    prefixes = covering_prefixes("2026-12-10 08:41:07", "2026-12-11 09:00:00")
    assert prefixes == (
        "2026-12-10 08",
        "2026-12-10 09",
        "2026-12-10 1",
        "2026-12-10 2",
        "2026-12-11",
    )
    assert not _covered("2026-12-10 07:59:59", prefixes)
    assert covering_prefixes("2026-12-11 00:00:00", "2026-12-10 00:00:00") is None


def test_prefixes_cover_random_ranges():
    rng = random.Random(20261212)
    start = datetime(1990, 1, 1)
    for _ in range(300):
        low = start + timedelta(seconds=rng.randint(0, 40 * 365 * 86400))
        high = low + timedelta(seconds=rng.choice([60, 3600, 86400, 40 * 86400, 900 * 86400]))
        prefixes = covering_prefixes(low.strftime(STAMP_FORMAT), high.strftime(STAMP_FORMAT))
        assert prefixes is not None
        assert len(prefixes) <= MAX_PREFIXES
        for stamp in _stamps_between(low, high, 50, rng):
            assert _covered(stamp.strftime(STAMP_FORMAT), prefixes), (low, high, prefixes)


# -- No change is missed, in any zone, across daylight saving ---------------------------

#: UTC, a zone with no daylight saving off UTC by a fraction of an hour, two common
#: daylight-saving zones, one shifting half an hour and the one shifting two hours.
ZONES = (
    "UTC",
    "Asia/Kathmandu",
    "Europe/Prague",
    "America/New_York",
    "Australia/Lord_Howe",
    "Antarctica/Troll",
)


def _transitions(zone: ZoneInfo, year: int) -> list[datetime]:
    """The UTC hours in ``year`` at which ``zone``'s offset changes."""
    found = []
    at = datetime(year, 1, 1)
    previous = at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    while at.year == year:
        at += timedelta(hours=1)
        offset = at.replace(tzinfo=UTC).astimezone(zone).utcoffset()
        if offset != previous:
            found.append(at)
            previous = offset
    return found or [datetime(year, 6, 1)]


def _misses(zone_name: str) -> list[tuple[datetime, ...]]:
    """Every (write, read, change, now) around ``zone``'s changes where one is missed.

    A row is written at ``write`` and read at ``read``; its marker is the platform's
    ``since``. A change is stamped at ``change``, no earlier than the read less the
    grace a write may take; a delta read at ``now`` must ask for a prefix it falls
    under.
    """
    zone = ZoneInfo(zone_name)
    quarter = timedelta(minutes=15)
    missed = []
    for transition in _transitions(zone, 2026):
        # Every half hour from four hours before the change to four after, and a
        # write a minute before it read a minute after it: the tightest case.
        writes = [transition + step * quarter for step in range(-16, 17, 2)]
        for write in [*writes, transition - timedelta(minutes=1)]:
            for read in (
                write,
                write + timedelta(minutes=2),
                write + quarter,
                write + timedelta(hours=1),
                write + 12 * quarter,
            ):
                marker = _clock(read, zone).marker(_local(write, zone))
                assert marker is not None
                for later in (0, 1, 4, 8, 12, 16):
                    change = read - timedelta(seconds=GRACE) + later * quarter
                    stamp = _local(change, zone)
                    for now in (
                        max(change, read),
                        max(change, read) + timedelta(hours=1),
                        max(change, read) + timedelta(hours=3),
                        max(change, read) + timedelta(days=182),
                    ):
                        prefixes = _clock(now, zone).prefixes_since(marker, GRACE)
                        if not _covered(stamp, prefixes):
                            missed.append((write, read, change, now))
    return missed


@pytest.mark.parametrize("zone", ZONES)
def test_a_change_after_the_marker_is_always_asked_for(zone):
    assert _misses(zone) == []


@pytest.mark.parametrize(
    ("zone", "allowance"),
    [("Europe/Prague", timedelta(0)), ("Antarctica/Troll", timedelta(hours=1))],
)
def test_a_smaller_allowance_than_the_zones_shift_misses_a_change(zone, allowance, monkeypatch):
    """The walk above is sharp: an allowance under the zone's shift misses a change."""
    monkeypatch.setattr(delta, "CLOCK_ALLOWANCE", allowance)
    assert _misses(zone)


def test_the_marker_of_a_read_is_never_later_than_the_read():
    """What the bound rests on: a summer stamp read just after clocks go back.

    Converted with the winter offset, 02:59 summer time would be 01:59 UTC, an hour
    after the read at 01:01 UTC; the marker is held at the read instead.
    """
    zone = ZoneInfo("Europe/Prague")
    write, read = datetime(2026, 10, 25, 0, 59), datetime(2026, 10, 25, 1, 1)
    assert _local(write, zone) == "2026-10-25 02:59:00"
    assert _clock(read, zone).marker(_local(write, zone)) == "2026-10-25T01:01:00Z"
