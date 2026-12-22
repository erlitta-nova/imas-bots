"""Deliver detected releases to Discord, keeping undelivered ones in a pending queue."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import Settings
from .embeds import bare_text, batch_embeds, build_embed, minimal_embed, plain_text
from .models import Release
from .safeout import defuse
from .state import STATUS_NOTIFIED, STATUS_UNDELIVERABLE, SeenState, iso, parse_iso
from .webhook import DiscordWebhook, PayloadError, WebhookError

log = logging.getLogger(__name__)

PENDING_MAX_AGE = timedelta(days=14)
PENDING_MAX_ITEMS = 200
# A lone release Discord refuses in every form while nothing else is sent: after this long, a message
# with nothing from YouTube in it tells whether the channel takes anything at all.
LONE_REFUSAL_PROBE_AFTER = timedelta(hours=24)
# (with a YouTube Music link: a channel rule against such links refuses it too, so the release is kept)
LONE_REFUSAL_PROBE = "🎵 新譜の通知を 1 件、Discord が受け付けませんでした（詳細は管理者向けのお知らせ） <https://music.youtube.com/>"


@dataclass
class DeliveryResult:
    sent: list[str] = field(default_factory=list)
    queued: list[str] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    error: str | None = None
    notices: list[str] = field(default_factory=list)  # releases Discord would not accept at all
    mention_refused: bool = False  # Discord refused DISCORD_MENTION (for its content) and took the message without


class _Ambiguous(Exception):
    """Discord rejected a message without saying why (or refused every form of a release), and
    nothing was delivered yet in this run."""

    def __init__(self, *, every_form: bool = False) -> None:
        super().__init__()
        self.every_form = every_form


def _may_be_about_mention(exc: PayloadError) -> bool:
    """A refusal that may be about the mention: automatic moderation, an error in the content, or no
    reason given. Not one that blames only the embeds (or the webhook request)."""
    verdict = exc.message_specific
    if verdict is None:
        return True
    if not verdict or exc.status == 413:
        return False
    body = exc.body if isinstance(exc.body, dict) else {}
    errors = body.get("errors")
    if isinstance(errors, dict) and errors:
        return "content" in errors
    if "code" not in body and "message" not in body and body:
        return "content" in body  # legacy shape
    return True


def collect_outbox(
    seen: SeenState, new_releases: list[Release], now: datetime, notices: list[str] | None = None
) -> tuple[list[Release], list[str]]:
    """Pending releases from earlier runs first (oldest first), then this run's. Releases that
    could not be delivered for PENDING_MAX_AGE are given up and reported in ``notices``."""
    outbox: list[Release] = []
    dropped: list[str] = []
    expired: list[str] = []
    seen_ids: set[str] = set()
    for entry in seen.pending:
        try:
            release = Release.from_json(entry["release"])
        except (KeyError, TypeError) as exc:
            log.warning("dropping malformed pending entry: %s", exc)
            continue
        queued_at = parse_iso(entry.get("queued_at")) or now
        if now - queued_at > PENDING_MAX_AGE:
            log.error("giving up on %s (%s): undelivered for %s", release.browse_id, release.title, PENDING_MAX_AGE)
            seen.mark(release.browse_id, title=release.title, status=STATUS_UNDELIVERABLE, via=release.source, when=now)
            dropped.append(release.browse_id)
            expired.append(release.title or release.browse_id)
            continue
        if release.browse_id not in seen_ids:
            outbox.append(release)
            seen_ids.add(release.browse_id)
    if expired and notices is not None:
        # One notice per run: a batch queued together expires together.
        notices.append(
            f"{len(expired)} 件の通知を {PENDING_MAX_AGE.days} 日間 Discord に送れなかったため、諦めました: "
            + "、".join(f"「{t}」" for t in expired[:10]) + (f" ほか {len(expired) - 10} 件" if len(expired) > 10 else "")
        )
    for release in new_releases:
        if release.browse_id not in seen_ids:
            outbox.append(release)
            seen_ids.add(release.browse_id)
    return outbox, dropped


def deliver(
    releases: list[Release],
    seen: SeenState,
    settings: Settings,
    webhook: DiscordWebhook | None,
    now: datetime,
    *,
    mention: str = "",
    dry_run: bool = False,
    dropped: list[str] | None = None,
    hold: bool = False,
    delivered: bool = False,
) -> DeliveryResult:
    """Send releases; update ``seen`` (notified) and ``seen.pending`` (everything not sent).
    ``hold``: send nothing now, only queue them (e.g. the start message has to go first).
    ``delivered``: Discord accepted a message in this run already (the start message)."""
    if webhook is None and not dry_run:
        raise ValueError("a webhook is required unless dry_run is set")
    result = DeliveryResult(dropped=list(dropped or []))
    previous_queue = {e.get("release", {}).get("browse_id"): e for e in seen.pending}

    if hold and not dry_run:
        to_send, overflow = [], list(releases)
    else:
        to_send = releases[: settings.max_notifications_per_run]
        overflow = releases[settings.max_notifications_per_run :]
        if overflow:
            log.warning("%d releases exceed max_notifications_per_run; they stay queued", len(overflow))

    large_image = len(to_send) <= 3
    pairs = [(r, build_embed(r, settings, large_image=large_image)) for r in to_send]
    unsent: list[Release] = list(overflow)

    state = {"delivered": delivered, "mentioned": False, "drop_mention": True}
    refused_at: dict[str, str] = {}  # releases refused in every form while nothing got through: since when
    lone = len(releases) == 1

    def next_content() -> str | None:
        # Ping once per run, not once per message (a split batch would ping for every release).
        return mention if mention and not state["mentioned"] else None

    def mark_sent(sent: list[Release]) -> None:
        for r in sent:
            seen.mark(r.browse_id, title=r.title, status=STATUS_NOTIFIED, via=r.source, when=now)
            result.sent.append(r.browse_id)
            log.info("notified: %s (%s)", r.title, r.browse_id)

    def send(embeds: list[dict] | None, text: str | None = None) -> None:
        assert webhook is not None
        ping = next_content()
        content = "\n".join(x for x in (ping, text) if x) or None
        try:
            webhook.send(content=content, embeds=embeds, allow_mentions=bool(ping))
        except PayloadError as exc:
            if not ping or not state["drop_mention"] or not _may_be_about_mention(exc):
                raise
            sent = False
            if exc.message_specific is None:
                # No reason given (perhaps a passing one): once more as it was, before the mention goes.
                try:
                    webhook.send(content=content, embeds=embeds, allow_mentions=True)
                    sent = True
                except PayloadError:
                    pass
            if not sent:
                # The mention itself may be what is refused (AutoMod): sent again without it.
                try:
                    webhook.send(content=text or None, embeds=embeds, allow_mentions=False)
                except PayloadError:
                    # Refused without it too: not (only) about the mention. No more no-mention retries in
                    # this run, so no more mentions either: a ping without its fallback would be refused
                    # with every later message if Discord does refuse it (AutoMod on "@").
                    state["drop_mention"] = False
                    state["mentioned"] = True
                    raise exc from None
                log.warning("Discord refused a message with the mention (%s) but took it without; "
                            "no more mentions in this run", exc)
                result.mention_refused = result.mention_refused or bool(exc.message_specific)
        state["delivered"] = True
        if ping:
            state["mentioned"] = True

    def classify(exc: PayloadError, *, defer: bool) -> None:
        """Raise unless the rejection may be about this message (then the caller tries other forms)."""
        verdict = exc.message_specific
        if verdict is False:
            # Forum channel without thread_name, bad username/avatar, ...: no message can pass.
            raise WebhookError(f"Discord rejected the webhook request itself: {exc}") from exc
        if verdict is None and not state["delivered"]:
            if defer:
                raise _Ambiguous() from exc
            raise WebhookError(f"Discord rejected every message without saying why: {exc}") from exc

    def post_single(pair: tuple[Release, dict], *, defer: bool) -> None:
        release, embed = pair
        last: PayloadError | None = None
        attempts = ((([embed], None), "full"), (([minimal_embed(release, settings)], None), "minimal"),
                    ((None, plain_text(release)), "plain text"), ((None, bare_text(release)), "link only"))
        for (embeds, text), form in attempts:
            try:
                send(embeds, text)
            except PayloadError as exc:
                classify(exc, defer=defer)
                last = exc
                continue
            if form != "full":
                log.warning("sent %s as %s after Discord rejected the full embed: %s", release.browse_id, form, last)
            mark_sent([release])
            return
        if not state["delivered"]:
            # Refused for its content in every form, even as a bare link, while nothing got through in
            # this run: perhaps nothing can (a channel rule). Kept pending; the run fails.
            since = refused_at.setdefault(
                release.browse_id, str(previous_queue.get(release.browse_id, {}).get("rx") or iso(now)))
            if lone and now - (parse_iso(since) or now) >= LONE_REFUSAL_PROBE_AFTER and not defer:
                probe_channel()  # raises unless the channel takes a message without it
            elif defer:
                raise _Ambiguous(every_form=True) from last
            else:
                raise WebhookError(f"Discord refused every form of every notification so far: {last}") from last
        give_up(release, last)

    def probe_channel() -> None:
        """Whether the channel takes anything at all: a message with nothing from YouTube in it (no
        mention either). Raises WebhookError when it is refused too."""
        assert webhook is not None
        try:
            webhook.send(content=LONE_REFUSAL_PROBE)
        except PayloadError as exc:
            raise WebhookError(f"Discord refused every notification, and a message without any: {exc}") from exc
        state["delivered"] = True

    def give_up(release: Release, last: PayloadError | None) -> None:
        # No title, and no link either when it holds the browseId: Discord may refuse the notice for
        # the same reason (the log has both).
        if release.audio_playlist_id:
            message = f"Discord が {release.browse_id} の通知をどの形式でも受け付けないため破棄しました: {last}"
        else:
            message = f"Discord が受け付けない通知を 1 件破棄しました（ID は Actions のログを参照）: {last}"
        log.error("%s [%s %s]", message, release.browse_id, release.url)
        result.notices.append(message[:300])
        seen.mark(release.browse_id, title=release.title, status=STATUS_UNDELIVERABLE, via=release.source, when=now)
        result.dropped.append(release.browse_id)

    def post(batch: list[tuple[Release, dict]]) -> None:
        """Send one message. If Discord rejects one release's embed, isolate that release so it
        cannot block every later notification. Webhook-wide problems raise WebhookError."""
        if len(batch) == 1:
            post_single(batch[0], defer=False)
            return
        try:
            send([e for _, e in batch])
        except PayloadError as exc:
            if exc.message_specific is False:
                raise WebhookError(f"Discord rejected the webhook request itself: {exc}") from exc
            # About one of the embeds, or unexplained: find out release by release.
            log.warning("Discord rejected a message (%s); sending its releases one by one", exc)
        else:
            mark_sent([r for r, _ in batch])
            return
        unclear: list[tuple[tuple[Release, dict], bool]] = []
        in_a_row = 0
        for one in batch:
            try:
                post_single(one, defer=True)
                in_a_row = 0
            except _Ambiguous as amb:
                unclear.append((one, amb.every_form))
                in_a_row += 1
                if in_a_row >= 2 and not state["delivered"]:
                    # Two refused in a row and nothing got through: perhaps nothing can. The rest waits
                    # (kept pending, the run fails) rather than costing four refused requests each.
                    raise WebhookError("Discord refused two notifications in a row (every form) while nothing got "
                                       "through; the rest waits for the next run")
        for one, every_form in unclear:  # judged now that we know whether anything gets through at all
            if every_form and state["delivered"]:
                give_up(one[0], None)  # (refused in every form already)
            else:
                post_single(one, defer=False)

    for batch in batch_embeds(pairs):
        batch_releases = [r for r, _ in batch]
        if dry_run or webhook is None:  # webhook is None only in dry-run (checked above)
            embeds = [e for _, e in batch]
            content = next_content()
            state["mentioned"] = state["mentioned"] or bool(content)
            print(defuse(json.dumps({"content": content, "embeds": embeds}, ensure_ascii=False, indent=2)))
            result.sent.extend(r.browse_id for r in batch_releases)
            continue
        if result.error:
            unsent.extend(batch_releases)
            continue
        try:
            post(batch)
        except _Ambiguous as exc:  # cannot escape post(), but never let it pass silently
            raise RuntimeError("unhandled ambiguous Discord rejection") from exc
        except WebhookError as exc:
            log.error("Discord delivery failed: %s", exc)
            result.error = str(exc)
            done = set(result.sent) | set(result.dropped)
            unsent.extend(r for r in batch_releases if r.browse_id not in done)

    if dry_run:
        return result

    def refused_since(r: Release) -> str | None:
        # (kept while it stays pending, whatever later runs show: written once, and the 24-hour clock of a
        # lone release is not restarted by a run that could not try it)
        return refused_at.get(r.browse_id) or (previous_queue.get(r.browse_id) or {}).get("rx") or None

    new_queue = []
    # Releases refused in every form go behind the others, so they cannot hold them back run after run.
    for r in sorted(unsent, key=lambda r: bool(refused_since(r))):
        prev = previous_queue.get(r.browse_id) or {}
        # No attempt counter: it would change seen.json (and cause a commit) on every failed run.
        entry = {"release": r.to_json(), "queued_at": prev.get("queued_at") or iso(now)}
        rx = refused_since(r)
        if rx:
            entry["rx"] = str(rx)  # since when it is refused in every form
        new_queue.append(entry)
        result.queued.append(r.browse_id)
    if len(new_queue) > PENDING_MAX_ITEMS:
        overflow_entries = new_queue[:-PENDING_MAX_ITEMS]
        message = (f"未送信の通知が {PENDING_MAX_ITEMS} 件を超えたため、古い {len(overflow_entries)} 件を破棄しました: "
                   + "、".join(str(e["release"].get("title") or e["release"]["browse_id"]) for e in overflow_entries[:5])
                   + (" ほか" if len(overflow_entries) > 5 else ""))
        log.error(message)
        result.notices.append(message)
        for e in overflow_entries:
            r = e["release"]
            seen.mark(r["browse_id"], title=str(r.get("title") or ""), status=STATUS_UNDELIVERABLE,
                      via=str(r.get("source") or ""), when=now)
            result.dropped.append(r["browse_id"])
        new_queue = new_queue[-PENDING_MAX_ITEMS:]
    seen.pending = new_queue
    return result
