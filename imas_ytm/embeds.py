"""Build Discord embeds for releases and split them into valid messages."""

from __future__ import annotations

import re
from typing import Any, Iterable

from .config import Settings
from .models import Release
from .state import parse_iso

TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_NAME_MAX = 256
FIELD_VALUE_MAX = 1024
FOOTER_MAX = 2048
AUTHOR_MAX = 256
MESSAGE_TOTAL_MAX = 6000
# Lengths are measured in UTF-16 code units (an emoji counts 2), the strictest plausible way
# Discord counts; batching also keeps a margin below the 6000 total.
BATCH_TOTAL_BUDGET = 5800
EMBEDS_PER_MESSAGE = 10

_MD_SPECIAL = re.compile(r"([\\*_~`|>\[\]])")


def escape_md(text: str) -> str:
    """Escape Discord markdown so titles like `*(Asterisk)` or `_` render literally."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def u16len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` UTF-16 code units, marking the cut with an ellipsis."""
    if u16len(text) <= limit:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > limit - 1:
            break
        out.append(ch)
        used += width
    return "".join(out) + "…"


def _nonempty(text: str, fallback: str = "—") -> str:
    return text if text.strip() else fallback


def _track_lines(release: Release, show_artists: bool, limit: int) -> str:
    lines: list[str] = []
    total = len(release.tracks)
    used = 0
    for i, track in enumerate(release.tracks, start=1):
        line = f"`{i:>2}` {escape_md(track.title)}"
        if show_artists and track.artists:
            line += f" ／ {escape_md('、'.join(track.artists))}"
        if track.duration:
            line += f" ({track.duration})"
        remaining = total - i
        tail = f"\n…ほか{remaining}曲" if remaining else ""
        line = truncate(line, limit - 20)  # a single absurdly long title must not overflow alone
        # +1 for the newline that joins this line to the previous one
        if used + u16len(line) + 1 + u16len(tail) > limit:
            rest = total - len(lines)
            return "\n".join(lines + [f"…ほか{rest}曲"])
        lines.append(line)
        used += u16len(line) + 1
    return _nonempty("\n".join(lines))


def build_embed(release: Release, settings: Settings, *, large_image: bool = True) -> dict[str, Any]:
    style = settings.brand_style(release.brand)
    names = [str(a.get("name")) for a in release.artists if a.get("name")]
    artist_text = "、".join(names) if names else "V.A."
    first_linked = next((a.get("id") for a in release.artists if a.get("id")), None)

    facts: list[str] = []
    if release.kind:
        facts.append(f"**{escape_md(release.kind)}**")
    if release.year:
        facts.append(f"{release.year}年")
    if release.track_count:
        facts.append(f"{release.track_count}曲")

    fields: list[dict[str, Any]] = []
    if release.tracks:
        # On compilations the per-track credit differs from the album credit and is the interesting part.
        album_names = set(names)
        show_track_artists = any(set(t.artists) - album_names for t in release.tracks if t.artists)
        fields.append(
            {
                "name": "収録曲",
                "value": _track_lines(release, show_track_artists, FIELD_VALUE_MAX),
                "inline": False,
            }
        )
    fields.append({"name": "ブランド", "value": _nonempty(truncate(style.label, FIELD_VALUE_MAX)), "inline": True})
    published = parse_iso(release.published_at)
    # (no upload time was read: the reader should know that it was not checked)
    when = f"<t:{int(published.timestamp())}:f>" if published else "確認できず"
    fields.append({"name": "配信開始(推定)", "value": when, "inline": True})
    if release.caution:
        fields.append({"name": "⚠️ 注意", "value": truncate(release.caution, FIELD_VALUE_MAX), "inline": False})

    author: dict[str, Any] = {"name": _nonempty(truncate(artist_text, AUTHOR_MAX), "V.A.")}
    if first_linked:
        author["url"] = f"https://music.youtube.com/channel/{first_linked}"

    embed: dict[str, Any] = {
        "title": _nonempty(truncate(release.title, TITLE_MAX), release.browse_id),
        "url": release.url,
        "description": _nonempty(truncate(" ・ ".join(facts), DESCRIPTION_MAX)),
        "color": style.color,
        "author": author,
        "fields": fields,
        "footer": {"text": truncate(f"YouTube Music ・ 検知: {release.source_name}", FOOTER_MAX)},
    }
    if release.detected_at:
        embed["timestamp"] = release.detected_at
    if release.thumbnail:
        embed["image" if large_image else "thumbnail"] = {"url": release.thumbnail}
    return embed


def minimal_embed(release: Release, settings: Settings) -> dict[str, Any]:
    """Bare-bones fallback used when Discord rejects the full embed: nothing a config value or a
    long field could break (no color, no image, no fields)."""
    return {
        "title": _nonempty(truncate(release.title, 200), release.browse_id),
        "url": release.url,
    }


def plain_text(release: Release) -> str:
    """Notification without any embed."""
    return truncate(f"🎵 新譜: {release.title}\n{release.url}", 1800)


def bare_text(release: Release) -> str:
    """Last-resort notification: nothing taken from YouTube but the link (a title Discord's AutoMod
    refuses cannot keep the release from being announced)."""
    return f"🎵 新譜: {release.url}"


def embed_size(embed: dict[str, Any]) -> int:
    """Characters that count toward Discord's 6000-per-message limit (UTF-16 units)."""
    size = u16len(embed.get("title", "")) + u16len(embed.get("description", ""))
    size += u16len(embed.get("footer", {}).get("text", ""))
    size += u16len(embed.get("author", {}).get("name", ""))
    for f in embed.get("fields", []):
        size += u16len(f.get("name", "")) + u16len(f.get("value", ""))
    return size


def batch_embeds(items: Iterable[tuple[Any, dict[str, Any]]]) -> list[list[tuple[Any, dict[str, Any]]]]:
    """Group (key, embed) pairs into messages of <=10 embeds and <=6000 chars."""
    batches: list[list[tuple[Any, dict[str, Any]]]] = []
    current: list[tuple[Any, dict[str, Any]]] = []
    current_size = 0
    for key, embed in items:
        size = embed_size(embed)
        if current and (len(current) >= EMBEDS_PER_MESSAGE or current_size + size > BATCH_TOTAL_BUDGET):
            batches.append(current)
            current, current_size = [], 0
        current.append((key, embed))
        current_size += size
    if current:
        batches.append(current)
    return batches
