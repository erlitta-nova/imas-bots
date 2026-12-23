"""Persistent state.

Two files are kept apart on purpose:

* ``seen.json``  -- durable. Every release browseId ever observed, which sources
  have been baselined, which artist tabs do not exist, auto-discovered artists
  and the undelivered queue.
  It only changes when something new happens, so committing it from CI
  does not create a commit every run.
* ``schedule.json`` -- volatile. When each source was last polled and what it
  returned. Losing it is harmless (sources are simply polled again sooner).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_VERSION = 1


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def atomic_write_json(path: Path, data: Any, *, indent: int | None = 1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=indent, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def norm_title(title: Any) -> str:
    """A title compared loosely: width-folded, case-folded, whitespace collapsed."""
    return " ".join(unicodedata.normalize("NFKC", str(title or "")).casefold().split())


def title_hash(title: Any) -> str:
    """A short fingerprint of the whole title (seen.json keeps only its first 80 characters)."""
    return hashlib.sha1(norm_title(title).encode("utf-8")).hexdigest()[:12]


TITLE_CHARS = 80

# Release status values stored in seen.json
STATUS_BASELINE = "baseline"  # existed when the source was first polled
STATUS_NOTIFIED = "notified"  # delivered to Discord
STATUS_PENDING = "pending"  # detected, waiting for delivery
STATUS_STALE = "stale"  # newly visible but too old to be a new release
STATUS_FILTERED = "filtered"  # not an IM@S release (search noise, covers, ...)
STATUS_UNDELIVERABLE = "undeliverable"  # Discord rejected every form of the notification
STATUS_RETRY = "retry"  # listed but not judged yet (album details failed or the run ran out of budget)
STATUS_UNAVAILABLE = "unavailable"  # album details could never be loaded; given up

# Optional per-release flags, cleared whenever a new verdict is recorded:
#   r  -- why a verdict was reached ("nodate" / "late-nodate": no upload time proved freshness,
#         so a source with more lenient rules may judge it again)
#   o  -- sources that listed it on their own first poll ("first-poll listers"). Non-empty means
#         the release still needs a proven fresh upload time before it may be announced.
#   ol -- (late-nodate) sources whose first poll listed it after that verdict: first-poll listers too, but
#         it was known to them (not part of a catalog they brought)
#   nb -- (with o) the release must also have gone live after this time: when the bot started
#         watching (the seed start), or when the lister's tab was found missing
#   f  -- (retry) album load failures shown to be about this album (capped at 3)
#   fd -- (retry) when the first of those failures happened
#   ud -- (retry) since when some upload times could not be read (durable 7-day clock)
#   nw -- (retry) the newest upload time read so far (none of them fresh): a lost cache must not
#         make a release that was shown to be old look unread
#   rl -- (retry) a known release with the same title and year that may be this one re-listed under a
#         new browseId; checked again on every attempt (its own tab must be shown not to list it)
#   rw -- (retry) since when the tab of such a release could not be read (judged on its own after a day)
#   rv -- (retry, with rl) runs in which that tab was shown to answer empty or to be missing (up to 2)
#   el -- (retry) {music video: its song's versions on other releases} found by songs searches
#   eo -- (retry) {music video: the oldest upload time read of its song (its versions and its video)},
#         when that is not fresh: a lost cache and a passing error cannot make an old song look new
#   x, l -- written by earlier versions; cleared with the next verdict
# Kept across verdicts: t (title, first 80 characters), h (fingerprint of the whole title), y (listed
# year), d (first seen), s (status), v (source).
VERDICT_FLAGS = ("r", "o", "ol", "f", "x", "l", "nb", "fd", "ud", "nw", "rl", "rw", "rv", "el", "eo")


@dataclass
class SeenState:
    releases: dict[str, dict[str, Any]] = field(default_factory=dict)
    baselined: set[str] = field(default_factory=set)
    # Artist tabs ("<channel>:singles|albums") known not to exist. Kept here rather than in the
    # volatile schedule so a lost cache cannot make hundreds of known gaps look like a breakage.
    missing_tabs: set[str] = field(default_factory=set)
    missing_tabs_known: bool = True  # False for a seen.json written before missing_tabs existed
    # When each missing tab was found missing (tabs recorded before this existed: the seed start).
    # A tab that appears later announces only releases that went live after this time.
    missing_since: dict[str, str] = field(default_factory=dict)
    # Sources that were in the watchlist during the seed but could not be read then. Their first
    # poll records older releases and announces only those that went live after ``seed_at``.
    silent_first: set[str] = field(default_factory=set)
    # Sources that failed during the unfinished seed (their failure counts live in the volatile cache:
    # after a lost cache they must not look untried, or the seed could never end).
    seed_failed: set[str] = field(default_factory=set)
    # Tabs that answered "missing" once during the unfinished seed (the second miss confirms them; the
    # streak lives in the volatile cache, so a lost cache must not restart it).
    seed_missed: set[str] = field(default_factory=set)
    # Tabs accepted as gone after they had listed releases. A shared release is credited to one tab
    # only, so this is how such a tab is still known to have a history when it comes back.
    vanished_tabs: set[str] = field(default_factory=set)
    auto_artists: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = ""
    seed_at: str = ""  # when the current seed started: releases older than this predate the bot
    heartbeat: str = ""
    seeding: bool = False  # an initial seed ran out of time; keep baselining before notifying
    start_pending: bool = False  # the "watching started" message has not been delivered yet
    # DISCORD_ALERT_WEBHOOK_URL refused by Discord: "gone:<when>" (deleted webhook or wrong token; a
    # GET shows when it is fixed) or "refused:<when>" (only an accepted message shows that). Durable,
    # so a lost cache does not hide it; it changes twice per incident.
    alert_dead: str = ""
    # Tracks whose upload time was read: asked again to tell whether lookups work when none answered
    # in a run. Durable (a lost cache must not silence the check); changes only when one dies.
    song_canaries: list[str] = field(default_factory=list)
    # Operator notices not delivered yet (DISCORD_ALERT_WEBHOOK_URL broken). Durable: each is the only
    # record of a one-off event.
    notices: list[str] = field(default_factory=list)
    exists: bool = False  # False when no state file was found (first run)

    def is_seen(self, browse_id: str) -> bool:
        return browse_id in self.releases

    def mark(
        self, browse_id: str, *, title: str, status: str, via: str, when: datetime,
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry = self.releases.get(browse_id)
        created = entry is None
        if entry is None:
            entry = self.releases[browse_id] = {"t": title[:TITLE_CHARS], "d": iso(when)[:10]}
        # The fingerprint of the whole title, unless ``title`` is the stored (maybe cut) one read back.
        if title and (created or not (len(title) == TITLE_CHARS and title == entry.get("t"))):
            entry["h"] = title_hash(title)
        entry["s"] = status
        entry["v"] = via  # the source whose rules produced this verdict
        for key in VERDICT_FLAGS:
            entry.pop(key, None)
        for key, value in (extra or {}).items():
            if value:
                entry[key] = value

    def to_json(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "created_at": self.created_at,
            "seed_at": self.seed_at,
            "heartbeat": self.heartbeat,
            "seeding": self.seeding,
            "start_pending": self.start_pending,
            "baselined": sorted(self.baselined),
            "missing_tabs": sorted(self.missing_tabs),
            "missing_since": dict(sorted(self.missing_since.items())),
            "silent_first": sorted(self.silent_first),
            **({"seed_failed": sorted(self.seed_failed)} if self.seed_failed else {}),
            **({"seed_missed": sorted(self.seed_missed)} if self.seed_missed else {}),
            "vanished_tabs": sorted(self.vanished_tabs),
            "alert_dead": self.alert_dead,
            "song_canaries": self.song_canaries,
            "notices": self.notices,
            "releases": self.releases,
            "auto_artists": self.auto_artists,
            "pending": self.pending,
        }

    @classmethod
    def load(cls, path: Path) -> "SeenState":
        if not path.exists():
            return cls(exists=False)
        with path.open(encoding="utf-8") as fh:
            raw = json.load(fh)
        version = raw.get("version", 0)
        if version != STATE_VERSION:
            raise ValueError(f"unsupported state version {version} in {path}")
        return cls(
            releases=dict(raw.get("releases", {})),
            baselined=set(raw.get("baselined", [])),
            missing_tabs=set(raw.get("missing_tabs", [])),
            missing_tabs_known="missing_tabs" in raw,
            missing_since={str(k): str(v) for k, v in (raw.get("missing_since") or {}).items()},
            silent_first=set(raw.get("silent_first", [])),
            seed_failed=set(raw.get("seed_failed", [])),
            seed_missed=set(raw.get("seed_missed", [])),
            vanished_tabs=set(raw.get("vanished_tabs", [])),
            alert_dead=str(raw.get("alert_dead", "")),
            song_canaries=[str(v) for v in raw.get("song_canaries", [])],
            notices=[str(n) for n in raw.get("notices", [])],
            auto_artists=dict(raw.get("auto_artists", {})),
            pending=list(raw.get("pending", [])),
            created_at=str(raw.get("created_at", "")),
            seed_at=str(raw.get("seed_at", "")),
            heartbeat=str(raw.get("heartbeat", "")),
            seeding=bool(raw.get("seeding", False)),
            start_pending=bool(raw.get("start_pending", False)),
            exists=True,
        )

    def save(self, path: Path) -> None:
        atomic_write_json(path, self.to_json())


@dataclass
class ScheduleState:
    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Volatile per-release state of releases waiting to be judged (status "retry"): {browseId:
    # {"t": last attempt, "rd": videos whose upload time was read (none fresh), "pe": videos whose
    #  lookup failed, "nw": newest upload time read so far, "ld": when the page last loaded, "px":
    #  {video: failing since}, "pa": when the long-failing ones were last asked, "pm": what the songs
    #  search found for each music video, "vd": upload times read, "vg": versions on other releases
    #  that answered "video unavailable" (and when), "vu": versions (and music videos) that cannot be
    #  read otherwise, and since when, "lj": last attempt not put off by the run's budgets, "rm":
    #  recent videos whose song could not be played, "bl": upload times were blocked in the last attempt}}.
    # Kept out of seen.json to avoid commits.
    albums: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Albums known to load ("ok", most recent first), known albums that no longer do ("dead") and
    # ones that failed while nothing else loaded ("suspect", tried last): used to tell a broken
    # album from a get_album outage.
    album_canaries: dict[str, list[str]] = field(default_factory=dict)
    album_streak: int = 0  # runs in a row in which no album at all could be loaded
    last_alert: str = ""
    alert_dead: str = ""  # written by earlier versions (now in seen.json); read once to migrate it
    song_canary: str = ""  # written by earlier versions (now seen.json song_canaries); read once to migrate it
    notices: list[str] = field(default_factory=list)  # written by earlier versions (now seen.json); migrated
    # Song canaries that failed while another lookup answered: {video: runs}.
    canary_fails: dict[str, int] = field(default_factory=dict)
    pair_fail_since: str = ""  # since when every songs search failed or came back empty
    pair_fail_last: str = ""  # ...and the last run in which they did
    mention_notice: str = ""  # when the operator was last told that Discord refuses DISCORD_MENTION

    def get(self, key: str) -> dict[str, Any]:
        return self.sources.setdefault(key, {})

    @classmethod
    def load(cls, path: Path) -> "ScheduleState":
        if not path.exists():
            return cls()
        try:
            with path.open(encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            # Volatile cache: a corrupt file is not worth failing the run for.
            return cls()
        return cls(
            sources=dict(raw.get("sources", {})),
            albums=dict(raw.get("albums", {})),
            album_canaries={k: [str(b) for b in v] for k, v in (raw.get("album_canaries") or {}).items()},
            album_streak=int(raw.get("album_streak") or 0),
            last_alert=str(raw.get("last_alert", "")),
            alert_dead=str(raw.get("alert_dead", "")),
            song_canary=str(raw.get("song_canary", "")),
            notices=[str(n) for n in raw.get("notices", [])],
            canary_fails={str(k): int(v) for k, v in (raw.get("canary_fails") or {}).items()},
            pair_fail_since=str(raw.get("pair_fail_since", "")),
            pair_fail_last=str(raw.get("pair_fail_last", "")),
            mention_notice=str(raw.get("mention_notice", "")),
        )

    def save(self, path: Path) -> None:
        atomic_write_json(
            path,
            {
                "sources": self.sources, "albums": self.albums, "album_canaries": self.album_canaries,
                "album_streak": self.album_streak, "last_alert": self.last_alert, "notices": self.notices,
                "canary_fails": self.canary_fails, "pair_fail_since": self.pair_fail_since,
                "pair_fail_last": self.pair_fail_last, "mention_notice": self.mention_notice,
            },
            indent=None,
        )
