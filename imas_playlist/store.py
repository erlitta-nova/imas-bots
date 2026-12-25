"""What became of each song: ``playlist.json``, written by this program only."""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from imas_ytm.songs import song_key
from imas_ytm.state import atomic_write_json, iso, parse_iso

PACIFIC = ZoneInfo("America/Los_Angeles")  # Google counts its days there

WAIT = "wait"  # to be searched for
FOUND = "found"  # to be added
ADDED = "added"  # done: never added again, also when the owner takes it out of the playlist
GIVEN_UP = "given_up"

# After a search that did not find it. A new song may take days to show up in searches.
NEW_DELAYS = [timedelta(hours=h) for h in (1, 5, 12, 24, 48, 96)]
OLD_DELAYS = [timedelta(days=1), timedelta(days=3)]
ADD_TRIES = 5
PUT_OFFS = 10  # (about a week)
IDS_KEPT = 20


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.playlist_id: str = raw.get("playlist_id", "")
        # {song: t title, a singers, r release, y year, ids, bad IDs refused, at, old, s status, n failed searches, w failed
        #  adds, p passing problems (since when), next, id the one found, direct not found by a search, why, told}
        self.songs: dict[str, dict[str, Any]] = raw.get("songs", {})
        self.albums: list[str] = raw.get("albums", [])  # releases whose title was searched for
        self.day: dict[str, Any] = raw.get("day", {})  # what was used of today's allowance
        self.last_added: str = raw.get("last_added", "")
        self.told: dict[str, str] = raw.get("told", {})  # {problem: when it was last reported}

    def save(self) -> None:
        atomic_write_json(self.path, {"version": 1, "playlist_id": self.playlist_id, "songs": self.songs,
                                      "albums": self.albums, "day": self.day,
                                      "last_added": self.last_added, "told": self.told})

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
        """Take over the songs noted by the notifier. A song that is on several releases is one song."""
        new = 0
        # (by ID, too: the same video may be credited differently on another release)
        by_id = {i: s for s in self.songs.values() for i in (*s["ids"], *s.get("bad", ()), s.get("id")) if i}
        for release in releases.values():
            for song in release["songs"]:
                key = song_key(song["title"], song["artists"])
                known = self.songs.get(key) or by_id.get(song["id"])
                if known is None:
                    new += 1
                    self.songs[key] = {"t": song["title"], "a": song["artists"], "r": release["title"],
                                       "y": release.get("year"), "ids": [song["id"]], "at": release["at"],
                                       "old": old, "s": WAIT}
                    by_id[song["id"]] = self.songs[key]
                    continue
                if not old and known["s"] in (WAIT, FOUND):
                    known["old"] = False
                if song["id"] not in (*known["ids"], *known.get("bad", ())) and known["s"] != ADDED and len(known["ids"]) < IDS_KEPT:
                    known["ids"].append(song["id"])
                    by_id[song["id"]] = known
                    if known["s"] == GIVEN_UP:  # out again on another release: another chance
                        known.update(s=WAIT, r=release["title"], at=release["at"], old=old)
                        for field in ("n", "w", "p", "since", "next", "id", "direct", "why", "told"):
                            known.pop(field, None)
        return new

    def due(self, status: str, now: datetime) -> list[dict[str, Any]]:
        """New songs first (the oldest of them first), then the back catalogue: what was not tried yet
        first, from the latest year backwards."""
        songs = [s for s in self.songs.values()
                 if s["s"] == status and (parse_iso(s.get("next")) or now) <= now]
        return sorted(songs, key=lambda s: (s["old"], s.get("n", 0), -(s.get("y") or 0), s["r"], s["t"])
                      if s["old"] else (False, 0, 0, s["at"], s["t"]))

    def not_found(self, song: dict[str, Any], now: datetime) -> None:
        song["n"] = song.get("n", 0) + 1
        delays = OLD_DELAYS if song["old"] else NEW_DELAYS
        if song["n"] > len(delays):
            # Not every song shows up in searches: then by the ID that was noted.
            song.update(s=FOUND, id=song["ids"][0], direct=True)
            for field in ("next", "p", "since"):  # (failed searches are no failed adds)
                song.pop(field, None)
        else:
            song["next"] = iso(now + delays[song["n"] - 1])

    def put_off(self, song: dict[str, Any], now: datetime) -> None:
        """Try again in some hours: one song that always fails must not hold the others back."""
        song["p"] = song.get("p", 0) + 1
        song.setdefault("since", iso(now))
        song["next"] = iso(now + timedelta(hours=min(2 ** song["p"], 24)))

    def not_added(self, song: dict[str, Any], why: str, now: datetime) -> None:
        song["w"] = song.get("w", 0) + 1
        song["next"] = iso(now + timedelta(days=1))
        if song["w"] >= ADD_TRIES:
            self.refused(song, why)

    def hopeless(self, song: dict[str, Any]) -> bool:
        """It failed again and again, while other songs could be added."""
        return song.get("p", 0) >= PUT_OFFS and self.last_added >= song["since"]

    def refused(self, song: dict[str, Any], why: str) -> None:
        """This ID is of no use; perhaps the song has another one, from another release."""
        song["bad"] = [*song.get("bad", ()), song["id"]]
        song["ids"] = [i for i in song["ids"] if i != song["id"]]
        for field in ("n", "w", "p", "since", "next"):
            song.pop(field, None)
        if song["ids"] and song.get("direct"):
            song.update(s=FOUND, id=song["ids"][0])
        elif song["ids"]:
            song.pop("id")
            song["s"] = WAIT
        else:
            song.update(s=GIVEN_UP, why=why)


def next_reset(now: datetime) -> datetime:
    """The next midnight in California."""
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), PACIFIC).astimezone(timezone.utc)
