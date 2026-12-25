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

WAIT = "wait"  # to be added
ADDED = "added"  # done: never added again, also when the owner takes it out of the playlist
GIVEN_UP = "given_up"

ADD_TRIES = 5
PUT_OFFS = 10  # (about a week)
IDS_KEPT = 20


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.playlist_id: str = raw.get("playlist_id", "")
        # {song: t title, a singers, r release, y year, ids (the first is the one to add, or added), bad IDs
        #  refused, at, old, s status, w failed adds, p passing problems (since when), next, why, told}
        self.songs: dict[str, dict[str, Any]] = raw.get("songs", {})
        for song in self.songs.values():  # written on 2026-12-25, when songs were searched for first
            if song["s"] == "found":
                song["s"] = WAIT
            if song.get("id") in song["ids"]:
                song["ids"].sort(key=lambda i: i != song["id"])
            if "n" in song:
                song.pop("next", None)
            for field in ("id", "n", "direct"):
                song.pop(field, None)
        self.day: dict[str, Any] = raw.get("day", {})  # what was used of today's allowance
        self.last_added: str = raw.get("last_added", "")
        self.told: dict[str, str] = raw.get("told", {})  # {problem: when it was last reported}

    def save(self) -> None:
        atomic_write_json(self.path, {"version": 1, "playlist_id": self.playlist_id, "songs": self.songs,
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
        """Take over the songs noted by the notifier. A song that is on several releases is one song."""
        new = 0
        # (by ID, too: the same video may be credited differently on another release)
        by_id = {i: s for s in self.songs.values() for i in (*s["ids"], *s.get("bad", ()))}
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
                if not old and known["s"] == WAIT:
                    known["old"] = False
                if song["id"] not in (*known["ids"], *known.get("bad", ())) and known["s"] != ADDED and len(known["ids"]) < IDS_KEPT:
                    known["ids"].append(song["id"])
                    by_id[song["id"]] = known
                    if known["s"] == GIVEN_UP:  # out again on another release: another chance
                        known.update(s=WAIT, r=release["title"], at=release["at"], old=old)
                        for field in ("w", "p", "since", "next", "why", "told"):
                            known.pop(field, None)
        return new

    def due(self, now: datetime) -> list[dict[str, Any]]:
        """New songs first (the oldest of them first), then the back catalogue from the latest year backwards;
        in both, those that failed before come last, so that they cannot hold the others back."""
        songs = [s for s in self.songs.values() if s["s"] == WAIT and (parse_iso(s.get("next")) or now) <= now]
        return sorted(songs, key=lambda s: (s["old"], s.get("w", 0) + s.get("p", 0),
                                            *((-(s.get("y") or 0), s["r"]) if s["old"] else (0, s["at"])), s["t"]))

    def put_off(self, song: dict[str, Any], why: str, now: datetime) -> None:
        """Try again in some hours: one song that always fails must not hold the others back."""
        song["p"] = song.get("p", 0) + 1
        song.setdefault("since", iso(now))
        song["next"] = iso(now + timedelta(hours=min(2 ** min(song["p"], 5), 24)))
        self._judge(song, why)

    def not_added(self, song: dict[str, Any], why: str, now: datetime) -> None:
        song["w"] = song.get("w", 0) + 1
        song.setdefault("since", iso(now))
        song["next"] = iso(now + timedelta(days=1))
        self._judge(song, why)

    def _judge(self, song: dict[str, Any], why: str) -> None:
        """Give an ID up that failed again and again, while other songs could be added (in a later run than
        its first failure: adding may have broken down in the middle of that one)."""
        if (song.get("w", 0) >= ADD_TRIES or song.get("p", 0) >= PUT_OFFS) and self.last_added > song["since"]:
            self._refused(song, why)

    def _refused(self, song: dict[str, Any], why: str) -> None:
        """This ID is of no use; perhaps the song has another one, from another release."""
        song["bad"] = [*song.get("bad", ()), song["ids"].pop(0)]
        for field in ("w", "p", "since", "next"):
            song.pop(field, None)
        if not song["ids"]:
            song.update(s=GIVEN_UP, why=why)


def next_reset(now: datetime) -> datetime:
    """The next midnight in California."""
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), PACIFIC).astimezone(timezone.utc)
