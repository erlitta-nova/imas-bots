"""The playlist program against a stand-in for Google's API."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from conftest import NOW, ROOT

from imas_playlist import cli, login
from imas_playlist.api import ApiError, YouTubeApi
from imas_playlist.store import ADDED, FOUND, GIVEN_UP, WAIT, Store, next_reset


class Answer:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body if body is not None else {}

    def json(self):
        return self._body


def refusal(status, reason, message=""):
    return Answer(status, {"error": {"code": status, "message": message, "errors": [{"reason": reason}]}})


class Google:
    """Searches find what is in ``index`` ({word in the query: IDs}); ``fail`` holds answers to give instead."""

    def __init__(self):
        self.index, self.playlist, self.fail = {}, [], {}
        self.queries, self.inserts, self.tokens = [], [], 0
        self.token = Answer(200, {"access_token": "at", "expires_in": 3600})

    def post(self, url, data, timeout):
        self.tokens += 1
        return self.token

    def request(self, method, url, params, json, headers, timeout):
        assert headers["Authorization"] == "Bearer at"
        what = method + " " + url.rsplit("/", 1)[1]
        video = json["snippet"]["resourceId"]["videoId"] if what == "POST playlistItems" else None
        if what == "GET search":
            self.queries.append(params["q"])
        if video:
            self.inserts.append(video)
        for key in (what, video):
            if self.fail.get(key):
                answer = self.fail[key].pop(0)
                if isinstance(answer, Exception):
                    raise answer
                if answer is not None:
                    return answer
        if what == "GET search":
            ids = [i for word, found in self.index.items() if word in params["q"] for i in found]
            return Answer(200, {"items": [{"id": {"videoId": i}} for i in ids]})
        if what == "GET playlistItems":
            return Answer(200, {"items": [1] if params["videoId"] in self.playlist else []})
        if what == "POST playlistItems":
            self.playlist.append(video)
            return Answer(200, {"id": "x"})
        raise AssertionError(what)


@pytest.fixture
def google():
    return Google()


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "playlist.json")
    s.playlist_id = "PLx"
    return s


def note(*songs, title="album", at="2026-12-07T00:00:00Z", year=2026):
    return {f"MPREb_{title}": {"title": title, "at": at, "year": year, "songs": [
        {"title": t, "artists": ["singer (CV.someone)"], "id": i} for t, i in songs]}}


def run(store, google, now=NOW, **config):
    store.start_day(now)
    api = YouTubeApi({"client_id": "c", "client_secret": "s", "refresh_token": "r"}, session=google, sleep=lambda s: None)
    runner = cli.Runner(store, api, cli.Config(**config), now, sleep=lambda s: None)
    runner.run()
    return runner


def status(store):
    return {s["t"]: s["s"] for s in store.songs.values()}


def test_a_song_is_added_when_a_hit_has_its_id(store, google):
    store.take_in(note(("one", "id1"), ("two -x-", "id2")), old=False)
    google.index = {"one": ["cover", "id1"], "two": ["same title, someone else"]}
    run(store, google)
    assert google.queries == ["one singer", "two x singer"]
    assert google.playlist == ["id1"] and status(store) == {"one": ADDED, "two -x-": WAIT}
    run(store, google, NOW + timedelta(minutes=30))  # too soon to search again
    assert len(google.queries) == 2
    google.index["アイドルマスター"] = ["id2"]
    run(store, google, NOW + timedelta(hours=1))
    assert google.queries[2:] == ["two x アイドルマスター"] and google.playlist == ["id1", "id2"]
    google.playlist.clear()  # taken out by the owner: it stays out, also when it is out on another release
    store.take_in(note(("one", "id9"), title="best"), old=False)
    run(store, google, NOW + timedelta(days=9))
    assert google.playlist == []


def test_a_song_by_various_artists_is_searched_for_by_its_release(store, google):
    noted = note(("BLACK LIPS", "id1"), title="BATTLE 11")
    noted["MPREb_BATTLE 11"]["songs"][0]["artists"] = ["Various Artists"]
    store.take_in(noted, old=False)
    run(store, google)
    run(store, google, NOW + timedelta(hours=1))
    assert google.queries == ["BLACK LIPS BATTLE 11", "BLACK LIPS アイドルマスター"]


def test_every_search_for_a_song_is_another_one():
    song = {"t": "one", "r": "album", "a": ["singer (CV.x)"]}
    assert [cli._query({**song, "n": n}) for n in range(3)] == ["one singer", "one アイドルマスター", "one album"]
    assert cli._query({**song, "r": "one", "n": 2}) == "one Topic" and cli._query({**song, "a": []}) == "one album"


def test_one_search_for_an_album(store, google):
    store.take_in(note(*((f"song {n}", f"id{n}") for n in range(4))), old=False)
    google.index = {"album": ["id0", "id1", "id2"], "song 3": ["id3"]}
    run(store, google)
    assert google.queries == ["album", "song 3 singer"] and sorted(google.playlist) == ["id0", "id1", "id2", "id3"]


def test_a_version_on_another_release_counts_too(store, google):
    store.take_in(note(("one", "id1"), title="single"), old=True)
    store.take_in(note(("one", "id2"), title="best"), old=True)
    google.index = {"one": ["id2", "id1"]}
    run(store, google)
    assert google.playlist == ["id2"] and len(store.songs) == 1


def test_a_song_never_found_is_added_by_its_id(store, google):
    store.take_in(note(("new", "id1")), old=False)
    store.take_in(note(("old", "id2"), title="b"), old=True)
    added = {}
    for h in range(24 * 12):
        run(store, google, NOW + timedelta(hours=h))
        for video_id in google.playlist:
            added.setdefault(video_id, h / 24)
    assert 7 < added["id1"] < 9 and 4 <= added["id2"] < 5 and google.playlist == ["id2", "id1"]
    assert sum("new" in q for q in google.queries) == 7 and sum("old" in q for q in google.queries) == 3


def test_failed_searches_do_not_count_as_failed_adds(store, google):
    store.take_in(note(("one", "i1")), old=True)
    song = next(iter(store.songs.values()))
    song.update(n=2, p=9, since="2026-12-01T00:00:00Z")
    store.last_added = "2026-12-05T00:00:00Z"
    google.fail["i1"] = [refusal(403, "forbidden")]
    run(store, google)
    assert song["s"] == FOUND and song["p"] == 1
    run(store, google, NOW + timedelta(hours=3))
    assert google.playlist == ["i1"]


def test_a_song_never_found_whose_ids_are_refused_is_told_once(store, google, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_tell", lambda text: sent.append(text) or True)
    store.take_in(note(("one", "i1")), old=True)
    store.take_in(note(("one", "i2"), title="best"), old=True)
    google.fail = {i: [refusal(404, "videoNotFound")] * 999 for i in ("i1", "i2")}
    for h in range(24 * 25):
        run(store, google, NOW + timedelta(hours=h))
        cli.report(store, {}, NOW + timedelta(hours=h))
    assert status(store) == {"one": GIVEN_UP} and google.inserts == ["i1"] * 5 + ["i2"] * 5 and len(google.queries) == 3
    assert len(sent) == 1 and "one" in sent[0] and "watch?v=i2" in sent[0]
    google.index = {"one": ["i3"]}
    store.take_in(note(("one", "i3"), title="again"), old=False)  # out again
    run(store, google, NOW + timedelta(days=30))
    assert google.playlist == ["i3"] and "direct" not in next(iter(store.songs.values()))


def test_new_songs_come_first_and_old_ones_leave_them_searches(store, google):
    for n in range(6):
        store.take_in(note((f"old {n}", f"o{n}"), title=f"r{n}", year=2010 + n), old=True)
    store.take_in(note(("new", "n1"), title="single"), old=False)
    run(store, google, old_searches_per_day=2)
    assert google.queries == ["new singer", "old 5 singer", "old 4 singer"]
    run(store, google, NOW + timedelta(hours=1), old_searches_per_day=2)
    assert google.queries[3:] == ["new アイドルマスター"]
    run(store, google, NOW + timedelta(days=1), old_searches_per_day=2)  # a new day in California
    assert google.queries[4:] == ["new single", "old 3 singer", "old 2 singer"]


def test_limits_of_a_run_and_of_a_day(store, google):
    for n in range(9):
        store.take_in(note((f"s{n}", f"i{n}"), title=f"r{n}"), old=False)
        google.index[f"s{n}"] = [f"i{n}"]
    run(store, google, max_searches_per_run=4, max_adds_per_run=3)
    assert len(google.queries) == 4 and len(google.playlist) == 3
    run(store, google, max_searches_per_day=5, max_units_per_day=51 * 5)
    assert len(google.queries) == 5 and len(google.playlist) == 5
    run(store, google, max_searches_per_day=5, max_units_per_day=51 * 5)
    assert len(google.queries) == 5 and len(google.playlist) == 5


@pytest.mark.parametrize("answer", [refusal(403, "quotaExceeded"), refusal(429, "RATE_LIMIT_EXCEEDED", "Quota exceeded: queries per day")])
def test_used_up_searches_do_not_stop_the_adding(store, google, answer):
    store.take_in(note(("one", "i1"), title="a"), old=False)
    store.take_in(note(("two", "i2"), title="b", at="2026-12-07T01:00:00Z"), old=False)
    google.index = {"one": ["i1"]}
    google.fail["GET search"] = [None, answer]
    runner = run(store, google)
    assert google.playlist == ["i1"] and not runner.problems and status(store)["two"] == WAIT
    run(store, google, NOW + timedelta(minutes=30))
    assert len(google.queries) == 2
    google.index["two"] = ["i2"]
    run(store, google, next_reset(NOW))
    assert google.playlist == ["i1", "i2"]


def test_used_up_units(store, google):
    store.take_in(note(("one", "i1")), old=False)
    google.index = {"one": ["i1"]}
    google.fail["POST playlistItems"] = [refusal(403, "quotaExceeded")]
    assert not run(store, google).problems and status(store) == {"one": FOUND}
    run(store, google, NOW + timedelta(minutes=30))
    assert len(google.inserts) == 1
    run(store, google, next_reset(NOW))
    assert google.playlist == ["i1"]


def test_an_answer_that_got_lost_does_not_add_a_song_twice(store, google):
    import requests

    store.take_in(note(("one", "i1")), old=False)
    google.index = {"one": ["i1"]}
    google.fail["POST playlistItems"] = [requests.ReadTimeout("x")]
    run(store, google)
    google.playlist.append("i1")  # it had been added all the same
    run(store, google, NOW + timedelta(hours=2))
    assert google.playlist == ["i1"] and google.inserts == ["i1"] and status(store) == {"one": ADDED}


def test_one_song_that_always_fails_does_not_block_the_others(store, google):
    store.take_in(note(("bad", "bad"), ("good", "good")), old=False)
    google.index = {"bad": ["bad"], "good": ["good"]}
    google.fail["bad"] = [refusal(500, "backendError")] * 50
    run(store, google)
    assert google.playlist == ["good"]
    google.fail = {}
    google.fail["GET search"] = [refusal(503, "backendError")]
    store.take_in(note(("x", "x"), title="b"), old=False)
    store.take_in(note(("y", "y"), title="c", at="2026-12-07T09:00:00Z"), old=False)
    google.index = {"y": ["y"]}
    assert "passing" in run(store, google, NOW + timedelta(minutes=30)).problems
    run(store, google, NOW + timedelta(minutes=60))
    assert "y" in google.playlist


def test_a_video_that_cannot_be_added(store, google):
    store.take_in(note(("one", "i1")), old=False)
    store.take_in(note(("one", "i2"), title="best"), old=False)
    google.index = {"one": ["i1", "i2"]}
    google.fail["i1"] = [refusal(404, "videoNotFound")] * 5
    for day in range(6):
        assert not run(store, google, NOW + timedelta(days=day)).problems
    assert google.playlist == ["i2"]  # its version on another release

    google.fail["i3"] = [refusal(400, "failedPrecondition")] * 5
    store.take_in(note(("three", "i3"), title="c"), old=False)
    google.index["three"] = ["i3"]
    for day in range(10, 16):
        run(store, google, NOW + timedelta(days=day))
    assert status(store)["three"] == GIVEN_UP


@pytest.mark.parametrize("reason, http", [("playlistNotFound", 404), ("playlistContainsMaximumNumberOfVideos", 403),
                                          ("authError", 401)])
def test_problems_of_the_playlist_are_not_held_against_songs(store, google, reason, http, monkeypatch):
    store.take_in(note(("one", "i1")), old=False)
    google.index = {"one": ["i1"]}
    google.fail["POST playlistItems"] = [refusal(http, reason)] * 9
    sent = []
    monkeypatch.setattr(cli, "_tell", lambda text: sent.append(text) or True)
    for n in range(9):
        now = NOW + timedelta(minutes=30 * n)
        runner = run(store, google, now)
        cli.report(store, runner.problems, now)
        assert list(runner.problems) == [reason]
    assert len(sent) == 1 and status(store) == {"one": FOUND}


def test_a_403_about_one_video_and_about_all(store, google):
    store.take_in(note(("bad", "bad"), ("good", "good")), old=False)
    google.index = {"bad": ["bad"], "good": ["good"]}
    google.fail["bad"] = [refusal(403, "forbidden")] * 99
    assert not run(store, google).problems and google.playlist == ["good"]
    for h in range(1, 24 * 14):
        if h == 100:  # (while nothing else can be added, it may not be about this song)
            google.index["later"] = ["later"]
            store.take_in(note(("later", "later"), title="c"), old=False)
        assert not run(store, google, NOW + timedelta(hours=h)).problems
    assert status(store)["bad"] == GIVEN_UP and google.inserts.count("bad") == 10

    google.fail = {"POST playlistItems": [refusal(403, "forbidden")] * 999}
    store.take_in(note(*((f"s{n}", f"i{n}") for n in range(4)), title="b"), old=False)
    google.index = {"b": [f"i{n}" for n in range(4)]}
    problems = [run(store, google, NOW + timedelta(days=20, hours=h)).problems for h in range(24 * 14)]
    assert "forbidden" in problems[0] and GIVEN_UP not in [status(store)[f"s{n}"] for n in range(4)]


def test_refused_ids_are_not_noted_again(store, google):
    pools = [note(("one", "i1"), title="a"), note(("one", "i2"), title="b")]
    google.index = {"one": ["i1", "i2"]}
    google.fail = {i: [refusal(404, "videoNotFound")] * 999 for i in ("i1", "i2")}
    for h in range(24 * 30):
        for pool in pools:
            store.take_in(pool, old=False)
        run(store, google, NOW + timedelta(hours=h))
    assert status(store)["one"] == GIVEN_UP and google.inserts.count("i1") == google.inserts.count("i2") == 5


def test_a_song_credited_differently_is_known_by_its_id(store, google):
    store.take_in(note(("one", "i1")), old=False)
    google.index = {"one": ["i1"]}
    run(store, google)
    google.playlist.clear()
    other = note(("one", "i1"), title="best")
    other["MPREb_best"]["songs"][0]["artists"] = ["unit", "singer"]
    store.take_in(other, old=False)
    run(store, google, NOW + timedelta(days=1))
    assert google.playlist == [] and len(store.songs) == 1


def test_a_run_stopped_midway_keeps_what_it_did(store, google):
    store.take_in(note(("one", "i1")), old=False)
    google.index = {"one": ["i1"]}
    google.playlist.append("i1")
    run(store, google)
    saved = Store(store.path)
    assert status(saved) == {"one": ADDED} and saved.used("searches") == 1 and saved.used("units") == 1


def test_another_playlist(store, monkeypatch, tmp_path):
    class Api:
        def own_playlists(self):
            return {"PLnew": "new"}

    monkeypatch.setattr(cli, "_api", lambda: Api())
    store.take_in(note(("one", "i1")), old=False)
    next(iter(store.songs.values())).update(s=ADDED, id="i1")
    store.save()
    args = ["--state-dir", str(tmp_path), "use", "https://music.youtube.com/playlist?list=PLnew&si=x"]
    assert cli.main(args) == 0 and status(Store(store.path)) == {"one": ADDED}
    assert Store(store.path).playlist_id == "PLnew"
    assert cli.main([*args, "--copy"]) == 0 and status(Store(store.path)) == {"one": FOUND}
    assert cli.main([*args[:-1], "PLother"]) == cli.EXIT_CONFIG


def test_a_permission_that_ended(store, google):
    store.take_in(note(("one", "i1")), old=False)
    google.token = Answer(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
    assert list(run(store, google).problems) == ["login"] and status(store) == {"one": WAIT}


def test_a_passing_problem_is_told_after_a_day(store, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_tell", lambda text: sent.append(text) or True)
    for h in range(0, 30):
        cli.report(store, {"passing": "p"}, NOW + timedelta(hours=h))
    assert len(sent) == 1
    cli.report(store, {}, NOW + timedelta(hours=31))
    cli.report(store, {"passing": "p"}, NOW + timedelta(hours=60))
    assert len(sent) == 1


def test_days_are_counted_in_california():
    assert next_reset(datetime(2026, 12, 8, 7, 59, tzinfo=timezone.utc)) == datetime(2026, 12, 8, 8, tzinfo=timezone.utc)
    assert next_reset(datetime(2026, 7, 8, 7, 0, tzinfo=timezone.utc)) == datetime(2026, 7, 9, 7, tzinfo=timezone.utc)


def test_the_command_keeps_what_it_did(tmp_path, google, monkeypatch):
    monkeypatch.setattr(cli, "_api", lambda: YouTubeApi({"client_id": "c", "client_secret": "s", "refresh_token": "r"},
                                                       session=google, sleep=lambda s: None))
    monkeypatch.setattr(cli, "_tell", lambda text: True)
    args = ["--state-dir", str(tmp_path)]
    assert cli.main([*args, "run"]) == cli.EXIT_CONFIG  # no playlist yet
    store = Store(tmp_path / "playlist.json")
    store.playlist_id = "PLx"
    store.save()
    for name, noted in (("songs_pool.json", note(("one", "i1"))), ("songs_existing.json", note(("two", "i2"), title="b"))):
        (tmp_path / name).write_text(json.dumps({"version": 1, "releases": noted}), encoding="utf-8")
    google.index = {"one": ["i1"], "two": ["i2"]}
    assert cli.main([*args, "run"]) == 0 and google.playlist == ["i1", "i2"]
    google.playlist.clear()
    assert cli.main([*args, "run"]) == 0 and google.playlist == []
    assert cli.main([*args, "status", "--missing"]) == 0


def test_it_does_not_use_ytmusicapi():
    """The program that uses the official API is kept apart from the unofficial library."""
    code = "import imas_playlist.cli, sys; sys.exit('ytmusicapi' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode == 0


def test_login(tmp_path, monkeypatch, capsys):
    path = tmp_path / "google.json"
    monkeypatch.setattr("builtins.input", lambda prompt: "x.apps.googleusercontent.com")
    monkeypatch.setattr(login.getpass, "getpass", lambda prompt: "secret")
    shown = threading.Event()
    urls, exchanged = [], []

    def fake_print(*args, **kw):
        if str(args[0]).startswith(login.AUTH_URL):
            urls.append(str(args[0]))
            shown.set()

    monkeypatch.setattr(login, "print", fake_print, raising=False)

    class Session:
        def post(self, url, data, timeout):
            exchanged.append(data)
            return Answer(200, {"access_token": "a", "refresh_token": "rt", "scope": login.SCOPE})

    def browser():
        shown.wait(10)
        q = {k: v[0] for k, v in parse_qs(urlsplit(urls[0]).query).items()}
        for query in ("?code=evil&state=wrong", f"?code=good&state={q['state']}"):
            try:
                urllib.request.urlopen(q["redirect_uri"] + "/" + query, timeout=10).read()
            except urllib.error.HTTPError:
                pass

    thread = threading.Thread(target=browser)
    thread.start()
    login.login(path, port=0, wait_sec=20, session=Session())
    thread.join()
    assert exchanged[0]["code"] == "good" and login._challenge(exchanged[0]["code_verifier"]) in urls[0]
    assert login.load_credentials(path)["refresh_token"] == "rt"
    assert "secret" not in urls[0]


def test_login_says_so_when_its_port_is_taken(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "login", lambda path: login.login(path, port=taken.server_address[1]))
    monkeypatch.setattr(login._Server, "allow_reuse_address", False)
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked before the port was checked"))
    monkeypatch.setenv("IMAS_BOTS_GOOGLE", str(tmp_path / "google.json"))
    with login._Server(("127.0.0.1", 0), login._Handler) as taken:
        assert cli.main(["login"]) == cli.EXIT_CONFIG


def test_a_refused_request_does_not_show_the_token():
    import requests

    class Session:
        def post(self, url, data, timeout):
            raise requests.ConnectionError(str(data))

    api = YouTubeApi({"client_id": "c", "client_secret": "SECRET", "refresh_token": "RT"}, session=Session())
    with pytest.raises(ApiError) as err:
        api.search("x")
    assert "SECRET" not in str(err.value) and err.value.passing
