"""Command line entry point: ``python -m imas_ytm <command>``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .config import Settings, load_artists, load_settings
from .detector import Detector, merge_watchlist, sync_missing_tabs
from .embeds import build_embed
from .models import Release
from .notify import collect_outbox, deliver
from .pool import EXISTING_FILE, NEW_FILE, SongPool, note_new_songs, resolve_new_songs
from .relevance import brand_from_title, title_is_denied
from .safeout import defuse, neutralize, one_line
from .scheduler import Source, build_sources, idol_searches, select_due, spin
from .selfcheck import run_check
from .state import STATUS_FILTERED, STATUS_RETRY, ScheduleState, SeenState, iso, parse_iso, utcnow
from .webhook import DiscordWebhook, PayloadError, WebhookError, redact, validate_url
from .ytm_client import FetchError, YTMClient

log = logging.getLogger("imas_ytm")

ROOT = Path(__file__).resolve().parent.parent
ALERT_COOLDOWN = timedelta(hours=6)
HEARTBEAT_EVERY = timedelta(days=30)
SEED_RETRIES = 3  # a source failing during the seed is retried (in seed mode) this many times
SEED_RETRY_WINDOW = timedelta(hours=3)  # ... but only this long after the seed started
SEED_STUCK_AFTER = timedelta(hours=12)  # a seed still open this long after it started fails the runs
NOTICE_CHARS = 1900
NOTICE_MESSAGES_PER_RUN = 5
NOTICE_PROBE = "・Discord が受け付けないお知らせが {} 件ありました（破棄します）"
NOTICE_SINGLES_PER_RUN = 10  # notices of a refused message sent one by one to find the refused one
NOTICE_HEADER = "ℹ️ IM@S 新譜ウォッチ:\n"
# Sent when Discord refuses the start message for what it says (nothing from the settings in it).
START_FALLBACK = "📡 新譜の通知を開始しました。"
MENTION_NOTICE_EVERY = timedelta(days=7)
NOTICES_KEPT = 50

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_UNHEALTHY = 3
EXIT_DELIVERY = 4


def _paths(args: argparse.Namespace) -> tuple[Path, Path]:
    config_dir = Path(args.config_dir or os.environ.get("IMAS_YTM_CONFIG_DIR") or ROOT / "config")
    state_dir = Path(args.state_dir or os.environ.get("IMAS_YTM_STATE_DIR") or ROOT / "state")
    return config_dir, state_dir


def _client(settings: Settings) -> YTMClient:
    return YTMClient(
        language=settings.language,
        location=settings.location,
        request_interval_sec=settings.request_interval_sec,
        timeout_sec=settings.timeout_sec,
    )


def _webhook(settings: Settings, url: str | None) -> DiscordWebhook | None:
    if not url:
        return None
    return DiscordWebhook(url, username=settings.discord_username, avatar_url=settings.discord_avatar_url or None)


ALERT_ENV = "DISCORD_ALERT_WEBHOOK_URL"
_DROPPED_NOTICES_RE = re.compile(r"ほか (\d+) 件のお知らせを破棄しました")


@dataclass
class AlertChannel:
    """DISCORD_ALERT_WEBHOOK_URL, read and checked once per run."""

    url: str | None = None  # set and well-formed
    misconfigured: bool = False  # set but not a Discord webhook URL
    unusable: bool = False  # Discord refused it this run (deleted webhook, wrong token, ...)
    dead_kind: str = ""  # with unusable: "gone" (a GET shows when it is fixed) or "refused"
    failed: bool = False  # a message could not be sent for a passing or unexplained reason
    delivered: bool = False  # Discord accepted a message in this run

    @property
    def broken(self) -> bool:
        return self.misconfigured or self.unusable

    @property
    def usable(self) -> bool:
        return bool(self.url) and not self.unusable


def _alert_channel() -> AlertChannel:
    url = os.environ.get(ALERT_ENV, "").strip()
    if not url:
        return AlertChannel()
    try:
        validate_url(url, ALERT_ENV)
    except ValueError as exc:
        log.error("%s; alerts and notices are not sent until it is fixed", exc)
        return AlertChannel(misconfigured=True)
    return AlertChannel(url=url)


def _alert_hook(settings: Settings, alert: AlertChannel) -> DiscordWebhook:
    assert alert.url
    return DiscordWebhook(alert.url, username=settings.discord_username, name=ALERT_ENV)


def _alert_failed(alert: AlertChannel, exc: WebhookError, what: str) -> None:
    if exc.webhook_unusable or (isinstance(exc, PayloadError) and exc.message_specific is False):
        alert.unusable = True
        alert.dead_kind = "gone" if exc.webhook_gone else "refused"
        log.error("%s is not usable (%s); fix or remove it", ALERT_ENV, exc)
    else:
        alert.failed = True
        log.error("could not send %s: %s", what, exc)


def _annotate(notices: list[str]) -> None:
    """In GitHub Actions, show the notices on the run page (the only record when no alert
    webhook is set). Workflow-command data must not contain raw %, CR or LF."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for notice in notices:
        data = neutralize(notice).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning::{data}", flush=True)


def _send_alert(settings: Settings, alert: AlertChannel, schedule: ScheduleState, now: datetime, text: str) -> None:
    """Post a recurring problem to DISCORD_ALERT_WEBHOOK_URL, at most every ALERT_COOLDOWN."""
    if not alert.usable:
        return
    last = parse_iso(schedule.last_alert)
    if last and now - last < ALERT_COOLDOWN:
        return
    try:
        _alert_hook(settings, alert).send(content=text[:NOTICE_CHARS])
        schedule.last_alert = iso(now)
        alert.delivered = True
    except WebhookError as exc:
        _alert_failed(alert, exc, "alert")


def _trim_notices(queue: list[str]) -> list[str]:
    """Keep at most NOTICES_KEPT notices; the oldest are dropped and counted in a last line."""
    dropped = 0
    kept: list[str] = []
    for notice in queue:
        m = _DROPPED_NOTICES_RE.fullmatch(notice)
        if m:
            dropped += int(m.group(1))
        else:
            kept.append(notice)
    if len(kept) + (1 if dropped else 0) > NOTICES_KEPT:
        cut = len(kept) - (NOTICES_KEPT - 1)
        log.error("too many unsent notices: dropping the %d oldest", cut)
        dropped += cut
        kept = kept[cut:]
    return kept + ([f"ほか {dropped} 件のお知らせを破棄しました"] if dropped else [])


class _AlertStop(Exception):
    """The alert webhook itself cannot be used in this run."""


def _send_notices(settings: Settings, alert: AlertChannel, store: SeenState | ScheduleState, notices: list[str]) -> None:
    """Post one-off notices (each would otherwise be lost) to DISCORD_ALERT_WEBHOOK_URL, split
    over several messages; what cannot be sent now is kept (``store.notices``, in seen.json) and sent
    by a later run. Without an alert webhook they only appear in the log (and as annotations in
    GitHub Actions).

    A message Discord refuses for its content (or without saying why) is sent again notice by
    notice, so one notice it will never take cannot hold the others back. A notice refused on its
    own is dropped once another message got through (then the refusal is about that notice); if
    none did, a message with nothing from YouTube in it tells whether anything gets through."""
    _annotate(notices)
    queue = list(dict.fromkeys([*store.notices, *notices]))
    if not alert.url and not alert.misconfigured:
        store.notices = []
        return
    if not alert.usable:  # set but broken: keep them for when it is fixed
        store.notices = _trim_notices(queue)
        return
    messages: list[list[int]] = []  # indexes into queue
    for i, notice in enumerate(queue):
        lines = [_notice_line(queue[j]) for j in (messages[-1] if messages else [])]
        if messages and len("\n".join(lines + [_notice_line(notice)])) + 30 <= NOTICE_CHARS:
            messages[-1].append(i)
        else:
            messages.append([i])
    done: set[int] = set()  # notices sent, or dropped because Discord refused them
    unclear: list[tuple[int, PayloadError]] = []  # refused on their own without a reason
    hook = _alert_hook(settings, alert)

    def send(indexes: list[int]) -> PayloadError | None:
        """None when Discord took the message, its refusal when about the message (or unexplained)."""
        lines = [_notice_line(queue[j]) for j in indexes] or [NOTICE_PROBE.format(len(unclear))]
        try:
            hook.send(content=NOTICE_HEADER + "\n".join(lines))
        except PayloadError as exc:
            if exc.message_specific is False:
                _alert_failed(alert, exc, "notices")  # about the webhook: keep them all
                raise _AlertStop() from exc
            return exc
        except WebhookError as exc:
            _alert_failed(alert, exc, "notices")
            raise _AlertStop() from exc
        alert.delivered = True
        done.update(indexes)
        return None

    def refused(j: int, exc: PayloadError) -> None:
        # Judged at the end: about this notice only if something else gets through.
        unclear.append((j, exc))

    singles = NOTICE_SINGLES_PER_RUN
    try:
        for message in messages[:NOTICE_MESSAGES_PER_RUN]:
            exc = send(message)
            if exc is None:
                continue
            if len(message) == 1:
                refused(message[0], exc)
                continue
            log.warning("Discord refused a notice message (%s); sending its notices one by one", exc)
            for j in message:
                if singles <= 0:
                    break  # the rest waits for the next run
                singles -= 1
                one = send([j])
                if one is not None:
                    refused(j, one)
    except _AlertStop:
        pass
    if unclear and not alert.delivered and not alert.unusable and not alert.failed:
        # Nothing got through: a message with nothing from YouTube in it tells whether anything can.
        try:
            send([])
        except _AlertStop:
            pass
    if unclear:
        if alert.delivered:  # others got through: these notices themselves were refused
            for j, exc in unclear:
                if exc.message_specific is None and singles > 0:
                    # Refused without a reason (perhaps a passing one): once more before it is dropped.
                    singles -= 1
                    try:
                        if send([j]) is None:
                            continue
                    except _AlertStop:
                        break
                log.error("Discord refused a notice (%s); dropped: %s", exc, _notice_line(queue[j]))
                done.add(j)
        elif not alert.unusable and not alert.failed:
            _alert_failed(alert, unclear[0][1], "notices")  # nothing gets through: keep them all
    store.notices = _trim_notices([n for i, n in enumerate(queue) if i not in done])
    if store.notices:
        log.warning("%d notices kept for the next run", len(store.notices))


def _notice_line(notice: str) -> str:
    return "・" + notice[:600]


def _start_message(settings: Settings, seen: SeenState, channels: int, searches: int) -> str:
    unread = (
        f"（シード中に読み取れなかった {len(seen.silent_first)} 件は、読めた時点で開始後に公開されたものだけを通知します）"
        if seen.silent_first else ""
    )
    return (
        f"📡 IM@S 新譜ウォッチを開始しました。{channels} チャンネル・検索 {searches} 件を監視し、"
        f"既存のリリース {sum(1 for e in seen.releases.values() if e.get('s') == 'baseline')} 件を既読として登録しました。"
        f"以降、新しいリリースをこのチャンネルに通知します。"
        + unread
    )


def _post_start(webhook: DiscordWebhook, text: str) -> tuple[str | None, bool, str | None]:
    """Post the start message: (the error when it is to be sent again by the next run, whether Discord
    took it, a notice). Refused for what it says (AutoMod), a plain text is tried; refused too, it is
    left out, rather than holding every notification back until they expire."""
    last: PayloadError | None = None
    for content in (text, START_FALLBACK):
        try:
            webhook.send(content=content)
            return None, True, None
        except PayloadError as exc:
            if exc.message_specific is False:
                return str(exc), False, None
            log.warning("Discord refused the start message (%s)", exc)
            last = exc
        except WebhookError as exc:
            return str(exc), False, None
    return None, False, f"開始メッセージを Discord が受け付けないため、省略しました: {last}"


def _send_exit(exc: WebhookError) -> int:
    return EXIT_CONFIG if exc.webhook_unusable else EXIT_DELIVERY


def _errors(schedule: ScheduleState, key: str) -> int:
    return int(schedule.sources.get(key, {}).get("errors") or 0)


# ---------------------------------------------------------------------- run
def cmd_run(args: argparse.Namespace) -> int:
    config_dir, state_dir = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    artists = load_artists(config_dir / "artists.json")
    seen_path, schedule_path = state_dir / "seen.json", state_dir / "schedule.json"
    seen = SeenState.load(seen_path)
    schedule = ScheduleState.load(schedule_path)
    now = utcnow()

    first_run = not seen.exists
    seed = args.seed or first_run or seen.seeding
    if seed and not args.seed:
        why = "no state file found" if first_run else "continuing an unfinished seed"
        log.info("%s: running in seed mode (baseline only, no release notifications)", why)
    if args.seed or first_run:
        seen.seed_at = iso(now)  # releases on sources unread during the seed must be newer than this
    elif seed and not seen.seed_at:
        seen.seed_at = seen.created_at or iso(now)  # an unfinished seed from before seed_at existed

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    try:
        webhook = None if args.dry_run else _webhook(settings, webhook_url)
    except ValueError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    if webhook is None and not args.dry_run and not seed:
        log.error("DISCORD_WEBHOOK_URL is not set (use --dry-run to only print notifications)")
        return EXIT_CONFIG
    mention = os.environ.get("DISCORD_MENTION", "").strip()
    alert = _alert_channel()
    if schedule.alert_dead and not seen.alert_dead:
        seen.alert_dead = "gone:" + schedule.alert_dead  # remembered by an earlier version
    schedule.alert_dead = ""
    alert_notice = None
    if not alert.url and not alert.misconfigured:
        seen.alert_dead = ""  # removed: nothing to remember
    elif alert.url and seen.alert_dead and not args.dry_run:
        kind, _, since = seen.alert_dead.partition(":")
        # A deleted webhook or a wrong token: a GET (no post) shows whether it is still gone.
        works = _alert_hook(settings, alert).check() if kind == "gone" else None
        if works is False:
            alert.unusable, alert.dead_kind = True, "gone"
            log.error("%s is not usable (refused since %s); fix or remove it", ALERT_ENV, since)
        else:
            # It exists again, was refused for a reason a GET cannot see (a forum channel, a deleted
            # thread), or the check could not tell: only a message Discord accepts shows that it
            # works (a replacement webhook may exist and still refuse posts), so every run tries one:
            # this notice, which also explains the gap once it gets through.
            alert_notice = f"管理者向け Webhook（{ALERT_ENV}）への投稿が {since} から拒否されていました"

    watch = merge_watchlist(artists, seen)
    sources = build_sources(list(watch.values()), settings)
    sync_missing_tabs(seen, schedule)
    if seed and not (args.seed or first_run):
        # Resume where the seed stopped; sources that failed before go last.
        due = sorted((s for s in sources if s.key not in seen.baselined),
                     key=lambda s: (_errors(schedule, s.key) or int(s.key in seen.seed_failed), spin(s.key, now)))
    elif seed:
        due = select_due(sources, schedule, settings, now, max_calls=None, force_all=True)
    else:
        if args.max_calls is not None:
            max_calls: int | None = args.max_calls
        else:
            max_calls = None if args.all else settings.max_calls_per_run
        due = select_due(sources, schedule, settings, now, max_calls=max_calls, force_all=args.all,
                         known=seen.baselined)
    log.info(
        "watching %d channels (%d polled) + %d search queries; polling %d of %d sources this run",
        len(watch), sum(1 for a in watch.values() if a.poll), sum(s.kind == "search" for s in sources), len(due), len(sources),
    )

    client = _client(settings)
    deadline = time.monotonic() + settings.max_run_minutes * 60
    detector = Detector(settings, watch, client, seen, schedule, now, seed=seed, deadline=deadline)
    detector.poll(due)
    releases = [] if seed else detector.process_candidates()
    report = detector.report
    log.info(
        "polled=%d failures=%d missing_tabs=%d skipped=%d baselined_sources=%d baselined_releases=%d "
        "canaries=%d/%d api_calls=%d %s",
        report.polled, report.failures, report.missing_tabs, report.skipped, report.baselined_sources,
        report.baselined_releases, report.canary_ok, report.canary_probes, client.calls, dict(report.stats),
    )

    seed_completed = False
    if seed:
        # The seed is finished once every source was tried, YouTube Music answered, nothing looked
        # like a parser breakage, no tab miss is waiting for confirmation and no failed source has
        # used up its retries (or the retry window). Sources still unread then are "silent first":
        # their first poll announces only what went live after the seed started.
        started = parse_iso(seen.seed_at)
        retry_open = started is None or now - started < SEED_RETRY_WINDOW
        # (errors live in the volatile cache: the durable seed_failed keeps a failing source from
        # looking untried after a lost cache)
        seen.seed_failed = (seen.seed_failed | set(report.failed_sources)) - seen.baselined

        def failing(k: str) -> bool:
            return bool(_errors(schedule, k)) or k in seen.seed_failed

        never_tried = [k for k in report.breaker_untried if retry_open or not failing(k)]
        retry = [k for k in dict.fromkeys(report.failed_sources)
                 if retry_open and k not in seen.baselined and _errors(schedule, k) < SEED_RETRIES]
        # Out of time: sources never tried keep the seed open; failing ones only within the window.
        skipped = [k for k in report.skipped_sources if retry_open or not failing(k)]
        seen.seeding = bool(due) and bool(
            skipped
            or never_tried
            or retry
            or report.breakage_suspected
            or not report.reachable
            or report.pending_misses
            or report.deferred_misses
        )
        seed_completed = not seen.seeding
        if seed_completed:
            seen.seed_failed = set()
            seen.seed_missed = set()
            seen.silent_first = {s.key for s in sources if s.key not in seen.baselined and not s.idol}
            seen.start_pending = True
            if seen.silent_first:
                log.warning("%d sources could not be read during the seed; their first poll announces only "
                            "releases that went live after %s", len(seen.silent_first), seen.seed_at)

    pool_error = None
    if settings.playlist_pool and not args.dry_run and not seed:
        # (before the state is saved: a run that ends early notes them again, which changes nothing)
        try:
            note_new_songs(state_dir, releases, now)
        except Exception as exc:  # the playlist must never keep a notification back
            log.exception("could not note the songs for the playlist")
            pool_error = (f"再生リストに入れる曲を控えられませんでした（{len(releases)} 件のリリース。"
                          f"あとで既存の曲として控えます）: {type(exc).__name__}")

    exit_code = EXIT_OK
    notices = list(report.notices) + ([alert_notice] if alert_notice else [])
    delivery_error = None
    start_error = None
    start_delivered = False
    if seen.start_pending and not seen.seeding and webhook is not None:
        # Retried by later runs until Discord accepts it, before any release notification.
        start_error, start_delivered, start_notice = _post_start(webhook, _start_message(settings, seen, len(watch), sum(s.kind == "search" for s in sources)))
        if start_error is None:
            seen.start_pending = False
        else:
            log.error("could not post the start message (the next run retries): %s", start_error)
        if start_notice:
            log.error("%s", start_notice)
            notices.append(start_notice)
    elif seen.start_pending and not seen.seeding and not args.dry_run:
        log.info("the start message is posted by the first run with DISCORD_WEBHOOK_URL set")
    outbox, dropped = collect_outbox(seen, releases, now, notices)
    if outbox and webhook is not None and not args.dry_run:
        # What is sent must be recorded, or every run would send it again: on a full disk (or a state
        # directory that cannot be written) this fails here, before anything is posted.
        probe = seen_path.with_name(seen_path.name + ".probe")
        seen.save(probe)
        probe.unlink()
    if outbox and (webhook is not None or args.dry_run):
        result = deliver(outbox, seen, settings, webhook, now, mention=mention, dry_run=args.dry_run,
                         dropped=dropped, hold=start_error is not None, delivered=start_delivered)
        log.info("delivery: sent=%d queued=%d dropped=%d", len(result.sent), len(result.queued), len(result.dropped))
        notices += result.notices
        told = parse_iso(schedule.mention_notice)
        if result.mention_refused and (told is None or now - told >= MENTION_NOTICE_EVERY):
            # (at most weekly: the setting is the operator's to fix, and nothing is lost meanwhile)
            notices.append("DISCORD_MENTION のメンション付きのメッセージを Discord が拒否したため、メンションなしで"
                           "通知しました（AutoMod などの設定を確認してください）")
            schedule.mention_notice = iso(now)
        if result.error:
            exit_code = EXIT_DELIVERY
            delivery_error = result.error
    elif dropped:
        seen.pending = [e for e in seen.pending if e.get("release", {}).get("browse_id") not in set(dropped)]

    problems = []
    started = parse_iso(seen.seed_at)
    if seen.seeding and not seed_completed and started is not None and now - started >= SEED_STUCK_AFTER:
        # Nothing is announced (not even the start message) until the seed ends: never silently.
        log.error("the seed has not finished in %s", now - started)
        problems.append(f"初回登録が {int((now - started).total_seconds() // 3600)} 時間経っても終わっていません"
                        "（終わるまで新譜は通知されません。実行ログを確認してください）。")
        exit_code = max(exit_code, EXIT_UNHEALTHY)
    if report.unhealthy:
        exit_code = EXIT_UNHEALTHY
        log.error("run unhealthy (%s); YouTube Music may be blocking requests or have changed", report.health_summary())
        problems.append(f"{report.health_summary()}。")
    if delivery_error:
        problems.append(f"Discord への通知に失敗しました（未送信は次回再送）: {delivery_error[:300]}")
    if pool_error:
        problems.append(pool_error)
        exit_code = exit_code or EXIT_UNHEALTHY
    if start_error:
        problems.append(f"開始メッセージを送れませんでした（次回再送）: {start_error[:300]}")
        if exit_code == EXIT_OK:
            exit_code = EXIT_DELIVERY
    if not args.dry_run:
        if problems:
            summary = "\n".join(e[:200] for e in report.errors[:10]) if report.unhealthy and report.errors else ""
            text = "⚠️ IM@S 新譜ウォッチ: " + "\n".join(problems)
            _send_alert(settings, alert, schedule, now, text + (f"\n```\n{summary}\n```" if summary else ""))
        if schedule.notices:  # kept by an earlier version in the volatile cache
            seen.notices = list(dict.fromkeys([*seen.notices, *schedule.notices]))
            schedule.notices = []
        _send_notices(settings, alert, seen, notices)
        if alert.unusable:
            # Remembered (durably), so calm runs keep failing until it is fixed.
            since = seen.alert_dead.partition(":")[2] or iso(now)
            seen.alert_dead = f"{alert.dead_kind or 'refused'}:{since}"
        elif alert.delivered and seen.alert_dead:
            log.info("%s works again", ALERT_ENV)
            seen.alert_dead = ""
    if alert.broken and exit_code == EXIT_OK:
        exit_code = EXIT_CONFIG  # make the broken alert setting visible as a failed run
    if alert.failed and exit_code == EXIT_OK:
        exit_code = EXIT_DELIVERY  # notices or an alert could not be sent

    if args.dry_run:
        log.info("dry run: state not saved")
        return exit_code

    if not seen.created_at:
        seen.created_at = iso(now)
    heartbeat = parse_iso(seen.heartbeat + "T00:00:00Z") if seen.heartbeat else None
    if heartbeat is None or now - heartbeat >= HEARTBEAT_EVERY:
        # Keeps the repository "active" so GitHub does not disable the scheduled workflow.
        seen.heartbeat = iso(now)[:10]
    seen.save(seen_path)
    schedule.save(schedule_path)
    if settings.playlist_pool:  # (last: everything else is done and saved)
        try:
            resolve_new_songs(state_dir, client, now)
        except Exception:
            log.exception("could not look up songs for the playlist")

    if seed and not seed_completed:
        log.warning(
            "seed not finished (%d sources untried, %d tab misses to confirm%s); the next run continues it",
            report.skipped + len(report.breaker_untried), report.pending_misses + report.deferred_misses,
            ", suspected breakage" if report.breakage_suspected else "" if report.reachable else ", YouTube Music unreachable",
        )
    return exit_code


# ------------------------------------------------------------------ preview
def cmd_preview(args: argparse.Namespace) -> int:
    """Show (or send) the notification for one release, e.g. to try the embed style."""
    config_dir, _ = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    artists = load_artists(config_dir / "artists.json")
    watch = {a.id: a for a in artists}
    client = _client(settings)
    try:
        album = client.album(args.browse_id)
    except FetchError as exc:
        log.error("could not load %s: %s", args.browse_id, exc)
        return EXIT_UNHEALTHY
    now = utcnow()
    source = Source(key="preview", kind="search", name="プレビュー")
    detector = Detector(settings, watch, client, SeenState(), ScheduleState(), now)
    release = detector._build_release(args.browse_id, {}, album, source)
    release.brand = brand_from_title(release.title) or release.brand
    embed = build_embed(release, settings)
    print(defuse(json.dumps({"embeds": [embed]}, ensure_ascii=False, indent=2)))
    if args.send:
        try:
            webhook = _webhook(settings, os.environ.get("DISCORD_WEBHOOK_URL", "").strip())
        except ValueError as exc:
            log.error("%s", exc)
            return EXIT_CONFIG
        if webhook is None:
            log.error("DISCORD_WEBHOOK_URL is not set")
            return EXIT_CONFIG
        try:
            webhook.send(embeds=[embed])
        except WebhookError as exc:
            log.error("could not send the preview: %s", exc)
            return _send_exit(exc)
        log.info("sent preview to Discord")
    return EXIT_OK


# -------------------------------------------------------------------- check
def cmd_check(args: argparse.Namespace) -> int:
    """Read a small sample of everything a run needs from YouTube Music, upload times included, and
    tell whether it works from here. Needs no Discord webhook, posts nothing and saves no state."""
    config_dir, state_dir = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    seen = SeenState.load(state_dir / "seen.json")
    sources = build_sources(load_artists(config_dir / "artists.json"), settings)
    result = run_check(_client(settings), settings, sources, seen.baselined - seen.missing_tabs)
    conclusion = result.conclusion(github=os.environ.get("GITHUB_ACTIONS") == "true")
    lines = [part.line() for part in result.parts]
    print(defuse("\n".join(["YouTube Music の読み取り確認", *lines, "", conclusion])), flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary:  # shown on the page of the run
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write("\n".join(["## YouTube Music の読み取り確認", "", *(f"- {line}" for line in lines), "", conclusion, ""]))
        except OSError as exc:
            log.warning("could not write the job summary: %s", exc)
    if result.works:
        return EXIT_OK
    _annotate([conclusion])
    return EXIT_UNHEALTHY


POOL_TRIES = 5  # a release whose page cannot be read is tried this often, a day apart


def _is_imas(detector: Detector, release: Release, source: Source | None) -> bool:
    """What the notifier would announce, and what a watched channel is credited on under its own name: it
    leaves such a release to the channel's own listing when a search finds it."""
    if source is not None and detector._is_relevant(release, source):
        return True
    return not title_is_denied(detector.settings, release.title) and any(
        a.get("id") in detector.trusted_ids and detector.idols.credited_as_itself(a) for a in release.artists)


def cmd_pool_existing(args: argparse.Namespace) -> int:
    """Note the songs of the known releases that were never announced for the playlist: the back catalogue,
    and later that of channels added since. Reads seen.json and changes nothing in it; each run goes on
    where the last one stopped."""
    config_dir, state_dir = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    seen = SeenState.load(state_dir / "seen.json")
    client = _client(settings)
    now = utcnow()
    detector = Detector(settings, merge_watchlist(load_artists(config_dir / "artists.json"), seen), client, seen,
                        ScheduleState(), now)
    pool = SongPool(state_dir / EXISTING_FILE)
    noted = SongPool(state_dir / NEW_FILE).releases

    def due(bid: str) -> bool:
        entry = pool.releases.get(bid)
        if entry is None:
            return bid not in noted
        return 0 < entry.get("fails", 0) < POOL_TRIES and now - (parse_iso(entry["at"]) or now) >= timedelta(days=1)

    todo = [b for b, e in seen.releases.items() if e.get("s") not in (STATUS_FILTERED, STATUS_RETRY) and due(b)]
    # The newest first: they are the first to be added.
    todo.sort(key=lambda b: (seen.releases[b].get("y") or 0, seen.releases[b].get("d") or ""), reverse=True)
    waiting = len(todo)
    if args.limit is not None:
        todo = todo[: args.limit]
    pool.resolve(client, now, old=True)
    in_a_row = 0
    for n, bid in enumerate(todo, start=1):
        entry = seen.releases[bid]
        source = detector._source_for(str(entry.get("v", ""))) or detector._fallback_source()
        try:
            album = client.album(bid)
        except FetchError as exc:
            log.warning("could not read %s (%s): %s", bid, one_line(str(entry.get("t"))), exc)
            in_a_row += 1
            if in_a_row >= 3:  # not about these releases
                log.error("3 releases in a row could not be read; the next run goes on")
                for failed in todo[n - 3: n - 1]:
                    pool.releases.pop(failed, None)
                break
            fails = pool.releases.get(bid, {}).get("fails", 0) + 1
            pool.releases[bid] = {"title": str(entry.get("t")), "at": iso(now), "songs": [], "fails": fails}
            continue
        in_a_row = 0
        pool.releases.pop(bid, None)
        release = detector._build_release(bid, {}, album, source or Source(key="existing", kind="search", name="existing"))
        if _is_imas(detector, release, source):
            # What cannot be played (any more) cannot be added either.
            for track in release.tracks:
                track.title = track.title if track.video_id else ""
            pool.add(release, now)
            if pool.releases[bid].get("todo"):
                pool._resolve(bid, client, now, old=True)
        else:
            log.info("not IM@S: %s", one_line(release.title))
            pool.releases[bid] = {"title": release.title, "at": iso(now), "songs": []}
        waiting -= 1
        if n % 25 == 0:
            pool.save()
            log.info("%d of %d", n, len(todo))
    pool.save()
    songs = sum(len(e["songs"]) for e in pool.releases.values())
    print(f"既存の曲: {len(pool.releases)} リリース・{songs} 曲を控えました（残り {waiting} リリース）")
    return EXIT_UNHEALTHY if in_a_row >= 3 else EXIT_OK


def cmd_test_webhook(args: argparse.Namespace) -> int:
    """Post a test message to DISCORD_WEBHOOK_URL and, when set, DISCORD_ALERT_WEBHOOK_URL."""
    config_dir, _ = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    try:
        webhook = _webhook(settings, os.environ.get("DISCORD_WEBHOOK_URL", "").strip())
    except ValueError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    if webhook is None:
        log.error("DISCORD_WEBHOOK_URL is not set")
        return EXIT_CONFIG
    exit_code = EXIT_OK
    try:
        webhook.send(content="✅ IM@S 新譜ウォッチ: Webhook の接続テストに成功しました。")
        log.info("test message sent to DISCORD_WEBHOOK_URL")
    except WebhookError as exc:
        log.error("DISCORD_WEBHOOK_URL: %s", exc)
        exit_code = _send_exit(exc)
    alert = _alert_channel()
    if alert.misconfigured:
        return EXIT_CONFIG
    if alert.url:
        try:
            _alert_hook(settings, alert).send(content="✅ IM@S 新譜ウォッチ: 管理者向け Webhook の接続テストに成功しました。")
            log.info("test message sent to %s", ALERT_ENV)
        except WebhookError as exc:
            log.error("%s: %s", ALERT_ENV, exc)
            exit_code = exit_code or _send_exit(exc)
    return exit_code


def cmd_status(args: argparse.Namespace) -> int:
    config_dir, state_dir = _paths(args)
    settings = load_settings(config_dir / "settings.toml")
    artists = load_artists(config_dir / "artists.json")
    seen = SeenState.load(state_dir / "seen.json")
    schedule = ScheduleState.load(state_dir / "schedule.json")
    watch = merge_watchlist(artists, seen)
    statuses: dict[str, int] = {}
    for entry in seen.releases.values():
        statuses[entry.get("s", "?")] = statuses.get(entry.get("s", "?"), 0) + 1
    print(f"state file      : {'present' if seen.exists else 'missing (next run seeds)'}")
    print(f"channels        : {len(watch)} ({sum(1 for a in watch.values() if a.poll)} polled, {len(seen.auto_artists)} auto-discovered)")
    names = len(idol_searches(list(watch.values()), settings))
    print(f"search queries  : {len(settings.search_queries)} + {names} idol names")
    print(f"baselined       : {len(seen.baselined)} sources ({len(seen.missing_tabs)} tabs do not exist)")
    print(f"seeding         : {'yes (unfinished)' if seen.seeding else 'no'}")
    if seen.silent_first:
        print(f"unread at seed  : {len(seen.silent_first)} sources (only releases uploaded after "
              f"{seen.seed_at or seen.created_at or 'the seed'} will be announced from them)")
    if seen.start_pending:
        print("start message   : not posted yet (the next run with DISCORD_WEBHOOK_URL posts it)")
    print(f"known releases  : {len(seen.releases)} {statuses}")
    print(f"pending         : {len(seen.pending)}")
    print(f"schedule entries: {len(schedule.sources)}")
    recent = sorted(
        ((e.get("d", ""), bid, e.get("t", "")) for bid, e in seen.releases.items() if e.get("s") == "notified"),
        reverse=True,
    )[:10]
    for d, bid, t in recent:
        print(defuse(f"  {d} {bid} {one_line(t)}"))
    return EXIT_OK


# --------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m imas_ytm", description="IM@S YouTube Music → Discord 新譜通知")
    parser.add_argument("--config-dir", help="config directory (default: ./config)")
    parser.add_argument("--state-dir", help="state directory (default: ./state)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{run,check,preview,test-webhook,status,pool-existing}")

    run = sub.add_parser("run", help="poll YouTube Music and notify new releases")
    run.add_argument("--dry-run", action="store_true", help="print notifications instead of sending; do not save state")
    run.add_argument("--seed", action="store_true", help="baseline every source without notifying")
    run.add_argument("--all", action="store_true", help="poll every source regardless of schedule")
    run.add_argument("--max-calls", type=int, help="override max_calls_per_run")
    run.set_defaults(func=cmd_run)

    check = sub.add_parser("check", help="check that YouTube Music can be read from here (posts and saves nothing)")
    check.set_defaults(func=cmd_check)

    prev = sub.add_parser("preview", help="show the Discord embed for one release (browseId MPREb_...)")
    prev.add_argument("browse_id")
    prev.add_argument("--send", action="store_true", help="also post it to DISCORD_WEBHOOK_URL")
    prev.set_defaults(func=cmd_preview)

    test = sub.add_parser("test-webhook", help="post a test message to DISCORD_WEBHOOK_URL")
    test.set_defaults(func=cmd_test_webhook)

    existing = sub.add_parser("pool-existing", help="note the songs of all known releases for the playlist")
    existing.add_argument("--limit", type=int, help="read at most this many releases")
    existing.set_defaults(func=cmd_pool_existing)

    status = sub.add_parser("status", help="summarise the saved state")
    status.set_defaults(func=cmd_status)
    return parser


_one_line = one_line


class SafeFormatter(logging.Formatter):
    """Every log line, whatever library wrote it (urllib3 logs request URLs) and tracebacks
    included: webhook tokens are hidden, and text from YouTube (a title) cannot become a workflow
    command GitHub Actions would run (``::add-mask::``, ``##[stop-commands]``)."""

    def format(self, record: logging.LogRecord) -> str:
        return defuse(redact(super().format(record)))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=[handler])
    # urllib3 logs request URLs at DEBUG level, webhook tokens included: never show them.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        return int(args.func(args))
    except WebhookError as exc:  # a send that no command handled: never show a traceback
        log.error("Discord: %s", exc)
        return _send_exit(exc)
    except FetchError as exc:
        log.error("YouTube Music: %s", exc)
        return EXIT_UNHEALTHY
