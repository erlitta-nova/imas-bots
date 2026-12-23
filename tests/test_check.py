"""``python -m imas_ytm check``: whether YouTube Music can be read from this machine."""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import re
import shutil

import pytest

from conftest import ROOT, FakeYT, album, cid, item

import imas_ytm.cli as cli
from imas_ytm.config import Artist, load_settings
from imas_ytm.scheduler import build_sources
from imas_ytm.selfcheck import CHECK_ALBUM_TABS, CHECK_CHANNELS, CHECK_RELEASES, CHECK_SECONDS, CHECK_SONGS, CheckResult, run_check, sample_tabs
from imas_ytm.ytm_client import SORTED_PARAMS, FetchError, PermanentFetchError, YTMClient, short_reason

BRANDS = ["SHINY", "GAKUEN", "MILLION"]
QUERY, QUERY2 = load_settings(ROOT / "config" / "settings.toml").search_queries[:2]
SINGLES, ALBUMS = "チャンネルのシングル・EP 一覧", "チャンネルのアルバム一覧"
DATE = "2026-11-25T07:00:00-08:00"


class NoDiscord:
    def __init__(self, *a, **kw):
        raise AssertionError("the check must not touch Discord")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Three brands with a singles tab, the last one with an albums tab too; upload times are readable."""
    config, state = tmp_path / "config", tmp_path / "state"
    config.mkdir()
    state.mkdir()
    shutil.copy(ROOT / "config" / "settings.toml", config / "settings.toml")
    artists = [{"id": cid(n), "name": f"unit {n}", "brand": b, "kind": "unit"} for n, b in enumerate(BRANDS)]
    (config / "artists.json").write_text(json.dumps({"artists": artists}), encoding="utf-8")
    keys = [f"{a['id']}:{tab}" for a in artists for tab in ("singles", "albums")]
    (state / "seen.json").write_text(json.dumps(
        {"version": 1, "baselined": keys, "missing_tabs": [k for k in keys if k.endswith(":albums")][:2]}), encoding="utf-8")
    (state / "schedule.json").write_text("{}", encoding="utf-8")
    # (main() attaches a log handler to this test's captured stderr: it must not outlive the test)
    monkeypatch.setattr(logging.getLogger(), "handlers", [])
    fake = FakeYT()
    for n in range(len(BRANDS)):
        fake.tabs[(cid(n), "singles")] = [item(f"MPREb_{n}", f"song {n}"), item(f"MPREb_old{n}", "old")]
    fake.tabs[(cid(2), "albums")] = [item("MPREb_3", "album")]
    for n in range(4):
        tracks = [{"title": f"{n}-{i}", "videoId": f"v{n}_{i}", "videoType": "MUSIC_VIDEO_TYPE_ATV"} for i in range(3)]
        fake.albums[f"MPREb_{n}"] = album(f"MPREb_{n}", f"song {n}", [], tracks=tracks)
        fake.songs.update({t["videoId"]: DATE for t in tracks})
    fake.searches[QUERY] = [item("MPREb_3", "compilation")]
    # (the albums search and the songs search canary use the same words: only the filter tells them apart)
    albums_search = fake.search
    monkeypatch.setattr(fake, "search", lambda query, filter=None, limit=20: (
        fake._song_hits(query) if filter == "songs" else albums_search(query, filter, limit)))
    monkeypatch.setattr(cli, "_client", lambda settings: YTMClient(yt=fake, request_interval_sec=0, sleep=lambda s: None))
    monkeypatch.setattr(cli, "DiscordWebhook", NoDiscord)
    for name in ("DISCORD_WEBHOOK_URL", "DISCORD_ALERT_WEBHOOK_URL", "GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    return fake, ["--config-dir", str(config), "--state-dir", str(state), "check"], state


def answers(fake, monkeypatch, status, *, only=lambda v: True, **more):
    """get_song answers with a playability status and no upload time, like a bot check."""
    real = fake.get_song
    monkeypatch.setattr(fake, "get_song", lambda v: (
        fake.calls.append(("get_song", v)) or {"playabilityStatus": {"status": status}, **more} if only(v) else real(v)))


def line(out: str, label: str) -> str:
    return next(x for x in out.splitlines() if label + ":" in x)


def digest(state):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in state.iterdir()}


def test_everything_readable_passes_and_changes_nothing(env, capsys, monkeypatch):
    fake, args, state = env
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/2/def")
    before = digest(state)
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert digest(state) == before
    assert line(out, SINGLES) == f"✅ {SINGLES}: 3 件中 3 件成功"
    assert line(out, ALBUMS) == f"✅ {ALBUMS}: 1 件中 1 件成功"
    assert line(out, "アルバムの検索") == "✅ アルバムの検索: 1 件中 1 件成功"
    assert line(out, "リリースの詳細") == "✅ リリースの詳細: 4 件中 4 件成功"
    assert line(out, "曲の検索") == "✅ 曲の検索: 1 件中 1 件成功"
    assert line(out, "曲の公開日時") == "✅ 曲の公開日時: 8 件中 8 件成功"
    assert "すべて読めました" in out and "GitHub" not in out and "::" not in out
    # the newest release of each channel, two songs each, one song of every release first
    assert [c[1] for c in fake.calls if c[0] == "get_song"] == [f"v{n}_{i}" for i in range(2) for n in range(4)]


def test_sample_stays_small_and_prefers_art_tracks(env, capsys):
    fake, args, state = env
    fake.searches[QUERY] = [item(f"MPREb_{n}", "x") for n in range(20)]
    for n in range(20):
        videos = [{"title": "mv", "videoId": f"mv{n}", "videoType": "MUSIC_VIDEO_TYPE_OMV"}, {"title": "no id"}]
        songs = [{"title": f"{i}", "videoId": f"v{n}_{i}", "videoType": "MUSIC_VIDEO_TYPE_ATV"} for i in range(3)]
        fake.albums[f"MPREb_{n}"] = album(f"MPREb_{n}", "x", [], tracks=videos + songs[: 3 if n else 0])
        fake.songs.update({f"v{n}_{i}": DATE for i in range(3)} | {f"mv{n}": DATE})
    assert cli.main(args) == 0
    asked = [c[1] for c in fake.calls if c[0] == "get_song"]
    # release 0 only has a music video: it is asked for, and leaves one song fewer
    assert asked == ["mv0"] + [f"v{n}_0" for n in range(1, 6)] + [f"v{n}_1" for n in range(1, 6)]
    assert fake.count("get_album") == CHECK_RELEASES and len(fake.calls) < 30


def test_a_tab_recorded_as_missing_is_not_asked_for(env):
    fake, args, state = env
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    seen["missing_tabs"] = [f"{cid(0)}:singles", f"{cid(1)}:albums", f"{cid(2)}:albums"]
    (state / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
    del fake.tabs[(cid(0), "singles")]
    fake.tabs[(cid(0), "albums")] = [item("MPREb_0", "song 0")]
    assert cli.main(args) == 0
    assert sorted(c[1] for c in fake.calls if c[0] == "get_artist_albums") == [
        "MPAD" + cid(0), "MPAD" + cid(1), "MPAD" + cid(2)]  # one answer each, no second try


def test_a_missing_state_folder_is_not_created(env, tmp_path):
    fake, args, state = env
    args[args.index("--state-dir") + 1] = str(tmp_path / "none")
    assert cli.main(args) == 0
    assert not (tmp_path / "none").exists()


def test_a_bot_check_on_upload_times_fails_the_check(env, capsys, monkeypatch, tmp_path):
    fake, args, state = env
    answers(fake, monkeypatch, "LOGIN_REQUIRED")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    (tmp_path / "summary.md").write_text("earlier\n", encoding="utf-8")
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, "曲の公開日時") == "❌ 曲の公開日時: 8 件中 0 件成功（LOGIN_REQUIRED 8 件）"
    assert "チャンネルの一覧と再生回数で新譜を判定するので、このまま使えます" in out
    assert "新譜を見つけられない" not in out  # the rest works
    assert "2〜3 回試してください" in out and "自宅の PC でも check を" in out and "無効にして" in out
    assert out.count("::warning::") == 1
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert summary.startswith("earlier\n## ") and "- ❌ 曲の公開日時" in summary and "- ✅ リリースの詳細" in summary
    assert "このまま使えます" in summary


def test_a_bot_check_on_a_server_is_told_as_no_problem(env, capsys, monkeypatch):
    """(It stays: neither trying again nor an update would help.)"""
    fake, args, state = env
    answers(fake, monkeypatch, "LOGIN_REQUIRED")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert "このまま使えます。" in out and "もう一度試してください" not in out and "ytmusicapi" not in out


def test_success_on_github_says_that_the_next_runner_may_differ(env, capsys, monkeypatch, tmp_path):
    fake, args, state = env
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "missing" / "summary.md"))  # (unwritable: not a failure)
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "2〜3 回試すと確実" in out and "::warning::" not in out


@pytest.mark.parametrize("blocked, code, mark, says", [
    (3, 0, "⚠", "一部は失敗しましたが"),
    (4, 0, "⚠", "一部は失敗しましたが"),  # half: as in the health check of a run
    (5, 3, "❌", "曲の公開日時は、過半数を読めませんでした"),
])
def test_some_upload_times_blocked(env, capsys, monkeypatch, blocked, code, mark, says):
    fake, args, state = env
    asked = [f"v{n}_{i}" for i in range(2) for n in range(4)]
    answers(fake, monkeypatch, "LOGIN_REQUIRED", only=lambda v: v in asked[:blocked])
    assert cli.main(args) == code
    out = capsys.readouterr().out
    assert line(out, "曲の公開日時").startswith(mark) and says in out


@pytest.mark.parametrize("status", ["ERROR", "UNPLAYABLE"])
@pytest.mark.parametrize("gone, code", [(4, 0), (5, 3), (8, 3)])
def test_songs_that_cannot_be_played(env, capsys, monkeypatch, status, gone, code):
    """A few removed songs are normal; when most answer so, YouTube may be turning the requests away."""
    fake, args, state = env
    asked = [f"v{n}_{i}" for i in range(2) for n in range(4)]
    answers(fake, monkeypatch, status, only=lambda v: v in asked[:gone])
    assert cli.main(args) == code
    out = capsys.readouterr().out
    mark = "❔" if code else "✅"
    assert line(out, "曲の公開日時") == f"{mark} 曲の公開日時: 8 件中 {8 - gone} 件成功（再生できない曲 {gone} 件）"
    assert ("読めた曲より多くの曲が「再生できない」という応答だったため、読めるかを確認できませんでした" in out) is bool(code)
    assert ("すべて読めました" in out) is not bool(code)
    assert "読めませんでした" not in out and "「曲の公開日時」" not in out and "このまま使えます" not in out


def test_answers_without_an_upload_time_are_failures(env, capsys, monkeypatch):
    """The bot does not wait for an upload time that an answer lacks: it announces without the check."""
    fake, args, state = env
    dated = dict(fake.songs)
    for songs, why in (
        ({}, "0 件成功（公開日時なし 8 件）"),
        (dict.fromkeys(dated, "yesterday"), "0 件成功（公開日時の形式不明 8 件）"),
        ({k: v for k, v in dated.items() if k in ("v0_0", "v1_0", "v2_0")}, "3 件成功（公開日時なし 5 件）"),
    ):
        fake.songs = songs
        assert cli.main(args) == cli.EXIT_UNHEALTHY
        out = capsys.readouterr().out
        assert line(out, "曲の公開日時") == f"❌ 曲の公開日時: 8 件中 {why}"
        assert "古い作品が新譜として届くことがあります" in out and "このまま使えます" not in out and "過半数" not in out
    # half of the failures are errors: a release may meet either kind, so both consequences are told
    fake.songs = {}
    answers(fake, monkeypatch, "LOGIN_REQUIRED", only=lambda v: v.endswith("_0"))
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert "このまま使えます" in out and "1 曲でもあるリリースは、公開日時を確かめずに通知する" in out


def test_a_few_answers_without_an_upload_time(env, capsys, monkeypatch):
    """Too few to fail the check, but a run does not read such a song again: the operator is told."""
    fake, args, state = env
    del fake.songs["v0_0"]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "その曲を読み直さず" in out and "問題ありません" not in out and "すべて" not in out
    answers(fake, monkeypatch, "LOGIN_REQUIRED", only=lambda v: v == "v1_0")
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "その曲を読み直さず" in out and "一部は失敗しましたが" in out


def test_a_usable_status_is_not_named_as_the_reason(env, capsys, monkeypatch):
    fake, args, state = env
    answers(fake, monkeypatch, "OK")
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    assert "0 件成功（応答に情報なし 8 件）" in line(capsys.readouterr().out, "曲の公開日時")


def test_failing_requests_are_named_by_kind(env, capsys, monkeypatch):
    fake, args, state = env
    from ytmusicapi.exceptions import YTMusicServerError

    def refuse(v):
        raise YTMusicServerError(f"Server returned HTTP 403: Forbidden.\n{v}")

    monkeypatch.setattr(fake, "get_song", refuse)
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    assert "（HTTP 403 8 件）" in line(capsys.readouterr().out, "曲の公開日時")


def test_nothing_reachable(env, capsys, monkeypatch):
    fake, args, state = env

    def down(*a, **kw):
        raise ConnectionError("no route")

    for name in ("get_artist_albums", "search", "get_album", "get_song"):
        monkeypatch.setattr(fake, name, down)
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, SINGLES) == f"❌ {SINGLES}: 3 件中 0 件成功（ConnectionError 3 件）"
    assert line(out, "リリースの詳細") == "❔ リリースの詳細: 確認できず"
    assert line(out, "曲の公開日時") == "❔ 曲の公開日時: 確認できず"
    assert f"「{SINGLES}」「{ALBUMS}」「アルバムの検索」「曲の検索」を読めませんでした。この状態が続くと" in out
    assert "もう一度試してください" in out and "GitHub" not in out
    assert "「リリースの詳細」「曲の公開日時」を読めるかは確認できませんでした" in out


def test_search_hits_stand_in_for_unreadable_channels(env, capsys):
    fake, args, state = env
    for n in range(3):
        fake.tabs[(cid(n), "singles")] = FetchError("blocked")
    fake.tabs[(cid(2), "albums")] = FetchError("blocked")
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, "曲の公開日時") == "✅ 曲の公開日時: 2 件中 2 件成功"
    assert f"「{SINGLES}」「{ALBUMS}」を読めませんでした" in out and "公開日時" not in out.split("\n\n")[1]


def test_unreadable_albums_tabs_fail_the_check(env, capsys):
    """Only one type of tab may break: the singles do not stand in for the albums."""
    fake, args, state = env
    del fake.tabs[(cid(2), "albums")]
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, SINGLES).startswith("✅") and line(out, ALBUMS) == f"❌ {ALBUMS}: 1 件中 0 件成功（タブなし 1 件）"
    assert f"「{ALBUMS}」を読めませんでした" in out


def test_mostly_unreadable_lists_are_not_called_unreadable(env, capsys):
    fake, args, state = env
    fake.tabs[(cid(0), "singles")] = fake.tabs[(cid(1), "singles")] = FetchError("blocked")
    fake.tabs[(cid(2), "albums")] = FetchError("blocked")
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, SINGLES).startswith(f"❌ {SINGLES}: 3 件中 1 件成功")
    assert f"「{ALBUMS}」を読めませんでした。「{SINGLES}」は、過半数を読めませんでした。この状態が続くと" in out


def test_one_search_the_parser_cannot_read_is_not_an_outage(env, capsys):
    fake, args, state = env
    fake.searches[QUERY] = KeyError("musicResponsiveListItemRenderer")
    fake.searches[QUERY2] = [item("MPREb_3", "compilation")]
    assert cli.main(args) == 0
    assert line(capsys.readouterr().out, "アルバムの検索") == "⚠ アルバムの検索: 2 件中 1 件成功（KeyError 1 件）"


def test_one_songs_search_the_parser_cannot_read_is_not_an_outage(env, capsys, monkeypatch):
    fake, args, state = env
    fake.song_extra = [{"resultType": "song", "videoId": "x", "title": CHECK_SONGS[1]}]
    hits = fake._song_hits

    def one_bad_row(query):
        if query == CHECK_SONGS[0]:
            raise ValueError("Expected flex column item at index 1")
        return hits(query)

    monkeypatch.setattr(fake, "_song_hits", one_bad_row)
    assert cli.main(args) == 0
    assert line(capsys.readouterr().out, "曲の検索") == "⚠ 曲の検索: 2 件中 1 件成功（失敗または該当なし 1 件）"
    fake.song_extra = []
    assert cli.main(args) == cli.EXIT_UNHEALTHY  # the second one is not found either
    assert line(capsys.readouterr().out, "曲の検索").startswith("❌ 曲の検索: 2 件中 0 件成功")


def test_empty_answers_are_failures(env, capsys):
    fake, args, state = env
    fake.searches[QUERY] = []
    fake.songs_empty = True
    fake.tabs[(cid(0), "singles")] = []
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out = capsys.readouterr().out
    assert line(out, SINGLES) == f"⚠ {SINGLES}: 3 件中 2 件成功（空の応答 1 件）"
    assert line(out, "アルバムの検索") == "❌ アルバムの検索: 2 件中 0 件成功（空の応答 2 件）"
    assert line(out, "曲の検索").startswith("❌")
    assert "「アルバムの検索」「曲の検索」を読めませんでした" in out


def test_a_tab_that_answers_missing(env, capsys):
    fake, args, state = env
    for n in range(3):
        del fake.tabs[(cid(n), "singles")]
    assert cli.main(args) == cli.EXIT_UNHEALTHY  # known tabs: the parser no longer finds them
    assert line(capsys.readouterr().out, SINGLES).startswith("❌")
    (state / "seen.json").unlink()  # nothing is known to exist: a missing tab tells nothing
    fake.tabs[(cid(1), "singles")] = [item("MPREb_1", "song 1")]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert line(out, SINGLES) == f"✅ {SINGLES}: 3 件中 1 件成功（タブなし 2 件）" and ALBUMS not in out


def test_text_from_youtube_stays_plain(env, capsys, monkeypatch, tmp_path):
    fake, args, state = env
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    answers(fake, monkeypatch, "\n::add-mask::x ##[y] <img src=a> [l](http://e) `z`" + "w" * 99)
    assert cli.main(args) == cli.EXIT_UNHEALTHY
    out, summary = capsys.readouterr().out, (tmp_path / "summary.md").read_text(encoding="utf-8")
    for text in (line(out, "曲の公開日時"), line(summary, "曲の公開日時")):
        reason = re.search(r"（(.*) 8 件）$", text).group(1)
        assert re.fullmatch(r"[0-9A-Za-z ]{1,40}", reason)
    assert not any(x.startswith("::add-mask") for x in out.splitlines())
    answers(fake, monkeypatch, "::")
    cli.main(args)
    assert "（不明 8 件）" in capsys.readouterr().out


def test_stops_asking_when_out_of_time(settings, fake_yt, client):
    artists = [Artist(id=cid(n), name=str(n), brand=b, kind="unit") for n, b in enumerate(BRANDS)]
    now = [0.0]

    def slow(*a, **kw):
        now[0] += CHECK_SECONDS / 2
        raise FetchError("timeout")

    fake_yt.get_artist_albums = slow
    result = run_check(client, settings, build_sources(artists, settings), {cid(n) + ":singles" for n in range(3)},
                       clock=lambda: now[0])
    assert result.singles.failed == 2 and result.search.untold and result.out_of_time and not result.works
    assert fake_yt.calls == []
    assert "途中で打ち切りました" in result.conclusion(github=False)
    for part in result.parts:
        part.ok, part.failed = 1, 0
    assert "途中で打ち切りました" in result.conclusion(github=False)  # also when what was read was fine
    result.out_of_time = False
    assert "打ち切り" not in result.conclusion(github=False)


def test_sample_is_one_tab_per_brand_groups_first(settings):
    artists = [
        Artist(id=cid(1), name="idol", brand="A", kind="idol"),
        Artist(id=cid(2), name="unit", brand="A", kind="unit"),
        Artist(id=cid(3), name="second unit", brand="A", kind="unit"),
        Artist(id=cid(4), name="solo only", brand="B", kind="idol"),
        *(Artist(id=cid(10 + n), name=str(n), brand=f"X{n}", kind="brand") for n in range(9)),
    ]
    sources = build_sources(artists, settings)
    assert [s.key for s in sample_tabs(sources[:8], "singles", 6)] == [f"{cid(2)}:singles", f"{cid(4)}:singles"]
    assert [s.key for s in sample_tabs(sources[:8], "albums", 1)] == [f"{cid(2)}:albums"]
    picked = sample_tabs(sources, "singles", 6)
    assert len(picked) == 6 == len({s.artist.brand for s in picked})
    assert sample_tabs([s for s in sources if s.kind == "search"], "singles", 6) == []


@pytest.mark.parametrize("existing, asked", [
    ({"0:albums", "1:singles"}, ["1:singles", "0:albums"]),
    ({"0:albums"}, ["0:albums"]),  # only albums are known: a guess at singles would tell nothing
    (set(), ["0:singles", "1:singles"]),
    ({"2:singles", "search:THE IDOLM@STER"}, ["0:singles", "1:singles"]),  # (of channels no longer watched)
])
def test_tabs_asked_for_are_the_known_ones(settings, fake_yt, client, existing, asked):
    artists = [Artist(id=cid(n), name=str(n), brand=BRANDS[n], kind="unit") for n in range(2)]
    fake_yt.tabs = {(cid(n), tab): [item(f"MPREb_{n}{tab}", "x")] for n in range(2) for tab in ("singles", "albums")}
    full = {k if k.startswith("search") else f"{cid(k[0])}{k[1:]}" for k in existing}
    result = run_check(client, settings, build_sources(artists, settings), full)
    called = [c[1:] for c in fake_yt.calls if c[0] == "get_artist_albums"]
    assert [(b, p) for b, p in called] == [
        ("MPAD" + cid(k[0]), SORTED_PARAMS[k[2:]]) for k in asked]
    labels = [p.label for p in result.parts]
    assert (SINGLES in labels) is any(k.endswith("singles") for k in asked)
    assert (ALBUMS in labels) is any(k.endswith("albums") for k in asked)


def test_the_real_watchlist_gives_a_small_sample_of_several_brands(settings):
    seen = cli.SeenState.load(ROOT / "state" / "seen.json")
    known = seen.baselined - seen.missing_tabs
    sources = [s for s in build_sources(cli.load_artists(ROOT / "config" / "artists.json"), settings) if s.key in known]
    for tab, limit in (("singles", CHECK_CHANNELS), ("albums", CHECK_ALBUM_TABS)):
        picked = sample_tabs(sources, tab, limit)
        assert len(picked) == limit == len({s.artist.brand for s in picked}) and all(s.is_group for s in picked)


def test_every_combination_of_outcomes_is_told_consistently():
    """The exit code, the marks and the sentences agree, whatever each kind of request did."""
    shapes = [(0, 0, 0), (1, 0, 0), (2, 2, 0), (1, 3, 0), (0, 2, 0), (0, 0, 3), (1, 0, 3), (3, 1, 2)]
    for lists, dates in itertools.product(shapes, shapes):
        for undated in {0, dates[1]}:
            for github in (False, True):
                r = CheckResult(undated=undated)
                for part in r.parts:
                    part.ok, part.failed, part.unclear = 1, 0, 0
                r.singles.ok, r.singles.failed, r.singles.unclear = lists
                r.dates.ok, r.dates.failed, r.dates.unclear = dates
                text = r.conclusion(github=github)

                def says(label, words):
                    return any(f"「{label}」" in s and words in s for s in text.split("。"))

                marks = {p.line()[0] for p in r.parts}
                assert r.works is (not marks & {"❌", "❔"})
                assert text.startswith("通知に必要な情報") is r.works
                assert ("すべて読めました" in text) is (marks == {"✅"})
                assert says(SINGLES, "」を読めませんでした") is (lists[0] == 0 < lists[1])
                assert says(SINGLES, "は、過半数") is (0 < lists[0] < lists[1])
                assert says(SINGLES, "を読めるかは確認") is (lists[0] == 0 == lists[1])
                bad = dates[1] > dates[0]
                assert ("公開日時を確かめずに通知するので" in text) is (bad and undated > 0)
                assert ("その曲を読み直さず" in text) is (r.works and undated > 0)
                assert ("問題ありません" in text) is (r.works and lists[1] + dates[1] > undated)
                assert ("このまま使えます" in text) is (bad and not undated and not dates[0])
                assert ("曲の公開日時は、過半数" in text) is (bad and not undated and dates[0] > 0)
                assert ("より多くの曲が" in text) is (not bad and dates[2] > dates[0])
                assert says("曲の公開日時", "を読めるかは確認") is (dates == (0, 0, 0))
                assert ("GitHub" in text) is github
                assert "。。" not in text and text.endswith("。")


def test_short_reason():
    try:
        try:
            raise KeyError("contents")
        except KeyError as exc:
            raise FetchError("get_album parse error for MPREb_x: KeyError('contents')") from exc
    except FetchError as exc:
        assert short_reason(exc) == "KeyError"
    assert short_reason(PermanentFetchError("HTTP 400: bad")) == "HTTP 400"
    assert short_reason(FetchError("YTMusicServerError: Server returned HTTP 429: Too Many")) == "HTTP 429"
    assert short_reason(IndexError("x")) == "IndexError"


def test_the_workflow_offers_every_mode_it_handles():
    text = (ROOT / ".github" / "workflows" / "imas-ytm-notify.yml").read_text(encoding="utf-8")
    options = [o.strip() for o in re.search(r"options: \[(.*)\]", text).group(1).split(",")]
    cases = re.findall(r"^\s+([a-z*-]+)\)\s+python -m imas_ytm (.+) ;;$", text, re.M)
    assert dict(cases)["check"] == "check"
    assert set(options) == {c for c, _ in cases if c != "*"} | {"run"}
    description = re.search(r'description: "(.*)"', text).group(1)
    assert [d.split(" = ")[0] for d in description.split(" / ")] == options
    for _, command in cases:
        cli.build_parser().parse_args(command.split())  # (exits when the command is unknown)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Disable workflow" in readme and "2. `check`:" in readme and "-m imas_ytm check`" in readme
