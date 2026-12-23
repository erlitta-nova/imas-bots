"""Release detection: poll sources, diff against seen state, enrich, filter, discover.

Safety rules (each one exists because of something observed on YouTube Music):

* The initial seed records everything as seen without notifying. An empty
  answer records nothing (soft blocks answer empty): the source is read again.
* A source polled for the first time *after* the seed (newly added or
  auto-discovered channel) records its older releases silently, but releases
  from this/last year are checked: they are announced only if an Art Track
  upload time proves they went live within ``max_age_days``. A source that was
  in the watchlist during the seed but could not be read then ("silent first")
  additionally needs the upload time to be after the seed started, so its
  catalog is not announced but nothing released since the bot started is lost.
  Every source that listed a release on its own first poll is remembered
  ("first-poll listers"), so only a channel with a history can vouch that a
  release is new to it.
* A release is new only if its browseId was never seen from any source, so the
  same release credited to several channels is announced once. A verdict made
  under stricter rules (search, first poll without an upload time) does not
  block a channel with more lenient rules from judging the release again.
* Before announcing, the release must look fresh: its listed year must not be
  older than last year, and (when available) the newest Art Track upload time
  must be within ``max_age_days``. Search results drift and channels get
  re-linked, which would otherwise surface old releases as "new".
* While YouTube refuses every upload time with its bot check (some machines of a
  data centre always get it), the place in the channel's listing and the play
  counts of the songs tell what is new (``_without_dates``). What they leave
  open is announced with a warning after a wait, never dropped silently.
* A fetch error never advances state; the source is simply tried again later.
  A release that could not be judged (album details failed, an upload time
  could not be read, or the run ran out of budget) is stored as "retry"
  together with the rules it must be judged by. An album is given up only on
  evidence that the failure is about that album (another album loaded after
  it, or a known album probed at the end of the run loaded fine).
* A tab counts as missing only after two consecutive misses, and only when a
  tab of the same type parsed fine *after* the misses (later in the run, or a
  known-good "canary" tab probed at the end). Otherwise the misses are a
  breakage. Known missing tabs are stored durably, so a lost schedule cache
  changes nothing.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .config import CHANNEL_ID_RE, Artist, Settings
from .models import Release, Track, best_thumbnail, extract_year, play_count
from .relevance import (
    CV_RE,
    artist_ids,
    IdolNames,
    brand_from_title,
    foreign_credit,
    search_result_is_imas,
    strict_release_is_imas,
    title_is_denied,
    title_is_imas,
)
from .scheduler import Source, idol_searches, jst_year
from .state import (
    STATUS_BASELINE,
    STATUS_FILTERED,
    STATUS_NOTIFIED,
    STATUS_PENDING,
    STATUS_RETRY,
    STATUS_STALE,
    STATUS_UNAVAILABLE,
    STATUS_UNDELIVERABLE,
    TITLE_CHARS,
    ScheduleState,
    SeenState,
    iso,
    norm_title,
    parse_iso,
    title_hash,
)
from .ytm_client import ATV, TABS, FetchError, PermanentFetchError, SongVersion, TabMissing, YTMClient

log = logging.getLogger(__name__)

POLL_BREAKER = 8  # consecutive poll failures before giving up on the rest of the run
ENRICH_BREAKER = 5  # consecutive get_album failures before deferring the rest
# Misses of one tab type with no way to check (no canary) before they count as a breakage.
SUSPICIOUS_MISSING_MIN = 10
CANARIES_PER_TAB = 3  # known-good tabs probed to tell "tab does not exist" from "parser broke"
MAX_CANARY_PROBES = 6
CANARY_GRACE_SEC = 90  # canaries may run this long past the deadline; later, misses wait a run
# A tab that listed releases and then disappears is accepted as gone only after this many polls
# AND this many days (while other tabs of the type parse fine). Until then it is a failure.
VANISHED_LIMIT = 6
VANISHED_MIN_DAYS = 3
ALBUM_STRIKES = 3  # failures shown to be about the album: from then on it no longer counts for health
# ...and once the first of them is this old, it is given up. Generous: an album page can answer
# errors for a while after the release is listed, and one more request per poll costs little.
ALBUM_GIVE_UP = timedelta(days=7)
ALBUM_OUTAGE_RUNS = 2  # runs in a row in which no album at all loaded: get_album is broken or blocked
ALBUM_CANARIES = 3  # known albums tried at the end of a run to tell a broken album from an outage
CANARY_MEMORY = 20
ORPHAN_RETRY_EVERY = timedelta(hours=2)  # a "retry" no source lists any more is still tried this often
# ...but in every run (30 min apart, give or take a few) after an attempt in which a block kept its upload
# times from being read: YouTube turns some machines of a data centre away, and the next run gets another
# one. Only for this long: a lasting block (or a track that never can be read) must not fail every run.
BLOCKED_RETRY_EVERY = timedelta(minutes=20)
BLOCKED_RETRY_FOR = timedelta(hours=12)
ORPHANS_PER_RUN = 5
# Tracks linked to their music video, asked when no Art Track proves a release new: at most this many
# per release, and MV_PAIRS_PER_RUN song searches per run. Each is judged by its song version's Art
# Track, found with a songs search (the watch playlist shows no song/video switcher without login).
OTHER_VIDEO_PROBES = 12
MV_PAIRS_PER_RUN = 24
# A music video whose song version was not found (the search lags behind new releases) proves a release
# new by its own upload time only after PAIR_WAIT, and only if it went up within VIDEO_PROOF_WINDOW.
# Otherwise the release waits PAIR_LONG for the song version, whatever the video's own date (a video
# may premiere months before or after its song); then the video is read for what it is.
PAIR_WAIT = timedelta(days=1)
VIDEO_PROOF_WINDOW = timedelta(days=14)
PAIR_LONG = timedelta(days=4)
# A music video still waiting for its song version is searched again at most this often (the index
# catches up in hours or days); an upload time once read is remembered, as it cannot change.
PAIR_RESEARCH = timedelta(hours=2)
# Versions of a song on other releases read to tell its age, besides the first one found (until an
# old one tells).
ELSEWHERE_READS = 8
# A first-poll release (it may predate the bot) with Art Tracks is proven new by a music video's own
# upload time only if the video went up within this long of the release first being listed.
FIRST_POLL_MV_SLACK = timedelta(days=3)
# Songs searches that have all failed or come back empty for this long make the run unhealthy.
PAIR_OUTAGE_AFTER = timedelta(hours=6)
# A suspected re-listing whose twin's tab could not be read waits this long for it (one request per
# tab and run reads a twin's tab that is not due), then is judged as a release of its own.
RELINK_WAIT = timedelta(days=1)
RELINK_FETCHES = 4
# Rounds of lookups asked only to tell whether lookups work, per run, and the runs in which a song
# canary must fail while another lookup answers before it is dropped (one "video unavailable" answer
# is enough).
PROBE_ROUNDS = 3
CANARY_STRIKES = 2
# A track that has failed this long (a removed video) is asked again only every REASK_EVERY.
REFUSED_FOR = timedelta(hours=24)
REASK_EVERY = timedelta(hours=6)
# While no upload time can be read at all (a player block), a release listed at the top of a curated
# channel's tab that nothing was ever read of is announced without one, as dateless answers are, after
# this wait. When YouTube's bot check is what refuses them, ``_without_dates`` judges instead, and says
# after this wait what it can.
BLOCK_TRUST_AFTER = timedelta(hours=12)
# Only a release of at most this many tracks (a single) is announced for its place in the listing after
# errors: an old compilation re-added at the top of a channel's listing must not pass for new.
BLOCK_TRUST_MAX_TRACKS = 4
BOT_CHECKS = 2  # lookups the bot check turned away before a block is put down to it
# More releases than this entering a tab on one day (at most 3 did on any day of 2026 on the watched tabs)
# may be the catalog of another artist of the same name merged into the channel: told with a warning.
LISTING_BATCH = 5
# More unknown releases of this and last year than this on a first poll are its older catalog.
FIRST_POLL_CROWD = 3
# A release that came in this shortly before may be listed above one that is new as well.
LISTING_SLACK = timedelta(days=3)
# A release whose least played song has fewer plays than this is taken for new when nothing else tells. On
# 2026-12-23 the songs of an EP one day old had 125-282 plays; of the 68 releases older than 45 days that
# only a search finds, 7 had a song this little played.
NEW_SONG_PLAYS = 1000
MAYBES_PER_RUN = 5  # releases announced with a warning in one run; what one source has more is only named in notices...
HELD_BACK_SHOWN = 12  # ...at most this many...
HELD_BACK_PER_NOTICE = 3  # ...so few in each that none is cut (cli._notice_line)
# Versions few people play, however old the release.
_SIDE_TRACK_RE = re.compile(
    r"off.?vocal|instrumental|\binst\b|カラオケ|オフ.?ボーカル|ドラマ|\bdrama\b|(?:game|tv|short).?(?:size|ver)", re.IGNORECASE)
# A release of the last days of December may first be judged after New Year (JST).
NEW_YEAR_SLACK = timedelta(days=14)
# Upload times that could never be read end a release's wait after ALBUM_GIVE_UP when lookups are
# shown to work in that run, and after this long in any case.
UNDETERMINED_CAP = timedelta(days=30)
# An album page that loaded this recently and fails now is flapping, not gone: no strike.
FLAP_GRACE = timedelta(days=1)
SONG_CANARIES = 5  # tracks whose upload time was read, kept to tell whether lookups work
# All that may follow a song's title in the title of its off-vocal / instrumental version (matched
# against the whole rest of the title, after norm_title).
_INSTRUMENTAL_RE = re.compile(
    r"\s*[(\[〔【\-~～]?\s*(?:off[\s_-]*vocal|instrumental|inst\.?|karaoke|backing\s*track|"
    r"オリジナル・カラオケ|カラオケ|インスト(?:ゥルメンタル)?|オフ\s*ボ(?:ーカル)?)"
    r"(?:\s*ver(?:sion|\.)?)?\s*[)\]〕】\-~～]?\s*",
    re.IGNORECASE,
)
# A tab type counts as broken when at least this many of its recently polled tabs are failing (more
# than half of them) and none of that type could be read in the run.
TYPE_FAILING_MIN = 4
TYPE_FAILING_WINDOW = timedelta(hours=24)
LISTING_LIMIT = 100  # releases per tab asked for; a shorter answer is the whole catalog
# Part of the run's time budget kept for judging candidates, so a slow poll phase cannot starve them.
CANDIDATE_RESERVE_SEC = 240
CANDIDATE_RESERVE_SHARE = 0.2
_KEEP = object()  # "leave the stored value as it is"

REASON_NODATE = "nodate"  # stale only for lack of an upload time: lenient sources may re-judge
REASON_LATE_NODATE = "late-nodate"  # baselined on a first poll for lack of an upload time
REASON_UNWATCHED = "unwatched"  # its source left the watchlist and no search can judge it instead
REASON_RELINK = "relink"  # the same release re-listed under a new browseId
RELINKABLE = (STATUS_NOTIFIED, STATUS_PENDING, STATUS_UNDELIVERABLE, STATUS_BASELINE, STATUS_STALE)


@dataclass
class Candidate:
    browse_id: str
    item: dict[str, Any]
    source: Source
    # Sources that listed it on their own first poll. Non-empty: announce only with a proven
    # fresh upload time. Cleared when a channel with a history lists it as new.
    origins: set[str] = field(default_factory=set)
    strikes: int = 0  # earlier album failures shown to be about this album
    # With origins: the release must also have gone live after this time (when the bot started
    # watching, or when the lister's tab was found missing).
    not_before: datetime | None = None
    orphan: bool = False  # a "retry" that no source listed in this run, judged on its stored rules
    fallback: bool = False  # an orphan whose source is no longer watched, judged by search rules
    twin: str | None = None  # a known release it may re-list under a new browseId
    relink_since: datetime | None = None  # since when its twin's tab could not be read
    relink_emptied: int = 0  # runs (durable) in which the twin's tab answered without any release since

    @property
    def late_baseline(self) -> bool:
        return bool(self.origins)


@dataclass
class Freshness:
    fresh: bool | None  # None: undecided, some upload times could not be read
    date: datetime | None  # the upload time that proves it fresh, or the newest one read
    read: list[str] = field(default_factory=list)  # videos whose upload time was read (none fresh)
    errored: list[str] = field(default_factory=list)  # videos whose lookup failed
    deferred: bool = False  # stopped because the run ran out of time, not because of errors
    # Music videos that may be a new song's whose song version was not found yet.
    waiting: list[str] = field(default_factory=list)
    # A music video went up within max_age while its song's Art Track could not be read: a verdict
    # by the other tracks' dates waits for it until UNDETERMINED_CAP.
    recent_mv: bool = False
    # A music video within max_age whose song version was never found was left out of the verdict.
    unpaired: bool = False
    # A music video within max_age whose song was found only on another release, with an old date.
    elsewhere: bool = False
    # A music video's songs search kept failing past PAIR_LONG: a verdict by the other tracks' dates
    # waits for the search (until UNDETERMINED_CAP), as for a player outage.
    search_down: bool = False
    maybe: bool = False  # announced although it may not be new: the notice says so


@dataclass
class RunReport:
    polled: int = 0
    failures: int = 0
    missing_tabs: int = 0
    skipped: int = 0  # not polled because the run's time budget ran out
    skipped_sources: list[str] = field(default_factory=list)
    breaker_untried: list[str] = field(default_factory=list)  # not polled: the circuit breaker tripped
    breakage_suspected: bool = False  # tabs "missing" while no tab of that type could be read
    # Tab types most of whose recently polled tabs are failing, none of them readable in this run
    # (an API change answered with errors rather than with an unparseable page).
    failing_tab_types: list[str] = field(default_factory=list)
    failed_sources: list[str] = field(default_factory=list)  # sources whose poll failed in this run
    pending_misses: int = 0  # tabs missed once: confirmed (or not) by the next poll
    deferred_misses: int = 0  # misses left undecided because the run ran out of time
    repeat_failures: int = 0  # failures of sources that were failing already before this run
    item_polls: int = 0  # listings that returned at least one release
    canary_probes: int = 0
    canary_ok: int = 0
    baselined_sources: int = 0
    baselined_releases: int = 0
    enrich_attempts: int = 0
    enrich_failures: int = 0
    album_canary_probes: int = 0
    album_canary_ok: int = 0
    album_outage: bool = False  # no album could be loaded, a known one included, runs in a row
    publish_lookups: int = 0
    publish_errors: int = 0
    # ...of which answered "video unavailable" (removed, or not released yet): the player works.
    publish_gone: int = 0
    publish_dated: int = 0
    pair_lookups: int = 0  # song versions of music videos searched
    pair_errors: int = 0
    pair_outage: bool = False  # every songs search has failed or come back empty for PAIR_OUTAGE_AFTER
    # Lookups asked only to tell whether lookups work: left out of the error ratio (publish_blocked
    # holds their verdict).
    probe_lookups: int = 0
    probe_errors: int = 0
    probe_gone: int = 0
    # The songs search canary (asked to tell a search failing for one title from an outage): left out
    # of the error ratio too (it clears or keeps the outage clock).
    pair_probe_lookups: int = 0
    pair_probe_errors: int = 0
    # Failed lookups of tracks that had failed in an earlier run already (re-asked early), and of the
    # second and later versions of one song: like repeat poll failures, they say little about this run.
    lookup_repeat_errors: int = 0
    # Lookups asked to see whether lookups work failed with a bot check or an error.
    publish_blocked: bool = False
    bot_check: bool = False  # ...with YouTube's bot check (it comes and goes with the machine), not an error
    publish_albums: int = 0  # albums whose tracks were looked up and answered
    publish_albums_dated: int = 0  # ...of which at least one track had an upload time
    stats: Counter = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)  # one-off events the operator should know about

    @property
    def reachable(self) -> bool:
        """Some listing in this run returned releases: YouTube Music answered normally."""
        return self.item_polls > 0 or self.canary_ok > 0

    @property
    def poll_unhealthy(self) -> bool:
        if self.breakage_suspected or self.failing_tab_types:
            return True
        # Sources that were failing already (retried sooner than their normal interval) say
        # little about this run, unless nothing at all could be read.
        polled, failures = self.polled - self.repeat_failures, self.failures - self.repeat_failures
        if polled >= 4 and failures / polled > 0.5:
            return True
        return self.polled >= 4 and self.failures >= self.polled

    @property
    def enrich_unhealthy(self) -> bool:
        if self.album_outage:
            return True
        return self.enrich_attempts >= 3 and self.enrich_failures / self.enrich_attempts > 0.5

    @property
    def publish_unhealthy(self) -> bool:
        if self.pair_outage:
            return True
        if self.publish_blocked:
            return not self.bot_check  # (releases are judged without upload times then: nothing is wrong)
        gone = self.publish_gone - self.probe_gone  # answers, not failures: the player works
        pair_lookups = self.pair_lookups - self.pair_probe_lookups
        pair_errors = self.pair_errors - self.pair_probe_errors
        lookups = self.publish_lookups - self.probe_lookups + pair_lookups - self.lookup_repeat_errors
        errors = self.publish_errors - self.probe_errors - gone + pair_errors - self.lookup_repeat_errors
        if lookups >= 3 and errors / lookups > 0.5:
            return True
        # The songs search on its own (outnumbered by upload-time lookups), repeats included.
        if pair_lookups >= 4 and pair_errors * 2 > pair_lookups:
            return True
        # A player response without an upload time is not an exception, but when no lookup
        # at all returns one the freshness protection is silently off. One album whose tracks
        # all lack it is not enough to tell.
        return self.publish_albums >= 2 and self.publish_lookups - self.probe_lookups >= 4 and self.publish_albums_dated == 0

    @property
    def unhealthy(self) -> bool:
        return self.poll_unhealthy or self.enrich_unhealthy or self.publish_unhealthy

    def health_summary(self) -> str:
        parts = [f"取得 {self.failures}/{self.polled} 件失敗"
                 + (f"（以前から失敗中の {self.repeat_failures} 件を含む）" if self.repeat_failures else "")]
        if self.enrich_attempts:
            parts.append(f"詳細取得 {self.enrich_failures}/{self.enrich_attempts} 件失敗")
        if self.publish_lookups:
            parts.append(f"公開日時 {self.publish_lookups - self.publish_dated}/{self.publish_lookups} 件取得できず"
                         + (f"（以前から失敗中、または同じ曲の別の版の {self.lookup_repeat_errors} 件を含む）" if self.lookup_repeat_errors else ""))
        if self.pair_errors:
            parts.append(f"MV の楽曲版の検索 {self.pair_errors}/{self.pair_lookups} 件失敗")
        if self.pair_outage:
            parts.append("MV の楽曲版の検索が失敗し続けている")
        if self.publish_blocked:
            parts.append("曲の公開日時をまったく読めず（ボット確認かエラー）")
        if self.breakage_suspected:
            parts.append("タブの解析不能を検知")
        if self.failing_tab_types:
            parts.append(f"{'・'.join(self.failing_tab_types)} タブの大半が取得に失敗中")
        if self.album_outage:
            parts.append("既知のアルバムも含め詳細を取得できず")
        return "、".join(parts)


def merge_watchlist(artists: list[Artist], seen: SeenState) -> dict[str, Artist]:
    watch = {a.id: a for a in artists}
    for cid, info in seen.auto_artists.items():
        if cid in watch:
            continue
        watch[cid] = Artist(
            id=cid,
            name=str(info.get("name", cid)),
            brand=str(info.get("brand", "SERIES")),
            kind=str(info.get("kind", "idol")),
            poll=True,
            strict=True,
            auto=True,
        )
    return watch


def sync_missing_tabs(seen: SeenState, schedule: ScheduleState) -> None:
    """The durable list of missing tabs wins over the volatile schedule cache."""
    if not seen.missing_tabs_known:
        # seen.json from before missing_tabs existed: the schedule cache was the only record.
        # A baselined artist tab the cache does not know about and that no release was ever
        # credited to is most likely a gap too. Getting one wrong is harmless: a "missing" tab
        # that lists releases is simply taken off the list (it was baselined, so nothing old is
        # announced), whereas a known gap taken for a tab that vanished would count as a failure.
        with_items = {str(e.get("v", "")) for e in seen.releases.values()}
        seen.missing_tabs = {
            k for k in seen.baselined
            if not k.startswith("search:") and k.rpartition(":")[2] in TABS
            and (schedule.sources[k].get("missing") if k in schedule.sources else k not in with_items)
        }
        seen.missing_tabs_known = True
    for key in seen.missing_tabs:
        schedule.get(key)["missing"] = True
    for key, entry in schedule.sources.items():
        if entry.get("missing") and key not in seen.missing_tabs:
            entry["missing"] = False


def _probe_order(ids: list[str]) -> list[str]:
    """Every id, most telling first: first, last, middle, then evenly spread over the rest."""
    n = len(ids)
    order: list[int] = [i for i in (0, n - 1, n // 2) if 0 <= i < n]
    step = n
    while len(set(order)) < n and step > 1:
        step = max(step // 2, 1)
        order.extend(range(step // 2, n, step) if step > 1 else range(n))
    return list(dict.fromkeys(ids[i] for i in dict.fromkeys(order)))


_CLIENT_COUNTERS = ("publish_lookups", "publish_errors", "publish_gone", "publish_dated", "pair_lookups", "pair_errors")


def _covered(track: dict[str, Any], atv_tracks: list[dict[str, Any]]) -> bool:
    """A music-video track whose song has an Art Track in the same release (the song itself, or its
    off-vocal / instrumental version): that Art Track's upload time already tells."""
    title = norm_title(track.get("title"))
    if not title:
        return False
    for other in (norm_title(t.get("title")) for t in atv_tracks):
        if other == title or (other.startswith(title) and _INSTRUMENTAL_RE.fullmatch(other[len(title):])):
            return True
    return False


def _track_artists(track: dict[str, Any], release: Release) -> list[dict[str, Any]]:
    """The track's own artists (the release's when it lists none). The first is searched with the
    title, and the same song on another release must share one of them: a brand channel credited on a
    whole album is not the singer of every song on it."""
    out: list[dict[str, Any]] = []
    for a in (track.get("artists") or []) or release.artists:
        if isinstance(a, dict) and a.get("name") and all(a.get("name") != o["name"] for o in out):
            out.append({"name": str(a["name"]), "id": a.get("id")})
    return out


def _reach(items: list[dict[str, Any]]) -> int | None:
    """The oldest year a listing asked for newest first reached (None: unsorted or undated). A
    release of a later year missing from a partial listing has left it."""
    years = [extract_year(it) for it in items]
    if not years or any(y is None for y in years):
        return None
    ordered = [int(y) for y in years if y is not None]
    if any(a < b for a, b in zip(ordered, ordered[1:])):
        return None
    return ordered[-1]


def _plain_title(title: Any) -> str:
    """A title without punctuation: the same release is found as "VOY@GER【SideM盤】" and "VOY@GER (SideM盤)"."""
    plain = norm_title(title)
    return re.sub(r"[\W_]+", "", plain) or plain


def _later(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None or b is None:
        return a or b
    return max(a, b)


class Detector:
    def __init__(
        self,
        settings: Settings,
        watch: dict[str, Artist],
        client: YTMClient,
        seen: SeenState,
        schedule: ScheduleState,
        now: datetime,
        *,
        seed: bool = False,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.watch = watch
        self.client = client
        self.seen = seen
        self.schedule = schedule
        self.now = now
        self.seed = seed
        self.deadline = deadline  # time.monotonic() value after which no new work starts
        self._clock = clock
        self.min_year = jst_year(now) - 1
        self.known_ids: set[str] = set(watch)
        self.idols = IdolNames(settings, watch.values())
        self._idol_searches = {s.query: s for s in idol_searches(list(watch.values()), settings)}
        # Channels whose co-credit is enough to call a release IM@S (curated, not mixed).
        self.trusted_ids: set[str] = {a.id for a in watch.values() if not a.auto and not a.strict}
        # Sources that are known (durably) to have listed releases before.
        self._sources_with_items: set[str] = {str(e.get("v", "")) for e in seen.releases.values()}
        self.candidates: dict[str, Candidate] = {}
        self._baseline_items: list[tuple[str, str, str, int | None]] = []  # (browseId, title, source key, year)
        self._missing: list[tuple[Source, dict[str, Any]]] = []
        self._vanished: list[tuple[Source, dict[str, Any], str]] = []  # (source, entry, "gone"|"empty")
        self._polled: set[str] = set()
        # Order of events within the run, so evidence that a tab type parses only vouches for
        # misses that happened before it (a block that starts mid-run must not look like gaps).
        self._seq = 0
        self._last_ok: dict[str, int] = {}
        self._last_miss: dict[str, int] = {}
        # tab types whose canaries said "no" in this run, with the evidence then (asked again only after news)
        self._evidence_no: dict[str, tuple[int, int]] = {}
        self._ok_tabs: dict[str, list[tuple[int, Artist]]] = {}  # tabs that listed releases this run
        # What each tab listed in this run, and whether that was its whole catalog.
        self._listings: dict[str, tuple[set[str], bool]] = {}
        self._relink_index: dict[str, list[str]] | None = None
        self._listed_now: set[str] = set()
        self._order: dict[str, list[str]] = {}  # what each tab listed, in its order (newest first)
        self._unsorted: set[str] = set()  # tabs YouTube refused to sort: their order tells little
        self._extra_listings: dict[str, tuple[set[str], bool] | None] = {}  # twin tabs read only for a relink
        self._reach: dict[str, int | None] = {}  # see _reach()
        self._lookups_shown: bool | None = None  # whether lookups were shown to work (or not) in this run
        self._probe_rounds = 0
        self._probe_asked: Counter = Counter()
        self._probe_bad: set[str] = set()  # probes that failed with a bot check or an error
        self._emptied_now: set[str] = set()  # artist tabs that answered without any release in this run
        self._search_canary: bool | None = None  # whether the songs search answers (asked once a run)
        # {release: {music video: [its song's versions on other releases]}} found in this run (kept as "el")
        self._found_elsewhere: dict[str, dict[str, list[str]]] = {}
        # {release: {music video: the oldest upload time read of its song}} in this run, when old (kept as "eo")
        self._oldest_elsewhere: dict[str, dict[str, str]] = {}
        self._probe_lone_bad = False  # a lone probe failed both times in one round
        self._probe_lookups = self._probe_errors = self._probe_gone = 0
        self._refused = 0  # lookups of this run that YouTube's bot check turned away
        self._plays_shown: bool | None = None  # see _plays_are_shown()
        self._maybes: Counter[str] = Counter()  # {source: releases announced with a warning in this run}
        self._held: dict[str, list[str]] = {}  # {what turned up where: releases not announced, told together}
        self._last_gone = False  # the last lookup failed with a "video unavailable" answer
        # Song canaries asked in this run: answered, failed, failed as "video unavailable".
        self._canary_ok: set[str] = set()
        self._canary_failed: set[str] = set()
        self._canary_gone: set[str] = set()
        # Upload times read in this run: (video, its release's tracks, that release), offered as canaries.
        self._canary_offers: list[tuple[str, frozenset[str], str | None]] = []
        self._reading: str | None = None  # the release being judged
        self._pair_budget = MV_PAIRS_PER_RUN
        if schedule.song_canary:  # remembered by an earlier version
            if schedule.song_canary not in seen.song_canaries and len(seen.song_canaries) < SONG_CANARIES:
                seen.song_canaries.append(schedule.song_canary)
            schedule.song_canary = ""
        # The client's counters at the start, so only this run's lookups count.
        self._client_start = {k: int(getattr(client, k, 0) or 0) for k in _CLIENT_COUNTERS}
        # Releases found on a first poll count as new only if they went live after this.
        self._watch_start = parse_iso(seen.seed_at) or parse_iso(seen.created_at)
        self.releases: list[Release] = []
        self.report = RunReport()
        sync_missing_tabs(seen, schedule)

    def _out_of_time(self, grace: float = 0.0) -> bool:
        return self.deadline is not None and self._clock() > self.deadline + grace

    # ------------------------------------------------------------------ polling
    def poll(self, sources: list[Source]) -> None:
        if self.seed:
            before = (set(self.seen.baselined), set(self.seen.missing_tabs))
        # Sources that answered last time first (stable otherwise): retries of failing ones (dead
        # channels) must not trip the breaker before anything had a chance to answer.
        sources = sorted(sources, key=lambda s: int(self.schedule.sources.get(s.key, {}).get("errors") or 0) > 0)
        consecutive_failures = 0
        consecutive_any = 0  # every failure since the last success, repeat failures included
        any_ok = False
        poll_deadline: float | None = None
        for i, source in enumerate(sources):
            clock = self._clock() if self.deadline is not None else 0.0
            if self.deadline is not None and poll_deadline is None:
                # Polling stops a little earlier, so the candidates found are judged in this run.
                budget = max(self.deadline - clock, 0.0)
                reserve = 0.0 if self.seed else min(CANDIDATE_RESERVE_SEC, CANDIDATE_RESERVE_SHARE * budget)
                poll_deadline = self.deadline - reserve
            if poll_deadline is not None and clock > poll_deadline:
                self.report.skipped += len(sources) - i
                self.report.skipped_sources = [s.key for s in sources[i:]]
                log.warning("time budget used up; %d sources left for the next run", len(sources) - i)
                break
            failing_before = int(self.schedule.sources.get(source.key, {}).get("errors") or 0) > 0
            ok = self._poll_one(source)
            if ok:
                any_ok = True
                consecutive_failures = consecutive_any = 0
            else:
                consecutive_any += 1
                if not failing_before or self.seed or not any_ok:
                    # A source that was failing already and is retried early fails again: that says
                    # little about the sources behind it, once something answered in this run. Not
                    # during the seed (which polls nothing else and must not spend every run on them),
                    # and not while nothing answered at all (a total block: requests that hang cost a
                    # minute each). A long run of failures of any kind still trips the breaker.
                    consecutive_failures += 1
            if consecutive_failures >= POLL_BREAKER or consecutive_any >= 2 * POLL_BREAKER:
                tripped = consecutive_failures if consecutive_failures >= POLL_BREAKER else consecutive_any
                if i + 1 < len(sources):
                    rest = [s.key for s in sources[i + 1 :]]
                    self.report.polled += len(rest)
                    self.report.failures += len(rest)
                    # Those that were failing already count as such: a trip must not make them news.
                    self.report.repeat_failures += sum(
                        1 for k in rest if int(self.schedule.sources.get(k, {}).get("errors") or 0) > 0
                    )
                    self.report.breaker_untried = rest
                    self.report.errors.append(f"{tripped} consecutive failures: skipped the remaining {len(rest)} sources")
                    log.error("%d consecutive poll failures; skipping the remaining %d sources", tripped, len(rest))
                    break
        self._resolve_missing()
        if not self.seed:
            self.report.failing_tab_types = self._failing_tab_types()
        if self.seed and self._polled and not self._confirm_reachable():
            # Nothing returned a single release and no known-good tab could be read: whatever
            # this run "saw" (empty or missing tabs) is not trustworthy enough to baseline.
            self.seen.baselined, self.seen.missing_tabs = before
            self._baseline_items.clear()
            self.report.errors.append("no listing returned any release; nothing was baselined")
            log.error("seed run could not read any release; nothing baselined")
            return
        self._apply_baselines()

    def _failing_tab_types(self) -> list[str]:
        """Tab types that failed in this run, none of them readable, while most of their recently
        polled tabs keep failing. An API change answered with errors (HTTP 400 for the tab params)
        never looks like missing tabs, and its failures soon all count as repeat failures."""
        failed_now = {key.rpartition(":")[2] for key in self.report.failed_sources}
        since = self.now - TYPE_FAILING_WINDOW
        broken = []
        for tab in TABS:
            if tab not in failed_now or tab in self._last_ok:
                continue
            recent = failing = 0
            for key, entry in self.schedule.sources.items():
                channel, _, kind = key.rpartition(":")
                artist = self.watch.get(channel)
                if kind != tab or artist is None or not artist.poll or key in self.seen.missing_tabs:
                    continue
                last = parse_iso(entry.get("last"))
                if last is None or last < since:
                    continue
                recent += 1
                failing += 1 if int(entry.get("errors") or 0) > 0 else 0
            if failing >= TYPE_FAILING_MIN and failing * 2 > recent:
                broken.append(tab)
                self.report.errors.append(f"{failing} of the {recent} {tab} tabs polled in the last day are failing")
        return broken

    def _fetch(self, source: Source) -> list[dict[str, Any]]:
        if source.kind == "search":
            assert source.query is not None
            return self.client.search_albums(source.query, source.limit(self.settings))
        assert source.artist is not None and source.tab is not None
        return self.client.artist_releases(source.artist.id, source.tab)

    def _known_to_exist(self, source: Source) -> bool:
        """The tab listed releases (or at least existed) when it was baselined."""
        return source.key in self._sources_with_items or (
            source.key in self.seen.baselined and source.key not in self.seen.missing_tabs
        )

    def _poll_one(self, source: Source) -> bool:
        entry = self.schedule.get(source.key)
        prev_count = int(entry.get("count") or 0)
        self.report.polled += 1
        self._polled.add(source.key)
        self._seq += 1
        fallbacks = self._client_count("fallbacks")
        try:
            items = self._fetch(source)
        except TabMissing:
            self.report.missing_tabs += 1
            if source.key in self.seen.missing_tabs:
                entry.update(last=iso(self.now), count=0, errors=0, missing=True)  # still missing
                self._mark_baselined(source)
                return True
            self._last_miss[source.tab or ""] = self._seq
            if prev_count > 0 or self._known_to_exist(source):
                # The tab existed before: a breakage unless it stays gone while others parse.
                self._vanished.append((source, entry, "gone"))
                return False
            self._missing.append((source, entry))
            return True
        except FetchError as exc:
            self._fail(source, entry, f"{source.key}: {exc}")
            return False

        items = [it for it in items if isinstance(it, dict) and it.get("browseId")]
        if not items and (prev_count > 0 or source.key in self._sources_with_items):
            if source.kind == "artist":
                self._last_miss[source.tab or ""] = self._seq
                self._vanished.append((source, entry, "empty"))
            else:
                self._fail(source, entry, f"{source.key}: returned 0 items (had {prev_count or 'some'})")
            return False

        if not items:
            # Nothing to record, not even during the seed: soft blocks answer with empty lists, and
            # baselining a source as empty would announce its whole catalog once the block ends.
            # The source stays unread (the seed or its first poll reads it again); a pending miss
            # is neither confirmed nor cleared by it.
            entry.update(last=iso(self.now), count=0, errors=0)
            if source.key in self.seen.missing_tabs:
                entry["missing"] = True  # an empty answer for a missing tab proves nothing
            return True

        years = [y for y in (extract_year(it) for it in items) if y is not None]
        entry.update(last=iso(self.now), count=len(items), miss_streak=0, vanished_streak=0, errors=0, missing=False)
        self.seen.seed_missed.discard(source.key)  # (a miss of the seed counts only when the next answer misses too)
        entry.pop("vanished_since", None)
        entry.pop("vanished_ok", None)
        if years:
            entry["latest_year"] = max(years)
        # A tab that appears (an idol's debut album) or was taken for missing by mistake (it
        # answered without contents twice): what went live since it was found missing is new.
        appeared = source.key in self.seen.missing_tabs
        # A tab that listed releases before it went missing has a history: its catalog is known,
        # so whatever it lists now is judged like any channel's new releases. (Releases listed by
        # several tabs are credited to one of them only, so a tab that vanished is marked as well.)
        had_items = source.key in self._sources_with_items or source.key in self.seen.vanished_tabs
        self.seen.vanished_tabs.discard(source.key)
        missing_since = parse_iso(self.seen.missing_since.pop(source.key, None)) or self._watch_start
        self.seen.missing_tabs.discard(source.key)
        self.report.item_polls += 1
        self._listings[source.key] = ({str(it["browseId"]) for it in items}, len(items) < LISTING_LIMIT)
        self._reach[source.key] = _reach(items)
        self._order[source.key] = [str(it["browseId"]) for it in items]
        if self._client_count("fallbacks") > fallbacks:
            self._unsorted.add(source.key)
        if source.kind == "artist":
            self._last_ok[source.tab or ""] = self._seq
            assert source.artist is not None
            self._ok_tabs.setdefault(source.tab or "", []).append((len(items), source.artist))

        if source.idol:
            # A name finds hundreds of releases of other artists: they are not even recorded.
            items = [it for it in items if search_result_is_imas(
                self.settings, str(it.get("title") or ""), it.get("artists") or [], self.known_ids, self.idols)]

        if self.seed:
            for it in items:
                self._baseline_items.append((it["browseId"], str(it.get("title") or ""), source.key, extract_year(it)))
            self._mark_baselined(source)
            self.seen.silent_first.discard(source.key)
            return True

        # First polls: a new channel, a source that could not be read during the seed, a tab that
        # appeared. Older releases are recorded; newer ones need an upload time that proves they
        # went live after the bot started watching (or after the tab was found missing).
        first_poll = (
            (appeared and not had_items) or source.key in self.seen.silent_first or source.key not in self.seen.baselined
        )
        not_before = (missing_since if appeared else self._watch_start) if first_poll else None
        if first_poll:
            self._mark_baselined(source)
            self.seen.silent_first.discard(source.key)
        for it in items:
            bid = it["browseId"]
            self._backfill(self.seen.releases.get(bid), it)
            existing = self.candidates.get(bid)
            if existing is not None:
                self._merge(existing, source, first_poll, not_before)
                continue
            seen_entry = self.seen.releases.get(bid)
            if seen_entry is not None:
                cand = self._from_seen(bid, it, seen_entry, source, first_poll, not_before)
                if cand is not None:
                    self.candidates[bid] = cand
                continue
            if first_poll:
                year = extract_year(it)
                if year is not None and year < self.min_year:
                    self._baseline_items.append((bid, str(it.get("title") or ""), source.key, year))
                    continue
            self.candidates[bid] = Candidate(
                browse_id=bid, item=it, source=source, origins={source.key} if first_poll else set(),
                strikes=self._strikes(bid), not_before=not_before if first_poll else None,
            )
        return True

    @staticmethod
    def _backfill(entry: dict[str, Any] | None, item: dict[str, Any]) -> None:
        """What an earlier version did not record, read once from a listing: the fingerprint of a title
        it cut at 80 characters, and the listed year (both used to recognize a re-listing)."""
        if entry is None or entry.get("s") not in RELINKABLE:
            return
        if "h" not in entry and len(str(entry.get("t") or "")) == TITLE_CHARS:
            full = str(item.get("title") or "")
            if full[:TITLE_CHARS] == entry["t"]:
                entry["h"] = title_hash(full)
        if not entry.get("y"):
            year = extract_year(item)
            if year is not None:
                entry["y"] = year

    @staticmethod
    def _vouches(source: Source, first_poll: bool, origins: set[str]) -> bool:
        """A channel with a history that lists a release as new proves it is new to that channel.
        Search results (they drift) and channels on their first poll prove nothing."""
        return source.kind == "artist" and not first_poll and source.key not in origins

    def _merge(self, cand: Candidate, source: Source, first_poll: bool, not_before: datetime | None) -> None:
        if cand.origins:
            if first_poll:
                cand.origins.add(source.key)
                cand.not_before = _later(cand.not_before, not_before)
            elif self._vouches(source, first_poll, cand.origins):
                cand.origins, cand.not_before = set(), None
                cand.source = source
                return
        if cand.source.kind == "search" and source.kind == "artist":
            # Judge it under the channel's rules rather than the stricter search rules; a channel
            # on its first poll still needs proof of freshness.
            cand.source = source
            if first_poll and not cand.origins:
                cand.origins, cand.not_before = {source.key}, not_before

    @staticmethod
    def _entry_origins(entry: dict[str, Any]) -> set[str]:
        origins = {str(o) for o in (*(entry.get("o") or []), *(entry.get("ol") or []))}
        if entry.get("l") and entry.get("v"):  # retry entries written by an earlier version
            origins.add(str(entry["v"]))
        return origins

    def _from_seen(
        self, bid: str, item: dict[str, Any], entry: dict[str, Any], source: Source, first_poll: bool,
        not_before: datetime | None,
    ) -> Candidate | None:
        """A listed release that is already in seen.json: judge it (again) or leave it alone."""
        status, origins = entry.get("s"), self._entry_origins(entry)
        if status == STATUS_RETRY:
            via = str(entry.get("v", ""))
            if source.kind == "search" and self._polled_artist(via):
                # Waiting for its channel's rules: a search hit (often matched only by the artist
                # name) must not turn it into a search verdict and reset its failure counters.
                return None
            # Not judged yet. A regular one stays regular; one found by first polls keeps needing
            # proof unless a channel with a history vouches for it.
            stored_nb = parse_iso(entry.get("nb"))
            if origins:
                if first_poll:
                    origins.add(source.key)
                    stored_nb = _later(stored_nb, not_before)
                elif self._vouches(source, first_poll, origins):
                    origins, stored_nb = set(), None
            return Candidate(bid, item, source, origins=origins, strikes=self._strikes(bid),
                             not_before=stored_nb if origins else None)
        if status == STATUS_BASELINE and entry.get("r") == REASON_LATE_NODATE and first_poll:
            # Another channel's first poll lists it too: remember it, so its next poll does not
            # count as "a channel with a history".
            if source.key not in origins:
                entry["ol"] = sorted({*(entry.get("ol") or []), source.key})
            return None
        if not self._rejudge(entry, source, first_poll, origins):
            return None
        stored_nb = parse_iso(entry.get("nb"))
        if first_poll:
            origins.add(source.key)
            stored_nb = _later(stored_nb, not_before)
        elif self._vouches(source, first_poll, origins):
            origins = set()
        return Candidate(bid, item, source, origins=origins, strikes=self._strikes(bid),
                         not_before=stored_nb if origins else None)

    def _polled_artist(self, key: str) -> bool:
        """``key`` is an artist tab that is still being polled."""
        channel, _, tab = key.rpartition(":")
        artist = self.watch.get(channel)
        return tab in TABS and artist is not None and artist.poll

    def _rejudge(self, entry: dict[str, Any], source: Source, first_poll: bool, origins: set[str]) -> bool:
        """Re-open a verdict that only the rules of another source produced.

        * a search rejection (not IM@S enough, or no upload time to prove freshness) must not
          hide a release that a curated channel lists;
        * a first poll that baselined a release for lack of an upload time must not hide it
          from a channel with a history that now lists it as new.
        Verdicts based on an old year or an old upload time are final.
        """
        status, reason, via = entry.get("s"), entry.get("r"), str(entry.get("v", ""))
        if source.kind == "artist" and status == STATUS_STALE and reason == REASON_UNWATCHED:
            return True  # closed only because nothing watched it any more
        if source.kind != "artist" or source.key == entry.get("v"):
            return False
        if via.startswith("search:") and (
            status == STATUS_FILTERED or (status == STATUS_STALE and reason == REASON_NODATE)
        ):
            return True
        return status == STATUS_BASELINE and reason == REASON_LATE_NODATE and self._vouches(source, first_poll, origins)

    def _mark_baselined(self, source: Source) -> None:
        if source.key not in self.seen.baselined:
            self.seen.baselined.add(source.key)
            self.report.baselined_sources += 1

    def _fail(self, source: Source, entry: dict[str, Any], message: str) -> None:
        log.warning("poll failed: %s", message)
        self.report.failures += 1
        if int(entry.get("errors") or 0) > 0:
            self.report.repeat_failures += 1
        self.report.failed_sources.append(source.key)
        self.report.errors.append(message)
        # Record the attempt so a persistently broken source does not hog every run's budget,
        # but keep count/latest_year so the anomaly checks keep working.
        entry.update(last=iso(self.now), errors=int(entry.get("errors") or 0) + 1)

    def _set_missing(self, source: Source, entry: dict[str, Any], since: datetime | None = None) -> None:
        # A tab that does not exist is an empty baseline: when it appears later, the releases it
        # lists that went live after ``since`` (e.g. an idol's debut album) are new. A tab that was
        # never read keeps the seed start as its limit, so its catalog is not announced.
        entry.update(last=iso(self.now), count=0, errors=0, missing=True)
        since = since or self.now
        if source.key in self.seen.silent_first or source.key not in self.seen.baselined:
            since = min(since, self._watch_start or since)
        self.seen.missing_tabs.add(source.key)
        self.seen.missing_since[source.key] = iso(since)
        self.seen.silent_first.discard(source.key)
        self._mark_baselined(source)

    # ------------------------------------------------------- missing-tab evidence
    def _canaries(self, tab: str) -> list[Artist]:
        """Tabs of this type that are known to list releases, best first: healthy baselined tabs
        not polled in this run, then tabs that listed releases earlier in this run (during a
        first seed nothing else is known; asking one of them again shows whether tabs still parse
        *now*, after the misses), then tabs that have been failing lately. Those go last rather
        than not at all: when every tab of a type has been failing for days, asking them is the
        only way to keep noticing that the type is broken."""
        healthy, failing = [], []
        for a in self.watch.values():
            key = f"{a.id}:{tab}"
            if not a.poll or key in self._polled or key not in self.seen.baselined or key in self.seen.missing_tabs:
                continue
            entry = self.schedule.sources.get(key, {})
            count = int(entry.get("count") or 0)
            rank = ((key not in self._sources_with_items, not a.is_group, -count, key), a)
            if int(entry.get("errors") or 0) or int(entry.get("vanished_streak") or 0):
                failing.append(rank)
            else:
                healthy.append(rank)
        chosen = [a for _, a in sorted(healthy, key=lambda r: r[0])]
        chosen += [a for _, a in sorted(self._ok_tabs.get(tab, []), key=lambda r: -r[0])]
        chosen += [a for _, a in sorted(failing, key=lambda r: r[0])]
        return list({a.id: a for a in chosen}.values())[:CANARIES_PER_TAB]

    def _tab_evidence(self, tab: str) -> str:
        """"yes": tabs of this type parse (shown after the last miss); "no": they do not;
        "unknown": nothing to ask; "later": out of time (or probes) to ask."""
        if self._last_ok.get(tab, 0) > self._last_miss.get(tab, 0):
            return "yes"
        evidence = (self._last_ok.get(tab, 0), self._last_miss.get(tab, 0))
        if self._evidence_no.get(tab) == evidence:
            return "no"  # (asked in this run, and nothing listed or missed since: no more canaries)
        if self._out_of_time(CANARY_GRACE_SEC):
            return "later"
        canaries = self._canaries(tab)
        tried = 0
        answered = False  # a canary answered (missing or empty), as opposed to a network error
        for artist in canaries:
            if self.report.canary_probes >= MAX_CANARY_PROBES or self._out_of_time(CANARY_GRACE_SEC):
                break
            tried += 1
            self.report.canary_probes += 1
            key = f"{artist.id}:{tab}"
            self._polled.add(key)
            try:
                items = self.client.artist_releases(artist.id, tab)
            except TabMissing:
                log.warning("canary %s could not be parsed", key)
                answered = True
                continue
            except FetchError as exc:
                log.warning("canary %s could not be read: %s", key, exc)
                continue
            if items:
                log.info("canary %s parsed fine (%d releases)", key, len(items))
                self.report.canary_ok += 1
                self._seq += 1
                self._last_ok[tab] = self._seq
                return "yes"
            answered = True
        if not tried:
            return "later" if self._out_of_time(CANARY_GRACE_SEC) or canaries else "unknown"
        if answered or tried == len(canaries):
            self._evidence_no[tab] = evidence
            return "no"
        return "later"  # stopped early after network errors only: ask again next run

    def _confirm_reachable(self) -> bool:
        if self.report.reachable:
            return True
        return any(self._tab_evidence(tab) == "yes" for tab in TABS)

    def _resolve_missing(self) -> None:
        for tab in TABS:
            misses = [(s, e) for s, e in self._missing if s.tab == tab]
            vanished = [(s, e, k) for s, e, k in self._vanished if s.tab == tab]
            if not misses and not vanished:
                continue
            evidence = self._tab_evidence(tab)
            if evidence == "later":
                # No time left to check: decide nothing (the next run polls them again).
                self.report.deferred_misses += len(misses) + len(vanished)
                for source, entry in misses:
                    entry["last"] = iso(self.now)
                for source, entry, _ in vanished:
                    entry["last"] = iso(self.now)
                continue
            if evidence == "no" or (evidence == "unknown" and len(misses) + len(vanished) >= SUSPICIOUS_MISSING_MIN):
                # Hundreds of channels do not lose their tabs at once: the parser or API broke.
                self.report.breakage_suspected = True
                for source, entry in misses:
                    self._fail(source, entry, f"{source.key}: tab reported missing (suspected breakage)")
                for source, entry, kind in vanished:
                    self._fail(source, entry, f"{source.key}: tab {kind} (suspected breakage)")
                self.report.errors.append(
                    f"{len(misses) + len(vanished)} {tab} tabs looked missing or empty and no {tab} tab "
                    f"could be read after them; treated as a breakage"
                )
                continue
            for source, entry in misses:
                streak = int(entry.get("miss_streak") or 0) + 1
                if self.seed and source.key in self.seen.seed_missed:
                    streak = max(streak, 2)  # (the first miss of the seed is durable: the cache may be lost)
                entry.update(last=iso(self.now), count=0, errors=0, miss_streak=streak)
                # Two misses in a row (also during the seed), so one odd response cannot demote a tab.
                if streak >= 2:
                    self._set_missing(source, entry)
                    self.seen.seed_missed.discard(source.key)
                else:
                    self.report.pending_misses += 1
                    if self.seed:
                        self.seen.seed_missed.add(source.key)
            for source, entry, kind in vanished:
                self._resolve_vanished(source, entry, kind, proven=evidence == "yes")
        self._missing.clear()
        self._vanished.clear()

    def _resolve_vanished(self, source: Source, entry: dict[str, Any], kind: str, *, proven: bool) -> None:
        if proven:
            self._emptied_now.add(source.key)
            streak = int(entry.get("vanished_streak") or 0) + 1
            since = parse_iso(entry.get("vanished_since")) or self.now
            entry.update(vanished_streak=streak, vanished_since=iso(since))
            if entry.get("vanished_ok") or (
                streak >= VANISHED_LIMIT and self.now - since >= timedelta(days=VANISHED_MIN_DAYS)
            ):
                # Gone for days while other tabs parse fine (a release taken down, a single
                # reclassified): stop reporting it as a failure, and tell the operator once.
                if not entry.get("vanished_ok"):
                    message = (
                        f"{source.name} ({source.key}) のタブが {streak} 回・{(self.now - since).days} 日続けて"
                        f"{'消えている' if kind == 'gone' else '空になっている'}ため、{'存在しないタブ' if kind == 'gone' else '空のタブ'}として扱います"
                    )
                    log.error(message)
                    self.report.notices.append(message)
                entry["vanished_ok"] = True
                if kind == "gone":
                    self._set_missing(source, entry, since)
                    self.seen.vanished_tabs.add(source.key)  # it listed releases: it has a history
                else:
                    entry.update(last=iso(self.now), count=0, errors=0)
                return
        what = "vanished" if kind == "gone" else "returned 0 items"
        self._fail(source, entry, f"{source.key}: tab {what} (had releases before)")

    def _apply_baselines(self) -> None:
        for bid, title, key, year in self._baseline_items:
            if bid in self.candidates or self.seen.is_seen(bid):
                continue
            self.seen.mark(bid, title=title, status=STATUS_BASELINE, via=key, when=self.now, extra={"y": year})
            self.report.baselined_releases += 1
        self._baseline_items.clear()

    # --------------------------------------------------------------- candidates
    def _strikes(self, bid: str) -> int:
        entry = self.seen.releases.get(bid) or {}
        return int(entry.get("f") or 0) if entry.get("s") == STATUS_RETRY else 0

    def _source_for(self, key: str) -> Source | None:
        """The source a stored verdict was made under, if it is still watched."""
        if key.startswith("search:"):
            query = key[len("search:"):]
            if query in self.settings.search_queries:
                return Source(key=key, kind="search", name=f"検索「{query}」", query=query)
            return self._idol_searches.get(query)
        channel, _, tab = key.rpartition(":")
        artist = self.watch.get(channel)
        if artist is None or not artist.poll or tab not in TABS:
            return None
        return Source(key=key, kind="artist", name=artist.name, artist=artist, tab=tab)

    def _fallback_source(self) -> Source | None:
        if not self.settings.search_queries:
            return None
        query = self.settings.search_queries[0]
        return Source(key=f"search:{query}", kind="search", name=f"検索「{query}」", query=query)

    def _add_orphans(self) -> None:
        """Releases waiting to be judged ("retry") are normally judged again when a source lists
        them. One that no source listed in this run (a search hit that drifted out of the results,
        or one a search listed while its channel was not polled) is judged on its stored rules."""
        due = []
        for bid, entry in self.seen.releases.items():
            if entry.get("s") != STATUS_RETRY or bid in self.candidates:
                continue
            waiting = self.schedule.albums.get(bid, {})
            last = parse_iso(waiting.get("t"))
            since = parse_iso(entry.get("ud"))
            hurry = waiting.get("bl") and since is not None and self.now - since < BLOCKED_RETRY_FOR
            if last is not None and self.now - last < (BLOCKED_RETRY_EVERY if hurry else ORPHAN_RETRY_EVERY):
                continue
            # A source that is no longer watched (a query reworded, a channel removed): judge it
            # under the search rules, the strictest ones, rather than leave it waiting forever.
            source = self._source_for(str(entry.get("v", "")))
            fallback = source is None
            source = source or self._fallback_source()
            if source is None:
                # No search to judge it by either: close it (a channel that lists it again re-opens it).
                log.warning("%s (%s): its source is no longer watched; not judged", bid, entry.get("t"))
                # Its first-poll rules are kept: the channel that re-opens it must still prove it new.
                self.seen.mark(bid, title=str(entry.get("t") or ""), status=STATUS_STALE, via=str(entry.get("v", "")),
                               when=self.now, extra={"r": REASON_UNWATCHED, "o": entry.get("o"), "nb": entry.get("nb")})
                self.schedule.albums.pop(bid, None)
                self.report.stats["unwatched"] += 1
                continue
            due.append((last or datetime.min.replace(tzinfo=timezone.utc), bid, entry, source, fallback))
        due.sort(key=lambda d: (d[0], d[1]))
        for _, bid, entry, source, fallback in due[:ORPHANS_PER_RUN]:
            origins = self._entry_origins(entry)
            item = {"browseId": bid, "title": str(entry.get("t") or "")}
            if entry.get("y"):
                item["year"] = str(entry["y"])
            self.candidates[bid] = Candidate(
                browse_id=bid, item=item, source=source,
                origins=origins, strikes=self._strikes(bid),
                not_before=parse_iso(entry.get("nb")) if origins else None, orphan=True, fallback=fallback,
            )
            self.report.stats["orphan_retry"] += 1

    def process_candidates(self) -> list[Release]:
        self._add_orphans()
        budget = self.settings.max_enrich_per_run
        stats = self.report.stats
        consecutive_failures = 0
        loads: list[int] = []  # positions (in this run's album requests) that loaded fine
        loaded_bids: list[str] = []
        failed: list[tuple[int, Candidate, str, bool]] = []
        position = 0

        # Releases whose album failed before go last, so they cannot starve new ones.
        for cand in sorted(self.candidates.values(), key=lambda c: c.strikes):
            bid, item, source = cand.browse_id, cand.item, cand.source
            title = str(item.get("title") or "")
            year = extract_year(item)
            known_bad = cand.strikes >= ALBUM_STRIKES

            # Cheap checks first: no network.
            if year is not None and year < self.min_year:
                if cand.late_baseline:
                    self._mark(cand, title, STATUS_BASELINE)
                else:
                    self._mark(cand, title, STATUS_STALE, reason="year")
                stats["stale_year"] += 1
                continue
            if source.kind == "search" and not cand.orphan and not search_result_is_imas(
                self.settings, title, item.get("artists") or [], self.known_ids, self.idols
            ):
                self._mark(cand, title, STATUS_FILTERED)
                stats["filtered"] += 1
                continue
            stored = self.seen.releases.get(bid) or {}
            retrying = stored.get("s") == STATUS_RETRY
            cand.twin, unsure = self._relink_twin(cand, str(stored["rl"]) if retrying and stored.get("rl") else None)
            cand.relink_since = (parse_iso(stored.get("rw")) if retrying else None) or (self.now if unsure else None)
            if cand.twin and unsure:
                assert cand.relink_since is not None
                twin_tab = str((self.seen.releases.get(cand.twin) or {}).get("v", ""))
                # Runs in which that tab answered without any release while the candidate waits, kept
                # with the candidate ("rv"): the cache that holds the tab's own record may be lost.
                emptied = int(stored.get("rv") or 0) if retrying and stored.get("rl") == cand.twin else 0
                cand.relink_emptied = min(2, emptied + int(twin_tab in self._emptied_now))  # (2 is enough)
                if self.now - cand.relink_since < RELINK_WAIT:
                    self.schedule.albums.get(bid, {}).pop("bl", None)  # (waits for something else now)
                    self._retry(cand, title)  # its twin's tab may answer in a later run
                    stats["relink_wait"] += 1
                    continue
                tab_entry = self.schedule.sources.get(twin_tab, {})
                emptied_tab = cand.relink_emptied >= 2 or (int(tab_entry.get("vanished_streak") or 0) >= 2 and (
                    int(tab_entry.get("errors") or 0) > 0 or bool(tab_entry.get("vanished_ok"))))
                if emptied_tab and twin_tab.rpartition(":")[2] in self._lister_kinds(cand):
                    # That tab has answered without any release (while others parse) all along: the twin
                    # left it (an emptied tab is taken for gone only after days). Judged as a re-listing,
                    # if the candidate is listed as the same kind of release (a re-delivery keeps it; an
                    # album named after its lead single does not).
                    pass
                else:
                    log.info("%s (%s): the tab of %s could not be read for %s; judged as a release of its own",
                             bid, title, cand.twin, RELINK_WAIT)
                    cand.twin = None
            if budget <= 0 or consecutive_failures >= ENRICH_BREAKER or self._out_of_time():
                self._retry(cand, title)
                stats["deferred"] += 1
                continue
            budget -= 1
            position += 1

            try:
                album = self.client.album(bid)
            except FetchError as exc:
                permanent = isinstance(exc, PermanentFetchError)
                log.warning("could not load album %s (%s): %s", bid, title, exc)
                stats["enrich_rejected" if permanent else "enrich_failed"] += 1
                if not known_bad and not permanent:  # 4xx are judged below
                    self.report.enrich_attempts += 1
                    self.report.enrich_failures += 1
                    consecutive_failures += 1
                failed.append((position, cand, title, permanent))
                continue
            if not known_bad:
                self.report.enrich_attempts += 1
            consecutive_failures = 0
            loads.append(position)
            loaded_bids.append(bid)

            release = self._build_release(bid, item, album, source)
            if not self._is_relevant(release, source):
                self._mark(cand, release.title, STATUS_FILTERED)
                stats["filtered"] += 1
                continue

            if cand.twin and self._is_relink(cand, cand.twin, release):
                self._mark(cand, release.title, STATUS_STALE, reason=REASON_RELINK)
                stats["relink"] += 1
                continue

            fresh = self._judge(cand, release, album)
            if fresh.fresh is None:
                verdict = self._undetermined(cand, release, fresh, album)
                if verdict is None:
                    continue
                fresh = verdict
            if not fresh.fresh:
                if fresh.unpaired and not cand.late_baseline:
                    message = (f"「{release.title}」({bid}) の MV の楽曲版が {PAIR_LONG.days} 日間見つからないため、"
                               f"ほかの収録曲の公開日時で判定しました（新譜とは判定されませんでした）")
                    log.warning(message)
                    self.report.notices.append(message)
                elif fresh.elsewhere and not cand.late_baseline:
                    message = (f"「{release.title}」({bid}) の MV の曲が {PAIR_LONG.days} 日間、別のリリースの同じ曲名の"
                               f"曲としか見つからないため、その曲の最も古い公開日時（MV やほかの版を含む）で判定しました"
                               f"（新譜とは判定されませんでした）")
                    log.warning(message)
                    self.report.notices.append(message)
                self._mark_not_fresh(cand, release, fresh.date)
                stats["stale_date"] += 1
                continue
            release.published_at = iso(fresh.date) if fresh.date else None
            if fresh.maybe:
                release.caution = "以前からある作品か、別の版かもしれません（公開日時を確認できませんでした）"

            # An orphan judged by search rules because its channel was removed from the watchlist
            # must not bring that channel back through discovery.
            if self.settings.discovery_enabled and not cand.fallback:
                self._discover(release, album)

            self.seen.mark(bid, title=release.title, status=STATUS_PENDING, via=source.key, when=self.now,
                           extra={"y": release.year})
            self.releases.append(release)
            stats["new"] += 1

        # Is a failure about the album, or about get_album? Only an album that loaded *after* it
        # tells: a tail of failures is throttling or an outage starting. When failures have no
        # load after them, known albums are asked at the end of the run ("album canaries").
        tail = [f for f in failed if not any(p > f[0] for p in loads)]
        canary = self._album_canary(loaded_bids, {f[1].browse_id for f in failed}) if tail else None
        if canary:
            loads.append(position + 1)
        for pos, cand, title, permanent in failed:
            loaded_later = any(p > pos for p in loads)
            if permanent and not loaded_later and cand.strikes < ALBUM_STRIKES:
                # A 4xx that no later load shows to be about this album: perhaps a run-wide
                # refusal (bot check, API change).
                self.report.enrich_attempts += 1
                self.report.enrich_failures += 1
            if loaded_later:
                evidence: bool | None = True
            elif canary is False and not loads:
                evidence = False  # no album at all could be loaded in this run
            else:
                evidence = None  # it worked earlier in the run: throttling may have started
            self._album_failed(cand, title, evidence=evidence)
        # Runs in a row in which no album at all could be loaded (a known one included); any run
        # in which an album loads ends the streak, a run without album requests leaves it alone.
        if loads:
            self.schedule.album_streak = 0
        elif canary is False:
            self.schedule.album_streak += 1
            if self.schedule.album_streak >= ALBUM_OUTAGE_RUNS:
                self.report.album_outage = True
                self.report.errors.append(
                    f"no album could be loaded in {self.schedule.album_streak} runs in a row, a known one included"
                )
        self._remember_loaded(loaded_bids)
        for bid in list(self.schedule.albums):
            if self.seen.releases.get(bid, {}).get("s") != STATUS_RETRY:
                del self.schedule.albums[bid]

        for name in _CLIENT_COUNTERS:
            setattr(self.report, name, self._run_count(name))
        self.report.probe_lookups, self.report.probe_errors = self._probe_lookups, self._probe_errors
        self.report.probe_gone = self._probe_gone
        self.report.bot_check = self._refused >= BOT_CHECKS
        self._tell_held_back()
        self.report.pair_probe_lookups, self.report.pair_probe_errors = int(self._search_canary is not None), int(
            self._search_canary is False)
        self._settle_canaries()
        self._commit_canaries()
        self._check_pair_outage()
        return self.releases

    def _songs_search_works(self) -> bool:
        """A songs search answered in this run, or the search canary does (asked once a run)."""
        if self._run_count("pair_lookups") > self._run_count("pair_errors"):
            return True
        if self._search_canary is None:
            if self._pair_budget <= 0 or self._out_of_time():
                return False
            self._pair_budget -= 1
            self._search_canary = self.client.songs_search_works()
        return self._search_canary

    def _check_pair_outage(self) -> None:
        """Songs searches are rare (a few a day), so an outage is told across runs: since when every
        search has failed or come back empty (volatile; any search that answers clears it). Failures
        further apart than PAIR_OUTAGE_AFTER, with no search in between, start it again."""
        lookups, errors = self._run_count("pair_lookups"), self._run_count("pair_errors")
        if lookups > errors:
            self.schedule.pair_fail_since = self.schedule.pair_fail_last = ""
        elif lookups:
            since, last = parse_iso(self.schedule.pair_fail_since), parse_iso(self.schedule.pair_fail_last)
            self.schedule.pair_fail_last = iso(self.now)
            if since is None or last is None or self.now - last > PAIR_OUTAGE_AFTER:
                self.schedule.pair_fail_since = iso(self.now)
            elif self.now - since >= PAIR_OUTAGE_AFTER:
                self.report.pair_outage = True
                self.report.errors.append(f"every songs search since {iso(since)} failed or came back empty")

    def _run_count(self, name: str) -> int:
        return int(getattr(self.client, name, 0) or 0) - self._client_start[name]

    def _ensure_relink_index(self) -> dict[str, list[str]]:
        if self._relink_index is None:
            index: dict[str, list[str]] = {}
            for other, entry in self.seen.releases.items():
                if entry.get("s") not in RELINKABLE or str(entry.get("v", "")).startswith("search:"):
                    continue
                stored = str(entry.get("t") or "")
                fingerprint = entry.get("h") or (title_hash(stored) if len(stored) < TITLE_CHARS else None)
                if fingerprint:  # (a legacy title cut at 80 characters could be another volume's)
                    index.setdefault(str(fingerprint), []).append(other)
            self._relink_index = index
            self._listed_now = set().union(*(ids for ids, _ in self._listings.values()))
        return self._relink_index

    def _relink_twin(self, cand: Candidate, remembered: str | None) -> tuple[str | None, bool]:
        """A known release this candidate may re-list under a new browseId (labels re-deliver
        catalogs): the same whole title and year, shown to have left its own tab (``_twin_gone``),
        while a tab that lists the candidate answered with its whole catalog. A twin remembered by an
        earlier run is checked again. (twin, True) when the twin's tab could not be read in this run.
        Confirmed by ``_is_relink``."""
        bid = cand.browse_id
        index = self._ensure_relink_index()
        found: list[str] = [remembered] if remembered else []
        listers = [k for k, (ids, _) in self._listings.items() if bid in ids and not k.startswith("search:")]
        year = extract_year(cand.item)
        if any(self._listings[k][1] or (year is not None and (self._reach.get(k) or 9999) < year) for k in listers):
            this_year = jst_year(self.now)
            for twin in index.get(title_hash(cand.item.get("title")), []):
                entry = self.seen.releases.get(twin) or {}
                twin_year = entry.get("y")
                if twin_year is None and entry.get("s") in (STATUS_NOTIFIED, STATUS_PENDING, STATUS_UNDELIVERABLE):
                    first = parse_iso(str(entry.get("d") or "") + "T00:00:00Z")
                    twin_year = jst_year(first) if first else None
                if twin_year is None:
                    if year is not None and year >= this_year:
                        continue  # a catalog entry of unknown year: not taken for this year's release
                elif year is not None and int(twin_year) != year:
                    continue
                found.append(twin)
        unsure: str | None = None
        for twin in dict.fromkeys(found):
            if twin == bid:
                continue
            gone = self._twin_gone(twin)
            if gone:
                return twin, False
            if gone is None and unsure is None:
                unsure = twin
        return unsure, unsure is not None

    def _twin_gone(self, twin: str) -> bool | None:
        """True: the twin's own tab answered in this run without it, with its whole catalog or with a
        newest-first part of it that reached an older year (or that tab is gone, or no longer watched);
        False: something lists it, or its tab lists only part of its catalog; None: its tab could not
        be read in this run."""
        if twin in self._listed_now:
            return False
        tab = str((self.seen.releases.get(twin) or {}).get("v", ""))
        if tab in self.seen.vanished_tabs or tab in self.seen.missing_tabs:
            return True
        listing: tuple[set[str], bool] | None = self._listings.get(tab)
        if listing is None:
            if tab in self._polled:
                return None  # its poll failed (or answered nothing) in this run
            source = self._source_for(tab)
            if source is None or source.kind != "artist":
                return True  # no longer watched
            if tab not in self._extra_listings:
                if len(self._extra_listings) >= RELINK_FETCHES or self._out_of_time():
                    return None
                emptied = False
                try:  # not due in this run: one request to look
                    items = [it for it in self._fetch(source) if isinstance(it, dict) and it.get("browseId")]
                except TabMissing as exc:
                    log.info("could not read %s to check a re-listing: %s", tab, exc)
                    items, emptied = [], True
                except FetchError as exc:
                    log.info("could not read %s to check a re-listing: %s", tab, exc)
                    items = []
                else:
                    emptied = not items
                if items:
                    # (a tab of this kind listed releases: the proof a poll gives, which also ends a "no"
                    # remembered for the kind in this run)
                    self._seq += 1
                    self._last_ok[source.tab or ""] = self._seq
                if emptied and self._tab_evidence(source.tab or "") == "yes":
                    # (answered without any release while tabs of its kind list theirs: the proof the
                    # poll path asks for too)
                    self._emptied_now.add(tab)
                self._extra_listings[tab] = (
                    ({str(it["browseId"]) for it in items}, len(items) < LISTING_LIMIT) if items else None
                )
                self._reach[tab] = _reach(items)
            listing = self._extra_listings[tab]
        if listing is None:
            return None
        if twin in listing[0]:
            return False
        if listing[1]:
            return True
        year, reach = (self.seen.releases.get(twin) or {}).get("y"), self._reach.get(tab)
        return year is not None and reach is not None and int(year) > reach

    def _elsewhere(self, bid: str, entry: dict[str, Any] | None = None) -> dict[str, list[str]]:
        """{music video: its song's versions on other releases}: what the songs search found for a
        release waiting in retry ("el", durable: a later failing or missing answer does not erase it),
        with what it found in this run."""
        if entry is None:
            entry = self.seen.releases.get(bid) or {}
            if entry.get("s") != STATUS_RETRY:
                entry = {}
        kept = entry.get("el") if isinstance(entry.get("el"), dict) else {}
        merged = {str(k): [str(x) for x in v] for k, v in kept.items() if isinstance(v, list) and v}
        for video, found in self._found_elsewhere.get(bid, {}).items():
            known = merged.get(video, [])
            merged[video] = (known + [x for x in found if x not in known])[:ELSEWHERE_READS + 1]
        return merged

    def _oldest(self, bid: str, entry: dict[str, Any] | None = None) -> dict[str, str]:
        """{music video: the oldest upload time read of its song}, when not fresh ("eo", durable: a lost
        cache cannot make an old version unread), with what was read in this run."""
        if entry is None:
            entry = self.seen.releases.get(bid) or {}
            if entry.get("s") != STATUS_RETRY:
                entry = {}
        kept = entry.get("eo") if isinstance(entry.get("eo"), dict) else {}
        merged = {str(k): str(v) for k, v in kept.items() if parse_iso(v) is not None}
        for video, when in self._oldest_elsewhere.get(bid, {}).items():
            if video not in merged or parse_iso(when) < parse_iso(merged[video]):
                merged[video] = when
        return merged

    def _lister_kinds(self, cand: Candidate) -> set[str]:
        """The kinds of artist tabs ("singles", "albums") that list the candidate."""
        keys = {k for k, (ids, _) in self._listings.items() if cand.browse_id in ids and not k.startswith("search:")}
        if cand.source.kind == "artist":
            keys.add(cand.source.key)
        return {k.rpartition(":")[2] for k in keys}

    def _is_relink(self, cand: Candidate, twin: str, release: Release) -> bool:
        """The twin is the same release: its tab lists the candidate now, or the candidate is
        credited to the twin's channel (a new release of another artist may share a title)."""
        tab = str((self.seen.releases.get(twin) or {}).get("v", ""))
        listers = {k for k, (ids, _) in self._listings.items() if cand.browse_id in ids}
        if tab in listers or tab == cand.source.key or tab.rpartition(":")[0] in set(artist_ids(release.artists)):
            log.info("%s (%s) re-lists %s under a new browseId; not announced", cand.browse_id, release.title, twin)
            return True
        return False

    def _remember_loaded(self, bids: list[str]) -> None:
        memory = self.schedule.album_canaries
        recent = [b for b in bids if self.seen.releases.get(b, {}).get("s") != STATUS_RETRY]
        memory["ok"] = list(dict.fromkeys([*reversed(recent), *memory.get("ok", [])]))[:CANARY_MEMORY]
        if memory.get("suspect"):
            memory["suspect"] = [b for b in memory["suspect"] if b not in set(bids)]

    def _album_canary(self, loaded_now: list[str], failing: set[str]) -> bool | None:
        """Load albums known to exist: True if one loads (the failures were about those albums),
        False if none does (get_album is broken or blocked), None if nothing could be asked.

        Best first: an album that loaded earlier in this run (shows whether get_album still works
        *now*), albums that loaded in recent runs, announced ones, then the seed's catalog. A known
        album that fails while another loads is gone: it is not asked again. Albums that failed
        while nothing else loaded are suspects: asked last, so dead ones at the head of the list
        cannot pass for an outage run after run."""
        if self._out_of_time(CANARY_GRACE_SEC):
            return None
        memory = self.schedule.album_canaries
        dead = set(memory.get("dead", []))
        loaded_before = (STATUS_NOTIFIED, STATUS_PENDING, STATUS_UNDELIVERABLE)
        ranked = []
        for bid, e in self.seen.releases.items():
            if e.get("s") not in (*loaded_before, STATUS_BASELINE):
                continue
            day = str(e.get("d", "")).replace("-", "")
            ranked.append((e.get("s") not in loaded_before, -int(day) if day.isdigit() else 0, bid))
        ranked.sort()
        pool = [*reversed(loaded_now), *memory.get("ok", []), *(bid for *_, bid in ranked)]
        pool = [b for b in dict.fromkeys(pool) if b not in dead and b not in failing]
        suspect = set(memory.get("suspect", []))
        pool = [b for b in pool if b not in suspect] + [b for b in pool if b in suspect]
        tried: list[str] = []
        for bid in pool[:ALBUM_CANARIES]:
            if self._out_of_time(CANARY_GRACE_SEC):
                break
            self.report.album_canary_probes += 1
            try:
                self.client.album(bid)
            except FetchError as exc:
                log.warning("album canary %s could not be loaded: %s", bid, exc)
                tried.append(bid)
                continue
            log.info("album canary %s loaded fine", bid)
            self.report.album_canary_ok += 1
            if tried:
                memory["dead"] = list(dict.fromkeys([*tried, *memory.get("dead", [])]))[:CANARY_MEMORY]
            memory["ok"] = list(dict.fromkeys([bid, *(b for b in memory.get("ok", []) if b not in tried)]))[:CANARY_MEMORY]
            if memory.get("suspect"):
                memory["suspect"] = [b for b in memory["suspect"] if b != bid and b not in tried]
            return True
        if tried:
            memory["suspect"] = list(dict.fromkeys([*tried, *memory.get("suspect", [])]))[:CANARY_MEMORY]
            return False
        return None

    def _mark(self, cand: Candidate, title: str, status: str, *, reason: str | None = None) -> None:
        extra: dict[str, Any] = {"r": reason, "y": extract_year(cand.item)}
        if cand.origins:
            extra["o"] = sorted(cand.origins)
            extra["nb"] = iso(cand.not_before) if cand.not_before else None
        self.seen.mark(cand.browse_id, title=title, status=status, via=cand.source.key, when=self.now, extra=extra)

    def _mark_not_fresh(self, cand: Candidate, release: Release, published: datetime | None) -> None:
        if published is not None:
            reason = "date"
        elif release.year is not None and release.year < self.min_year:
            reason = "year"
        else:
            reason = REASON_NODATE
        if cand.late_baseline:
            self._mark(cand, release.title, STATUS_BASELINE, reason=REASON_LATE_NODATE if reason == REASON_NODATE else None)
        else:
            self._mark(cand, release.title, STATUS_STALE, reason=reason)

    def _retry(self, cand: Candidate, title: str, *, strikes: int | None = None,
               first_failure: Any = _KEEP, undetermined_since: Any = _KEEP, newest: datetime | None = None) -> None:
        """Remember an unjudged candidate together with the rules it must be judged by.
        ``first_failure`` / ``undetermined_since``: a datetime, None to clear, or kept. ``newest``:
        an upload time read in this attempt (the newest one read so far is kept)."""
        prev = self.seen.releases.get(cand.browse_id) or {}
        if prev.get("s") != STATUS_RETRY:
            prev = {}
        via = cand.source.key
        prev_via = str(prev.get("v") or "")
        if prev_via and prev_via != via and (
            cand.fallback or (self._polled_artist(prev_via) and cand.source.kind == "artist")
            or (cand.source.kind == "search" and self._source_for(prev_via) is not None)
        ):
            # Any of its channels (or searches) will do: do not rewrite seen.json for each lister. A removed source
            # stays recorded, so the next attempt is judged by search rules again (never discovered).
            via = prev_via
        first = parse_iso(prev.get("fd")) if first_failure is _KEEP else first_failure
        unclear = parse_iso(prev.get("ud")) if undetermined_since is _KEEP else undetermined_since
        known = _later(parse_iso(prev.get("nw")), newest)
        self.seen.mark(
            cand.browse_id, title=title, status=STATUS_RETRY, via=via, when=self.now,
            extra={
                "o": sorted(cand.origins),
                "nb": iso(cand.not_before) if cand.origins and cand.not_before else None,
                "f": int(prev.get("f") or 0) if strikes is None else strikes,
                "fd": iso(first) if first else None,
                "ud": iso(unclear) if unclear else None,
                "nw": iso(known) if known else None,
                "rl": cand.twin,
                "rw": iso(cand.relink_since) if cand.relink_since else None,
                "rv": cand.relink_emptied if cand.twin and cand.relink_emptied else None,
                "el": self._elsewhere(cand.browse_id, prev) or None,
                "eo": self._oldest(cand.browse_id, prev) or None,
                "y": extract_year(cand.item),
            },
        )
        self.schedule.albums.setdefault(cand.browse_id, {})["t"] = iso(self.now)

    def _album_failed(self, cand: Candidate, title: str, *, evidence: bool | None) -> None:
        """``evidence``: True if the failure was shown to be about this album, False if no album at
        all could be loaded (an outage: nothing is held against the album), None if unknown."""
        bid = cand.browse_id
        prev = self.seen.releases.get(bid) or {}
        if prev.get("s") != STATUS_RETRY:
            prev = {}
        strikes, first = int(prev.get("f") or 0), parse_iso(prev.get("fd"))
        self.schedule.albums.get(bid, {}).pop("bl", None)  # (its page is what fails now)
        loaded = parse_iso(self.schedule.albums.get(bid, {}).get("ld"))
        if evidence and loaded is not None and self.now - loaded < FLAP_GRACE:
            evidence = None  # the page loaded lately: it flaps, it is not gone (and seen.json stays put)
        if evidence:
            # Capped, so a known-bad album does not rewrite seen.json (a commit) on every run.
            strikes = min(strikes + 1, ALBUM_STRIKES)
            first = first or self.now
        failing_for = self.now - first if first else timedelta(0)
        # Only a failure shown in this run to be about this album can end it: never in the middle
        # of a get_album outage or while requests are being throttled.
        if evidence and strikes >= ALBUM_STRIKES and failing_for >= ALBUM_GIVE_UP:
            message = (
                f"「{title}」({bid}) の詳細を {failing_for.days} 日間取得できないため、通知を諦めました"
            )
            log.error(message)
            self.report.notices.append(message)
            self.report.stats["unavailable"] += 1
            self.seen.mark(bid, title=title, status=STATUS_UNAVAILABLE, via=cand.source.key, when=self.now)
            self.schedule.albums.pop(bid, None)
            return
        self._retry(cand, title, strikes=strikes, first_failure=first)

    def _undetermined(
        self, cand: Candidate, release: Release, fresh: "Freshness", album: dict[str, Any],
    ) -> "Freshness | None":
        """Some upload times could not be read (or the run ran out of time while reading them, or a
        music video's song version was not found yet) and none of the others proves the release
        fresh: the unread ones may be the new songs. What was read is kept, so the next attempt only
        asks the rest. Returns a verdict once the wait is over, else None (kept as "retry")."""
        bid = cand.browse_id
        self.report.stats["freshness_unknown"] += 1
        counter = self.schedule.albums.setdefault(bid, {})
        failing = {v: t for v, t in (counter.get("px") or {}).items() if v in fresh.errored}
        for video_id in fresh.errored:
            failing.setdefault(video_id, iso(self.now))
        judged_before = parse_iso(counter.setdefault("lj", iso(self.now))) or self.now
        counter.update(rd=fresh.read, pe=fresh.errored, nw=iso(fresh.date) if fresh.date else None,
                       ld=iso(self.now), px=failing)
        for key in ("pn", "u", "rf") + (() if failing else ("pa",)):
            counter.pop(key, None)
        prev = self.seen.releases.get(bid) or {}
        # The clock is durable (seen.json, written once): a lost cache must not restart it. It starts
        # also when the run's budgets defer the release, or its waits would never begin.
        first = (parse_iso(prev.get("ud")) if prev.get("s") == STATUS_RETRY else None) or self.now
        # The album page loaded, so earlier page failures no longer count against it.
        if fresh.deferred:
            self._retry(cand, release.title, strikes=0, first_failure=None, undetermined_since=first, newest=fresh.date)
            return None
        counter["lj"] = iso(self.now)
        waited = self.now - first
        needs_date = cand.late_baseline or (cand.source.kind == "search" and release.year is None)
        verdict: Freshness | None = None
        works: bool | None = None
        # (checked also for a release that merely waits, its song known to be old by another version: a
        # failed read of a version that never could be read would not tell of an outage)
        if (fresh.errored or self._run_count("publish_errors") > self._run_count("publish_gone")
                # (music videos only, their songs not found yet: nothing was asked that could tell)
                or (fresh.waiting and not fresh.read and fresh.date is None and not counter.get("vg"))):
            # (such a release offers a version read before to ask: a lone canary may have become private)
            known = fresh.read or ([] if fresh.errored else [v for v, t in (counter.get("vd") or {}).items() if t])
            works = self._lookups_work(known, fresh.errored)
        counter.pop("bl", None)
        if works is False:
            if fresh.errored:
                counter["bl"] = 1  # judged again soon, listed or not
            counter.pop("pa", None)  # asked during a block: the next run asks again
            # A block says nothing about any version: those that failed for the first time in it are
            # forgotten, and the clocks of the others stand still (since the last run that got this far:
            # one that put the release off could not tell a block).
            counter["vu"] = {v: iso(min(self.now, since + (self.now - judged_before)))
                             for v, t in (counter.get("vu") or {}).items()
                             if t != iso(self.now) and (since := parse_iso(t)) is not None}
        if works is False and not fresh.read and fresh.date is None and self._refused >= BOT_CHECKS:
            told = self._without_dates(cand, release, album, waited)
            if told is not None:
                log.warning("%s (%s): no upload time can be read; judged without: %s", bid, release.title, told)
                self.report.stats[f"undated_{told}"] += 1
                return Freshness(told != "old", None, maybe=told == "maybe")
        if fresh.errored:
            if works and waited >= ALBUM_GIVE_UP and not (fresh.recent_mv and fresh.date is not None) and not fresh.search_down:
                verdict = self._close(fresh, needs_date)
            elif (works is False and not fresh.read and fresh.date is None and waited >= BLOCK_TRUST_AFTER
                  and self._refused < BOT_CHECKS  # (errors: they pass, or someone has to look)
                  and not needs_date and cand.source.kind == "artist" and not cand.fallback
                  and (release.track_count or len(release.tracks)) <= BLOCK_TRUST_MAX_TRACKS
                  and (release.year is None or release.year >= jst_year(self.now - NEW_YEAR_SLACK))
                  and self._newest_on_tab(cand)):
                # No upload time can be read at all, and nothing of this release ever was: a curated
                # channel's listing is trusted, as when the player answers without an upload time, if
                # the release is listed above everything that channel had before it (a release re-added
                # to a catalog sorts among the old ones) and is a single.
                log.warning("%s (%s): no upload time can be read; announced on the channel's listing", bid, release.title)
                return Freshness(True, None)
            elif waited >= UNDETERMINED_CAP:
                verdict = self._close(fresh, needs_date)
            elif waited >= ALBUM_GIVE_UP:
                self.report.errors.append(f"{bid}: upload times unread for {waited.days} days; waiting for lookups to work")
        if verdict is not None:
            if not verdict.fresh and not cand.late_baseline:
                message = (
                    f"「{release.title}」({bid}) の収録曲の公開日時（または MV の楽曲版）を {waited.days} 日間確認できないため、"
                    f"読めた分だけで判定しました（新譜とは判定されませんでした）"
                )
                log.error(message)
                self.report.notices.append(message)
            return verdict
        self._retry(cand, release.title, strikes=0, first_failure=None, undetermined_since=first, newest=fresh.date)
        return None

    @staticmethod
    def _close(fresh: "Freshness", needs_date: bool) -> "Freshness":
        """The verdict on what could be read, the unread tracks taken as answered without a date. A
        release none of whose tracks ever answered (all removed) is not trusted."""
        if fresh.date is not None:
            return Freshness(False, fresh.date)
        if needs_date or not fresh.read:
            return Freshness(False, None)
        return Freshness(True, None)

    def _judge(self, cand: Candidate, release: Release, album: dict[str, Any]) -> Freshness:
        bid = cand.browse_id
        self._reading = bid
        # (also what the songs searches found, kept between attempts: dropped with the verdict)
        counter = self.schedule.albums.setdefault(bid, {})
        prev = self.seen.releases.get(bid) or {}
        retry = prev.get("s") == STATUS_RETRY
        since = parse_iso(prev.get("ud")) if retry else None
        # Tracks failing for a day (removed videos) are asked again only every few hours.
        skip: set[str] = set()
        long_failing = {
            v for v, t in (counter.get("px") or {}).items()
            if (p := parse_iso(t)) is not None and self.now - p >= REFUSED_FOR
        }
        if long_failing:
            asked = parse_iso(counter.get("pa"))
            if asked is not None and self.now - asked < REASK_EVERY:
                skip = long_failing
            else:
                self.schedule.albums.setdefault(bid, {})["pa"] = iso(self.now)
        return self._freshness(
            release, album, cand.source, require_date=cand.late_baseline, not_before=cand.not_before,
            resume=counter if counter.get("rd") or counter.get("pe") else None,
            known_newest=parse_iso(prev.get("nw")) if retry else None,
            pair_wait_over=since is not None and self.now - since >= PAIR_WAIT,
            pair_long_over=since is not None and self.now - since >= PAIR_LONG,
            listed_at=parse_iso(str(prev.get("d") or "") + "T00:00:00Z") or self.now, skip=skip, memo=counter,
        )

    def _newest_on_tab(self, cand: Candidate) -> bool:
        """Listed by its tab (newest first) above every release that tab listed which was known
        before it."""
        order = self._order.get(cand.source.key) or []
        if cand.browse_id not in order:
            return False
        first_seen = str((self.seen.releases.get(cand.browse_id) or {}).get("d") or iso(self.now)[:10])
        for other in order[: order.index(cand.browse_id)]:
            entry = self.seen.releases.get(other)
            if entry and entry.get("s") != STATUS_RETRY and str(entry.get("d") or "") < first_seen:
                return False
        return True

    def _without_dates(self, cand: Candidate, release: Release, album: dict[str, Any], waited: timedelta) -> str | None:
        """While YouTube's bot check refuses every upload time: "new", "maybe" (announced with a warning),
        "old", or None: wait, as upload times may be read by a later run. Only "new" is said before
        BLOCK_TRUST_AFTER; after it only a release that cannot be played yet goes on waiting."""
        tracks = [t for t in album.get("tracks") or [] if isinstance(t, dict)]
        playable = [t for t in tracks if t.get("videoId") and t.get("isAvailable") is not False]
        if len(playable) * 2 <= len(tracks):
            return None  # (announced for a later day)
        plays = self._least_plays(playable)
        waiting = self.schedule.albums.setdefault(cand.browse_id, {})
        if plays is not None and plays < NEW_SONG_PLAYS:
            waiting["lp"] = 1  # (a popular one may pass the limit while it waits)
        hardly_played = bool(waiting.get("lp"))
        known_title = self._title_is_known(cand, release)
        over = waited >= BLOCK_TRUST_AFTER
        if cand.source.kind == "artist" and not cand.late_baseline and not cand.fallback:
            if self._came_along(cand) > LISTING_BATCH:
                return self._maybe(cand, release) if over else None
            on_top, year = self._came_in_on_top(cand), extract_year(cand.item)
            if on_top and not known_title and (hardly_played or (
                # Works of 2012-2014 added to YouTube Music in October 2025 are listed under those years. Of
                # the 130 dated releases of 2026 on the watched tabs, all went live in 2026 and nearly all
                # entered their tab at the top (measured on 2026-12-23). Music videos only may be new
                # videos of old songs.
                year is not None and year >= jst_year(self.now - NEW_YEAR_SLACK)
                and any(t.get("videoType") == ATV for t in playable)
            )):
                return "new"
            if not over or (cand.orphan and waited < LISTING_SLACK):
                return None  # (its tab is polled again soon: its place there tells more)
            if cand.orphan and known_title:
                return "old"  # (its tab has replaced it by the known one)
            below = not on_top and cand.source.key not in self._unsorted
            return "old" if below and not hardly_played else self._maybe(cand, release)
        # A search hit, a first poll: its place in the list tells nothing.
        crowd = self._first_poll_crowd(cand) > FIRST_POLL_CROWD
        if hardly_played and not known_title and not crowd:
            return "new"
        if not over:
            return None
        if crowd or (known_title and cand.source.kind == "search"):
            return "old"
        return self._maybe(cand, release)

    def _maybe(self, cand: Candidate, release: Release) -> str | None:
        """Too many of one source in one run are not announced one by one: something else is going on. When
        several sources bring too many together, the rest is said by the next runs."""
        key = cand.source.key
        if self._maybes[key] >= MAYBES_PER_RUN:
            return self._held_back(cand, release)
        if self._maybes.total() >= MAYBES_PER_RUN:
            return None
        self._maybes[key] += 1
        return "maybe"

    def _held_back(self, cand: Candidate, release: Release) -> str:
        self._held.setdefault(f"{cand.source.name} に、見慣れない作品", []).append(f"「{release.title[:60]}」{release.url}")
        return "old"

    def _tell_held_back(self) -> None:
        for name, held in self._held.items():
            shown = held[:HELD_BACK_SHOWN]
            for at in range(0, len(shown), HELD_BACK_PER_NOTICE):
                message = f"{name}が {len(held)} 件現れたため、新譜として通知していません: " + "、".join(shown[at:at + HELD_BACK_PER_NOTICE])
                if at + HELD_BACK_PER_NOTICE >= len(shown) and len(held) > len(shown):
                    message += f" ほか {len(held) - len(shown)} 件"
                log.warning(message)
                self.report.notices.append(message)

    def _came_in_on_top(self, cand: Candidate) -> bool:
        """Listed by its tab above every release known before it came in. Above it may be releases that
        wait too, and ones announced in this run or first seen at most LISTING_SLACK before it
        (announced, or turned down as no IM@S release). Its own first-seen day tells nothing: a search
        may have turned it down months ago."""
        key = cand.source.key
        order = self._order.get(key) or []
        if cand.browse_id not in order or key in self._unsorted:
            return False
        releases = self.seen.releases
        own = releases.get(cand.browse_id) or {}
        came = (parse_iso(own.get("ud")) if own.get("s") == STATUS_RETRY else None) or self.now
        lately = iso(came - LISTING_SLACK)[:10]
        told_now = {r.browse_id for r in self.releases}
        for other in order[: order.index(cand.browse_id)]:
            entry = releases.get(other)
            if entry is None or entry.get("s") == STATUS_RETRY or other in told_now:
                continue
            tells_nothing = entry.get("s") in (STATUS_NOTIFIED, STATUS_PENDING, STATUS_UNDELIVERABLE, STATUS_FILTERED)
            if not (tells_nothing and str(entry.get("d") or "") >= lately):
                return False
        return True

    def _came_along(self, cand: Candidate) -> int:
        """Releases that entered its tab on its day, whatever became of them (old ones too: they show that
        a catalog was merged into the channel)."""
        releases, today = self.seen.releases, iso(self.now)[:10]
        day = str((releases.get(cand.browse_id) or {}).get("d") or today)
        return sum(1 for b in self._order.get(cand.source.key) or []
                   if str((releases.get(b) or {}).get("d") or today) == day
                   and (releases.get(b) or {}).get("s") != STATUS_BASELINE)

    def _first_poll_crowd(self, cand: Candidate) -> int:
        """Releases of this and last year unknown before the first poll that found it, whatever became of
        them since, but for those turned down as no IM@S releases (a label lists dozens). 0: no first poll."""
        seen = self.seen.releases
        found = {bid: e.get("o") or () for bid, e in seen.items() if e.get("s") != STATUS_FILTERED}
        for bid, c in self.candidates.items():  # (in the run of that poll: many are not judged yet)
            entry = seen.get(bid) or {}
            if not (entry.get("s") == STATUS_FILTERED and entry.get("o")):
                found[bid] = c.origins
        return max((sum(1 for origins in found.values() if key in origins) for key in cand.origins), default=0)

    def _least_plays(self, playable: list[dict[str, Any]]) -> int | None:
        """Plays of its least played song (an album may hold old songs, whose plays are counted across
        releases), side tracks left out (they are hardly played ever). None: not known."""
        songs = [t for t in playable if not _SIDE_TRACK_RE.search(str(t.get("title") or ""))] or playable
        counts = [play_count(t.get("views")) for t in songs]
        if any(c is None and t.get("views") for c, t in zip(counts, songs)):
            return None  # (a count in a form not known: it may be large)
        if all(c is None for c in counts) and not self._plays_are_shown():
            return None
        return min((c or 0 for c in counts), default=None)

    def _plays_are_shown(self) -> bool:
        """Album pages tell play counts at all (a page without any is that of a new release, then): pages
        of known releases are asked, once a run."""
        if self._plays_shown is None:
            self._plays_shown = False
            known = [b for b in self.schedule.album_canaries.get("ok", []) if self._settled(b)]
            known += [b for b, e in self.seen.releases.items() if e.get("y") and self._settled(b)]
            for bid in list(dict.fromkeys(known))[:ALBUM_CANARIES]:
                try:
                    tracks = self.client.album(bid).get("tracks") or []
                except FetchError as exc:
                    log.info("could not load %s to see whether plays are shown: %s", bid, exc)
                    continue
                if any(isinstance(t, dict) and play_count(t.get("views")) for t in tracks):
                    self._plays_shown = True
                    break
        return self._plays_shown

    def _settled(self, bid: str) -> bool:
        """A release known for more than LISTING_SLACK."""
        entry = self.seen.releases.get(bid) or {}
        return entry.get("s") in RELINKABLE and str(entry.get("d") or "9") < iso(self.now - LISTING_SLACK)[:10]

    def _title_is_known(self, cand: Candidate, release: Release) -> bool:
        """Another known release has its title: maybe the same one under another browseId."""
        names = {str(t or "") for t in (release.title, cand.item.get("title"))}
        hashes, plain = {title_hash(t) for t in names}, {_plain_title(t) for t in names}
        cut = {t[:TITLE_CHARS] for t in names}
        for other, entry in self.seen.releases.items():
            if other == cand.browse_id or entry.get("s") in (STATUS_RETRY, STATUS_FILTERED):
                continue
            by = self.watch.get(str(entry.get("v", "")).rpartition(":")[0])
            if by is not None and by.strict and entry.get("s") in (STATUS_BASELINE, STATUS_STALE):
                continue  # (the catalog of a label: another song of that name)
            stored = str(entry.get("t") or "")
            if len(stored) < TITLE_CHARS:
                same = _plain_title(stored) in plain
            else:  # (cut: its fingerprint tells, or for an old entry without one its beginning)
                same = entry["h"] in hashes if entry.get("h") else stored in cut
            if same:
                log.info("%s (%s) has the title of %s", cand.browse_id, release.title, other)
                return True
        return False

    def _client_count(self, name: str) -> int:
        return int(getattr(self.client, name, 0) or 0)

    def _lookups_work(self, known: list[str], unread: list[str]) -> bool | None:
        """Whether get_song works in this run. True when a lookup answered. False when lookups asked
        only to tell (a track of this release read before, the song canaries, or, when none of those
        exists, the release's own track asked again) fail twice with a bot check or an error; a "video
        unavailable" answer says nothing about the player. None when nothing could tell yet: asked
        again for a later release, at most PROBE_ROUNDS times per run."""
        if self._run_count("publish_lookups") > self._run_count("publish_errors"):
            return True
        if self._lookups_shown is not None:
            return self._lookups_shown
        if self._probe_rounds >= PROBE_ROUNDS:
            return None
        self._probe_rounds += 1
        canaries = list(self.seen.song_canaries)
        probes = [p for p in dict.fromkeys([*known[:1], *canaries]) if self._probe_asked[p] < 2][:3]
        if not probes and not known and not canaries:
            probes = [p for p in unread[:1] if self._probe_asked[p] < 2]  # nothing ever answered
        lone = len(probes) == 1 and not self._probe_asked[probes[0]]
        if lone:
            probes *= 2  # a lone one is asked twice: one failure may be a passing one
        siblings = frozenset([*known, *unread])
        bad_now = 0
        lookups, errors = self._client_count("publish_lookups"), self._client_count("publish_errors")
        gone = self._client_count("publish_gone")
        try:
            for probe in probes:
                if self._out_of_time(CANARY_GRACE_SEC):
                    break
                self._probe_asked[probe] += 1
                _, error = self._publish_date(probe, siblings)
                if not error:
                    self._lookups_shown = True
                    return True
                if not self._last_gone:
                    self._probe_bad.add(probe)
                    bad_now += 1
        finally:
            self._probe_lookups += self._client_count("publish_lookups") - lookups
            self._probe_errors += self._client_count("publish_errors") - errors
            self._probe_gone += self._client_count("publish_gone") - gone
        self._probe_lone_bad = self._probe_lone_bad or (lone and bad_now == 2)
        # Two different tracks (one asked again in a later round counts once), or a lone one twice in a row.
        if len(self._probe_bad) >= 2 or self._probe_lone_bad:
            self._lookups_shown = False
            self.report.publish_blocked = True
            asked = sorted(self._probe_bad)
            self.report.errors.append(f"upload times cannot be read now: lookups asked to check fail with a bot check or an error ({asked})")
            log.error("upload times cannot be read now (lookups asked to check fail: %s)", asked)
            return False
        return None

    def _settle_canaries(self) -> None:
        """Song canaries that failed in this run while another lookup answered are dropped if the
        player said the video is unavailable, or once they have failed in CANARY_STRIKES runs."""
        fails = self.schedule.canary_fails
        for canary in self._canary_ok:
            fails.pop(canary, None)
        if self._run_count("publish_lookups") > self._run_count("publish_errors"):
            dead = []
            for canary in sorted(self._canary_failed | self._canary_gone):
                if canary not in self.seen.song_canaries or canary in self._canary_ok:
                    continue
                fails[canary] = int(fails.get(canary) or 0) + 1
                if canary in self._canary_gone or fails[canary] >= CANARY_STRIKES:
                    dead.append(canary)
            if dead:
                log.info("song canaries no longer answer: %s", dead)
                self.seen.song_canaries = [c for c in self.seen.song_canaries if c not in dead]
        for key in list(fails):
            if key not in self.seen.song_canaries:
                del fails[key]

    def _commit_canaries(self) -> None:
        """Tracks read in this run become song canaries: newest first, one per release, so the oldest
        (the likeliest to be removed by now) drop out. Only from releases judged in this run (their
        verdict changes seen.json anyway) unless a place is free: the tracks of a release still waiting
        are read again and again, and must not rewrite seen.json in calm runs."""
        canaries = self.seen.song_canaries
        for video_id, siblings, bid in self._canary_offers:
            if video_id in canaries or siblings.intersection(canaries):
                continue
            judged = bid is None or (self.seen.releases.get(bid) or {}).get("s") != STATUS_RETRY
            if not judged and len(canaries) >= SONG_CANARIES:
                continue
            canaries.insert(0, video_id)
            del canaries[SONG_CANARIES:]

    def _build_release(self, bid: str, item: dict[str, Any], album: dict[str, Any], source: Source) -> Release:
        title = str(album.get("title") or item.get("title") or bid)
        artists = [
            {"name": str(a.get("name") or ""), "id": a.get("id")}
            for a in (album.get("artists") or item.get("artists") or [])
            if a.get("name") or a.get("id")
        ]
        tracks = [
            Track(
                title=str(t.get("title") or ""),
                duration=t.get("duration"),
                video_id=t.get("videoId"),
                artists=[str(a.get("name")) for a in (t.get("artists") or []) if a.get("name")],
            )
            for t in (album.get("tracks") or [])
        ]
        return Release(
            browse_id=bid,
            title=title,
            kind=str(album.get("type") or item.get("type") or ""),
            year=extract_year(album) or extract_year(item),
            artists=artists,
            brand=self._brand_for(title, artists, source),
            track_count=album.get("trackCount") or (len(tracks) or None),
            tracks=tracks,
            audio_playlist_id=album.get("audioPlaylistId") or item.get("playlistId"),
            thumbnail=best_thumbnail(album.get("thumbnails") or item.get("thumbnails")),
            detected_at=iso(self.now),
            source=source.key,
            source_name=source.name,
        )

    def _brand_for(self, title: str, artists: list[dict[str, Any]], source: Source) -> str:
        brand = brand_from_title(title)
        if brand:
            return brand
        brand = self.idols.brand(self.idols.of(self.settings, title, artists))
        if brand:
            return brand
        counts = Counter(self.watch[i].brand for i in artist_ids(artists) if i in self.watch)
        if counts:
            return counts.most_common(1)[0][0]
        if source.artist is not None:
            return source.artist.brand
        return "SERIES"

    def _is_relevant(self, release: Release, source: Source) -> bool:
        if source.kind == "search":
            return search_result_is_imas(self.settings, release.title, release.artists, self.known_ids, self.idols)
        assert source.artist is not None
        if source.artist.strict:
            return strict_release_is_imas(
                self.settings, release.title, release.artists, source.artist.id, self.trusted_ids, self.idols
            )
        if any(i in self.settings.deny_artists for i in artist_ids(release.artists)):
            return False
        foreign = foreign_credit(self.settings, release.title, release.artists, source.artist.id, source.artist.name,
                                 self.trusted_ids)
        if foreign:
            key = f"{source.name} のチャンネルに、別の名義（{foreign[:60]}）の作品"
            self._held.setdefault(key, []).append(f"「{release.title[:60]}」{release.url}")
        return not foreign

    def _freshness(
        self, release: Release, album: dict[str, Any], source: Source, *, require_date: bool = False,
        min_year: int | None = None, not_before: datetime | None = None, resume: dict[str, Any] | None = None,
        known_newest: datetime | None = None, pair_wait_over: bool = False, pair_long_over: bool = False,
        listed_at: datetime | None = None, skip: set[str] | frozenset = frozenset(),
        memo: dict[str, Any] | None = None,
    ) -> "Freshness":
        floor = self.min_year if min_year is None else min_year
        if release.year is not None and release.year < floor:
            return Freshness(False, None)
        # Earlier digital singles are often reused on a CD, at any position. A stale-by-date
        # verdict is final, so every Art Track is checked (most telling positions first) until
        # one went live within max_age_days (and after ``not_before``).
        tracks = [t for t in (album.get("tracks") or []) if isinstance(t, dict) and t.get("videoId")]
        siblings = frozenset(str(t["videoId"]) for t in tracks)
        atv_tracks = [t for t in tracks if t.get("videoType") == ATV]
        atv_ids = list(dict.fromkeys(str(t["videoId"]) for t in atv_tracks))
        mv_tracks: dict[str, dict[str, Any]] = {}
        for t in tracks:
            if t.get("videoType") != ATV and not _covered(t, atv_tracks):
                mv_tracks.setdefault(str(t["videoId"]), t)
        mv_list = list(mv_tracks.values())[:OTHER_VIDEO_PROBES]
        max_age = timedelta(days=self.settings.max_age_days)
        has_atv = bool(atv_ids)
        this_year = jst_year(self.now)

        def is_fresh(date: datetime) -> bool:
            return self.now - date <= max_age and (not_before is None or date >= not_before)

        def first_listing_allows(date: datetime) -> bool:
            # A release that may predate the bot: only a date around its first listing proves it new.
            return not (require_date and has_atv) or (
                listed_at is not None and abs(date - listed_at) <= FIRST_POLL_MV_SLACK
            )

        def video_proves(date: datetime) -> bool:
            """A music video's own upload time proves the release new (its song version unknown)."""
            if not (pair_wait_over and is_fresh(date) and self.now - date <= VIDEO_PROOF_WINDOW):
                return False
            # A release that may predate the bot: only a video that went up when it was first listed.
            return not (require_date and has_atv) or (
                listed_at is not None and abs(date - listed_at) <= FIRST_POLL_MV_SLACK
            )

        # An earlier attempt may have read some upload times already (none of them fresh): only
        # the others are asked, those that failed before last, so one failing lookup at the
        # deadline cannot block the rest. Tracks added to the album since are asked too.
        read: set[str] = set((resume or {}).get("rd") or [])
        failed_before = set((resume or {}).get("pe") or [])
        newest = _later(parse_iso((resume or {}).get("nw")) if read else None, known_newest)
        errored: list[str] = []
        waiting: list[str] = []
        asked = 0
        flags = {"recent_mv": False, "unpaired": False, "old": False, "elsewhere": False, "search_down": False}
        # Kept between attempts (``memo``, the release's volatile entry): what the songs search found
        # for each music video (``pm``: [when, "found"|"none"|"error", Art Track, same release]), upload
        # times read (``vd``: they cannot change) and recent videos whose song could not be played (``rm``).
        memo = memo if memo is not None else {}
        pair_memo: dict[str, Any] = dict(memo.get("pm") or {})
        known_dates: dict[str, str] = dict(memo.get("vd") or {})
        recent: dict[str, str] = dict(memo.get("rm") or {})

        def undecided(deferred: bool = False) -> Freshness:
            return Freshness(None, newest, sorted(read), errored, deferred=deferred, waiting=waiting,
                             recent_mv=flags["recent_mv"], search_down=flags["search_down"])

        def held(video_id: str) -> bool:
            """Not asked now (kept as unread): asked again later, or lookups do not work in this run
            (one track of each release is still asked: it may answer after all)."""
            if video_id in skip or (self._lookups_shown is False and asked):
                errored.append(video_id)
                return True
            return False

        order = [v for v in _probe_order(atv_ids) if v not in read]
        order = [v for v in order if v not in failed_before] + [v for v in order if v in failed_before]
        answered = 0
        for video_id in order:
            if held(video_id):
                continue
            if asked and self._out_of_time():
                return undecided(deferred=True)  # the rest is asked next time
            asked += 1
            date, error = self._publish_date(video_id, siblings)
            if error:
                errored.append(video_id)
                if video_id in failed_before and not self._last_gone:
                    self.report.lookup_repeat_errors += 1  # ("video unavailable" is left out of the ratio anyway)
                continue
            read.add(video_id)
            answered += 1
            if date is None:
                continue
            newest = date if newest is None else max(newest, date)
            if is_fresh(date):
                self._count_publish_album(dated=True)
                return Freshness(True, date)
        if answered:
            self._count_publish_album(dated=newest is not None)
        needs_date = require_date or (source.kind == "search" and release.year is None)
        # Nothing answered at all (a player outage, perhaps with a lost cache): no rule may decide.
        if errored and (newest is not None or needs_date or not read):
            return undecided()
        if newest is None and not needs_date and (atv_ids or not mv_list):
            # Curated channel listings are trusted unless their year is known to be old.
            return Freshness(True, None)
        # Every Art Track is old, or none has an upload time while one is needed (search hits,
        # first polls), or there is none. A track linked to its music video (common for a lead
        # song) may be the new song: it is judged by its song version's Art Track (found with a songs
        # search; the same song on another release counts too), which can also show that it is old.
        gone_at: dict[str, str] = dict(memo.get("vg") or {})
        skipped_gone: list[str] = []  # versions skipped on a remembered "video unavailable" (this music video)
        # Lookups that failed otherwise (private, an age gate, a passing error), and since when ("vu").
        unread_at: dict[str, str] = dict(memo.get("vu") or {})
        unread_before = frozenset(unread_at)  # those that failed in an earlier run already
        unread_now: list[str] = []  # those that failed in this run (this music video)

        def date_of(video_id: str, elsewhere: bool = False, live: bool = False) -> tuple[datetime | None, bool]:
            """An upload time read once is remembered (asked again only after a failure). ``elsewhere``:
            a version on another release; one that answered "video unavailable" is asked again only
            every REASK_EVERY (and not once another such version starts to fail otherwise, or lookups are
            known not to work: an outage must not cost a read of each), unless ``live``."""
            if video_id in known_dates:
                return parse_iso(known_dates[video_id]), False
            gone_since = parse_iso(gone_at.get(video_id)) if elsewhere and not live else None
            if gone_since is not None and (self.now - gone_since < REASK_EVERY or self._lookups_shown is False
                                           or any(v in gone_at and v not in unread_before for v in unread_now)):
                self._last_gone = True
                skipped_gone.append(video_id)
                return None, True
            date, error = self._publish_date(video_id, siblings)
            if not error:
                known_dates[video_id] = iso(date) if date else ""
                memo["vd"] = known_dates
            elif elsewhere and self._last_gone:
                gone_at[video_id] = iso(self.now)
                memo["vg"] = gone_at
            if error and not self._last_gone:
                if unread_now or video_id in unread_before:
                    # One failure a music video tells of an outage, and only the first time: the others are
                    # versions of the same song, or ones that keep failing (private).
                    self.report.lookup_repeat_errors += 1
                unread_now.append(video_id)
                unread_at.setdefault(video_id, iso(self.now))
                memo["vu"] = unread_at
            return date, error

        def keep_oldest(video_id: str, song_date: datetime | None, oldest: datetime | None) -> None:
            """Keeps (as "eo") an upload time of the song that is not fresh: written once, as any such time
            keeps the song old (again only when the kept one no longer does)."""
            if has_atv and song_date is not None and not is_fresh(song_date) and (oldest is None or is_fresh(oldest)):
                self._oldest_elsewhere.setdefault(release.browse_id, {})[video_id] = iso(song_date)

        def unread_settled() -> bool:
            """Whether what cannot be read for this music video (private, an age gate) is left out of the
            verdict: after the long wait, once all of it has failed for a day (one passing error at the end
            of the wait decides nothing)."""
            sinces = [parse_iso(unread_at.get(v)) or self.now for v in unread_now]
            return pair_long_over and self.now - max(sinces) >= REFUSED_FOR

        def search(track: dict[str, Any], video_id: str) -> tuple[str, str, bool, list[str]] | None:
            """("found", its Art Track, whether of this release, versions on other releases), ("none", "",
            False, []) or ("error", "", False, []): searched again only every PAIR_RESEARCH. None: the
            run's budget or time is used up."""
            nonlocal asked
            kept = pair_memo.get(video_id)
            if isinstance(kept, list) and len(kept) in (4, 5):
                at = parse_iso(kept[0])
                if at is not None and self.now - at < PAIR_RESEARCH:
                    return str(kept[1]), str(kept[2]), bool(kept[3]), [str(o) for o in (kept[4:5] or [[]])[0]]
            if (asked and self._out_of_time()) or self._pair_budget <= 0:
                return None
            self._pair_budget -= 1
            asked += 1
            # (what was found before counts only for a release with Art Tracks: a music video that is the
            # whole release is judged by what the search finds now, as an older song of that title may
            # have shown up once)
            found_before = self._elsewhere(release.browse_id).get(video_id) if has_atv else None
            try:
                song: SongVersion | None = self.client.song_version(
                    str(track.get("title") or ""), _track_artists(track, release), release.browse_id, video_id)
            except FetchError:
                # A failing search tells nothing new: what an earlier search found stands.
                if isinstance(kept, list) and len(kept) in (4, 5) and kept[1] == "found" and bool(kept[3]):
                    outcome = ("found", str(kept[2]), True, [])  # (this release's own version)
                elif found_before:
                    outcome = ("found", found_before[0], False, found_before[1:])  # (on another release)
                elif self._songs_search_works():
                    # Other songs searches answer: it fails for this title only (a parser error on one of
                    # its hits, say), not for a while: as not found.
                    log.info("the songs search fails for %s (%s) only; taken as not found", video_id, release.browse_id)
                    outcome = ("none", "", False, [])
                else:
                    outcome = ("error", "", False, [])  # (the health check watches the search)
            else:
                if song is not None and not song.same_release and has_atv:
                    self._found_elsewhere.setdefault(release.browse_id, {})[video_id] = [song.video_id, *song.others]
                    found_before = self._elsewhere(release.browse_id)[video_id]
                if song is not None and (song.same_release or not found_before):
                    outcome = ("found", song.video_id, song.same_release, list(song.others))
                elif song is not None:
                    # (the version this answer ranks first, with every version found before)
                    outcome = ("found", song.video_id, False, [x for x in found_before if x != song.video_id])
                elif found_before:
                    # (also when this search missed it: search results vary, and the version found
                    # before still exists)
                    outcome = ("found", found_before[0], False, found_before[1:])
                else:
                    outcome = ("none", "", False, [])
            pair_memo[video_id] = [iso(self.now), *outcome]
            memo["pm"] = pair_memo
            return outcome

        for track in mv_list:
            video_id = str(track["videoId"])
            if video_id in read:
                continue
            if held(video_id):
                # (a recent video whose song could not be played keeps a verdict by date waiting)
                kept_date = parse_iso(recent.get(video_id))
                flags["recent_mv"] = flags["recent_mv"] or (kept_date is not None and is_fresh(kept_date))
                # (and so does a songs search that kept failing for it)
                kept = pair_memo.get(video_id)
                flags["search_down"] = flags["search_down"] or (
                    pair_long_over and has_atv and isinstance(kept, list) and len(kept) in (4, 5) and kept[1] == "error")
                continue
            outcome = search(track, video_id)
            if outcome is None:
                return undecided(deferred=True)
            kind, song_id, same_release, others = outcome
            unread_now.clear()
            if kind == "found":
                if song_id in read:  # (an Art Track of this release, read above)
                    read.add(video_id)
                    continue
                walk_unread = False  # a version before the one that stands for the song could not be read
                if same_release:
                    date, error = date_of(song_id)
                    song_gone = self._last_gone
                else:
                    # The first version found that can be read stands for the song. A removed one tells
                    # nothing; one that cannot be read now (private, an age gate, a passing error) may be the
                    # old one, so the release is held for it like for any other unread version. One that
                    # fails for the first time ends the walk (a player outage must not cost a read of every
                    # version), unless it was removed before; the next run steps past it.
                    versions = [song_id, *others]
                    skipped_gone.clear()
                    for i, version in enumerate(versions):
                        # (the last one is always asked: when every version answers so, one read a run, as before)
                        last = i == len(versions) - 1
                        date, error = date_of(version, elsewhere=True, live=last)
                        song_gone = self._last_gone
                        # (behind an unread one, an answer without an upload time does not tell enough)
                        failed_first = version not in unread_before and version not in gone_at
                        if last or (not error and (date is not None or not walk_unread)) or (
                                error and not song_gone and (failed_first or self._out_of_time())):
                            song_id, others = version, versions[i + 1:]
                            break
                        walk_unread = walk_unread or (error and not song_gone)
                    if walk_unread and date is None:
                        error, song_gone = True, False  # (no version told its age, and one may be read later)
                if not error and same_release:
                    read.add(video_id)
                    if date is not None and is_fresh(date):
                        return Freshness(True, date)
                    if date is not None:
                        newest = date if newest is None else max(newest, date)
                    continue
                if not error:
                    # The same title and singer on another release: the same song (an old one on a new
                    # compilation, perhaps), or another song of that title. Its age is the oldest of what
                    # tells it: its versions found and its own music video.
                    song_date = date
                    unread = False
                    oldest = parse_iso(self._oldest(release.browse_id).get(video_id)) if has_atv else None
                    if date is not None and oldest is not None:
                        song_date = min(date, oldest)  # (read before: a lost cache cannot make it unread)
                    if date is not None and is_fresh(song_date):
                        own, own_error = date_of(video_id)
                        unread = own_error and not self._last_gone
                        if own is not None:
                            song_date = min(song_date, own)
                        for other in others[:ELSEWHERE_READS]:
                            if not is_fresh(song_date):
                                break  # (an old version tells already)
                            other_date, other_error = date_of(other, elsewhere=True)
                            unread = unread or (other_error and not self._last_gone)
                            if other_date is not None:
                                song_date = min(song_date, other_date)
                    keep_oldest(video_id, song_date, oldest)
                    if date is not None and is_fresh(date):
                        if is_fresh(song_date) and (
                                (unread and not pair_long_over) or (walk_unread and not unread_settled())):
                            # An older version may be the one not read (a passing error, a bot check):
                            # read again next time; after the long wait, judged without it.
                            errored.append(video_id)
                            continue
                        if is_fresh(song_date) and first_listing_allows(song_date) and skipped_gone:
                            # Before it proves the release new, a version skipped on a remembered "video
                            # unavailable" is asked again (that answer may have been passing).
                            for skipped in list(dict.fromkeys(skipped_gone)):
                                again, again_error = date_of(skipped, elsewhere=True, live=True)
                                unread = unread or (again_error and not self._last_gone)
                                if again is not None:
                                    song_date = min(song_date, again)
                            skipped_gone.clear()
                            keep_oldest(video_id, song_date, oldest)
                            if unread and is_fresh(song_date) and not pair_long_over:
                                errored.append(video_id)
                                continue
                        if is_fresh(song_date) and first_listing_allows(song_date):
                            read.add(video_id)
                            return Freshness(True, date)
                    if not pair_long_over:
                        # Perhaps another, older song of that title, with this release's own song version
                        # not found yet: nothing proves either for now.
                        waiting.append(video_id)
                        continue
                    read.add(video_id)
                    if song_date is not None:  # (a date that proves nothing is still a date read)
                        newest = song_date if newest is None else max(newest, song_date)
                    own, own_error = date_of(video_id)
                    # (told when something fresh was outvoted: its video, or its version elsewhere)
                    flags["elsewhere"] = flags["elsewhere"] or (not own_error and own is not None and is_fresh(own)) or (
                        date is not None and is_fresh(date))
                    continue
                if not song_gone:
                    errored.append(video_id)  # a passing error or a bot check: read again next time
                    continue
                if not same_release:
                    # Removed (or not playable) on another release: no date either way. Judged as not
                    # found, except that its video proves nothing before the long wait.
                    kind = "unproven"
                elif not pair_wait_over:
                    errored.append(video_id)
                    continue
                # (this release's own Art Track cannot be played, not released yet perhaps: its video tells)
            elif kind == "error":
                # The search failed or answered nothing: that proves nothing (not even "not found yet").
                if not pair_long_over:
                    waiting.append(video_id)
                    continue
                if has_atv:
                    errored.append(video_id)  # waits like an unread track, until the search answers
                    flags["search_down"] = True
                    continue
                song_gone = None
            elif not pair_wait_over and (release.year is None or release.year >= this_year):
                waiting.append(video_id)  # the search may not have caught up yet
                continue
            date, error = date_of(video_id)
            if error:
                errored.append(video_id)
                continue
            if date is None:
                read.add(video_id)
                continue
            if release.year is not None and release.year < jst_year(date):
                # Uploaded in a later year than the release: made for an old release, proves nothing.
                read.add(video_id)
                flags["old"] = True
                continue
            if kind not in ("error", "unproven") and video_proves(date):
                read.add(video_id)
                return Freshness(True, date)
            if kind == "found":
                # Its song's Art Track is unreadable: a recent video keeps a verdict by date waiting.
                if is_fresh(date):
                    flags["recent_mv"] = True
                    recent[video_id] = iso(date)
                    memo["rm"] = recent
                errored.append(video_id)
                continue
            if not pair_long_over:
                waiting.append(video_id)
                continue
            read.add(video_id)
            if not has_atv:
                # No Art Track at all: the music video is the release itself.
                newest = date if newest is None else max(newest, date)
                if is_fresh(date):
                    return Freshness(True, date)
            elif is_fresh(date):
                flags["unpaired"] = True
        if errored or waiting:
            return undecided()
        if newest is None and not needs_date and not flags["old"]:
            return Freshness(True, None)
        return Freshness(False, newest, unpaired=flags["unpaired"], elsewhere=flags["elsewhere"])

    def _publish_date(self, video_id: str, siblings: frozenset[str] = frozenset()) -> tuple[datetime | None, bool]:
        """(upload time or None, whether the lookup failed). ``_last_gone``: it failed with a "video
        unavailable" answer (the player works). ``siblings``: the tracks of the same release."""
        errors_before = self._client_count("publish_errors")
        gone_before = self._client_count("publish_gone")
        date = self.client.publish_date(video_id)
        self._last_gone = self._client_count("publish_gone") > gone_before
        error = date is None and self._client_count("publish_errors") > errors_before
        if error and getattr(self.client, "publish_problem", "") == "LOGIN_REQUIRED":
            self._refused += 1
        if video_id in self.seen.song_canaries:
            if not error:
                self._canary_ok.add(video_id)
            else:
                (self._canary_gone if self._last_gone else self._canary_failed).add(video_id)
        if date is None:
            return None, error
        if self._lookups_shown is False:
            log.info("an upload time was read after all: lookups are not blocked")
            self._lookups_shown = True
            self.report.publish_blocked = False
        self._canary_offers.append((video_id, siblings, self._reading))  # see _commit_canaries
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)), False

    def _count_publish_album(self, *, dated: bool) -> None:
        self.report.publish_albums += 1
        self.report.publish_albums_dated += 1 if dated else 0

    # ---------------------------------------------------------------- discovery
    def _discover(self, release: Release, album: dict[str, Any]) -> None:
        titled = title_is_imas(self.settings, release.title) and not title_is_denied(self.settings, release.title)
        co_credited = any(i in self.trusted_ids for i in artist_ids(release.artists))
        named = bool(self.idols.of(self.settings, release.title, release.artists))
        if not (titled or co_credited or named):
            return
        credits: list[tuple[dict[str, Any], bool]] = [(a, i == 0) for i, a in enumerate(release.artists)]
        for t in album.get("tracks") or []:
            credits.extend((a, False) for a in (t.get("artists") or []))
        blocked = self.settings.ignore_artists | self.settings.deny_artists
        for artist, first in credits:
            cid = artist.get("id")
            name = str(artist.get("name") or "")
            if not cid or not CHANNEL_ID_RE.match(str(cid)) or cid in self.known_ids or cid in blocked:
                continue
            is_idol = bool(CV_RE.search(name))
            # Composers and arrangers are credited too: only take idols "(CV...)" and the
            # lead credit of an IM@S-titled release (e.g. a new Song for Prism special unit).
            # (A character of another series who sings with a watched idol is taken for a new idol:
            # her songs are turned down one by one, see ignore_artists.)
            if not (is_idol or (first and titled)):
                continue
            if not (titled or co_credited or self.idols.names(name)):
                continue  # (a guest of a collaboration)
            info = {
                "name": name,
                "brand": release.brand,
                "kind": "idol" if is_idol else "unit",
                "added": iso(self.now),
                "via": release.browse_id,
            }
            self.seen.auto_artists[cid] = info
            self.watch[cid] = Artist(
                id=cid, name=name, brand=release.brand, kind=info["kind"], poll=True, strict=True, auto=True
            )
            self.known_ids.add(cid)
            self.report.stats["discovered"] += 1
            log.info("discovered new artist channel %s (%s) via %s", name, cid, release.title)
