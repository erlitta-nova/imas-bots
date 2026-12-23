from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from imas_ytm.config import Artist, Settings, load_settings  # noqa: E402
from imas_ytm.ytm_client import DEFAULT_PARAMS, SORTED_PARAMS, YTMClient  # noqa: E402

NOW = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)


def cid(n: int | str) -> str:
    """Make a syntactically valid channel id."""
    s = str(n)
    return "UC" + s.rjust(22, "x")


class FakeYT:
    """Stands in for ytmusicapi.YTMusic. Tests mutate the dicts between runs."""

    def __init__(self) -> None:
        self.tabs: dict[tuple[str, str], list[dict[str, Any]] | Exception] = {}
        self.searches: dict[str, list[dict[str, Any]] | Exception] = {}
        self.albums: dict[str, dict[str, Any] | Exception] = {}
        self.songs: dict[str, str] = {}
        # music video id -> its song version (Art Track) id, found by a songs search of its title
        # (an Exception: that search fails); missing: the search finds no song of its release
        self.pairs: dict[str, str | Exception] = {}
        # More songs-search hits (the same song on other releases...), returned when their title is in
        # the query. Every songs search also returns an unrelated hit, as YouTube Music does, unless
        # ``songs_empty`` is set (a soft block answers with nothing).
        self.song_extra: list[dict[str, Any]] = []
        self.songs_empty = False
        self.calls: list[tuple] = []

    def get_artist_albums(self, browse_id: str, params: str, limit: int | None = 100, order=None):
        self.calls.append(("get_artist_albums", browse_id, params))
        channel = browse_id.removeprefix("MPAD")
        tab = next((t for t, p in {**SORTED_PARAMS}.items() if p == params), None)
        if tab is None:
            tab = next(t for t, p in DEFAULT_PARAMS.items() if p == params)
        value = self.tabs.get((channel, tab), KeyError("contents"))
        if isinstance(value, Exception):
            raise value
        return list(value)

    def search(self, query: str, filter: str | None = None, limit: int = 20):
        self.calls.append(("search", query))
        if filter == "songs" and query not in self.searches:
            return self._song_hits(query)
        value = self.searches.get(query, [])
        if isinstance(value, Exception):
            raise value
        return list(value)

    def get_album(self, browse_id: str):
        self.calls.append(("get_album", browse_id))
        value = self.albums.get(browse_id)
        if value is None:
            raise KeyError("contents")
        if isinstance(value, Exception):
            raise value
        return value

    def get_song(self, video_id: str):
        self.calls.append(("get_song", video_id))
        date = self.songs.get(video_id)
        if date is None:
            return {"microformat": {"microformatDataRenderer": {}}}
        return {"microformat": {"microformatDataRenderer": {"publishDate": date, "uploadDate": date}}}

    def _song_hits(self, query: str) -> list[dict[str, Any]]:
        """Songs search: the Art Tracks paired with music videos whose title is in the query, as
        ytmusicapi parses them (the album they belong to included). Like YouTube, a word written
        "-word" excludes every hit that contains it."""
        if self.songs_empty:
            return []
        excluded = [w[1:].casefold() for w in query.split() if w.startswith("-") and len(w) > 1]
        words = " ".join(w for w in query.split() if not w.startswith("-"))

        def matches(title: str) -> bool:
            plain = " ".join(re.sub(r'[-"]+', " ", title).split())
            return bool(plain) and plain in words and not any(x in title.casefold() for x in excluded)

        hits = []
        for bid, alb in self.albums.items():
            if not isinstance(alb, dict):
                continue
            for t in alb.get("tracks") or []:
                song = self.pairs.get(t.get("videoId"))
                if song is None or not t.get("title") or not matches(str(t["title"])):
                    continue
                if isinstance(song, Exception):
                    raise song
                hits.append({"resultType": "song", "videoId": song, "videoType": "MUSIC_VIDEO_TYPE_ATV",
                             "title": t["title"], "album": {"name": alb.get("title"), "id": bid}})
        hits += [h for h in self.song_extra if matches(str(h.get("title") or ""))]
        if words == "THE IDOLM@STER":  # (the songs search canary: like YouTube Music, credited to the idols)
            hits.append({"resultType": "song", "videoId": "canary_song", "videoType": "MUSIC_VIDEO_TYPE_ATV",
                         "title": "THE IDOLM@STER", "album": {"name": "THE IDOLM@STER", "id": "MPREb_canary_song"},
                         "artists": [{"name": "天海春香"}, {"name": "如月千早"}]})
        hits.append({"resultType": "song", "videoId": "unrelated_song", "videoType": "MUSIC_VIDEO_TYPE_ATV",
                     "title": "an unrelated song", "album": {"name": "elsewhere", "id": "MPREb_elsewhere"},
                     "artists": [{"name": "someone else", "id": "UCsomeoneelse"}]})
        return hits

    def count(self, name: str) -> int:
        return sum(1 for c in self.calls if c[0] == name)


def item(bid: str, title: str, year: int | None = 2026, kind: str = "シングル", artists=None) -> dict[str, Any]:
    d: dict[str, Any] = {"browseId": bid, "title": title, "type": kind, "thumbnails": [{"url": "https://t/" + bid, "width": 226, "height": 226}]}
    if year is not None:
        d["views"] = f"{year}年"
    if artists is not None:
        d["artists"] = artists
    return d


def album(
    bid: str,
    title: str,
    artists: list[dict[str, Any]],
    *,
    year: int | None = 2026,
    tracks: list[dict[str, Any]] | None = None,
    kind: str = "シングル",
) -> dict[str, Any]:
    tracks = tracks if tracks is not None else [
        {"title": title, "videoId": "v_" + bid, "videoType": "MUSIC_VIDEO_TYPE_ATV", "duration": "3:30", "artists": artists}
    ]
    d: dict[str, Any] = {
        "title": title,
        "type": kind,
        "artists": artists,
        "trackCount": len(tracks),
        "tracks": tracks,
        "audioPlaylistId": "OLAK5uy_" + bid,
        "thumbnails": [
            {"url": "https://t/small", "width": 60, "height": 60},
            {"url": "https://t/large", "width": 544, "height": 544},
        ],
    }
    if year is not None:
        d["views"] = f"{year}年"
    return d


@pytest.fixture
def settings() -> Settings:
    s = load_settings(ROOT / "config" / "settings.toml")
    s.request_interval_sec = 0
    s.search_queries = ["THE IDOLM@STER"]
    s.search_idol_names, s.idols = False, {}
    return s


@pytest.fixture
def fake_yt() -> FakeYT:
    return FakeYT()


@pytest.fixture
def client(fake_yt: FakeYT) -> YTMClient:
    return YTMClient(yt=fake_yt, request_interval_sec=0, sleep=lambda s: None)


def artist(n: int | str, name: str = "unit", *, brand: str = "SHINY", kind: str = "unit", strict: bool = False, poll: bool = True) -> Artist:
    return Artist(id=cid(n), name=name, brand=brand, kind=kind, strict=strict, poll=poll)


