"""Which sources to poll on this run.

Every artist channel contributes two sources (its "singles" and "albums" tab);
every search query is one source. Each source has a polling interval that
depends on whether the channel is a group (brand/unit) or a solo (idol/other)
channel and whether it released anything recently. Each run polls the sources
that are due, most overdue first, up to a request budget.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import Artist, Settings
from .relevance import idol_brands
from .state import ScheduleState, iso, parse_iso
from .ytm_client import TABS

JST = timezone(timedelta(hours=9))


def jst_year(now: datetime) -> int:
    return now.astimezone(JST).year


@dataclass(frozen=True)
class Source:
    key: str  # "UC...:singles" | "UC...:albums" | "search:<query>"
    kind: str  # "artist" | "search"
    name: str
    artist: Artist | None = None
    tab: str | None = None
    query: str | None = None
    idol: bool = False  # a search for an idol's name: most of its hits are other artists'

    @property
    def is_group(self) -> bool:
        return (self.kind == "search" and not self.idol) or (self.artist is not None and self.artist.is_group)

    def limit(self, settings: Settings) -> int:
        """Hits asked for in a search (YouTube Music answers 20 per request)."""
        return min(settings.search_limit, 20) if self.idol else settings.search_limit

    def cost(self, settings: Settings) -> int:
        """Rough number of HTTP requests one poll of this source costs."""
        if self.kind == "search":
            return max(1, math.ceil(self.limit(settings) / 20))
        return 1


def build_sources(artists: list[Artist], settings: Settings) -> list[Source]:
    sources: list[Source] = []
    for artist in artists:
        if not artist.poll:
            continue
        for tab in TABS:
            sources.append(Source(key=f"{artist.id}:{tab}", kind="artist", name=artist.name, artist=artist, tab=tab))
    for query in settings.search_queries:
        sources.append(Source(key=f"search:{query}", kind="search", name=f"検索「{query}」", query=query))
    return sources + idol_searches(artists, settings)


def idol_searches(artists: list[Artist], settings: Settings) -> list[Source]:
    """One search per idol, whether their channel is polled or not: any of them may sing a song that it does
    not list."""
    if not settings.search_idol_names:
        return []
    names = [n for n in idol_brands(settings, artists) if n not in settings.search_queries]
    return [Source(key=f"search:{q}", kind="search", name=f"検索「{q}」", query=q, idol=True) for q in names]


def _slot(when: datetime, interval: int) -> int:
    """Intervals counted from midnight in Japan, where releases come out at 0:00."""
    local = when.astimezone(JST)
    return (local.date().toordinal() * 1440 + local.hour * 60 + local.minute) // max(interval, 1)


RETRY_AFTER_ERROR_MIN = 60  # a failed poll is retried after 1 h, 2 h, 4 h, ... (at most the normal interval)
# A source polled before whose last poll a lost cache forgot is due once per interval, in a window as
# long as the time between runs (30 min cron) at a point of the interval set by its key.
LOST_WINDOW_MIN = 30


def interval_minutes(source: Source, entry: dict, settings: Settings, now: datetime) -> int:
    interval = _base_interval(source, entry, settings, now)
    errors = int(entry.get("errors") or 0)
    if errors > 0:
        # One transient error must not cost a whole interval (48 h for a missing solo albums tab).
        interval = min(interval, RETRY_AFTER_ERROR_MIN * 2 ** min(errors - 1, 10))
    return interval


def _base_interval(source: Source, entry: dict, settings: Settings, now: datetime) -> int:
    if source.kind == "search":
        return settings.interval_minutes("search_idol" if source.idol else "search")
    if entry.get("missing"):
        # A unit without an albums tab, or an idol who has not debuted there yet, gets one some
        # day, and its first release is exactly what should be announced: keep checking at the
        # dormant pace (hours) rather than weekly. It costs a few hundred requests a day.
        group = "group" if source.is_group else "solo"
        return min(settings.interval_minutes("missing_tab"), settings.interval_minutes(f"dormant_{group}_{source.tab}"))
    latest = entry.get("latest_year")
    active = latest is None or int(latest) >= jst_year(now) - settings.active_within_years
    group = "group" if source.is_group else "solo"
    return settings.interval_minutes(f"{'active' if active else 'dormant'}_{group}_{source.tab}")


def spin(key: str, now: datetime) -> bytes:
    """A tie-break that changes every run: ties (a lost cache makes every source equally urgent)
    are not settled by the order of artists.json, so no fixed set of dead channels leads every run."""
    return hashlib.sha1(f"{key}|{now.isoformat()[:16]}".encode()).digest()


def _lost_elapsed(key: str, now: datetime, interval: int) -> float:
    """Minutes since an assumed last poll, for a source whose last poll is unknown (a lost cache):
    spread over its interval by its key and advancing with the clock, so such sources keep their
    usual pace instead of all crowding the first runs (or the same ones winning every run)."""
    span = max(interval, 1)
    offset = int.from_bytes(hashlib.sha1(key.encode()).digest()[:4], "big") % span
    return (now.timestamp() / 60.0 + offset) % span


def select_due(
    sources: list[Source],
    schedule: ScheduleState,
    settings: Settings,
    now: datetime,
    *,
    max_calls: int | None,
    force_all: bool = False,
    known: set[str] | frozenset[str] = frozenset(),
) -> list[Source]:
    """Pick the sources to poll now, most urgent first, within the request budget. ``known``: sources
    polled before (seen.json), so one without a last poll in the cache lost it rather than being new."""
    ranked: list[tuple[float, int, bytes, Source]] = []
    for source in sources:
        entry = schedule.sources.get(source.key, {})
        interval = interval_minutes(source, entry, settings, now)
        # ("al": the last poll assumed after a lost cache, until the source is polled again)
        last = parse_iso(entry.get("last")) or parse_iso(entry.get("al"))
        lost = last is None and source.key in known and not force_all
        if lost:
            # A lost cache: a last poll is assumed, spread over the interval by the key, and kept, so the
            # source stays due (and gains urgency) until it is polled, rather than waiting a whole
            # interval more when a run misses its window or the budget drops it.
            base = _base_interval(source, entry, settings, now)
            last = now - timedelta(minutes=_lost_elapsed(source.key, now, base))
            schedule.get(source.key)["al"] = iso(last)
        if force_all or last is None:
            # never polled: as soon as possible (hundreds of new idol searches must not hold up the channels)
            urgency = 0.0 if source.idol else 2.0
        else:
            elapsed = (now - last).total_seconds() / 60.0
            # Scheduled CI runs drift by several minutes; poll a little early rather than a whole run late.
            slack = float(LOST_WINDOW_MIN) if lost else min(10.0, interval / 3.0)
            # An idol search is due from 0:00 in Japan, not an interval after the last time: a song out then
            # is found soon, and before its play counts say that it is an old one.
            base = _base_interval(source, entry, settings, now)
            turned = source.idol and _slot(last, base) != _slot(now, base)
            if elapsed + slack < interval and not turned:
                continue
            # Ranked by the normal interval: a failing source retried early waits behind the
            # sources that are due anyway instead of crowding them out.
            urgency = elapsed / _base_interval(source, entry, settings, now)
        if source.is_group:
            urgency *= 2.0  # brand/unit channels carry most releases; never let solos starve them
        ranked.append((-round(urgency, 6), 0 if source.tab != "albums" else 1, spin(source.key, now), source))
    ranked.sort(key=lambda r: (r[0], r[1], r[2]))

    chosen: list[Source] = []
    budget = max_calls
    for _, _, _, source in ranked:
        cost = source.cost(settings)
        if budget is not None:
            if cost > budget:
                continue
            budget -= cost
        chosen.append(source)
    return chosen
