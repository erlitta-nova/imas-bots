"""The songs noted for the playlist: which tracks, and with which IDs."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import NOW, album, item
from test_detector import UNIT
from test_hardening import cli_env  # noqa: F401
from test_server import posted, server  # noqa: F401

from imas_ytm import cli
from imas_ytm.models import Release, Track
from imas_ytm.pool import GIVE_UP, SongPool
from imas_ytm.songs import song_key, why_not

ATV, OMV = "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"


@pytest.mark.parametrize("title, why", [
    ("Naraku (Game Size)", "game"), ("GOIN'!!! (GAME VERSION)", "game"), ("灼熱にて純情(wii-wii-woo) [GAME VERSION]", "game"),
    ("HALLOWEEN GAME (GAME VERSION)", "game"), ("Karma（ゲームサイズ）", "game"), ("X -game ver.-", "game"),
    ("HALLOWEEN GAME", None), ("LOVE is GAME", None), ("パーフェクトゲーム", None),
    ("VEIL [Instrumental]", "off vocal"), ("リンク(off vocal ver.)", "off vocal"), ("愛なんですよ (Off Voice)", "off vocal"),
    ("スタートライン -off vocal ver.-", "off vocal"), ("ジュビリー (M@STER VERSION) オリジナル・カラオケ", "off vocal"),
    ("Migratory Echoes (アンティーカ Ver. [Off Vocal])", "off vocal"), ("ORIGINAL COVER INST Ver.", "off vocal"),
    ("リンク (Inst.)", "off vocal"), ("リンク（インスト）", "off vocal"), ("リンク ～オフボーカル～", "off vocal"),
    ("Love is [Un] Dead -Voice Drama-", "spoken"), ("ボイスドラマ「夏」", "spoken"),
    ("マイドラマティックヒロイン", None), ("穴【ドラマ用BGM】", None), ("つよつよ最強エクササイズ", None),
    ("A New Voice", None), ("Study Equal Magic! (S.E.M Ver.)", None), ("Reason!! (TV Size)", None),
    ("レッド・ソール (THE IDOLM@STER 20th Anniversary Piano Arrange Version)", None), ("アワスト配信用BGM1", None),
    ("Constant Instinct", None), ("", "untitled"),
])
def test_which_tracks(title, why):
    assert why_not(title) == why


def test_the_same_song_on_two_releases():
    assert song_key("おねだり Shall We 〜?", ["a (CV.b)", "c"]) == song_key("おねだり Shall We 〜？", ["c", "a（CV.b）"])
    assert song_key("UNION!!", ["a"]) != song_key("UNION!!", ["b"]) and song_key("!!", []) != song_key("??", [])


def release(*tracks, bid="MPREb_a"):
    return Release(browse_id=bid, title="release", kind="EP", year=2026, artists=[{"name": "unit", "id": None}],
                   brand="SHINY", tracks=list(tracks), audio_playlist_id="OLAK5uy_a")


def test_the_song_is_noted_instead_of_its_music_video(tmp_path, client, fake_yt):
    pool = SongPool(tmp_path / "p.json")
    pool.add(release(Track("lead", video_id="mv", video_type=OMV), Track("b", video_id="b", video_type=ATV, artists=["x"]),
                     Track("lead (Off Vocal)", video_id="ov", video_type=ATV)), NOW)
    asked = []
    lists = [None, {"tracks": [{"title": "lead", "videoId": "song", "videoType": ATV}, {"title": "b", "videoId": "b", "videoType": ATV},
                               {"title": "lead (Off Vocal)", "videoId": "ov", "videoType": ATV}]}]

    def get_playlist(playlist_id, limit):
        asked.append(playlist_id)
        answer = lists.pop(0)
        if answer is None:
            raise KeyError("contents")
        return answer

    fake_yt.get_playlist = get_playlist
    pool.resolve(client, NOW)  # fails
    pool.resolve(client, NOW + timedelta(minutes=30))  # too soon
    assert [s["id"] for s in pool.releases["MPREb_a"]["songs"]] == ["b"] and len(asked) == 1
    pool.save()
    pool = SongPool(tmp_path / "p.json")
    pool.resolve(client, NOW + timedelta(hours=2))
    entry = pool.releases["MPREb_a"]
    assert [(s["title"], s["artists"], s["id"]) for s in entry["songs"]] == [("b", ["x"], "b"), ("lead", ["unit"], "song")]
    assert "todo" not in entry and "list" not in entry


def test_without_a_song_the_music_video_is_noted_in_the_end(tmp_path, client, fake_yt):
    pool = SongPool(tmp_path / "p.json")
    pool.add(release(Track("lead", video_id="mv", video_type=OMV), Track("gone")), NOW)
    fake_yt.get_playlist = lambda playlist_id, limit: {"tracks": []}
    pool.resolve(client, NOW)
    pool.prune(NOW + timedelta(days=400))
    assert pool.releases["MPREb_a"]["songs"] == [] and len(pool.releases["MPREb_a"]["todo"]) == 2
    pool.resolve(client, NOW + GIVE_UP)
    assert [s["id"] for s in pool.releases["MPREb_a"]["songs"]] == ["mv"]
    pool.prune(NOW + timedelta(days=400))
    assert pool.releases == {}


def test_lookups_stop_when_youtube_music_does_not_answer(tmp_path, client, fake_yt):
    pool = SongPool(tmp_path / "p.json")
    for n in range(9):
        pool.add(release(Track("lead", video_id="mv", video_type=OMV), bid=f"MPREb_{n}"), NOW)
    asked = []

    def get_playlist(playlist_id, limit):
        asked.append(playlist_id)
        raise KeyError("contents")

    fake_yt.get_playlist = get_playlist
    pool.resolve(client, NOW)
    assert len(asked) == 2
    pool.resolve(client, NOW)
    assert len(asked) == 4 and sum("asked" in e for e in pool.releases.values()) == 4  # others than before


def test_the_lead_song_of_a_run_is_looked_up_after_the_notification(server):  # noqa: F811
    fake, args, state = server
    fake.albums["MPREb_new"]["tracks"][0]["videoType"] = OMV
    order = []

    def get_playlist(playlist_id, limit):
        order.append((posted(), json.loads((state / "seen.json").read_text(encoding="utf-8"))["releases"]["MPREb_new"]["s"]))
        return {"tracks": [{"title": "brand new", "videoId": "song", "videoType": ATV}]}

    fake.get_playlist = get_playlist
    fake.song_extra = [{"title": "brand new", "videoId": "song", "videoType": ATV, "album": {"id": "MPREb_new"}}]
    fake.songs["song"] = fake.songs["v_MPREb_new"]
    assert cli.main([*args, "run", "--all"]) == 0
    assert order == [(["brand new"], "notified")]
    noted = json.loads((state / "songs_pool.json").read_text(encoding="utf-8"))["releases"]["MPREb_new"]
    assert [s["id"] for s in noted["songs"]] == ["song"] and "todo" not in noted


def test_an_existing_release_found_by_a_search(server):  # noqa: F811
    """Its title does not say IM@S, but a watched channel is credited (世界一可愛い私 by 初星学園)."""
    fake, args, state = server
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    credits = {"MPREb_s1": [{"name": UNIT.name, "id": UNIT.id}, {"name": "composer", "id": None}],
               "MPREb_s2": [{"name": "namesake", "id": UNIT.id}], "MPREb_s3": [{"name": "someone", "id": "UCsomeone"}]}
    seen["releases"] = {}
    for bid, credit in credits.items():
        seen["releases"][bid] = {"t": bid, "s": "stale", "d": "2026-12-08", "v": "search:THE IDOLM@STER"}
        fake.albums[bid] = album(bid, "a plain title", credit)
    fake.albums["MPREb_s1"]["tracks"][0]["videoType"] = OMV
    fake.get_playlist = lambda playlist_id, limit: {"tracks": []}
    (state / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
    assert cli.main([*args, "pool-existing", "--limit", "2"]) == 0 and cli.main([*args, "pool-existing", "--limit", "2"]) == 0
    noted = json.loads((state / "songs_existing.json").read_text(encoding="utf-8"))["releases"]
    # (without an Art Track on an old release: its music video)
    assert {b: [s["id"] for s in e["songs"]] for b, e in noted.items()} == {"MPREb_s1": ["v_MPREb_s1"], "MPREb_s2": [], "MPREb_s3": []}


def test_a_run_notes_the_songs_it_announces(server):  # noqa: F811
    fake, args, state = server
    fake.albums["MPREb_new"]["tracks"].append({"title": "brand new (Off Vocal)", "videoId": "v2", "videoType": ATV})
    assert cli.main([*args, "run", "--all"]) == 0
    noted = json.loads((state / "songs_pool.json").read_text(encoding="utf-8"))["releases"]
    assert list(noted) == ["MPREb_new"] and [s["id"] for s in noted["MPREb_new"]["songs"]] == ["v_MPREb_new"]


def test_a_failure_to_note_songs_does_not_hold_the_notification_back(server, monkeypatch):  # noqa: F811
    fake, args, state = server

    def broken(*a):
        raise OSError("no")

    monkeypatch.setattr(cli, "note_new_songs", broken)
    assert cli.main([*args, "run", "--all"]) == cli.EXIT_UNHEALTHY
    assert posted() == ["brand new"]


def test_existing_songs(server):  # noqa: F811
    fake, args, state = server
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    me = [{"name": UNIT.name, "id": UNIT.id}]
    for bid, status in (("MPREb_ualb", "baseline"), ("MPREb_not", "filtered"), ("MPREb_other", "stale"), ("MPREb_bad", "stale")):
        seen["releases"][bid] = {"t": bid, "s": status, "d": "2026-12-08", "v": f"{UNIT.id}:albums"}
        fake.albums[bid] = album(bid, bid, me if bid != "MPREb_other" else [{"name": "someone else", "id": UNIT.id}])
    fake.albums["MPREb_ualb"]["tracks"].append({"title": "cannot be played", "videoId": None})
    del fake.albums["MPREb_bad"]
    (state / "seen.json").write_text(json.dumps(seen), encoding="utf-8")
    before = (state / "seen.json").read_bytes()
    assert cli.main([*args, "pool-existing"]) == 0
    noted = json.loads((state / "songs_existing.json").read_text(encoding="utf-8"))["releases"]
    assert {b: [s["id"] for s in e["songs"]] for b, e in noted.items()} == {"MPREb_ualb": ["v_MPREb_ualb"], "MPREb_other": [], "MPREb_bad": []}
    assert (state / "seen.json").read_bytes() == before
    fake.calls.clear()
    assert cli.main([*args, "pool-existing"]) == 0 and fake.count("get_album") == 0  # (the one that failed: tomorrow)
