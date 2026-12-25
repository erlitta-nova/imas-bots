"""Command line entry point: ``python -m imas_playlist <command>``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import tomllib
from collections import Counter
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from imas_ytm.relevance import VARIOUS_ARTISTS_RE
from imas_ytm.state import iso, parse_iso, utcnow
from imas_ytm.webhook import DiscordWebhook, WebhookError, redact

from .api import SLOW_DOWN, UNITS_ADD, UNITS_READ, ApiError, LoginNeeded, YouTubeApi
from .login import credentials_path, load_credentials, login
from .store import ADDED, FOUND, GIVEN_UP, WAIT, Store, next_reset

log = logging.getLogger("imas_playlist")

ROOT = Path(__file__).resolve().parent.parent
NAME = "IM@S 再生リスト"
ALBUM_SEARCH_FROM = 3  # waiting songs of a release from which its title is searched for first
ADD_PAUSE_SEC = 1.5  # (changes to a playlist in quick succession are refused with 409)
TELL_AGAIN = timedelta(hours=24)
SHOWN = 10  # songs named in one message
EXIT_OK, EXIT_CONFIG, EXIT_FAILED = 0, 2, 3
# The playlist or the account is the problem, not the song.
FATAL = {
    "playlistNotFound": "再生リストが見つかりません（削除された可能性があります）",
    "playlistContainsMaximumNumberOfVideos": "再生リストが上限の曲数に達しました。新しい再生リストを作り、`playlist.sh use <その URL>` で切り替えてください（続きの曲から入ります）",
    "accessNotConfigured": "Google Cloud のプロジェクトで YouTube Data API v3 が有効になっていません",
    "youtubeSignupRequired": "このアカウントには YouTube のチャンネルがありません",
}


@dataclass
class Config:
    title: str = "アイドルマスター 全曲"
    privacy: str = "private"
    max_searches_per_day: int = 95
    max_units_per_day: int = 9500
    old_searches_per_day: int = 75
    max_searches_per_run: int = 8
    max_adds_per_run: int = 25


def load_config(path: Path) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8")).get("playlist", {})
    config = Config(**{f.name: raw[f.name] for f in fields(Config) if f.name in raw})
    if config.privacy not in ("private", "unlisted", "public"):
        raise ValueError(f"[playlist] privacy は private / unlisted / public のどれかです: {config.privacy!r}")
    return config


# -------------------------------------------------------------------- run
_OPERATORS_RE = re.compile(r'[-"|＂－]+')  # they exclude or combine words


def _words(*parts: str) -> str:
    return " ".join(_OPERATORS_RE.sub(" ", " ".join(parts)).split())


def _singer(song: dict[str, Any]) -> str:
    """The first singer, without the voice actor."""
    return re.split(r"[(（]", song["a"][0])[0].strip() if song["a"] else ""


def _query(song: dict[str, Any]) -> str:
    """The title with something else, each time another: the search answers nothing at all when it finds a
    word nowhere, and one song is found by its singer, another one only by the series (2026-12-25)."""
    singer = _singer(song)
    release = song["r"] if song["r"] != song["t"] else "Topic"  # (the channels are called "... - Topic")
    ways = [singer, "アイドルマスター", release]
    if not singer or VARIOUS_ARTISTS_RE.match(singer):
        ways = [release, "アイドルマスター"]
    return _words(song["t"], ways[song.get("n", 0) % len(ways)])


class Runner:
    def __init__(self, store: Store, api: YouTubeApi, config: Config, now: datetime,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.store, self.api, self.config, self.now, self._sleep = store, api, config, now, sleep
        self.problems: dict[str, str] = {}
        self.added = self.handled = self.searched = 0

    def run(self) -> None:
        try:
            self.add_found()  # those of earlier runs
            self.search()
            self.add_found()
        except LoginNeeded as exc:
            self.problems["login"] = (
                f"Google の許可が無効になりました（{exc.reason}）。もう一度ログインしてください"
                "（クライアントを作り直したときは、先に google.json を消します）")
        except ApiError as exc:
            if exc.passing:  # the next run goes on
                log.warning("stopped for now: %s", exc)
                self.problems["passing"] = f"YouTube に接続できない状態が続いています: {exc}"
            else:
                self.problems[exc.reason] = FATAL.get(exc.reason) or f"YouTube に拒否されました: {exc}"

    # -- search -----------------------------------------------------------
    def _may_search(self, old: bool) -> bool:
        used, day = self.store.used, self.config
        return (self.searched < day.max_searches_per_run and used("searches") < day.max_searches_per_day
                and not (old and used("old_searches") >= day.old_searches_per_day)
                and not self.store.day.get("no_searches"))

    def search(self) -> None:
        for song in self.store.due(WAIT, self.now):
            if song["s"] != WAIT:
                continue  # found along with another one
            if not self._may_search(song["old"]):
                break  # (new songs come first, and only they may go beyond the share of the old ones)
            mates = [s for s in self.store.songs.values()
                     if s["s"] == WAIT and s["r"] == song["r"] and not s.get("n")]
            if len(mates) >= ALBUM_SEARCH_FROM and song["r"] not in self.store.albums:
                if not self._ask(_words(song["r"]), song):
                    return
                self.store.albums.append(song["r"])
                if song["s"] != WAIT or not self._may_search(song["old"]):
                    continue
            if not self._ask(_query(song), song):
                return
            if song["s"] == WAIT:
                self.store.not_found(song, self.now)

    def _ask(self, query: str, song: dict[str, Any]) -> bool:
        """Search, and mark every waiting song that is among the hits by an ID noted for it. False when
        today's searches are used up."""
        self.searched += 1
        self.store.use("searches")
        if song["old"]:
            self.store.use("old_searches")
        try:
            hits = self.api.search(query)
        except ApiError as exc:
            if exc.quota:
                log.info("no more searches until %s", iso(next_reset(self.now)))
                self.store.day["no_searches"] = True
                return False
            if exc.status != 400:
                if exc.passing:
                    self.store.put_off(song, self.now)
                raise
            log.warning("search refused: %s", exc)  # about these words: as good as nothing found
            hits = []
        waiting = {i: s for s in self.store.songs.values() if s["s"] == WAIT for i in s["ids"]}
        found = 0
        for video_id in hits:
            match = waiting.get(video_id)
            if match is not None and match["s"] == WAIT:
                match.update(s=FOUND, id=video_id)
                for field in ("next", "p", "since"):
                    match.pop(field, None)
                found += 1
        self.store.save()
        log.info("search: %d of %d hits are songs to add", found, len(hits))
        return True

    # -- add --------------------------------------------------------------
    def add_found(self) -> None:
        in_a_row = 0
        for song in self.store.due(FOUND, self.now):
            units = UNITS_ADD + UNITS_READ
            if (self.handled >= self.config.max_adds_per_run or self.store.day.get("no_units")
                    or self.store.used("units") + units > self.config.max_units_per_day):
                return
            self.handled += 1
            try:
                self._add(song)
                in_a_row = 0
            except ApiError as exc:
                if exc.quota:
                    log.info("no more changes until %s", iso(next_reset(self.now)))
                    self.store.day["no_units"] = True
                    return
                if exc.reason in FATAL or exc.status == 401:
                    raise
                log.warning("could not add %s (%s): %s", song["t"], song["id"], exc)
                if exc.status in (400, 404):  # about the video
                    self.store.not_added(song, f"YouTube が追加を受け付けない（{exc.reason}）", self.now)
                    continue
                self.store.put_off(song, self.now)
                if self.store.hopeless(song):
                    self.store.refused(song, f"追加に失敗し続けた（{exc.reason}）")
                in_a_row += 1
                if in_a_row >= 3 or exc.reason in SLOW_DOWN:  # not about these songs
                    raise
                self._sleep(ADD_PAUSE_SEC)
            finally:
                self.store.save()

    def _add(self, song: dict[str, Any]) -> None:
        # It may be there already: added by the owner, or by a request whose answer got lost.
        self.store.use("units", UNITS_READ)
        if not self.api.contains(self.store.playlist_id, song["id"]):
            self.store.use("units", UNITS_ADD)
            try:
                self.api.add(self.store.playlist_id, song["id"])
            except ApiError as exc:
                if exc.reason != "videoAlreadyInPlaylist":
                    raise
            self.added += 1
            self._sleep(ADD_PAUSE_SEC)
        for field in ("n", "w", "p", "since", "next"):
            song.pop(field, None)
        self.store.last_added = iso(self.now)
        song.update(s=ADDED, on=self.store.last_added)
        log.info("added%s: %s", " without a search hit" if song.get("direct") else "", song["t"])


# ---------------------------------------------------------------- messages
def _tell(text: str) -> bool:
    url = (os.environ.get("DISCORD_ALERT_WEBHOOK_URL") or os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
    if not url:
        return False
    try:
        DiscordWebhook(url, username=NAME).send(content=text[:1900])
        return True
    except WebhookError as exc:
        log.error("could not send a message to Discord: %s", exc)
        return False


def _song_line(song: dict[str, Any]) -> str:
    return f"{song['t'][:60]} <https://music.youtube.com/watch?v={song.get('id') or song['ids'][0]}>"


def report(store: Store, problems: dict[str, str], now: datetime) -> None:
    """Tell the owner what needs them: a problem at most once a day, a song given up once."""
    def quiet(key: str) -> bool:
        told = parse_iso(store.told.get(key))
        return told is not None and now - told < TELL_AGAIN

    # A passing problem is told once it has lasted for a day.
    if "passing" not in problems:
        store.told.pop("passing_since", None)
    else:
        since = parse_iso(store.told.setdefault("passing_since", iso(now))) or now
        if now - since < TELL_AGAIN:
            problems = {k: v for k, v in problems.items() if k != "passing"}
    for key, text in problems.items():
        if not quiet(key) and _tell(f"⚠️ {NAME}: {text}"):
            store.told[key] = iso(now)
    lost = [s for s in store.songs.values() if s["s"] == GIVEN_UP and not s.get("told")]
    if lost and not quiet("lost"):
        more = f"\nほか {len(lost) - SHOWN} 曲（`playlist.sh status --missing` で見られます）" if len(lost) > SHOWN else ""
        text = "\n".join("・" + _song_line(s) for s in lost[:SHOWN])
        if _tell(f"ℹ️ {NAME}: 自動で追加できなかった曲があります。必要なら手で追加してください。\n{text}{more}"):
            store.told["lost"] = iso(now)
            for song in lost:
                song["told"] = True


# ---------------------------------------------------------------- commands
def _state_dir(args: argparse.Namespace) -> Path:
    return Path(args.state_dir or os.environ.get("IMAS_YTM_STATE_DIR") or ROOT / "state")


def _store(args: argparse.Namespace) -> Store:
    return Store(_state_dir(args) / "playlist.json")


def _api() -> YouTubeApi:
    credentials = load_credentials(credentials_path())
    if not credentials.get("refresh_token"):
        raise ValueError("Google の許可がありません。先に login を実行してください")
    return YouTubeApi(credentials)


def _noted(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8"))["releases"]) if path.exists() else {}


def cmd_run(args: argparse.Namespace, config: Config) -> int:
    store, now = _store(args), utcnow()
    if not store.playlist_id:
        raise ValueError("再生リストが決まっていません。先に create か use を実行してください")
    api = _api()
    state_dir = _state_dir(args)
    new = store.take_in(_noted(state_dir / "songs_pool.json"), old=False)
    old = store.take_in(_noted(state_dir / "songs_existing.json"), old=True)
    store.start_day(now)
    runner = Runner(store, api, config, now)
    try:
        runner.run()
        report(store, runner.problems, now)
    finally:
        store.save()
    left = Counter(s["s"] for s in store.songs.values())
    log.info("taken in: %d new, %d old; searches %d, added %d; %s", new, old, runner.searched, runner.added, dict(left))
    for text in runner.problems.values():
        log.error("%s", text)
    return EXIT_FAILED if set(runner.problems) - {"passing"} else EXIT_OK


def cmd_login(args: argparse.Namespace, config: Config) -> int:
    login(credentials_path())
    return EXIT_OK


def _url(playlist_id: str) -> str:
    return f"https://music.youtube.com/playlist?list={playlist_id}"


def cmd_create(args: argparse.Namespace, config: Config) -> int:
    store = _store(args)
    if store.playlist_id:
        raise ValueError(f"再生リストはもうあります: {_url(store.playlist_id)}")
    store.save()  # (fails here, not after the playlist exists, when it cannot be written)
    store.playlist_id = _api().create_playlist(config.title, config.privacy)
    store.save()
    print(f"再生リストを作りました: {_url(store.playlist_id)}")
    return EXIT_OK


def cmd_use(args: argparse.Namespace, config: Config) -> int:
    match = re.search(r"(?:^|[?&]list=)(PL[\w-]+)", args.playlist)
    if not match:
        raise ValueError("再生リストの URL か、PL で始まる ID を指定してください")
    own = _api().own_playlists()
    if match.group(1) not in own:
        raise ValueError("ログインしたアカウントの再生リストの中に見つかりません")
    store = _store(args)
    if args.copy:
        for song in store.songs.values():
            if song["s"] == ADDED:
                song["s"] = FOUND
    store.playlist_id = match.group(1)
    store.save()
    print(f"この再生リストに追加します: 「{own[match.group(1)]}」 {_url(match.group(1))}")
    return EXIT_OK


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    store = _store(args)
    store.start_day(utcnow())
    print("再生リスト    : " + (_url(store.playlist_id) if store.playlist_id else "未設定（create か use を実行）"))
    for label, old in (("新曲", False), ("既存の曲", True)):
        count = Counter(s["s"] for s in store.songs.values() if s["old"] == old)
        print(f"{label}: 追加済み {count[ADDED]}・検索待ち {count[WAIT]}・追加待ち {count[FOUND]}・追加できない {count[GIVEN_UP]}")
    reset = next_reset(utcnow()).astimezone(timezone(timedelta(hours=9)))
    print(f"今日の使用量  : 検索 {store.used('searches')} 回・{store.used('units')} 単位（{reset:%H:%M} に戻る）")
    if args.missing:
        for song in store.songs.values():
            if song["s"] == GIVEN_UP:
                print(f"  {_song_line(song)} {song.get('why', '')}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m imas_playlist", description="アイマスの曲を YouTube の再生リストに追加する")
    parser.add_argument("--config-dir", help="config directory (default: ./config)")
    parser.add_argument("--state-dir", help="state directory (default: ./state)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="Google に許可をもらう（最初の 1 回）").set_defaults(func=cmd_login)
    sub.add_parser("create", help="再生リストを作る").set_defaults(func=cmd_create)
    use = sub.add_parser("use", help="すでにある自分の再生リストを使う")
    use.add_argument("playlist", help="再生リストの URL か ID")
    use.add_argument("--copy", action="store_true", help="これまでに追加した曲も、この再生リストに入れ直す")
    use.set_defaults(func=cmd_use)
    sub.add_parser("run", help="控えた曲を探して追加する").set_defaults(func=cmd_run)
    status = sub.add_parser("status", help="進み具合を表示する")
    status.add_argument("--missing", action="store_true", help="追加できなかった曲も表示する")
    status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)  # (it logs webhook URLs)
    try:
        config = load_config(Path(args.config_dir or ROOT / "config") / "settings.toml")
        return int(args.func(args, config))
    except (ValueError, PermissionError, TimeoutError, ApiError) as exc:
        log.error("%s", redact(str(exc)))
        return EXIT_CONFIG
