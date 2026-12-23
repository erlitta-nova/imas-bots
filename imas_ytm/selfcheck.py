"""``python -m imas_ytm check``: can this machine read what the bot needs from YouTube Music?

YouTube may answer a data centre (a GitHub runner) differently from a home connection, above all for
the upload times of songs, and a normal run asks for those only once a new release has appeared. This
asks for a small sample of everything right away. It posts nothing and changes no state.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Any, Callable

from .config import Settings
from .scheduler import Source
from .ytm_client import ATV, SEARCH_CANARY, FetchError, TabMissing, YTMClient, short_reason

CHECK_CHANNELS = 6  # channels whose singles are listed, one per brand
CHECK_ALBUM_TABS = 2  # channels whose albums are listed
CHECK_QUERIES = 2  # album searches at most: the second only when the first one fails
CHECK_RELEASES = 6
SONGS_PER_RELEASE = 2
CHECK_SONGS = (SEARCH_CANARY, "お願い！シンデレラ")  # songs searched for: the second only when the first one fails
CHECK_SECONDS = 300.0  # no new request after this long (one that gets no answer takes a minute)


def _plain(reason: str) -> str:
    """A playability status comes from YouTube: nothing in it may become markup or a log command."""
    return re.sub(r"[^0-9A-Za-z_ ぁ-んァ-ヶー一-龠]", "", reason)[:40].strip() or "不明"


@dataclass
class Part:
    """One kind of request, and how its sample went."""

    label: str
    ok: int = 0
    failed: int = 0
    unclear: int = 0  # answers that show neither (a removed song, a tab that may not exist)
    why: Counter[str] = field(default_factory=Counter)
    # A few unclear answers are normal, more of them than successes are not: YouTube may turn requests
    # away with the answer it gives for a removed song. Then nothing is proved.
    mostly_clear: bool = False
    unused: bool = False  # nothing of this kind is watched: left out

    def fail(self, reason: str) -> None:
        self.failed += 1
        self.why[reason] += 1

    def skip(self, reason: str) -> None:
        self.unclear += 1
        self.why[reason] += 1

    @property
    def untold(self) -> bool:
        """Nothing was asked, or the answers do not tell whether it works."""
        if self.failed > self.ok:
            return False
        return not self.ok or (self.mostly_clear and self.unclear > self.ok)

    @property
    def works(self) -> bool:
        """(as the health check of a run: more than half failing is a problem)"""
        return not self.untold and self.failed <= self.ok

    def line(self) -> str:
        mark = "❔" if self.untold else "❌" if not self.works else "⚠️" if self.failed else "✅"
        why = "、".join(f"{_plain(reason)} {n} 件" for reason, n in self.why.most_common(4))
        asked = self.ok + self.failed + self.unclear
        return f"{mark} {self.label}: " + (f"{asked} 件中 {self.ok} 件成功" if asked else "確認できず") + (f"（{why}）" if why else "")


@dataclass
class CheckResult:
    singles: Part = field(default_factory=lambda: Part("チャンネルのシングル・EP 一覧"))
    album_tabs: Part = field(default_factory=lambda: Part("チャンネルのアルバム一覧"))
    search: Part = field(default_factory=lambda: Part("アルバムの検索"))
    albums: Part = field(default_factory=lambda: Part("リリースの詳細"))
    songs: Part = field(default_factory=lambda: Part("曲の検索"))
    dates: Part = field(default_factory=lambda: Part("曲の公開日時", mostly_clear=True))
    undated: int = 0  # (counted in dates.failed) answers that carry no upload time, rather than errors
    out_of_time: bool = False

    @property
    def parts(self) -> list[Part]:
        every = [self.singles, self.album_tabs, self.search, self.albums, self.songs, self.dates]
        return [p for p in every if not p.unused]

    @property
    def works(self) -> bool:
        return all(p.works for p in self.parts)

    def conclusion(self, *, github: bool) -> str:
        """What the sample means for the operator, in one paragraph."""
        if self.works:
            failed = sum(p.failed for p in self.parts)
            text = "通知に必要な情報を読めました。" if failed else "通知に必要な情報をすべて読めました。"
            if failed > self.undated:
                text += "一部は失敗しましたが、通常の実行では次回に読み直すので問題ありません。"
            if self.undated:
                text += ("公開日時を含まない応答もありました。通常の実行ではその曲を読み直さず、公開日時なしで判定するので、"
                         "古い作品が新譜として届いたり、新譜を見落としたりすることがあります。")
            if self.out_of_time:
                text += "ただし応答が遅いため、途中で打ち切りました。"
            return text + ("ただし GitHub の実行環境（IP アドレス）は毎回変わるので、時間をおいて 2〜3 回試すと確実です。" if github else "")
        said = []
        broken = [p for p in self.parts if p is not self.dates and not p.works and not p.untold]
        for labels, problem in (
            ([p.label for p in broken if not p.ok], "を読めませんでした。"),
            ([p.label for p in broken if p.ok], "は、過半数を読めませんでした。"),
        ):
            if labels:
                said.append(f"「{'」「'.join(labels)}」{problem}")
        if broken:
            said.append("この状態が続くと、新譜を見つけられないか、通知が遅れます。")
        unplayable = self.dates.untold and self.dates.unclear > 0
        untold = [p.label for p in self.parts if p.untold and not (p is self.dates and unplayable)]
        if untold:
            said.append(f"「{'」「'.join(untold)}」を読めるかは確認できませんでした。")
        if unplayable:
            said.append("曲の公開日時は、読めた曲より多くの曲が「再生できない」という応答だったため、読めるかを確認できませんでした。")
        elif self.dates.failed > self.dates.ok:
            if self.undated * 2 > self.dates.failed:
                said.append("届いた応答の多くから、曲の公開日時を読み取れませんでした。この状態が続くと、公開日時を確かめずに通知するので、"
                            "古い作品が新譜として届くことがあります。")
            elif self.dates.ok:
                said.append("曲の公開日時は、過半数を読めませんでした。通知が遅れることがあります。")
            else:
                said.append(
                    "曲の公開日時を読めませんでした。YouTube のボット確認（LOGIN_REQUIRED）による拒否なら、データセンターの"
                    "サーバーではよくあることで、チャンネルの一覧と再生回数で新譜を判定するので、このまま使えます。"
                )
                if self.undated:
                    said.append("ただし、公開日時を含まない応答が 1 曲でもあるリリースは、公開日時を確かめずに通知するので、"
                                "古い作品が新譜として届くことがあります。")
        if self.out_of_time:
            said.append("応答が遅いため、途中で打ち切りました。")
        if not github and not broken and not untold and not self.out_of_time and set(self.dates.why) == {"LOGIN_REQUIRED"} and not self.dates.ok:
            return "".join(said)  # (trying again or updating changes nothing about it)
        said.append(
            "GitHub の実行環境（IP アドレス）は毎回変わるので、時間をおいて 2〜3 回試してください。毎回同じ結果なら、"
            "自宅の PC でも check を試してください（README の「ローカルで動かす」）。成功するなら、GitHub のワークフローを"
            "無効にして自宅の PC から動かします。同じように失敗するなら、ytmusicapi の更新を確認してください。"
            if github else
            "時間をおいて、もう一度試してください。毎回同じ結果なら、ytmusicapi の更新を確認してください。"
        )
        return "".join(said)


def sample_tabs(sources: list[Source], tab: str, limit: int) -> list[Source]:
    """That tab of one channel per brand, its first brand/unit channel that has one in ``sources``."""
    picked: dict[str, Source] = {}
    for source in sorted((s for s in sources if s.artist is not None and s.tab == tab), key=lambda s: not s.is_group):
        picked.setdefault(source.artist.brand, source)  # type: ignore[union-attr]
    return list(picked.values())[:limit]


def _browse_ids(items: list[Any]) -> list[str]:
    return [str(i["browseId"]) for i in items if isinstance(i, dict) and i.get("browseId")]


def run_check(
    client: YTMClient, settings: Settings, sources: list[Source], existing: set[str],
    *, clock: Callable[[], float] = time.monotonic,
) -> CheckResult:
    """Ask for a sample of every kind of request a run makes, through the same client. ``existing``: the
    channel tabs known to exist; any other tab may simply not be there."""
    result = CheckResult()
    deadline = clock() + CHECK_SECONDS

    def time_left() -> bool:
        result.out_of_time = result.out_of_time or clock() >= deadline
        return not result.out_of_time

    known = [s for s in sources if s.key in existing]
    if not any(s.artist for s in known):  # no state file, or another watchlist: most channels have singles
        known = [s for s in sources if s.tab == "singles"]
    singles = sample_tabs(known, "singles", CHECK_CHANNELS)
    album_tabs = sample_tabs(known, "albums", CHECK_ALBUM_TABS)
    result.singles.unused, result.album_tabs.unused = not singles, not album_tabs

    releases: list[str] = []  # the newest one of each channel, then search hits
    for source in [*singles, *album_tabs]:
        if not time_left():
            break
        part = result.album_tabs if source.tab == "albums" else result.singles
        try:
            listed = _browse_ids(client.artist_releases(source.artist.id, source.tab))  # type: ignore[union-attr,arg-type]
        except TabMissing:
            # (a parser broken by a change at YouTube answers this for a tab that does exist)
            (part.fail if source.key in existing else part.skip)("タブなし")
            continue
        except FetchError as exc:
            part.fail(short_reason(exc))
            continue
        if listed:
            part.ok += 1
            releases.append(listed[0])
        else:
            part.fail("空の応答")

    # (a second query: one hit the parser cannot read fails the search that finds it, and no other)
    for query in (settings.search_queries or ["THE IDOLM@STER"])[:CHECK_QUERIES]:
        if not time_left():
            break
        try:
            found = _browse_ids(client.search_albums(query, 20))
        except FetchError as exc:
            result.search.fail(short_reason(exc))
            continue
        if found:
            result.search.ok += 1
            releases += found
            break
        result.search.fail("空の応答")

    for title in CHECK_SONGS:
        if not time_left():
            break
        if client.songs_search_works(title):
            result.songs.ok += 1
            break
        result.songs.fail("失敗または該当なし")

    songs: list[list[str]] = []
    for bid in list(dict.fromkeys(releases))[:CHECK_RELEASES]:
        if not time_left():
            break
        try:
            tracks = client.album(bid).get("tracks") or []
        except FetchError as exc:
            result.albums.fail(short_reason(exc))
            continue
        result.albums.ok += 1
        # (Art Tracks first: their upload times decide whether a release is new)
        playable = sorted((t for t in tracks if isinstance(t, dict) and t.get("videoId")),
                          key=lambda t: t.get("videoType") != ATV)
        songs.append(list(dict.fromkeys(str(t["videoId"]) for t in playable))[:SONGS_PER_RELEASE])

    # One song of every release first, so running out of time leaves the widest sample.
    for video_id in dict.fromkeys(v for turn in zip_longest(*songs) for v in turn if v):
        if not time_left():
            break
        gone, errors = client.publish_gone, client.publish_errors
        if client.publish_date(video_id) is not None:
            result.dates.ok += 1
        elif client.publish_gone > gone:
            result.dates.skip("再生できない曲")
        else:
            result.dates.fail(client.publish_problem)
            result.undated += client.publish_errors == errors
    return result
