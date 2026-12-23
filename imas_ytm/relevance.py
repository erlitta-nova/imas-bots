"""Decide whether a release is an IM@S release, and which brand it belongs to."""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

from .config import Settings

# "(CV.長谷川明子)", "(CV: 大橋彩香)", "(CV:安齋由香里)", "（CV．…）"
CV_RE = re.compile(r"[\(（]\s*CV\s*[.:：．]", re.IGNORECASE)

# Credit strings that mean "compilation without a linked artist channel".
VARIOUS_ARTISTS_RE = re.compile(r"^(V\.?\s?A\.?|Various Artists|ヴァリアス・アーティスト)$", re.IGNORECASE)

# Title keyword -> brand. Checked in order; first match wins.
_BRAND_TITLE_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("SHINY", re.compile(r"SHINY COLORS|シャイニーカラーズ|シャニマス|シャニソン", re.I)),
    ("GAKUEN", re.compile(r"初星学園|学園アイドルマスター|学マス", re.I)),
    ("CINDERELLA", re.compile(r"CINDERELLA|シンデレラ|STARLIGHT MASTER|U149", re.I)),
    ("MILLION", re.compile(r"MILLION|ミリオン|THE[@＠]TER|ミリシタ", re.I)),
    ("SideM", re.compile(r"SideM|315 ?(ALL)?STARS", re.I)),
    ("VALIV", re.compile(r"vα-liv|ヴイアライヴ", re.I)),
    ("SERIES", re.compile(r"STARLIT SEASON|スターリットシーズン", re.I)),
]


def title_is_imas(settings: Settings, title: str) -> bool:
    return any(p.search(title) for p in settings.title_patterns)


def title_is_denied(settings: Settings, title: str) -> bool:
    return any(p.search(title) for p in settings.title_deny_patterns)


def brand_from_title(title: str) -> str | None:
    for brand, pattern in _BRAND_TITLE_RULES:
        if pattern.search(title):
            return brand
    return None


def artist_ids(artists: Iterable[dict]) -> list[str]:
    return [a["id"] for a in artists if a.get("id")]


def looks_like_various_artists(artists: list[dict]) -> bool:
    """True if the credit has no linked channel at all (V.A. compilation or plain text credit)."""
    if not artists:
        return True
    return all(not a.get("id") for a in artists) or any(
        VARIOUS_ARTISTS_RE.match(str(a.get("name", "")).strip()) for a in artists
    )


def search_result_is_imas(
    settings: Settings, title: str, artists: list[dict], known_ids: set[str] | frozenset[str]
) -> bool:
    """A search hit is accepted only if it is titled like IM@S *and* credited plausibly.

    Unknown linked artists with IM@S-like titles are typically cover/BGM channels,
    so they are rejected unless the credit looks like an idol ("(CV...)").
    """
    if title_is_denied(settings, title) or not title_is_imas(settings, title):
        return False
    ids = artist_ids(artists)
    if any(i in settings.deny_artists for i in ids):
        return False
    if any(i in known_ids for i in ids):
        return True
    if looks_like_various_artists(artists):
        return True
    return any(CV_RE.search(str(a.get("name", ""))) for a in artists)


def _bare_name(name: str) -> str:
    """An artist name without its "(CV...)" or member list, width, case, spaces and punctuation."""
    name = unicodedata.normalize("NFKC", name)
    return re.sub(r"[\W_]+", "", name.split("(")[0]).casefold()


def foreign_credit(
    settings: Settings, title: str, artists: list[dict], source_id: str, source_name: str,
    trusted_ids: set[str] | frozenset[str],
) -> str | None:
    """The name a release credits its channel under when it is another artist's: YouTube Music merges
    artists of similar names into one channel ("ROCO" into ロコ, "Eternal Harmony" into エターナルハーモニー).
    So ``source_name`` (config/artists.json) must be the channel's name on YouTube Music: it was for all
    318 polled channels on 2026-12-23, but for one that is flagged ``strict``. Of the 291 releases of
    2025-2026 on them, 30 foreign ones, and no other, are told by this."""
    own = [str(a.get("name")) for a in artists if a.get("id") == source_id and a.get("name")]
    if not own or any(_bare_name(n) == _bare_name(source_name) or not _bare_name(n) for n in own):
        return None
    if title_is_imas(settings, title) or any(i != source_id and i in trusted_ids for i in artist_ids(artists)):
        return None
    return own[0]


def strict_release_is_imas(
    settings: Settings, title: str, artists: list[dict], source_id: str, trusted_ids: set[str] | frozenset[str]
) -> bool:
    """For channels flagged ``strict`` (merged/mixed channels, auto-discovered ones)."""
    if title_is_denied(settings, title):
        return False
    ids = artist_ids(artists)
    if any(i in settings.deny_artists for i in ids):
        return False
    if title_is_imas(settings, title):
        return True
    return any(i != source_id and i in trusted_ids for i in ids)
