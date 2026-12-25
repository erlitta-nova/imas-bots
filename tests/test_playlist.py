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
from imas_playlist.store import ADDED, GIVEN_UP, WAIT, Store, next_reset


class Answer:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body if body is not None else {}

    def json(self):
        return self._body


def refusal(status, reason, message=""):
    return Answer(status, {"error": {"code": status, "message": message, "errors": [{"reason": reason}]}})


class Google:
    """``fail`` holds answers to give instead: {request or video ID: [answers]}."""

    def __init__(self):
        self.playlist, self.fail = [], {}
        self.inserts, self.tokens = [], 0
        self.token = Answer(200, {"access_token": "at", "expires_in": 3600})

    def post(self, url, data, timeout):
        self.tokens += 1
        return self.token

    def request(self, method, url, params, json, headers, timeout):
        assert headers["Authorization"] == "Bearer at"
        what = method + " " + url.rsplit("/", 1)[1]
        video = json["snippet"]["resourceId"]["videoId"] if what == "POST playlistItems" else None
        if video:
            self.inserts.append(video)
        for key in (what, video):
            if self.fail.get(key):
                answer = self.fail[key].pop(0)
                if isinstance(answer, Exception):
                    raise answer
                if answer is not None:
                    return answer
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


def test_songs_are_added_by_their_ids(store, google):
    store.take_in(note(("one", "id1"), ("two", "id2")), old=False)
    run(store, google)
    assert google.playlist == ["id1", "id2"] and status(store) == {"one": ADDED, "two": ADDED}
    google.playlist.clear()  # taken out by the owner: they stay out, also when one is out on another release
    store.take_in(note(("one", "id9"), title="best"), old=False)
    run(store, google, NOW + timedelta(days=9))
    assert google.playlist == []


def test_the_same_song_on_two_releases_is_added_once(store, google):
    store.take_in(note(("one", "id1"), title="single"), old=True)
    store.take_in(note(("one", "id2"), title="best"), old=True)
    run(store, google)
    assert google.playlist == ["id1"] and len(store.songs) == 1


def test_new_songs_come_first_then_the_latest_years(store, google):
    for n in range(3):
        store.take_in(note((f"old {n}", f"o{n}"), title=f"r{n}", year=2010 + n), old=True)
    store.take_in(note(("undated", "o9"), title="u", year=None), old=True)
    store.take_in(note(("new", "n1"), title="single"), old=False)
    run(store, google)
    assert google.playlist == ["n1", "o2", "o1", "o0", "o9"]


def test_limits_of_a_run_and_of_a_day(store, google):
    store.take_in(note(*((f"s{n}", f"i{n}") for n in range(9))), old=False)
    run(store, google, max_adds_per_run=3)
    assert len(google.playlist) == 3
    run(store, google, max_units_per_day=51 * 5)
    run(store, google, max_units_per_day=51 * 5)
    assert len(google.playlist) == 5
    run(store, google, next_reset(NOW), max_units_per_day=51 * 5)
    assert len(google.playlist) == 9


def test_old_songs_leave_units_for_new_ones(store, google):
    store.take_in(note(*((f"old {n}", f"o{n}") for n in range(9))), old=True)
    run(store, google, max_units_per_day=51 * 5, units_for_new_songs=51 * 2)
    assert len(google.playlist) == 3
    store.take_in(note(("new", "n1"), title="single"), old=False)
    run(store, google, NOW + timedelta(hours=1), max_units_per_day=51 * 5, units_for_new_songs=51 * 2)
    assert google.playlist[3:] == ["n1"]


def test_songs_that_fail_do_not_block_the_queue(store, google):
    store.take_in(note(*((f"a{n:03}", f"bad{n}") for n in range(200))), old=True)
    store.take_in(note(*((f"b{n}", f"good{n}") for n in range(5)), title="z"), old=True)
    google.fail = {f"bad{n}": [refusal(403, "forbidden")] * 99 for n in range(200)}
    for h in range(0, 24 * 5):
        run(store, google, NOW + timedelta(hours=h))
    assert len(google.playlist) == 5


@pytest.mark.parametrize("answer", [refusal(403, "quotaExceeded"), refusal(429, "RATE_LIMIT_EXCEEDED", "Quota exceeded: queries per day")])
def test_used_up_units(store, google, answer):
    store.take_in(note(("one", "i1")), old=False)
    google.fail["POST playlistItems"] = [answer]
    assert not run(store, google).problems and status(store) == {"one": WAIT}
    run(store, google, NOW + timedelta(minutes=30))
    assert len(google.inserts) == 1
    run(store, google, next_reset(NOW))
    assert google.playlist == ["i1"]


def test_a_record_from_when_songs_were_searched_for(tmp_path, google):
    base = {"a": ["x"], "r": "r", "y": 2026, "at": "2026-12-25T00:00:00Z", "old": True}
    songs = {"done": {**base, "t": "done", "ids": ["d1", "d2"], "id": "d2", "s": "added", "on": "2026-12-25T01:00:00Z"},
             "found": {**base, "t": "found", "ids": ["f1", "f2"], "id": "f2", "s": "found"},
             "missed": {**base, "t": "missed", "ids": ["m1"], "n": 2, "next": "2026-12-28T00:00:00Z", "s": "wait"}}
    path = tmp_path / "playlist.json"
    path.write_text(json.dumps({"version": 1, "playlist_id": "PLx", "songs": songs, "albums": ["r"],
                                "day": {"date": "2026-12-24", "searches": 13, "units": 1020}, "told": {}}), encoding="utf-8")
    run(Store(path), google, datetime(2026, 12, 25, 3, tzinfo=timezone.utc))
    assert google.playlist == ["f2", "m1"]
    saved = Store(path)
    assert set(status(saved).values()) == {ADDED} and saved.used("units") == 1020 + 102


def test_an_answer_that_got_lost_does_not_add_a_song_twice(store, google):
    import requests

    store.take_in(note(("one", "i1")), old=False)
    google.fail["POST playlistItems"] = [requests.ReadTimeout("x")]
    run(store, google)
    google.playlist.append("i1")  # it had been added all the same
    run(store, google, NOW + timedelta(hours=2))
    assert google.playlist == ["i1"] and google.inserts == ["i1"] and status(store) == {"one": ADDED}


def test_one_song_that_always_fails_does_not_block_the_others(store, google):
    store.take_in(note(("bad", "bad"), ("good", "good")), old=False)
    google.fail["bad"] = [refusal(500, "backendError")] * 99
    assert not run(store, google).problems and google.playlist == ["good"]
    for h in range(24 * 14):
        if h == 100:
            store.take_in(note(("later", "later"), title="c"), old=False)
        run(store, google, NOW + timedelta(hours=h))
    assert status(store)["bad"] == GIVEN_UP and google.inserts.count("bad") == 10


def test_a_refused_id_is_replaced_by_that_of_another_release(store, google, monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_tell", lambda text: sent.append(text) or True)
    pools = [note(("one", "i1"), title="a"), note(("one", "i2"), title="b")]
    google.fail = {i: [refusal(404, "videoNotFound")] * 999 for i in ("i1", "i2")}
    for h in range(24 * 25):
        for pool in (*pools, note((f"other {h // 24}", f"o{h // 24}"), title="c")):  # (other songs can be added)
            store.take_in(pool, old=False)
        run(store, google, NOW + timedelta(hours=h))
        cli.report(store, {}, NOW + timedelta(hours=h))
    assert status(store)["one"] == GIVEN_UP and google.inserts.count("i1") == google.inserts.count("i2") == 5
    assert len(sent) == 1 and "one" in sent[0] and "watch?v=i1" in sent[0]
    store.take_in(note(("one", "i3"), title="again"), old=False)  # out again
    run(store, google, NOW + timedelta(days=30))
    assert "i3" in google.playlist


@pytest.mark.parametrize("answer", [refusal(403, "forbidden"), refusal(400, "invalidSnippet"), refusal(500, "backendError")])
def test_no_song_is_given_up_while_none_can_be_added(store, google, answer):
    store.take_in(note(*((f"s{n}", f"i{n}") for n in range(1, 5))), old=False)
    store.take_in(note(("first", "i0"), title="a", at="2026-12-06T00:00:00Z"), old=False)
    google.fail["POST playlistItems"] = [None] + [answer] * 9999  # it breaks down in the middle of a run
    for h in range(24 * 20):
        run(store, google, NOW + timedelta(hours=h))
    assert list(status(store).values()).count(WAIT) == 4
    google.fail = {}
    run(store, google, NOW + timedelta(days=22))
    assert len(google.playlist) == 5


@pytest.mark.parametrize("reason, http", [("playlistNotFound", 404), ("playlistContainsMaximumNumberOfVideos", 403),
                                          ("authError", 401)])
def test_problems_of_the_playlist_are_not_held_against_songs(store, google, reason, http, monkeypatch):
    store.take_in(note(("one", "i1")), old=False)
    google.fail["POST playlistItems"] = [refusal(http, reason)] * 9
    sent = []
    monkeypatch.setattr(cli, "_tell", lambda text: sent.append(text) or True)
    for n in range(9):
        now = NOW + timedelta(minutes=30 * n)
        runner = run(store, google, now)
        cli.report(store, runner.problems, now)
        assert list(runner.problems) == [reason]
    assert len(sent) == 1 and status(store) == {"one": WAIT}


def test_a_song_credited_differently_is_known_by_its_id(store, google):
    store.take_in(note(("one", "i1")), old=False)
    run(store, google)
    google.playlist.clear()
    other = note(("one", "i1"), title="best")
    other["MPREb_best"]["songs"][0]["artists"] = ["unit", "singer"]
    store.take_in(other, old=False)
    run(store, google, NOW + timedelta(days=1))
    assert google.playlist == [] and len(store.songs) == 1


def test_a_run_stopped_midway_keeps_what_it_did(store, google):
    store.take_in(note(("one", "i1")), old=False)
    google.playlist.append("i1")
    run(store, google)
    saved = Store(store.path)
    assert status(saved) == {"one": ADDED} and saved.used("units") == 1


def test_another_playlist(store, monkeypatch, tmp_path):
    class Api:
        def own_playlists(self):
            return {"PLnew": "new"}

    monkeypatch.setattr(cli, "_api", lambda: Api())
    store.take_in(note(("one", "i1")), old=False)
    next(iter(store.songs.values())).update(s=ADDED)
    store.save()
    args = ["--state-dir", str(tmp_path), "use", "https://music.youtube.com/playlist?list=PLnew&si=x"]
    assert cli.main(args) == 0 and status(Store(store.path)) == {"one": ADDED}
    assert Store(store.path).playlist_id == "PLnew"
    assert cli.main([*args, "--copy"]) == 0 and status(Store(store.path)) == {"one": WAIT}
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
        api.contains("PLx", "x")
    assert "SECRET" not in str(err.value) and err.value.passing
