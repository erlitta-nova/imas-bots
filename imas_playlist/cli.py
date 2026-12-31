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
from collections import Counter, defaultdict
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from imas_ytm.songs import song_key
from imas_ytm.state import iso, parse_iso, utcnow
from imas_ytm.webhook import DiscordWebhook, WebhookError, redact

from .api import SLOW_DOWN, UNITS_ADD, ApiError, LoginNeeded, YouTubeApi
from .login import credentials_path, load_credentials, login
from .same import Video, credited_alike, same_song, video_of
from .store import ADDED, GIVEN_UP, SAME, WAIT, Store, next_reset

log = logging.getLogger("imas_playlist")

ROOT = Path(__file__).resolve().parent.parent
NAME = "IM@S 再生リスト"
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
    max_units_per_day: int = 9500
    units_for_new_songs: int = 1020
    max_adds_per_run: int = 25
    same_songs: list[list[str]] = field(default_factory=list)
    idols: list[str] = field(default_factory=list)  # (config/idols.json) named by the labels without a voice actor


def load_config(path: Path) -> Config:
    raw = tomllib.loads(path.read_text(encoding="utf-8")).get("playlist", {})
    names = path.with_name("idols.json")
    raw["idols"] = json.loads(names.read_text(encoding="utf-8")).get("without_cv", []) if names.exists() else []
    config = Config(**{f.name: raw[f.name] for f in fields(Config) if f.name in raw})
    if config.privacy not in ("private", "unlisted", "public"):
        raise ValueError(f"[playlist] privacy は private / unlisted / public のどれかです: {config.privacy!r}")
    return config


# -------------------------------------------------------------------- run
def _title(text: str) -> str:
    return song_key(text, [])


class Runner:
    def __init__(self, store: Store, api: YouTubeApi, config: Config, now: datetime,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.store, self.api, self.config, self.now, self._sleep = store, api, config, now, sleep
        api.spend = lambda units: store.use("units", units)
        self.problems: dict[str, str] = {}
        self.added = 0
        self.there: dict[str, str] = {}  # {video: title} of what is in the playlist
        # {title: {video: the song of the playlist it is, or was left out for}}
        self.titles: dict[str, dict[str, str]] = defaultdict(dict)
        self.videos: dict[str, Video] = {}
        self.gone: set[str] = set()  # videos YouTube does not have any more
        self.unsure: set[str] = set()  # titles of which one may have been added in this run

    def run(self) -> None:
        try:
            self.add_songs()
        except LoginNeeded as exc:
            self.problems["login"] = (
                f"Google の許可が無効になりました（{exc.reason}）。もう一度ログインしてください"
                "（クライアントを作り直したときは、先に google.json を消します）")
        except ApiError as exc:
            if exc.quota:
                log.info("no more changes until %s", iso(next_reset(self.now)))
                self.store.day["no_units"] = True
            elif exc.passing:  # the next run goes on
                log.warning("stopped for now: %s", exc)
                self.problems["passing"] = f"YouTube に接続できない状態が続いています: {exc}"
            else:
                self.problems[exc.reason] = FATAL.get(exc.reason) or f"YouTube に拒否されました: {exc}"

    def _may_add(self, video_id: str) -> bool:
        """Whether there are units left today (old songs leave some of them for new ones)."""
        kept = self.config.units_for_new_songs if self.store.songs[video_id]["old"] else 0
        return not self.store.day.get("no_units") and (
            self.store.used("units") + UNITS_ADD + kept <= self.config.max_units_per_day)

    def add_songs(self) -> None:
        songs = self.store.due(self.now)[: self.config.max_adds_per_run]
        if not songs or not self._may_add(songs[0]):
            return
        # (when one of these cannot be read, nothing is decided in this run)
        self._read_playlist()
        self._read_videos(songs)
        in_a_row = 0
        for video_id in songs:
            song = self.store.songs[video_id]
            if song["s"] != WAIT or _title(song["t"]) in self.unsure:
                continue
            if not self._may_add(video_id):
                return
            try:
                same = self._same_as(video_id)
                if same is None:
                    self._add(video_id)
                    in_a_row = 0
                else:
                    self._leave_out(video_id, same)
            except ApiError as exc:
                if exc.quota or exc.reason in FATAL or exc.status == 401:
                    raise
                log.warning("could not add %s (%s): %s", song["t"], video_id, exc)
                if exc.status in (400, 404):  # about the video
                    self.store.not_added(video_id, f"YouTube が追加を受け付けない（{exc.reason}）", self.now)
                    self._not_missed(video_id)
                    continue
                # (the next run sees whether it was added all the same)
                self.unsure |= {_title(self.store.songs[i]["t"]) for i in (video_id, *self._partners(video_id))}
                self.store.put_off(video_id, f"追加に失敗し続けた（{exc.reason}）", self.now)
                self._not_missed(video_id)
                in_a_row += 1
                if in_a_row >= 3 or exc.reason in SLOW_DOWN:  # not about these songs
                    raise
                self._sleep(ADD_PAUSE_SEC)
            finally:
                self.store.save()

    def _read_playlist(self) -> None:
        """See what is in the playlist: the owner may have added songs, or the answer to a request that added one
        got lost. (What the owner took out keeps its entry, and stays out.)"""
        self.there = self.api.playlist(self.store.playlist_id)
        songs = self.store.songs
        for video_id, title in self.there.items():
            if video_id not in songs:
                self.titles[_title(title)][video_id] = video_id
            elif songs[video_id]["s"] != ADDED:
                self.store.added(video_id, self.now)
        for video_id, song in songs.items():
            added = self.store.stands_for(video_id)
            if added is not None:
                self.titles[_title(song["t"])].update({added: added, video_id: added})

    def _read_videos(self, songs: list[str]) -> None:
        """What the labels tell about the songs whose title is there already, or twice among those to add."""
        groups: dict[str, set[str]] = defaultdict(set)
        for video_id in songs:
            title = _title(self.store.songs[video_id]["t"])
            groups[title] |= {video_id, *self.titles.get(title, ()), *self._partners(video_id)}
        ids = {i for group in groups.values() if len(group) > 1 for i in group}
        # ...and whether those for which others were left out can still be played: if not, the next run adds
        # one of the others.
        needed = {s["as"] for s in self.store.songs.values() if s["s"] == SAME} & self.there.keys()
        told = self.api.videos(sorted(ids | needed))
        self.videos = {i: video_of(item, self.config.idols) for i, item in told.items()}
        self.gone = (ids | needed) - told.keys()
        for video_id in needed & self.gone:
            log.info("gone from YouTube: %s", self.there[video_id])
            self.store.wake(video_id)

    def _partners(self, video_id: str) -> set[str]:
        """The songs that are this one according to the settings."""
        return {i for pair in self.config.same_songs if video_id in pair
                for i in pair if i != video_id and i in self.store.songs}

    def _same_as(self, video_id: str) -> str | None:
        """The song added before that is this one, by the same singers (also when the owner took it out)."""
        songs = self.store.songs
        partners = self._partners(video_id)
        others = {**self.titles.get(_title(songs[video_id]["t"]), {}),
                  **{i: added for i in partners if (added := self.store.stands_for(i))}}
        if others and video_id not in self.videos:
            raise ApiError(404, "videoNotFound")
        for other, added in others.items():
            if other in partners:
                same = True
            elif other in self.videos:
                same = same_song(songs[video_id], songs.get(other, {"a": []}), self.videos[video_id], self.videos[other])
            else:  # Gone: only its credits are left. (Those of one left out do not count when the other can be compared.)
                same = (other == added or added in self.gone) and other in songs and (
                    credited_alike(songs[video_id], songs[other]))
            # One that is gone from YouTube, but not from the playlist, is replaced.
            if same and not (added in self.gone and added in self.there):
                return added
        return None

    def _add(self, video_id: str) -> None:
        song = self.store.songs[video_id]
        try:
            self.api.add(self.store.playlist_id, video_id)
        except ApiError as exc:
            if exc.reason != "videoAlreadyInPlaylist":
                raise
        self.store.added(video_id, self.now)
        self.store.last_added = iso(self.now)
        self.titles[_title(song["t"])][video_id] = video_id
        self.added += 1
        log.info("added: %s", song["t"])
        self._sleep(ADD_PAUSE_SEC)

    def _leave_out(self, video_id: str, same: str) -> None:
        song = self.store.songs[video_id]
        self.store.left_out(video_id, same)
        self.titles[_title(song["t"])][video_id] = same
        log.info("left out: %s (%s), the same as in %s", song["t"], song["r"], self.store.release_of(same))

    def _not_missed(self, video_id: str) -> None:
        """A song given up need not be reported when the same one is in the playlist, as far as one can tell."""
        songs = self.store.songs
        if songs[video_id]["s"] == GIVEN_UP:
            for other, added in self.titles.get(_title(songs[video_id]["t"]), {}).items():
                if other in songs and added not in self.gone and credited_alike(songs[video_id], songs[other]):
                    self._leave_out(video_id, added)
                    return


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


def _song_line(video_id: str, song: dict[str, Any]) -> str:
    return f"{song['t'][:60]} <https://music.youtube.com/watch?v={video_id}>"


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
    lost = [(i, s) for i, s in store.songs.items() if s["s"] == GIVEN_UP and not s.get("told")]
    if lost and not quiet("lost"):
        more = f"\nほか {len(lost) - SHOWN} 曲（`playlist.sh status --missing` で見られます）" if len(lost) > SHOWN else ""
        text = "\n".join("・" + _song_line(i, s) for i, s in lost[:SHOWN])
        if _tell(f"ℹ️ {NAME}: 自動で追加できなかった曲があります。必要なら手で追加してください。\n{text}{more}"):
            store.told["lost"] = iso(now)
            for _, song in lost:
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
    log.info("taken in: %d new, %d old; added %d; %s", new, old, runner.added, dict(left))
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
            if song["s"] == ADDED or (song["s"] == SAME and song["as"] not in store.songs):
                song["s"] = WAIT
                song.pop("as", None)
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
        print(f"{label}: 追加済み {count[ADDED]}・追加待ち {count[WAIT]}・同じ曲があるので入れない {count[SAME]}・追加できない {count[GIVEN_UP]}")
    reset = next_reset(utcnow()).astimezone(timezone(timedelta(hours=9)))
    print(f"今日の使用量  : {store.used('units')} / {config.max_units_per_day} 単位（{reset:%H:%M} に戻る）")
    for video_id, song in store.songs.items():
        if args.missing and song["s"] == GIVEN_UP:
            print(f"  {_song_line(video_id, song)} {song.get('why', '')}")
        if args.same and song["s"] == SAME:
            print(f"  {_song_line(video_id, song)} {song['r']} → 入っているのは {store.release_of(song['as'])}")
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
    sub.add_parser("run", help="控えた曲を追加する").set_defaults(func=cmd_run)
    status = sub.add_parser("status", help="進み具合を表示する")
    status.add_argument("--missing", action="store_true", help="追加できなかった曲も表示する")
    status.add_argument("--same", action="store_true", help="同じ曲があるので入れなかった曲も表示する")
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
