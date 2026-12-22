"""Regression tests for the findings of the sixth review round."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, album, artist, item
from test_detector import UNIT, _baselined, artist_sources, run
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, cli_env, tab_sources  # noqa: F401
from test_round4 import clock, finish_seed, give_everyone_a_catalog, load, tracks_of  # noqa: F401

import imas_ytm.cli as cli
from imas_ytm.detector import POLL_BREAKER
from imas_ytm.state import ScheduleState, SeenState, iso
from imas_ytm.webhook import PayloadError, WebhookError
from imas_ytm.ytm_client import FetchError, YTMClient

ATV, OMV = "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"
ALERT = "https://discord.com/api/webhooks/2/alert"
SERVER_ERROR = YTMusicServerError("Server returned HTTP 503: Service Unavailable.")
DEAD = {"playabilityStatus": {"status": "ERROR", "reason": "Video unavailable"}}


def credit(a):
    return [{"name": a.name, "id": a.id}]


def trk(video_id, kind=ATV):
    return {"title": video_id, "videoId": video_id, "videoType": kind}


def ago(**kw) -> str:
    return (NOW - timedelta(**kw)).isoformat()


def player(fake, *, down=None, dead=(), fail=()):
    """get_song: everything fails while down["on"]; ``dead`` answer a removed-video response, ``fail``
    raise a server error (both sets can be changed by the test)."""
    original = fake.get_song

    def get_song(video_id):
        if (down and down["on"]) or video_id in fail:
            raise SERVER_ERROR
        if video_id in dead:
            return DEAD
        return original(video_id)

    fake.get_song = get_song


# --- SMS6-1 / SMS6-3 / E2E6-3: the poll breaker ---------------------------------------------------------------
def test_seed_resume_trips_the_breaker_on_sources_that_keep_failing(settings, client, fake_yt):
    seen, schedule = SeenState(), ScheduleState()
    srcs = tab_sources(settings, IDOLS, "singles")
    for s in srcs:
        schedule.get(s.key)["errors"] = 1
        fake_yt.tabs[(s.artist.id, "singles")] = SERVER_ERROR
    det, _ = run(settings, client, seen, schedule, IDOLS, sources=srcs, seed=True)
    assert len(det.report.breaker_untried) == len(srcs) - POLL_BREAKER


def test_total_block_trips_the_breaker_although_every_source_was_failing_before(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, *IDOLS], {})
    srcs = artist_sources(settings, [UNIT, *IDOLS])
    for s in srcs:
        schedule.get(s.key)["errors"] = 2
        fake_yt.tabs[(s.artist.id, s.tab)] = SERVER_ERROR
    det, _ = run(settings, client, seen, schedule, [UNIT, *IDOLS], sources=srcs)
    assert len(det.report.breaker_untried) == len(srcs) - POLL_BREAKER
    assert det.report.repeat_failures == len(srcs)  # none of them is news
    assert any(e.startswith(f"{POLL_BREAKER} consecutive failures") for e in det.report.errors)
    assert det.report.poll_unhealthy


# --- SMS6-2: a tab type answering errors is reported for as long as it lasts ------------------------------------
def test_albums_tabs_failing_for_a_day_keep_the_run_unhealthy(settings, client, fake_yt):
    artists = [UNIT, *IDOLS]
    for a in artists:
        fake_yt.tabs[(a.id, "albums")] = [item(f"MPREb_al_{a.id}", "album", year=2020, kind="アルバム")]
    seen, schedule, _ = _baselined(settings, client, fake_yt, artists, {})
    albums = tab_sources(settings, artists, "albums")
    for s in albums:
        schedule.get(s.key).update(last=iso(NOW - timedelta(hours=2)), errors=1)
        fake_yt.tabs[(s.artist.id, "albums")] = YTMusicServerError("Server returned HTTP 400: Bad Request.")
    polled = [*tab_sources(settings, artists[:4], "singles"), *albums[:3]]
    det, _ = run(settings, client, seen, schedule, artists, sources=polled)
    assert det.report.repeat_failures == 3 and det.report.failing_tab_types == ["albums"]
    assert det.report.poll_unhealthy
    for s in albums:
        fake_yt.tabs[(s.artist.id, "albums")] = [item(f"MPREb_al_{s.artist.id}", "album", year=2020, kind="アルバム")]
    det, _ = run(settings, client, seen, schedule, artists, sources=polled, now=NOW + timedelta(hours=1))
    assert not det.report.failing_tab_types and not det.report.poll_unhealthy  # recovered at once


# --- ARF6-1 / SM5-2 / NB-G: a music video is judged by its song version --------------------------------------------
def test_music_video_of_an_old_single_does_not_announce_it(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=30))
    newcomer = artist(95, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_old1", "older single")]
    fake_yt.albums["MPREb_old1"] = album("MPREb_old1", "older single", credit(newcomer),
                                         tracks=[trk("lead_mv", OMV), trk("bside"), trk("inst")])
    fake_yt.pairs["lead_mv"] = "lead_song"
    fake_yt.songs.update(lead_mv=ago(days=5), lead_song=ago(days=40), bside=ago(days=40), inst=ago(days=40))
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_relinked", "relinked single"), cat]
    fake_yt.albums["MPREb_relinked"] = album("MPREb_relinked", "relinked single", UNIT_CREDIT,
                                             tracks=[trk("r_mv", OMV), trk("r_b")])
    fake_yt.pairs["r_mv"] = "r_song"
    fake_yt.songs.update(r_mv=ago(days=5), r_song=ago(days=70), r_b=ago(days=70))
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer],
                      sources=[*srcs, *tab_sources(settings, [newcomer], "singles")])
    assert releases == []
    assert seen.releases["MPREb_old1"]["s"] == "baseline"
    assert (seen.releases["MPREb_relinked"]["s"], seen.releases["MPREb_relinked"]["r"]) == ("stale", "date")


# --- ARF6-3: an MV that premiered weeks before the release does not hide it ----------------------------------------
def test_new_song_whose_music_video_premiered_weeks_earlier_is_found(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cd", "new cd"), cat]
    fake_yt.albums["MPREb_cd"] = album("MPREb_cd", "new cd", UNIT_CREDIT, tracks=[trk("promo_mv", OMV), *tracks_of("o", 3)])
    fake_yt.pairs["promo_mv"] = "promo_song"
    fake_yt.songs.update(promo_mv=ago(days=20), promo_song=ago(days=2), o0=ago(days=200), o1=ago(days=200), o2=ago(days=200))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_cd"]
    assert releases[0].published_at == iso(NOW - timedelta(days=2))


def test_music_video_only_debut_is_judged_by_its_video_without_a_window(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=30))
    newcomer = artist(96, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_mvdebut", "mv debut"), item("MPREb_unsure", "unsure")]
    fake_yt.albums["MPREb_mvdebut"] = album("MPREb_mvdebut", "mv debut", credit(newcomer), tracks=[trk("debut_mv", OMV)])
    fake_yt.albums["MPREb_unsure"] = album("MPREb_unsure", "unsure", credit(newcomer), tracks=[trk("unsure_mv", OMV)])
    fake_yt.songs.update(debut_mv=ago(days=20), unsure_mv=ago(days=20))
    fake_yt.pairs["unsure_mv"] = SERVER_ERROR  # the songs search for its song version fails
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == []  # its song version may be found by a search that has not caught up yet
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert releases == []  # (a video weeks old proves nothing before the long wait)
    # Not found (or searches failing) for days: judged by its own upload time (it is the release itself).
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert sorted(r.browse_id for r in releases) == ["MPREb_mvdebut", "MPREb_unsure"]


def test_fourth_music_video_of_a_best_of_is_asked(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_bestof", "best of"), cat]
    mvs = [trk(f"mv{i}", OMV) for i in range(5)]
    fake_yt.albums["MPREb_bestof"] = album("MPREb_bestof", "best of", UNIT_CREDIT, tracks=[*mvs, *tracks_of("o", 2)])
    for i in range(5):
        fake_yt.pairs[f"mv{i}"] = f"song{i}"
        fake_yt.songs[f"song{i}"] = ago(days=1 if i == 4 else 300)
    fake_yt.songs.update(o0=ago(days=300), o1=ago(days=300))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_bestof"]


def test_song_version_is_the_songs_search_hit_of_the_same_release(fake_yt):
    client = YTMClient(yt=fake_yt, request_interval_sec=0, sleep=lambda s: None)
    own = {"id": "MPREb_x"}
    who = [{"name": "artist", "id": "UCartist"}]
    fake_yt.searches["lead artist"] = [
        {"videoId": "radio", "videoType": ATV, "album": {"id": "MPREb_other"}},  # another release's
        {"videoId": "mv", "videoType": OMV, "album": own},  # the video itself
        {"videoId": "live", "videoType": "MUSIC_VIDEO_TYPE_UGC", "album": own},
        "junk",
        {"videoId": "song", "videoType": ATV, "album": own},
    ]
    fake_yt.searches["untyped artist"] = [{"videoId": "song2", "album": own}]
    fake_yt.searches["none artist"] = [{"videoId": "radio", "videoType": ATV, "album": None}]
    fake_yt.searches["broken artist"] = KeyError("contents")
    assert client.song_version("lead", who, "MPREb_x", "mv") == ("song", True, ())
    assert client.song_version("untyped", who, "MPREb_x", "mv") == ("song2", True, ())
    assert client.song_version("none", who, "MPREb_x", "mv") is None
    assert client.song_version(" ", [], "MPREb_x", "mv") is None
    with pytest.raises(FetchError):
        client.song_version("broken", who, "MPREb_x", "mv")
    assert (client.pair_lookups, client.pair_errors) == (5, 1)


# --- ARF6-2: the 7-day clock does not end in the middle of a player outage ------------------------------------------
def test_undetermined_release_waits_out_a_player_outage(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    down, fail = {"on": False}, {"w1"}
    player(fake_yt, down=down, fail=fail)
    fake_yt.songs["w0"] = ago(days=200)
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_half", "half readable"), cat]
    fake_yt.albums["MPREb_half"] = album("MPREb_half", "half readable", UNIT_CREDIT, tracks=tracks_of("w", 2))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_half"]["s"] == "retry"
    down["on"] = True
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=8))
    assert seen.releases["MPREb_half"]["s"] == "retry" and not det.report.notices
    assert det.report.publish_blocked and det.report.unhealthy
    down["on"] = False
    fail.clear()
    fake_yt.songs["w1"] = (NOW + timedelta(days=7)).isoformat()  # the new song it was waiting for
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=8, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_half"]


# --- ARF6-4 / E2E6-2: a removed track neither holds its release for a week nor fails runs ----------------------------
def test_removed_track_is_asked_less_often_and_settles_after_a_week(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    player(fake_yt, dead={"p0", "q0"})
    asked = []
    dead_player = fake_yt.get_song

    def get_song(video_id):
        asked.append(video_id)
        return dead_player(video_id)

    fake_yt.get_song = get_song
    fake_yt.songs.update(p1=ago(days=300), p2=ago(days=300), q1=ago(days=300), q2=ago(days=300))
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    comps = [item("MPREb_cp", "compilation p"), item("MPREb_cq", "compilation q")]
    fake_yt.albums["MPREb_cp"] = album("MPREb_cp", "compilation p", UNIT_CREDIT, tracks=tracks_of("p", 3))
    fake_yt.albums["MPREb_cq"] = album("MPREb_cq", "compilation q", UNIT_CREDIT, tracks=tracks_of("q", 3))
    fake_yt.tabs[(UNIT.id, "singles")] = [*comps, cat]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_cp"]["s"] == seen.releases["MPREb_cq"]["s"] == "retry"
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_s1", "new single"), *comps, cat]
    fake_yt.albums["MPREb_s1"] = album("MPREb_s1", "new single", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_s1"] = ago(hours=1)
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_s1"]
    # (removed videos answer: not failures at all, so not counted as repeat failures either)
    assert (det.report.publish_gone, det.report.lookup_repeat_errors) == (2, 0) and not det.report.publish_unhealthy
    # A day on, it may still be a new song that is not playable yet: the release keeps waiting,
    # but the track is asked only every few hours.
    for hours in (25, 27):
        asked.clear()
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert seen.releases["MPREb_cp"]["s"] == seen.releases["MPREb_cq"]["s"] == "retry"
        assert not det.report.unhealthy
        assert ("p0" in asked) == (hours == 25)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert seen.releases["MPREb_cp"]["s"] == seen.releases["MPREb_cq"]["s"] == "stale"
    assert len(det.report.notices) == 2 and not det.report.publish_unhealthy


# --- E2E6-1: no lookup answering never announces a release ------------------------------------------------------------
def test_lost_cache_and_failing_lookups_do_not_announce_an_old_compilation(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    down = {"on": False}
    player(fake_yt, down=down, fail={"c1"})
    fake_yt.songs.update(c0=ago(days=90), c2=ago(days=90))
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_oc", "old compilation"), cat]
    fake_yt.albums["MPREb_oc"] = album("MPREb_oc", "old compilation", UNIT_CREDIT, tracks=tracks_of("c", 3))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_oc"]["s"] == "retry"
    down["on"] = True
    _, releases = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert releases == [] and seen.releases["MPREb_oc"]["s"] == "retry"


# --- E2E6-4 / E2E6-5: orphans of a removed channel -----------------------------------------------------------------------
def test_orphan_with_no_search_to_judge_it_is_closed_until_a_channel_lists_it(settings, client, fake_yt):
    settings.search_queries = []
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    gone = artist(97, "removed channel")
    seen.mark("MPREb_orph", title="orphan", status="retry", via=f"{gone.id}:singles", when=NOW)
    run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3))
    assert (seen.releases["MPREb_orph"]["s"], seen.releases["MPREb_orph"]["r"]) == ("stale", "unwatched")
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_orph", "orphan"), item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)]
    fake_yt.albums["MPREb_orph"] = album("MPREb_orph", "orphan", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_orph"] = ago(hours=5)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=4))
    assert [r.browse_id for r in releases] == ["MPREb_orph"]


def test_orphan_judged_by_search_rules_does_not_bring_back_its_channel(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    gone = artist(98, "島村卯月 (CV.大橋彩香)", kind="idol")
    seen.mark("MPREb_va2", title="THE IDOLM@STER V.A.", status="retry", via=f"{gone.id}:singles", when=NOW)
    fake_yt.albums["MPREb_va2"] = album("MPREb_va2", "THE IDOLM@STER CINDERELLA GIRLS V.A.", [*UNIT_CREDIT, *credit(gone)])
    fake_yt.songs["v_MPREb_va2"] = ago(hours=4)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_va2"]
    assert gone.id not in seen.auto_artists


# --- SMS6-4: a vanished tab whose releases were credited to another tab keeps its history ----------------------------------
def test_vanished_tab_whose_catalog_is_credited_elsewhere_keeps_its_history(settings, client, fake_yt):
    other = artist(2, "シャイニーカラーズ", kind="brand")
    shared = item("MPREb_shared", "shared", year=2020)
    fake_yt.tabs[(other.id, "singles")] = [shared]
    fake_yt.tabs[(UNIT.id, "singles")] = [shared]
    seen, schedule = SeenState(), ScheduleState()
    o_src, u_src = tab_sources(settings, [other], "singles")[0], tab_sources(settings, [UNIT], "singles")[0]
    run(settings, client, seen, schedule, [other, UNIT], sources=[o_src, u_src], seed=True)
    assert seen.releases["MPREb_shared"]["v"] == o_src.key
    fake_yt.tabs[(UNIT.id, "singles")] = KeyError("contents")
    schedule.get(u_src.key)["vanished_ok"] = True  # gone for days already
    run(settings, client, seen, schedule, [other, UNIT], sources=[u_src, o_src], now=NOW + timedelta(hours=1))
    assert u_src.key in seen.missing_tabs and u_src.key in seen.vanished_tabs
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_away", "while away"), shared]
    fake_yt.albums["MPREb_away"] = album("MPREb_away", "while away", UNIT_CREDIT, tracks=[])  # no upload time
    _, releases = run(settings, client, seen, schedule, [other, UNIT], sources=[u_src], now=NOW + timedelta(days=5))
    assert [r.browse_id for r in releases] == ["MPREb_away"]
    assert u_src.key not in seen.vanished_tabs


# --- SMS6-5: a release re-listed under a new browseId is not announced again ----------------------------------------------
def test_release_relisted_under_a_new_browse_id_is_not_announced_again(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    key = f"{UNIT.id}:singles"
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    seen.mark("MPREb_orig", title="Song  A", status="notified", via=key, when=NOW - timedelta(days=10))
    seen.mark("MPREb_b_old", title="Song B", status="notified", via=key, when=NOW - timedelta(days=10))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_relink", "song a"), item("MPREb_b_new", "Song B"),
                                          item("MPREb_b_old", "Song B"), cat]
    for bid, title in (("MPREb_relink", "song a"), ("MPREb_b_new", "Song B")):
        fake_yt.albums[bid] = album(bid, title, UNIT_CREDIT)
        fake_yt.songs[f"v_{bid}"] = ago(hours=1)  # re-delivered: new Art Tracks
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    # Song B's old release is still listed next to the new one: that one is new.
    assert [r.browse_id for r in releases] == ["MPREb_b_new"]
    assert (seen.releases["MPREb_relink"]["s"], seen.releases["MPREb_relink"]["r"]) == ("stale", "relink")


# --- ARF6-5: an album page that flaps does not rewrite seen.json -------------------------------------------------------------
def test_flapping_album_page_does_not_rewrite_seen_json(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    player(fake_yt, fail={"f1"})
    fake_yt.songs.update(f0=ago(days=200), k0=ago(days=200))
    cat = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_flap", "flapping"), item("MPREb_ok", "loads"), cat]
    page = album("MPREb_flap", "flapping", UNIT_CREDIT, tracks=tracks_of("f", 2))
    fake_yt.albums["MPREb_flap"] = page
    fake_yt.albums["MPREb_ok"] = album("MPREb_ok", "loads", UNIT_CREDIT, tracks=tracks_of("k", 1))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    before = json.dumps(seen.releases["MPREb_flap"], sort_keys=True)
    fake_yt.albums["MPREb_flap"] = KeyError("contents")  # fails while the album after it loads
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_flap", "flapping"), item("MPREb_ok2", "loads"), cat]
    fake_yt.albums["MPREb_ok2"] = album("MPREb_ok2", "loads", UNIT_CREDIT, tracks=tracks_of("k", 1))
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert json.dumps(seen.releases["MPREb_flap"], sort_keys=True) == before


# --- DC6-1: legacy ##[command] lines and invisible characters ------------------------------------------------------------------
def test_log_lines_cannot_carry_legacy_workflow_commands():
    fmt = cli.SafeFormatter("%(message)s")

    def as_runner_sees(text):  # its culture-sensitive matching skips invisible characters
        return text.replace("\u200b", "").replace("\ufeff", "").replace("\u2060", "")

    titles = ("Song ##[add-mask]Song ##[error]x", "a #\u200b#[stop-commands]t", "b #\u2060##[error]x",
              "\u200b::add-mask::x", "\ufeff\u00a0::error::y")
    for title in titles:
        record = logging.LogRecord("imas_ytm", logging.INFO, __file__, 1, "notified: %s", (title,), None)
        out = as_runner_sees(fmt.format(record))
        assert "##[" not in out and not any(line.lstrip().startswith("::") for line in out.split("\n"))
        record = logging.LogRecord("imas_ytm", logging.INFO, __file__, 1, "%s", (title,), None)
        assert not as_runner_sees(fmt.format(record)).lstrip().startswith("::")


def test_dry_run_output_cannot_carry_legacy_workflow_commands(cli_env, clock, capsys):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    clock["now"] = NOW + timedelta(hours=2)
    title = "Shiny ##[add-mask]Shiny ##[error]x"
    fake.tabs[(UNIT.id, "singles")] = [item("MPREb_inj", title), *fake.tabs[(UNIT.id, "singles")]]
    fake.albums["MPREb_inj"] = album("MPREb_inj", title, UNIT_CREDIT)
    fake.songs["v_MPREb_inj"] = (NOW + timedelta(hours=1)).isoformat()
    capsys.readouterr()
    cli.main(args + ["run", "--dry-run", "--all"])
    out = capsys.readouterr().out
    assert "Shiny" in out and "##[" not in out


# --- DC6-2: a refusal a GET cannot see is remembered until a message gets through ------------------------------------------
def _alert_hooks(state_of_alert):
    class Hooks(RecordingWebhook):
        def __init__(self, url, **kw):
            super().__init__(url, **kw)
            self.url = url

        def check(self):
            return state_of_alert["check"]

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if self.url.endswith("alert") and state_of_alert["error"] is not None:
                raise state_of_alert["error"]
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    return Hooks


def _unhealthy_run(fake, args):
    tabs = dict(fake.tabs)
    for key in tabs:
        fake.tabs[key] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    code = cli.main(args + ["run", "--all"])
    fake.tabs.update(tabs)
    return code


def test_alert_webhook_in_a_forum_channel_keeps_failing_calm_runs(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    forum = PayloadError("Discord 400", status=400, body={"code": 220001, "message": "Webhooks posted to forum channels must have a thread_name or thread_id"})
    alert = {"check": True, "error": forum}
    monkeypatch.setattr(cli, "DiscordWebhook", _alert_hooks(alert))
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    assert _unhealthy_run(fake, args) == cli.EXIT_UNHEALTHY
    assert load(state)["alert_dead"].startswith("refused:")
    for hours in (1, 2):
        clock["now"] = NOW + timedelta(hours=hours)
        assert cli.main(args + ["run"]) == cli.EXIT_CONFIG  # the GET answers fine: not trusted
    alert["error"] = None
    clock["now"] = NOW + timedelta(hours=3)
    RecordingWebhook.instances = []
    assert cli.main(args + ["run"]) == cli.EXIT_OK
    assert load(state)["alert_dead"] == ""
    posted = [m["content"] for h in RecordingWebhook.instances if h.url.endswith("alert") for m in h.sent]
    assert any("拒否されていました" in (c or "") for c in posted)


def test_deleted_alert_webhook_is_remembered_across_a_lost_cache(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    alert = {"check": False, "error": WebhookError("Discord 404", status=404, body={"code": 10015})}
    monkeypatch.setattr(cli, "DiscordWebhook", _alert_hooks(alert))
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    assert _unhealthy_run(fake, args) == cli.EXIT_UNHEALTHY
    (state / "schedule.json").unlink()
    clock["now"] = NOW + timedelta(hours=1)
    assert cli.main(args + ["run"]) == cli.EXIT_CONFIG
    assert load(state)["alert_dead"].startswith("gone:")


# --- DC6-3: an unexplained refusal of one notice does not block the others; of all, fails the run ---------------------------
def test_unexplained_refusal_of_one_notice_does_not_block_the_others(settings, monkeypatch):
    sent = []

    class Poison:
        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if "POISON" in content:
                raise PayloadError("Discord 400: <html>", status=400, body=None)
            sent.append(content)

    monkeypatch.setattr(cli, "DiscordWebhook", Poison)
    schedule = ScheduleState()
    alert = cli.AlertChannel(url=ALERT)
    # Three 600-character notices fill a message: the poisoned one and the "ok" one are sent apart.
    cli._send_notices(settings, alert, schedule, ["POISON " + "x" * 600, "y" * 600, "z" * 600, "w" * 600, "ok notice"])
    delivered = "\n".join(sent)
    assert all(n in delivered for n in ("y" * 600, "z" * 600, "w" * 600, "ok notice"))
    assert "POISON" not in delivered  # the refused one alone is dropped
    assert schedule.notices == [] and not alert.failed and not alert.unusable


def test_alert_webhook_refusing_everything_without_a_reason_fails_the_run(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    schedule = ScheduleState.load(state / "schedule.json")
    schedule.notices = ["kept from an earlier run"]
    schedule.save(state / "schedule.json")
    alert = {"check": True, "error": PayloadError("Discord 400: <html>", status=400, body=None)}
    monkeypatch.setattr(cli, "DiscordWebhook", _alert_hooks(alert))
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    clock["now"] = NOW + timedelta(hours=1)
    assert cli.main(args + ["run"]) == cli.EXIT_DELIVERY
    assert SeenState.load(state / "seen.json").notices == ["kept from an earlier run"]
