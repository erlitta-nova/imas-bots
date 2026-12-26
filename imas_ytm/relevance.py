"""Decide whether a release is an IM@S release, and which brand it belongs to."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Iterable

from .config import Artist, Settings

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


_JA = "一-龥々〆ぁ-んァ-ヶー"
_KANJI_RE = re.compile("[一-龥々]")
_SEPARATORS = r"[\s・=]*"
_FEAT_RE = re.compile(r"(?<![A-Za-z])(?:feat|ft|featuring|with|starring)(?![A-Za-z])", re.IGNORECASE)
_CROSS_RE = re.compile("[×✕]")
# Covers, and songs sung by a machine (not "Discovery", "リカバー", "カバーガール" or someone named Ai,
# but "ピアノカバー" and "カバーソング").
_COVER_RE = re.compile(
    r"(?<![A-Za-z])(?i:cover(?!age|[a-z]*girl))|(?<!リ)(?<!ディス)(?:カバー|カヴァー)(?!ガール)|(?<![A-Za-z])AI(?![A-Za-z])|(?:弾い|叩い|歌っ)てみた")
_ROMAN_RE = re.compile(r"[A-Z][a-z]+ [A-Z][a-z]+")
# Ways to write the same name (黒埼ちとせ / 黒崎ちとせ, 城ヶ崎 / 城ケ崎, 櫻木 / 桜木).
_VARIANTS = str.maketrans("ヶ櫻埼﨑髙澤來惠濵濱廣", "ケ桜崎崎高沢来恵浜浜広")


def _plain(text: object) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).translate(_VARIANTS)


def _own_name(name: str) -> str:
    """The name of an idol without "(CV...)"."""
    return " ".join(unicodedata.normalize("NFKC", name).split("(")[0].split())


def plain_name(name: str) -> str:
    """A name without spaces and separators, its variants alike."""
    return re.sub(_SEPARATORS, "", _plain(name))


def is_full_name(name: str) -> bool:
    """Not a single name (ロコ, ジュリア, ライラ...): many others have those."""
    bare = re.sub(_SEPARATORS, "", name)
    if _KANJI_RE.search(bare):
        return len(bare) >= 3
    return len(bare) >= 8 and bare != name and not bare.isascii()  # (エミリー スチュアート)


def idol_brands(settings: Settings, artists: Iterable[Artist]) -> dict[str, str]:
    """{full name: brand} of every idol: config/idols.json and the watched ones (but not those the bot
    added itself: a singer of another franchise may have been one)."""
    names: dict[str, str] = {}
    known: set[str] = set()
    watched = ((_own_name(a.name), a.brand) for a in artists if a.kind == "idol" and not a.auto)
    for name, brand in [*settings.idols.items(), *watched]:
        bare = plain_name(name)
        if is_full_name(name) and bare not in known:
            known.add(bare)
            names[name] = brand
    return names


class IdolNames:
    """Finds idols in the credits and titles of releases whose artists are not watched: collaborations with
    other artists, and songs whose idols YouTube Music did not link to their channels ("SYMPHONY" of
    October 2026 by 天海春香, 島村卯月 and 春日未来)."""

    def __init__(self, settings: Settings, artists: Iterable[Artist]) -> None:
        artists = [a for a in artists if not a.auto]
        self.brands = {plain_name(n): b for n, b in idol_brands(settings, artists).items()}
        names = sorted(self.brands, key=len, reverse=True)
        spelled = "|".join(_SEPARATORS.join(map(re.escape, n)) for n in names)
        # (not inside a longer name: 関裕美子 is someone else; と joins two names)
        self._re = re.compile(f"(?:(?<![{_JA}])|(?<=と))(?:{spelled})(?:(?![{_JA}])|(?=と))") if names else None
        self._watched = {a.id: a for a in artists}
        # A single name counts with its voice actor: "ロコ (CV.中村温姫)".
        self._singles = {self._squash(a.name): a for a in artists
                         if a.kind == "idol" and CV_RE.search(a.name) and not is_full_name(_own_name(a.name))}

    @staticmethod
    def _squash(text: str) -> str:
        return re.sub(r"[\W_]+", "", _plain(text)).casefold()

    def _find(self, text: str) -> list[str]:
        return [re.sub(_SEPARATORS, "", m) for m in self._re.findall(text)] if self._re else []

    def credited_as_itself(self, artist: dict) -> bool:
        """The credit links a watched channel under its own name, not that of another artist merged into it
        (siqlo into 秦谷美鈴). Idols credited without "(CV...)" may have their name in Roman letters."""
        watched = self._watched.get(str(artist.get("id")))
        name = str(artist.get("name") or "")
        return watched is not None and (
            _bare_name(name) == _bare_name(watched.name) or (watched.kind == "idol" and bool(_ROMAN_RE.fullmatch(name))))

    def of(self, settings: Settings, title: str, artists: list[dict]) -> list[str]:
        """The idols that take part in a release, if its credits or its title show that they do."""
        texts = [_plain(title), *(_plain(a.get("name")) for a in artists)]
        if title_is_denied(settings, title) or any(i in settings.deny_artists for i in artist_ids(artists)):
            return []
        cover = _COVER_RE.search(texts[0])
        credited: list[str] = []
        sure = False
        for artist, name in zip(artists, texts[1:]):
            found = self._find(name)
            squashed = self._squash(name)
            found += [_own_name(a.name) for whole, a in self._singles.items() if whole in squashed]
            own = self._watched.get(str(artist.get("id")))
            if not found and own is not None and own.kind == "idol" and self.credited_as_itself(artist):
                found = [_own_name(own.name)]
            if not CV_RE.search(name) and (cover or _COVER_RE.search(name)):
                continue
            credited += found
            # A namesake sings under a channel of their own; an idol credited alone has "(CV...)", no link,
            # or the link to the watched channel.
            sure = sure or bool(found and (CV_RE.search(name) or not artist.get("id") or self.credited_as_itself(artist)))
        if credited and (sure or len(set(credited)) >= 2):
            return credited
        if cover:
            return []
        mark = _FEAT_RE.search(texts[0])
        featured = self._find(texts[0][mark.end():]) if mark else []
        return featured or (self._find(texts[0]) if _CROSS_RE.search(texts[0]) else [])

    def names(self, text: str) -> bool:
        """An idol's full name is in it."""
        return bool(self._find(_plain(text)))

    def brand(self, names: list[str]) -> str | None:
        """The brand most of the idols are of; songs across brands are SERIES."""
        by_name = {_own_name(a.name): a.brand for a in self._watched.values()}
        counts = Counter(self.brands.get(n) or by_name.get(n, "SERIES") for n in names).most_common(2)
        if not counts:
            return None
        return "SERIES" if len(counts) == 2 and counts[0][1] == counts[1][1] else counts[0][0]


def search_result_is_imas(
    settings: Settings, title: str, artists: list[dict], known_ids: set[str] | frozenset[str],
    idols: IdolNames | None = None,
) -> bool:
    """A search hit is accepted only if it is titled like IM@S *and* credited plausibly, or if idols
    take part in it by name (``IdolNames``).

    Unknown linked artists with IM@S-like titles are typically cover/BGM channels,
    so they are rejected unless the credit looks like an idol ("(CV...)").
    """
    if idols is not None and idols.of(settings, title, artists):
        return True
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
    trusted_ids: set[str] | frozenset[str], idols: IdolNames | None = None,
) -> str | None:
    """The name a release credits its channel under when it is another artist's: YouTube Music merges
    artists of similar names into one channel ("ROCO" into ロコ, "Eternal Harmony" into エターナルハーモニー).
    So ``source_name`` (config/artists.json) must be the channel's name on YouTube Music: it was for all
    318 polled channels on 2026-12-23, but for one that is flagged ``strict``. Of the 291 releases of
    2025-2026 on them, 30 foreign ones, and no other, are told by this.

    It may also list releases that are credited to a channel of the namesake's own ("Olympus (Greek
    Meditation)" by Eternal Harmony on エターナルハーモニー): of all releases known on 2026-12-26, the two of
    that artist, and no other, are credited only to channels that are not watched and name no idol."""
    own = [str(a.get("name")) for a in artists if a.get("id") == source_id and a.get("name")]
    if not own and artists and all(a.get("id") for a in artists):
        if (title_is_imas(settings, title) or any(i in trusted_ids for i in artist_ids(artists))
                or (idols is not None and idols.of(settings, title, artists))):
            return None
        return str(artists[0].get("name") or "?")
    if not own or any(_bare_name(n) == _bare_name(source_name) or not _bare_name(n) for n in own):
        return None
    if title_is_imas(settings, title) or any(i != source_id and i in trusted_ids for i in artist_ids(artists)):
        return None
    return own[0]


def strict_release_is_imas(
    settings: Settings, title: str, artists: list[dict], source_id: str, trusted_ids: set[str] | frozenset[str],
    idols: IdolNames | None = None,
) -> bool:
    """For channels flagged ``strict`` (merged/mixed channels, auto-discovered ones, labels)."""
    if idols is not None and idols.of(settings, title, artists):
        return True
    if title_is_denied(settings, title):
        return False
    ids = artist_ids(artists)
    if any(i in settings.deny_artists for i in ids):
        return False
    if title_is_imas(settings, title):
        return True
    return any(
        a.get("id") != source_id and a.get("id") in trusted_ids and (idols is None or idols.credited_as_itself(a))
        for a in artists
    )
