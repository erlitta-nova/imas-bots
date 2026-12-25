"""Thin, polite wrapper around ytmusicapi.

All YouTube Music access goes through :class:`YTMClient` so request pacing,
retries and error classification live in one place.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from datetime import datetime
from typing import Any, Callable, NamedTuple

import requests
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError, YTMusicServerError, YTMusicUserError

log = logging.getLogger(__name__)

# Protobuf params for an artist's "Singles & EPs" / "Albums" grid sorted by recency
# (newest first). Decoded from YouTube Music's own sort menu; language independent.
# Field layout: f50{ f15{ f1=type(1 albums, 2 singles), f2=sort(1 recency), f3=0x0102 }, f100=1 }
SORTED_PARAMS = {
    "singles": "ggMKeggIAhABGgIBAqAGAQ%3D%3D",
    "albums": "ggMKeggIARABGgIBAqAGAQ%3D%3D",
}
# Default-order params (what get_artist() hands out). Used as a fallback if the
# sorted params ever stop working; then the whole list is fetched (limit=None)
# because new items are not guaranteed to be near the top in default order.
DEFAULT_PARAMS = {
    "singles": "ggMIegYIAhoCAQI%3D",
    "albums": "ggMIegYIARoCAQI%3D",
}
TABS = ("singles", "albums")
ATV = "MUSIC_VIDEO_TYPE_ATV"
# Player answers that say the video itself cannot be played (removed, or not released yet): the
# player works. A bot check or login wall answers LOGIN_REQUIRED and the like instead.
GONE_STATUSES = ("ERROR", "UNPLAYABLE")
# Search operators: a title like "夏恋 -NATSU KOI-" would exclude the very song it looks for.
_QUERY_OPERATORS_RE = re.compile(r'[-"\uff02]+')


# A song that a songs search always finds while it works, asked by its title alone (song_version's second
# query): it is credited to the idols who sing it, so "THE IDOLM@STER 765PRO ALLSTARS" does not find it.
SEARCH_CANARY = "THE IDOLM@STER"

class SongVersion(NamedTuple):
    """The Art Track of a music video's song, found with a songs search."""

    video_id: str
    same_release: bool  # False: the same song (title and artist) on another release
    # (another release) further hits of the same title and artist on other releases, in search order
    others: tuple[str, ...] = ()


def _norm(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def _query(*parts: str) -> str:
    return " ".join(_QUERY_OPERATORS_RE.sub(" ", " ".join(p for p in parts if p)).split())


class FetchError(RuntimeError):
    """A YouTube Music request failed (network, HTTP error, unexpected payload)."""


class PermanentFetchError(FetchError):
    """HTTP 4xx other than 429: the request itself is rejected; retrying cannot help."""


class TabMissing(Exception):
    """The artist has no such tab (YouTube Music returns an error message instead of a grid)."""


class _TimeoutSession(requests.Session):
    """requests.Session that applies a default timeout (ytmusicapi sets none)."""

    def __init__(self, timeout: float) -> None:
        super().__init__()
        self._default_timeout = timeout

    def request(self, method, url, **kwargs):  # type: ignore[override]
        kwargs.setdefault("timeout", self._default_timeout)
        return super().request(method, url, **kwargs)


_RETRYABLE = (requests.RequestException, json.JSONDecodeError, ConnectionError, TimeoutError)
_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")


def _raised_in_send_request(exc: BaseException) -> bool:
    """ytmusicapi builds its HTTP-error message with ``message + error`` and raises
    TypeError when the response has no error text. That TypeError is a server error,
    not a parser miss, so it must not be mistaken for "this tab does not exist"."""
    tb = exc.__traceback__
    last = None
    while tb is not None:
        last = tb
        tb = tb.tb_next
    return last is not None and last.tb_frame.f_code.co_name == "_send_request"


def _http_status(exc: BaseException) -> int | None:
    m = _HTTP_STATUS_RE.search(str(exc))
    return int(m.group(1)) if m else None


def short_reason(exc: BaseException) -> str:
    """The kind of failure without its details: "HTTP 429", "ConnectionError", "KeyError"."""
    status = _http_status(exc)
    if status is not None:
        return f"HTTP {status}"
    return type(exc.__cause__ or exc).__name__  # (a FetchError is raised from what went wrong)


class YTMClient:
    def __init__(
        self,
        *,
        language: str = "ja",
        location: str = "JP",
        request_interval_sec: float = 0.7,
        timeout_sec: float = 20.0,
        retries: int = 2,
        yt: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.yt = yt or YTMusic(
            requests_session=_TimeoutSession(timeout_sec), language=language, location=location
        )
        self.interval = request_interval_sec
        self.retries = retries
        self._sleep = sleep
        self._clock = clock
        self._last_call = float("-inf")
        self.calls = 0  # logical API calls made (for budgeting / logging)
        self.fallbacks = 0  # times the sorted params failed but default params worked
        self.publish_lookups = 0
        self.publish_errors = 0  # get_song failed
        self.publish_dated = 0  # get_song answered with a usable upload time
        self.publish_problem = ""  # why the last publish_date() that returned None did
        self.pair_lookups = 0  # song_version() calls
        self.pair_errors = 0  # ...that failed, or whose searches all came back empty
        self.publish_gone = 0  # get_song answered that the video cannot be played (counted in publish_errors)

    # -- plumbing ---------------------------------------------------------
    def _throttle(self) -> None:
        wait = self._last_call + self.interval - self._clock()
        if wait > 0:
            self._sleep(wait)
        self._last_call = self._clock()

    def _call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Call a ytmusicapi function with pacing and retries.

        KeyError / IndexError / TypeError raised by the response *parser* (it could not
        find what it expected) are propagated unchanged so callers can classify them.
        Network errors, 429 and 5xx are retried; other 4xx raise PermanentFetchError.
        """
        attempt = 0
        while True:
            self._throttle()
            self.calls += 1
            try:
                return fn(*args, **kwargs)
            except TypeError as exc:
                if not _raised_in_send_request(exc):
                    raise
                err: Exception = exc  # HTTP error response without an error message
            except (KeyError, IndexError):
                raise
            except YTMusicUserError as exc:  # our own misuse: retrying will not help
                raise FetchError(f"{type(exc).__name__}: {exc}") from exc
            except YTMusicServerError as exc:
                status = _http_status(exc)
                if status is not None and 400 <= status < 500 and status != 429:
                    raise PermanentFetchError(f"HTTP {status}: {exc}") from exc
                err = exc
            except (*_RETRYABLE, YTMusicError) as exc:  # network, bad JSON
                err = exc
            except Exception as exc:  # any other parser breakage: do not retry, isolate per source
                raise FetchError(f"{type(exc).__name__}: {exc}") from exc
            if attempt >= self.retries:
                raise FetchError(f"{type(err).__name__}: {err}") from err
            backoff = min(2.0 * (2**attempt), 30.0)
            log.warning("YouTube Music request failed (%s); retrying in %.0fs", err, backoff)
            self._sleep(backoff)
            attempt += 1

    # -- public API -------------------------------------------------------
    def artist_releases(self, channel_id: str, tab: str) -> list[dict[str, Any]]:
        """Return the artist's singles/EPs or albums, newest first.

        Raises TabMissing if the artist has no such tab, FetchError on failure.
        """
        if tab not in TABS:
            raise ValueError(tab)
        browse_id = "MPAD" + channel_id
        try:
            return list(self._call(self.yt.get_artist_albums, browse_id, SORTED_PARAMS[tab], limit=100))
        except (KeyError, IndexError, TypeError, PermanentFetchError):
            pass
        # Either the tab does not exist, or the sorted params stopped working
        # (YouTube answers invalid browse params with HTTP 400).
        try:
            items = list(self._call(self.yt.get_artist_albums, browse_id, DEFAULT_PARAMS[tab], limit=None))
        except (KeyError, IndexError, TypeError) as exc:
            raise TabMissing(f"{channel_id}:{tab}") from exc
        if items:
            self.fallbacks += 1
            log.warning("sorted params failed but default params worked for %s:%s", channel_id, tab)
        return items

    def search_albums(self, query: str, limit: int) -> list[dict[str, Any]]:
        try:
            return list(self._call(self.yt.search, query, filter="albums", limit=limit))
        except (KeyError, IndexError, TypeError) as exc:
            raise FetchError(f"search parse error for {query!r}: {exc!r}") from exc

    def album(self, browse_id: str) -> dict[str, Any]:
        try:
            return dict(self._call(self.yt.get_album, browse_id))
        except (KeyError, IndexError, TypeError) as exc:
            raise FetchError(f"get_album parse error for {browse_id}: {exc!r}") from exc

    def playlist_tracks(self, playlist_id: str) -> list[dict[str, Any]]:
        """The tracks of an album's own playlist (OLAK5uy_...): Art Tracks, also where the album page
        lists the music video instead."""
        try:
            return list(self._call(self.yt.get_playlist, playlist_id, limit=None).get("tracks") or [])
        except (KeyError, IndexError, TypeError) as exc:
            raise FetchError(f"get_playlist parse error for {playlist_id}: {exc!r}") from exc

    def song_version(
        self, title: str, artists: list[dict[str, Any]], album_id: str, video_id: str
    ) -> SongVersion | None:
        """The Art Track of a music-video track (``video_id``) of release ``album_id``, found with a
        songs search (the watch playlist has no song/video switcher without login): a hit from that
        very release, else the same song (title and artist) on another release. None when neither
        was found, which may only mean that the search index has not caught up with a new release.
        The title is searched with its first artist, then alone. Raises FetchError, also when every
        search came back empty (a soft block answers that way; a real title always has hits)."""
        self.pair_lookups += 1
        names = [str(a.get("name") or "") for a in artists if isinstance(a, dict)]
        ids = {a.get("id") for a in artists if isinstance(a, dict) and a.get("id")}
        wanted = _norm(title)
        if not wanted:
            return None
        queries = list(dict.fromkeys(q for q in (_query(title, names[0] if names else ""), _query(title)) if q))
        elsewhere: list[str] = []
        answered = False
        for query in queries:
            try:
                results = self._call(self.yt.search, query, filter="songs", limit=10)
            except (KeyError, IndexError, TypeError, FetchError) as exc:
                self.pair_errors += 1
                log.info("could not search the song version of %s: %s", video_id, exc)
                raise FetchError(f"songs search for {video_id}: {exc!r}") from None
            hits = [h for h in (results or []) if isinstance(h, dict)]
            answered = answered or bool(hits)
            for hit in hits:
                album = hit.get("album") if isinstance(hit.get("album"), dict) else {}
                song = hit.get("videoId")
                if not song or song == video_id or hit.get("videoType") not in (None, ATV):
                    continue
                if album.get("id") == album_id:
                    return SongVersion(str(song), True)
                if str(song) not in elsewhere and _norm(hit.get("title")) == wanted:
                    credited = [a for a in (hit.get("artists") or []) if isinstance(a, dict)]
                    if any(a.get("id") in ids for a in credited if a.get("id")) or (
                        {_norm(a.get("name")) for a in credited} & {_norm(n) for n in names if n}
                    ):
                        elsewhere.append(str(song))
        if elsewhere:
            # (all of them: one old version shows that the song is old, whichever ranks first)
            return SongVersion(elsewhere[0], False, tuple(elsewhere[1:]))
        if not answered:
            self.pair_errors += 1
            log.info("songs search for %s came back empty", video_id)
            raise FetchError(f"songs search for {video_id}: empty answer")
        return None

    def songs_search_works(self, title: str = SEARCH_CANARY) -> bool:
        """Whether the songs search works, asked for a song it always finds, the way song_version asks
        (by its title): tells a search that fails for one title (a parser error on one of its hits)
        from an outage. Its song, or a version of it (titled "THE IDOLM@STER (...)"), must be a hit."""
        self.pair_lookups += 1
        try:
            results = self._call(self.yt.search, _query(title), filter="songs", limit=10)
        except (KeyError, IndexError, TypeError, FetchError) as exc:
            self.pair_errors += 1
            log.info("the songs search canary failed: %s", exc)
            return False
        wanted = _norm(title)
        if not any(isinstance(h, dict) and h.get("videoId") and _norm(h.get("title")).startswith(wanted)
                   for h in (results or [])):
            self.pair_errors += 1
            log.info("the songs search canary did not find its song")
            return False
        return True

    def publish_date(self, video_id: str) -> datetime | None:
        """Upload time of a track (approximate YouTube Music availability time)."""
        self.publish_lookups += 1
        try:
            song = self._call(self.yt.get_song, video_id)
        except (KeyError, IndexError, TypeError, FetchError) as exc:
            self.publish_errors += 1
            self.publish_problem = short_reason(exc)
            log.info("could not read publish date of %s: %s", video_id, exc)
            return None
        song = song if isinstance(song, dict) else {}
        micro = (song.get("microformat") or {}).get("microformatDataRenderer") or {}
        text = micro.get("publishDate") or micro.get("uploadDate")
        status = (song.get("playabilityStatus") or {}).get("status")
        if not text and (not song.get("microformat") or (status and status != "OK")):
            # A bot check or login wall (playabilityStatus LOGIN_REQUIRED, no microformat) answers
            # without raising: the upload time is unknown, which is not the same as missing.
            self.publish_errors += 1
            if status in GONE_STATUSES:
                self.publish_gone += 1
            self.publish_problem = str(status) if status and status != "OK" else "応答に情報なし"
            log.info("no usable player response for %s (playability %s)", video_id, status or "?")
            return None
        if not text:
            # Not an exception, but the freshness check is blind without it: the health check
            # notices when no lookup in a run returns a date.
            self.publish_problem = "公開日時なし"
            log.info("no publish date in the player response of %s", video_id)
            return None
        try:
            published = datetime.fromisoformat(text)
        except ValueError:
            self.publish_problem = "公開日時の形式不明"
            log.info("unparseable publish date %r for %s", text, video_id)
            return None
        self.publish_dated += 1
        return published
