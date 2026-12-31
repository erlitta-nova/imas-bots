"""What became of each song: ``playlist.json``, written by this program only."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from imas_ytm.state import atomic_write_json, iso, parse_iso

PACIFIC = ZoneInfo("America/Los_Angeles")  # Google counts its days there

WAIT = "wait"  # to be added
ADDED = "added"  # done: never added again, also when the owner takes it out of the playlist
SAME = "same"  # left out: the same song by the same singers is in the playlist ("as")
GIVEN_UP = "given_up"

ADD_TRIES = 5
PUT_OFFS = 10  # (about a week)


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.playlist_id: str = raw.get("playlist_id", "")
        # {video: t title, a singers, r release, y year, at, old, s status, as (the same one), w failed adds,
        #  p passing problems (since when), next, why, told}
        self.songs: dict[str, dict[str, Any]] = raw.get("songs", {})
        if raw.get("version") == 1:
            # Until 2026-12-31 the videos of a song credited alike were one entry, "ids" (the first one added, or
            # to be added). The others are taken in again, now each on its own.
            self.songs = {[*s["ids"], *s.get("bad", ())][0]: {k: v for k, v in s.items() if k not in ("ids", "bad")}
                          for s in self.songs.values()}
        self.day: dict[str, Any] = raw.get("day", {})  # what was used of today's allowance
        self.last_added: str = raw.get("last_added", "")
        self.told: dict[str, str] = raw.get("told", {})  # {problem: when it was last reported}

    def save(self) -> None:
        atomic_write_json(self.path, {"version": 2, "playlist_id": self.playlist_id, "songs": self.songs,
                                      "day": self.day, "last_added": self.last_added, "told": self.told})

    # -- allowance --------------------------------------------------------
    def start_day(self, now: datetime) -> None:
        today = now.astimezone(PACIFIC).date().isoformat()
        if self.day.get("date") != today:
            self.day = {"date": today}

    def used(self, what: str) -> int:
        return int(self.day.get(what) or 0)

    def use(self, what: str, amount: int = 1) -> None:
        self.day[what] = self.used(what) + amount

    # -- songs ------------------------------------------------------------
    def take_in(self, releases: dict[str, dict[str, Any]], *, old: bool) -> int:
        """Take over the songs noted by the notifier."""
        new = 0
        # (videos the owner added by hand before they were noted: they count as added, also when taken out since)
        by_hand = {s["as"] for s in self.songs.values() if s["s"] == SAME} - self.songs.keys()
        for release in releases.values():
            for song in release["songs"]:
                known = self.songs.get(song["id"])
                if known is None:
                    new += 1
                    self.songs[song["id"]] = {"t": song["title"], "a": song["artists"], "r": release["title"],
                                              "y": release.get("year"), "at": release["at"], "old": old,
                                              "s": ADDED if song["id"] in by_hand else WAIT}
                elif not old and known["s"] == WAIT:
                    known["old"] = False
        return new

    def due(self, now: datetime) -> list[str]:
        """New songs first (the oldest of them first), then the back catalogue from the latest year backwards;
        in both, those that failed before come last, so that they cannot hold the others back."""
        songs = [(i, s) for i, s in self.songs.items()
                 if s["s"] == WAIT and (parse_iso(s.get("next")) or now) <= now]
        songs.sort(key=lambda e: (e[1]["old"], e[1].get("w", 0) + e[1].get("p", 0),
                                  *((-(e[1].get("y") or 0), e[1]["r"]) if e[1]["old"] else (0, e[1]["at"])), e[1]["t"]))
        return [i for i, _ in songs]

    def _done(self, video_id: str, status: str, **fields: str) -> None:
        song = self.songs[video_id]
        for field in ("w", "p", "since", "next", "why", "told", "as"):
            song.pop(field, None)
        song.update(s=status, **fields)

    def added(self, video_id: str, now: datetime) -> None:
        self._done(video_id, ADDED, on=iso(now))

    def left_out(self, video_id: str, same_as: str) -> None:
        self._done(video_id, SAME, **{"as": same_as})
        self.wake(video_id)

    def wake(self, video_id: str) -> None:
        """This one is of no use: those that were left out for it have their chance."""
        for song in self.songs.values():
            if song.get("as") == video_id:
                del song["as"]
                song["s"] = WAIT

    def release_of(self, video_id: str) -> str:
        return str(self.songs[video_id]["r"]) if video_id in self.songs else "手で足した曲"

    def stands_for(self, video_id: str) -> str | None:
        """The song added that this one is, or was left out for."""
        song = self.songs[video_id]
        if song["s"] == SAME:
            # (one the owner added by hand has no entry; after "use --copy" the other one may be waiting again)
            other = self.songs.get(song["as"])
            return song["as"] if other is None or other["s"] == ADDED else None
        return video_id if song["s"] == ADDED else None

    def put_off(self, video_id: str, why: str, now: datetime) -> None:
        """Try again in some hours: one song that always fails must not hold the others back."""
        song = self.songs[video_id]
        song["p"] = song.get("p", 0) + 1
        song.setdefault("since", iso(now))
        song["next"] = iso(now + timedelta(hours=min(2 ** min(song["p"], 5), 24)))
        self._judge(video_id, why)

    def not_added(self, video_id: str, why: str, now: datetime) -> None:
        song = self.songs[video_id]
        song["w"] = song.get("w", 0) + 1
        song.setdefault("since", iso(now))
        song["next"] = iso(now + timedelta(days=1))
        self._judge(video_id, why)

    def _judge(self, video_id: str, why: str) -> None:
        """Give a song up that failed again and again, while others could be added (in a later run than its
        first failure: adding may have broken down in the middle of that one)."""
        song = self.songs[video_id]
        if (song.get("w", 0) >= ADD_TRIES or song.get("p", 0) >= PUT_OFFS) and self.last_added > song["since"]:
            self._done(video_id, GIVEN_UP, why=why)
            self.wake(video_id)


def next_reset(now: datetime) -> datetime:
    """The next midnight in California."""
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), PACIFIC).astimezone(timezone.utc)
