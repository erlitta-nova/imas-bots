"""Whether two videos are the same song by the same singers.

The credits on YouTube Music, which the notifier notes, do not tell: they name four artists at most, a unit with
or without its members, or nobody ("Various Artists"). The description of a song, which the official API gives,
names everyone the label does:

    Provided to YouTube by Lantis

    オーディナリィ・クローバー · Kaori Sakuramori (CV: Arisa Kori) · Shizuka Mogami (CV: Azusa Tadokoro) · ...

    THE IDOLM@STER THE@TER BOOST 02

On 2026-12-31, 3,327 of the 3,328 songs noted had such a list. By it, 33 pairs were the same song though
credited differently (ストロベリーポップムーン with and without its members), and one was not though credited
alike (DIAMOND DAYS by two groups of "Various Artists").
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Collection

from imas_ytm.relevance import CV_RE, VARIOUS_ARTISTS_RE

CREDITED_AT_MOST = 4  # artists YouTube Music names
# The same recording on two releases was at most 4 seconds longer on one of them; two pieces of the same title
# (プロデューサーさん, プロデューサーさん！！) were 45 seconds apart.
LENGTH_SLACK_SEC = 5

_LENGTH_RE = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


@dataclass(frozen=True)
class Video:
    seconds: int
    names: frozenset[str]  # everyone on the label's list; nobody: there is none
    voices: frozenset[str]  # those of them known to be singing
    # Labels that write their singers without "(CV: ...)" list the writers of the song among them, on every
    # release in another way.
    with_writers: bool


def _plain(name: str) -> str:
    """A name in whichever way it is written: "High Joker", "High×Joker"; "(CV: X)", "(CV. X)".
    ("+" stays: IM@S ALLSTARS+ and IM@S ALLSTARS++ are two groups.)"""
    text = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"[^\w+]|_", "", text) or "".join(text.split())


def _names(title: str, description: str) -> list[str]:
    parts = description.split("\n\n")
    title = title.removesuffix("...")  # (a title of more than 100 characters is cut)
    if len(parts) < 3 or not parts[0].startswith("Provided to YouTube by ") or not parts[1].startswith(title):
        return []
    return [name for name in parts[1][len(title):].split(" · ")[1:] if name.strip()]


def video_of(item: dict[str, Any], idols: Collection[str] = ()) -> Video:
    """An item of the API's videos.list. ``idols``: those the labels name without a voice actor."""
    snippet = item.get("snippet") or {}
    length = _LENGTH_RE.fullmatch(str((item.get("contentDetails") or {}).get("duration") or ""))
    days, hours, minutes, seconds = (int(n or 0) for n in length.groups()) if length else (0, 0, 0, 0)
    names = {_plain(n): n for n in _names(str(snippet.get("title") or ""), str(snippet.get("description") or ""))}
    # (one name may hold several: "Ichinen Nikumi[China Kuramoto, Hiro Shinosawa, ...]")
    known = {plain: {i for i in map(_plain, idols) if i in plain} for plain in names}
    voices = {plain for plain, name in names.items() if CV_RE.search(name) and not known[plain]}
    found = frozenset().union(*known.values())
    return Video(((days * 24 + hours) * 60 + minutes) * 60 + seconds, frozenset(names), found | voices, bool(found))


def credited_alike(song: dict[str, Any], other: dict[str, Any]) -> bool:
    """YouTube Music credits both to the same artists, and may have named all of them."""
    credits = [frozenset(_plain(str(n)) for n in s["a"]) for s in (song, other)]
    return credits[0] == credits[1] and 0 < len(song["a"]) < CREDITED_AT_MOST and not any(
        VARIOUS_ARTISTS_RE.match(str(n).strip()) for n in song["a"])


def same_song(song: dict[str, Any], other: dict[str, Any], video: Video, other_video: Video) -> bool:
    """Whether two songs of the same title are the same one by the same singers."""
    if abs(video.seconds - other_video.seconds) > LENGTH_SLACK_SEC:
        return False
    if video.names and other_video.names:
        if video.voices != other_video.voices:
            return False
        if video.names == other_video.names or (video.with_writers and other_video.with_writers):
            return True
    # A list is missing, or the lists differ in names that may be singers or not: the credits have to do.
    return credited_alike(song, other)
