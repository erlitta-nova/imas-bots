"""Data shapes shared by the detector, the embed builder and the pending queue."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

_YEAR_ONLY_RE = re.compile(r"^\s*((?:19|20)\d{2})\s*$")
_YEAR_JA_RE = re.compile(r"((?:19|20)\d{2})\s*年")


def extract_year(item: dict[str, Any]) -> int | None:
    """Release year from a ytmusicapi list/album item.

    With language="ja" ytmusicapi leaves ``year`` empty and the "2026年" string
    lands in ``views`` (lists, search, get_album) or ``type`` (artist carousel).
    Only "2026" or "2026年" shaped values are accepted so a view count such as
    "再生回数 2026 回" is never mistaken for a year.
    """
    for key in ("year", "views", "type"):
        value = item.get(key)
        if value is None:
            continue
        text = str(value)
        m = _YEAR_ONLY_RE.match(text) or _YEAR_JA_RE.search(text)
        if m:
            return int(m.group(1))
    return None


_COUNT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(億|万|千|[KMB](?![a-z]))?", re.IGNORECASE)
_COUNT_UNITS = {"": 1, "千": 10**3, "万": 10**4, "億": 10**8, "K": 10**3, "M": 10**6, "B": 10**9}


def play_count(text: Any) -> int | None:
    """Plays of a track as an album page tells them ("再生回数 1.2万 回", "1.2M plays"); None without a number."""
    m = _COUNT_RE.search(str(text or ""))
    if m is None:
        return None
    return round(float(m.group(1).replace(",", "")) * _COUNT_UNITS[(m.group(2) or "").upper()])


def best_thumbnail(thumbnails: list[dict[str, Any]] | None) -> str | None:
    if not thumbnails:
        return None
    best = max(thumbnails, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
    return best.get("url")


@dataclass
class Track:
    title: str
    duration: str | None = None
    video_id: str | None = None
    video_type: str | None = None  # MUSIC_VIDEO_TYPE_ATV for a song (Art Track), others for music videos
    artists: list[str] = field(default_factory=list)


@dataclass
class Release:
    browse_id: str
    title: str
    kind: str  # シングル / EP / アルバム (as YouTube Music reports it)
    year: int | None
    artists: list[dict[str, str | None]]  # [{"name": ..., "id": ...}]
    brand: str
    track_count: int | None = None
    tracks: list[Track] = field(default_factory=list)
    audio_playlist_id: str | None = None
    thumbnail: str | None = None
    published_at: str | None = None  # ISO8601, the upload time the verdict rests on (not shown in notifications)
    detected_at: str = ""
    source: str = ""  # e.g. "UC...:singles" or "search:THE IDOLM@STER"
    source_name: str = ""
    caution: str = ""  # shown with the notification: why it may not be a new release

    @property
    def url(self) -> str:
        if self.audio_playlist_id:
            return f"https://music.youtube.com/playlist?list={self.audio_playlist_id}"
        return f"https://music.youtube.com/browse/{self.browse_id}"

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Release":
        data = dict(data)
        data["tracks"] = [Track(**t) for t in data.get("tracks", [])]
        known = set(cls.__dataclass_fields__)  # tolerate fields added/removed between versions
        return cls(**{k: v for k, v in data.items() if k in known})
