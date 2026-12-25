"""Configuration loading (config/settings.toml + config/artists.json)."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GROUP_KINDS = frozenset({"brand", "unit"})
VALID_KINDS = frozenset({"brand", "unit", "idol", "other"})
CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")


@dataclass(frozen=True)
class Artist:
    id: str
    name: str
    brand: str
    kind: str  # brand | unit | idol | other
    poll: bool = True
    strict: bool = False  # only accept releases that look like IM@S (title / co-credit)
    auto: bool = False  # added automatically by discovery

    @property
    def is_group(self) -> bool:
        return self.kind in GROUP_KINDS


@dataclass(frozen=True)
class BrandStyle:
    label: str
    color: int


@dataclass
class Settings:
    language: str = "ja"
    location: str = "JP"
    request_interval_sec: float = 0.7
    timeout_sec: float = 20.0

    max_calls_per_run: int = 160
    max_run_minutes: float = 20.0
    active_within_years: int = 1
    intervals: dict[str, int] = field(default_factory=dict)

    max_age_days: int = 45
    max_enrich_per_run: int = 60

    search_limit: int = 40
    search_queries: list[str] = field(default_factory=list)
    search_idol_names: bool = False  # search for every idol by name, too
    idols: dict[str, str] = field(default_factory=dict)  # {name: brand}, config/idols.json

    title_patterns: list[re.Pattern[str]] = field(default_factory=list)
    title_deny_patterns: list[re.Pattern[str]] = field(default_factory=list)
    deny_artists: frozenset[str] = frozenset()
    ignore_artists: frozenset[str] = frozenset()

    discovery_enabled: bool = True

    discord_username: str = "IM@S Release Watch"
    discord_avatar_url: str = ""
    max_notifications_per_run: int = 30

    playlist_pool: bool = False  # note the songs found for the playlist (imas_playlist)

    brands: dict[str, BrandStyle] = field(default_factory=dict)

    def interval_minutes(self, key: str) -> int:
        return int(self.intervals[key])

    def brand_style(self, brand: str) -> BrandStyle:
        return self.brands.get(brand) or self.brands.get("SERIES") or BrandStyle(label=brand, color=0xF34F6D)


DEFAULT_INTERVALS = {
    "active_group_singles": 30,
    "active_group_albums": 60,
    "dormant_group_singles": 240,
    "dormant_group_albums": 720,
    "active_solo_singles": 240,
    "active_solo_albums": 1440,
    "dormant_solo_singles": 720,
    "dormant_solo_albums": 2880,
    "search": 120,
    "search_idol": 720,
    "missing_tab": 10080,
}


def _compile(patterns: list[str]) -> list[re.Pattern[str]]:
    return [re.compile(p, re.IGNORECASE) for p in patterns]


def _parse_color(value: Any) -> int:
    if isinstance(value, int):
        color = value
    else:
        color = int(str(value).strip().lstrip("#"), 16)
    if not 0 <= color <= 0xFFFFFF:
        # Discord rejects such an embed, and the rejection would look specific to each release.
        raise ValueError(f"brand color {value!r} is not a 24-bit RGB value")
    return color


def _load_idols(path: Path) -> dict[str, str]:
    """The names of all idols, those without a channel of their own included (a missing file: none)."""
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {str(name): str(brand) for brand, names in raw["idols"].items() for name in names}


def load_settings(path: Path) -> Settings:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    yt = raw.get("ytmusic", {})
    sched = raw.get("schedule", {})
    detect = raw.get("detect", {})
    search = raw.get("search", {})
    rel = raw.get("relevance", {})
    disc = raw.get("discovery", {})
    discord = raw.get("discord", {})
    playlist = raw.get("playlist", {})

    intervals = dict(DEFAULT_INTERVALS)
    intervals.update({k: int(v) for k, v in sched.get("intervals", {}).items()})

    brands = {
        key: BrandStyle(label=str(val.get("label", key)), color=_parse_color(val.get("color", "#F34F6D")))
        for key, val in raw.get("brands", {}).items()
    }

    return Settings(
        language=yt.get("language", "ja"),
        location=yt.get("location", "JP"),
        request_interval_sec=float(yt.get("request_interval_sec", 0.7)),
        timeout_sec=float(yt.get("timeout_sec", 20)),
        max_calls_per_run=int(sched.get("max_calls_per_run", 160)),
        max_run_minutes=float(sched.get("max_run_minutes", 20)),
        active_within_years=int(sched.get("active_within_years", 1)),
        intervals=intervals,
        max_age_days=int(detect.get("max_age_days", 45)),
        max_enrich_per_run=int(detect.get("max_enrich_per_run", 60)),
        search_limit=int(search.get("limit", 40)),
        search_queries=[str(q) for q in search.get("queries", [])],
        search_idol_names=bool(search.get("idol_names", False)),
        idols=_load_idols(path.with_name("idols.json")),
        title_patterns=_compile(rel.get("title_patterns", [r"IDOLM[@＠]STER", "アイドルマスター"])),
        title_deny_patterns=_compile(rel.get("title_deny_patterns", [])),
        deny_artists=frozenset(rel.get("deny_artists", [])),
        ignore_artists=frozenset(rel.get("ignore_artists", [])),
        discovery_enabled=bool(disc.get("enabled", True)),
        discord_username=str(discord.get("username", "IM@S Release Watch")),
        discord_avatar_url=str(discord.get("avatar_url", "")),
        max_notifications_per_run=int(discord.get("max_notifications_per_run", 30)),
        playlist_pool=bool(playlist.get("pool", False)),
        brands=brands,
    )


def load_artists(path: Path) -> list[Artist]:
    with path.open(encoding="utf-8") as fh:
        raw = json.load(fh)
    artists: list[Artist] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw.get("artists", [])):
        cid = str(entry.get("id", ""))
        if not CHANNEL_ID_RE.match(cid):
            raise ValueError(f"artists.json entry #{i}: invalid channel id {cid!r}")
        if cid in seen:
            raise ValueError(f"artists.json entry #{i}: duplicate channel id {cid}")
        kind = str(entry.get("kind", "idol"))
        if kind not in VALID_KINDS:
            raise ValueError(f"artists.json entry #{i}: invalid kind {kind!r}")
        seen.add(cid)
        artists.append(
            Artist(
                id=cid,
                name=str(entry.get("name", cid)),
                brand=str(entry.get("brand", "SERIES")),
                kind=kind,
                poll=bool(entry.get("poll", True)),
                strict=bool(entry.get("strict", False)),
            )
        )
    return artists
