"""Notes the songs of the releases found, for the playlist (imas_playlist), which is a program of its own.

``songs_pool.json`` holds the songs of new releases (written by ``run``), ``songs_existing.json`` those that
were out before (written by ``pool-existing``). Each file has one writer, and imas_playlist only reads them.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import Release, Track
from .songs import why_not
from .state import atomic_write_json, iso, norm_title, parse_iso
from .ytm_client import ATV, FetchError, YTMClient

log = logging.getLogger(__name__)

NEW_FILE = "songs_pool.json"
EXISTING_FILE = "songs_existing.json"
KEEP = timedelta(days=180)  # (the playlist has read them long before)
ASK_AGAIN = timedelta(hours=2)
# A song without an Art Track for this long is noted with the ID of its music video, if it has one.
GIVE_UP = timedelta(days=14)
RESOLVED_PER_RUN = 5


def _song(title: str, artists: list[str], video_id: str) -> dict[str, Any]:
    return {"title": title, "artists": artists, "id": video_id}


def _has_song_id(track: Track) -> bool:
    return bool(track.video_id) and track.video_type == ATV


def _find(todo: dict[str, Any], listed: list[dict[str, Any]]) -> str | None:
    """The Art Track of a track in the album's own playlist: at the same place, else the only one so titled."""
    title = norm_title(todo["title"])
    same = [t for t in listed if norm_title(t.get("title")) == title]
    at_place = listed[todo["i"]] if len(listed) == todo["of"] else None
    if at_place not in same:
        at_place = same[0] if len(same) == 1 else None
    if at_place is None or at_place.get("videoType") != ATV or not at_place.get("videoId"):
        return None
    return str(at_place["videoId"])


class SongPool:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.releases: dict[str, dict[str, Any]] = {}
        if path.exists():
            self.releases = dict(json.loads(path.read_text(encoding="utf-8"))["releases"])

    def save(self) -> None:
        atomic_write_json(self.path, {"version": 1, "releases": self.releases})

    def add(self, release: Release, now: datetime) -> None:
        """Note the songs of a release (not its game-size, off-vocal and spoken tracks)."""
        if release.browse_id in self.releases:
            return
        entry: dict[str, Any] = {"title": release.title, "year": release.year, "at": iso(now), "songs": []}
        todo = []
        credit = [str(a["name"]) for a in release.artists if a.get("name")]
        for i, track in enumerate(release.tracks):
            if why_not(track.title):
                continue
            artists = track.artists or credit
            if _has_song_id(track):
                entry["songs"].append(_song(track.title, artists, str(track.video_id)))
            else:  # an album lists the music video of its lead song instead of the song
                todo.append({"title": track.title, "artists": artists, "mv": track.video_id,
                             "i": i, "of": len(release.tracks)})
        if todo:
            entry.update(todo=todo, list=release.audio_playlist_id)
        self.releases[release.browse_id] = entry

    def _resolve(self, bid: str, client: YTMClient, now: datetime, *, old: bool) -> bool:
        """Look up the IDs of the songs of a release noted without one. False when YouTube Music did not answer."""
        entry = self.releases[bid]
        entry["asked"] = iso(now)
        answered = True
        listed: list[dict[str, Any]] = []
        if entry.get("list"):
            try:
                listed = client.playlist_tracks(entry["list"])
            except FetchError as exc:
                log.info("could not read the songs of %s: %s", bid, exc)
                answered = False
        # (the song of an old release will not appear any more)
        over = now - (parse_iso(entry["at"]) or now) >= GIVE_UP or (old and answered)
        left = []
        for todo in entry["todo"]:
            video_id = _find(todo, listed) or (todo["mv"] if over else None)
            if video_id:
                entry["songs"].append(_song(todo["title"], todo["artists"], video_id))
            elif not over:
                left.append(todo)
            else:
                log.warning("no ID for %s (%s): not noted for the playlist", todo["title"], bid)
        entry["todo"] = left
        if not left:
            for key in ("todo", "list", "asked"):
                entry.pop(key, None)
        return answered

    def resolve(self, client: YTMClient, now: datetime, *, old: bool = False) -> None:
        """...of all releases, each at most every ASK_AGAIN and only a few in one run."""
        failed = 0
        due = [b for b, e in self.releases.items() if e.get("todo")
               and now - (parse_iso(e.get("asked")) or now - ASK_AGAIN) >= ASK_AGAIN]
        for bid in due[:RESOLVED_PER_RUN]:
            failed = 0 if self._resolve(bid, client, now, old=old) else failed + 1
            if failed >= 2:
                break

    def prune(self, now: datetime) -> None:
        self.releases = {b: e for b, e in self.releases.items()
                         if e.get("todo") or now - (parse_iso(e["at"]) or now) < KEEP}


def note_new_songs(state_dir: Path, releases: list[Release], now: datetime) -> None:
    """Asks YouTube Music nothing, so that it cannot delay the notifications (see resolve_new_songs)."""
    if releases:
        pool = SongPool(state_dir / NEW_FILE)
        for release in releases:
            pool.add(release, now)
        pool.prune(now)
        pool.save()


def resolve_new_songs(state_dir: Path, client: YTMClient, now: datetime) -> None:
    pool = SongPool(state_dir / NEW_FILE)
    if any(e.get("todo") for e in pool.releases.values()):
        pool.resolve(client, now)
        pool.save()
