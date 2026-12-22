"""Regression tests for the round-9 review findings."""

from __future__ import annotations

import json
import unicodedata
from datetime import timedelta

import pytest

from conftest import NOW, album, artist, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, tab_sources
from test_notify_embeds import rel
from test_round4 import tracks_of
from test_round7 import ATV, DEAD, OMV, SERVER_ERROR, ago, credit, player, trk

from imas_ytm.detector import RunReport, _covered
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.safeout import neutralize
from imas_ytm.scheduler import Source, select_due
from imas_ytm.state import ScheduleState, SeenState, iso, title_hash
from imas_ytm.webhook import PayloadError
from imas_ytm.ytm_client import FetchError, YTMClient

KEY = f"{UNIT.id}:singles"
AKEY = f"{UNIT.id}:albums"
CAT = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)
ACAT = item(f"MPREb_acat_{UNIT.id}", "album catalog", year=2019, kind="アルバム")


def mv(title, video_id):
    return {"title": title, "videoId": video_id, "videoType": OMV}


def with_albums_tab(settings, client, fake_yt):
    """UNIT baselined with both tabs; only its singles tab is polled by the runs that follow."""
    fake_yt.tabs[(UNIT.id, "albums")] = [ACAT]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    return seen, schedule, tab_sources(settings, [UNIT], "singles")


# --- ARF8-1: a title with " -word-" is searched without YouTube's exclusion operator; empty answers fail --------------
def test_song_version_of_a_title_with_hyphens_is_found(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    title = "夏恋 -NATSU KOI- (GAME VERSION)"
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_hy", "hyphens"), CAT]
    fake_yt.albums["MPREb_hy"] = album("MPREb_hy", "hyphens", UNIT_CREDIT, tracks=[mv(title, "mv_hy"), trk("old_hy")])
    fake_yt.songs.update(old_hy=ago(days=300), mv_hy=ago(days=60), song_hy=ago(hours=2))
    fake_yt.pairs["mv_hy"] = "song_hy"
    # (as YouTube does, the title as it is excludes the very song it looks for)
    assert [h["videoId"] for h in fake_yt.search(f"{title} ストレイライト", filter="songs")] == ["unrelated_song"]
    start = len(fake_yt.calls)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_hy"]
    assert releases[0].published_at == ago(hours=2).replace("+00:00", "Z")
    searched = [c[1] for c in fake_yt.calls[start:] if c[0] == "search"]
    assert searched and all("-" not in q for q in searched)


def test_empty_songs_search_is_a_failure_and_the_title_is_searched_alone(fake_yt):
    client = YTMClient(yt=fake_yt, request_interval_sec=0, sleep=lambda s: None)
    fake_yt.songs_empty = True
    with pytest.raises(FetchError):
        client.song_version('Say "Hi" -x-', [{"name": "artist"}], "MPREb_x", "mv")
    assert (client.pair_lookups, client.pair_errors) == (1, 1)
    assert [c[1] for c in fake_yt.calls if c[0] == "search"] == ["Say Hi x artist", "Say Hi x"]


# --- NB8-2: the same song on another release shows an old song; first polls need the pair ---------------------------------
def test_song_found_on_another_release_shows_that_the_song_is_old(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    other = [{"name": "someone else", "id": "UCsomeone_else_xxxxxxxx"}]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_comp", "compilation"), item("MPREb_comp2", "compilation 2"), CAT]
    fake_yt.albums["MPREb_comp"] = album("MPREb_comp", "compilation", UNIT_CREDIT, tracks=[mv("Old Hit", "mv_c"), trk("old_c")])
    fake_yt.albums["MPREb_comp2"] = album("MPREb_comp2", "compilation 2", UNIT_CREDIT, tracks=[mv("Cover", "mv_d"), trk("old_d")])
    fake_yt.song_extra += [
        {"videoId": "hit_atv", "videoType": ATV, "title": "Old Hit", "album": {"id": "MPREb_single"}, "artists": UNIT_CREDIT},
        {"videoId": "cover_atv", "videoType": ATV, "title": "Cover", "album": {"id": "MPREb_x"}, "artists": other},
    ]
    fake_yt.songs.update(hit_atv=ago(days=200), cover_atv=ago(days=200), mv_c=ago(days=5), mv_d=ago(days=5),
                         old_c=ago(days=300), old_d=ago(days=300))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_comp"]["s"] == seen.releases["MPREb_comp2"]["s"] == "retry"
    # Another artist's song of that name proves nothing: after a day the video tells.
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_comp2"] and seen.releases["MPREb_comp"]["s"] == "retry"
    # The same song of the same artist: final once the release's own song version had days to turn up
    # (ARF9-1), with a notice as its video is recent.
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and (seen.releases["MPREb_comp"]["s"], seen.releases["MPREb_comp"]["r"]) == ("stale", "date")
    assert any("別のリリースの同じ曲名" in n for n in det.report.notices)


def test_first_poll_music_video_proves_only_when_it_went_up_with_the_listing(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=30))
    newcomer = artist(94, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_now", "new now"), item("MPREb_pre", "predates")]
    fake_yt.albums["MPREb_now"] = album("MPREb_now", "new now", credit(newcomer), tracks=[trk("mv_now", OMV), trk("atv_now")])
    fake_yt.albums["MPREb_pre"] = album("MPREb_pre", "predates", credit(newcomer), tracks=[trk("mv_pre", OMV), trk("atv_pre")])
    # (Art Tracks from before the bot; one video went up with the listing, one ten days before it)
    fake_yt.songs.update(atv_now=ago(days=40), atv_pre=ago(days=40), mv_now=ago(hours=1), mv_pre=ago(days=10))
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == []
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_now"]
    assert seen.releases["MPREb_pre"]["s"] == "retry"
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert seen.releases["MPREb_pre"]["s"] == "baseline"


def test_video_of_a_later_year_never_makes_an_old_release_new(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ly", "last year's", year=2025), CAT]
    fake_yt.albums["MPREb_ly"] = album("MPREb_ly", "last year's", UNIT_CREDIT, year=2025, tracks=[mv("Old Song", "mv_ly")])
    fake_yt.songs["mv_ly"] = ago(days=30)  # (this year: made later for an old song)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_ly"]["s"] == "stale"


# --- ARF8-2 / NB8-1: a song version not found yet never makes a release final ---------------------------------------
def test_new_song_whose_video_premiered_weeks_before_waits_for_its_song_version(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_lead", "new album"), item("MPREb_mvo", "mv only"), CAT]
    fake_yt.albums["MPREb_lead"] = album("MPREb_lead", "new album", UNIT_CREDIT,
                                         tracks=[mv("New Lead", "mv_lead"), trk("reuse0"), trk("reuse1")])
    fake_yt.albums["MPREb_mvo"] = album("MPREb_mvo", "mv only", UNIT_CREDIT, tracks=[mv("Game Song", "mv_game")])
    fake_yt.songs.update(reuse0=ago(days=300), reuse1=ago(days=300), mv_lead=ago(days=20), mv_game=ago(days=60),
                         atv_lead=ago(hours=30), atv_game=ago(hours=30))
    for hours in (0, 25):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert releases == []
        assert seen.releases["MPREb_lead"]["s"] == seen.releases["MPREb_mvo"]["s"] == "retry"
        if not hours:  # (its own upload time cannot decide anything yet: not even asked)
            assert ("get_song", "mv_lead") not in fake_yt.calls
    fake_yt.pairs.update(mv_lead="atv_lead", mv_game="atv_game")  # the search has caught up
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=2))
    assert sorted(r.browse_id for r in releases) == ["MPREb_lead", "MPREb_mvo"]


# --- ARF8-6: an unplayable Art Track falls back on its video; a recent video holds a verdict by date ---------------------
def test_unplayable_song_version_is_judged_by_its_video(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    player(fake_yt, dead={"atv_u", "atv_r"})  # (not released yet: the player says it cannot be played)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_u", "pre-listed"), item("MPREb_r", "pre-listed 2"), CAT]
    fake_yt.albums["MPREb_u"] = album("MPREb_u", "pre-listed", UNIT_CREDIT, tracks=[mv("Unplayable", "mv_u"), trk("re_u")])
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "pre-listed 2", UNIT_CREDIT, tracks=[mv("Recent", "mv_r"), trk("re_r")])
    fake_yt.pairs.update(mv_u="atv_u", mv_r="atv_r")
    fake_yt.songs.update(re_u=ago(days=300), re_r=ago(days=300), mv_u=ago(days=2), mv_r=ago(days=20))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_u"]
    assert releases[0].published_at == ago(days=2).replace("+00:00", "Z")
    # A video weeks old (within max_age) keeps the old Art Tracks from deciding after the usual week.
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert seen.releases["MPREb_r"]["s"] == "retry"
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=26))  # (the video too old now)
    assert (seen.releases["MPREb_r"]["s"], seen.releases["MPREb_r"]["r"]) == ("stale", "date")


# --- ARF8-7: only a marker after the title makes an Art Track the same song's ----------------------------------------
def test_only_an_off_vocal_marker_covers_a_music_video():
    def covers(video_title, atv_title):
        return _covered({"title": video_title}, [{"title": atv_title}])

    for v, a in (("Shiny Song", "Shiny Song (Off Vocal)"), ("X", "X -off vocal-"), ("X", "X（オリジナル・カラオケ）"),
                 ("X", "X (Instrumental Ver.)"), ("X", "X【オフボーカル】"), ("Twin", "ＴＷＩＮ")):
        assert covers(v, a), (v, a)
    for v, a in (("夢", "夢色ハーモニー (オリジナル・カラオケ)"), ("Shine", "Shine!! (Instrumental)"),
                 ("Star", "Starry Sky -off vocal-"), ("Go", "Go Go Karaoke Night")):
        assert not covers(v, a), (v, a)


# --- SMS8-1 / NB8-3 / SMS7-2: a relink needs its twin shown gone from its own tab --------------------------------------
def test_relink_twin_still_listed_on_its_unpolled_tab_is_not_one(settings, client, fake_yt):
    seen, schedule, srcs = with_albums_tab(settings, client, fake_yt)
    seen.mark("MPREb_alb", title="Same Title", status="notified", via=AKEY, when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_alb", "Same Title", kind="アルバム"), ACAT]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_sgl", "Same Title"), CAT]
    fake_yt.albums["MPREb_sgl"] = album("MPREb_sgl", "Same Title", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_sgl"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_sgl"]  # its albums tab was read once to look
    assert sum(1 for c in fake_yt.calls if c[0] == "get_artist_albums" and c[1].endswith(UNIT.id)) >= 2


def test_relink_with_an_unreadable_twin_tab_waits_a_day_then_is_judged(settings, client, fake_yt):
    seen, schedule, srcs = with_albums_tab(settings, client, fake_yt)
    for old, new in (("MPREb_a1", "MPREb_n1"), ("MPREb_a2", "MPREb_n2")):
        seen.mark(old, title=f"Title {new}", status="notified", via=AKEY, when=NOW - timedelta(days=20))
        fake_yt.albums[new] = album(new, f"Title {new}", UNIT_CREDIT)
        fake_yt.songs[f"v_{new}"] = ago(hours=1)
    fake_yt.tabs[(UNIT.id, "albums")] = SERVER_ERROR
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_n1", "Title MPREb_n1"), item("MPREb_n2", "Title MPREb_n2"), CAT]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    entry = seen.releases["MPREb_n1"]
    assert (entry["s"], entry["rl"], entry["rw"]) == ("retry", "MPREb_a1", iso(NOW))
    # Its tab answers without MPREb_a1 (re-delivered) but still lists MPREb_a2.
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_a2", "Title MPREb_n2", kind="アルバム"), ACAT]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_n2"]
    assert (seen.releases["MPREb_n1"]["s"], seen.releases["MPREb_n1"]["r"]) == ("stale", "relink")
    # Unreadable for a whole day: judged as a release of its own.
    seen.mark("MPREb_a3", title="Title 3", status="notified", via=AKEY, when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "albums")] = SERVER_ERROR
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_n3", "Title 3"), CAT]
    fake_yt.albums["MPREb_n3"] = album("MPREb_n3", "Title 3", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_n3"] = ago(hours=1)
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=4))
    assert seen.releases["MPREb_n3"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=5))
    assert [r.browse_id for r in releases] == ["MPREb_n3"]


def test_relink_twin_whose_tab_failed_in_the_run_is_not_taken_for_gone(settings, client, fake_yt):
    seen, schedule, _ = with_albums_tab(settings, client, fake_yt)
    both = tab_sources(settings, [UNIT], "singles") + tab_sources(settings, [UNIT], "albums")
    seen.mark("MPREb_polled", title="Song F", status="notified", via=AKEY, when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "albums")] = SERVER_ERROR
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_f", "Song F"), CAT]
    fake_yt.albums["MPREb_f"] = album("MPREb_f", "Song F", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_f"] = ago(hours=1)
    run(settings, client, seen, schedule, [UNIT], sources=both)
    assert (seen.releases["MPREb_f"]["s"], seen.releases["MPREb_f"]["rl"]) == ("retry", "MPREb_polled")


def test_relink_twin_listed_by_another_tab_is_not_one(settings, client, fake_yt):
    seen, schedule, srcs = with_albums_tab(settings, client, fake_yt)
    seen.mark("MPREb_moved", title="Song G", status="notified", via=AKEY, when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "albums")] = [ACAT]  # (it left its own tab ...)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_g", "Song G"), item("MPREb_moved", "Song G"), CAT]  # (... for this one)
    fake_yt.albums["MPREb_g"] = album("MPREb_g", "Song G", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_g"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_g"]


def test_remembered_relink_twin_that_is_listed_again_is_not_one(settings, client, fake_yt):
    seen, schedule, srcs = with_albums_tab(settings, client, fake_yt)
    seen.mark("MPREb_back", title="Song E", status="notified", via=AKEY, when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_e", "Song E"), CAT]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)  # its album page fails
    assert seen.releases["MPREb_e"]["rl"] == "MPREb_back"
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_back", "Song E", kind="アルバム"), ACAT]  # listed again
    fake_yt.albums["MPREb_e"] = album("MPREb_e", "Song E", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_e"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_e"]


# --- NB8-7: a title of exactly 80 characters gets its fingerprint ----------------------------------------------------
def test_title_of_exactly_80_characters_gets_its_fingerprint():
    seen = SeenState()
    for n in (79, 80, 81):
        seen.mark(f"MPREb_{n}", title="x" * n, status="notified", via=KEY, when=NOW)
        assert seen.releases[f"MPREb_{n}"]["h"] == title_hash("x" * n)
    seen.releases["MPREb_80"].pop("h")
    seen.mark("MPREb_80", title="x" * 80, status="stale", via=KEY, when=NOW)  # (the stored title read back)
    assert "h" not in seen.releases["MPREb_80"]


# --- ARF8-4 / NB8-4 / NB8-6: when a player block is trusted ------------------------------------------------------------
def _blocked(settings, client, fake_yt, canaries=("c1", "c2")):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = list(canaries)
    player(fake_yt, down={"on": True})
    return seen, schedule, srcs


def test_search_hit_with_a_year_waits_for_lookups_during_a_block(settings, client, fake_yt):
    seen, schedule, srcs = _blocked(settings, client, fake_yt)
    query = settings.search_queries[0]
    seen.baselined.add(f"search:{query}")
    search = [Source(key=f"search:{query}", kind="search", name="search", query=query)]
    fake_yt.searches[query] = [item("MPREb_va", "THE IDOLM@STER V.A. old compilation", artists=UNIT_CREDIT)]
    fake_yt.albums["MPREb_va"] = album("MPREb_va", "THE IDOLM@STER V.A. old compilation", UNIT_CREDIT)
    run(settings, client, seen, schedule, [UNIT], sources=srcs + search)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs + search, now=NOW + timedelta(hours=13))
    assert releases == [] and seen.releases["MPREb_va"]["s"] == "retry"


def test_release_listed_below_known_ones_is_not_trusted_during_a_block(settings, client, fake_yt):
    seen, schedule, srcs = _blocked(settings, client, fake_yt)
    seen.mark("MPREb_known", title="known single", status="notified", via=KEY, when=NOW - timedelta(days=5))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_top", "new"), item("MPREb_known", "known single"),
                                          item("MPREb_oldc", "re-added old collection"), CAT]
    for bid in ("MPREb_top", "MPREb_oldc"):
        fake_yt.albums[bid] = album(bid, bid, UNIT_CREDIT)
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=13))
    assert [r.browse_id for r in releases] == ["MPREb_top"] and seen.releases["MPREb_oldc"]["s"] == "retry"


def test_bot_check_without_any_canary_is_a_block_but_removed_videos_are_not(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    down = {"on": True}
    player(fake_yt, down=down, dead={"v_MPREb_gone"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_s1", "single one"), CAT]
    fake_yt.albums["MPREb_s1"] = album("MPREb_s1", "single one", UNIT_CREDIT)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.publish_blocked and "read before" not in " ".join(det.report.errors)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=13))
    assert [r.browse_id for r in releases] == ["MPREb_s1"] and releases[0].published_at is None
    # Removed videos ("video unavailable") are not a block, with or without a canary.
    down["on"] = False
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_gone", "removed"), CAT]
    fake_yt.albums["MPREb_gone"] = album("MPREb_gone", "removed", UNIT_CREDIT)
    seen.song_canaries = []
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=14))
    assert not det.report.publish_blocked and seen.releases["MPREb_gone"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1))
    assert releases == []


# --- ARF8-3 / NB8-8: canaries are refreshed and dropped only on evidence; a block does not skip readable releases ---------
def test_song_canaries_are_the_newest_reads_one_per_release(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1", "c2", "c3", "c4", "c5"]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r1", "r one"), item("MPREb_r2", "r two"), CAT]
    fake_yt.albums["MPREb_r1"] = album("MPREb_r1", "r one", UNIT_CREDIT, tracks=tracks_of("a", 3))
    fake_yt.albums["MPREb_r2"] = album("MPREb_r2", "r two", UNIT_CREDIT, tracks=tracks_of("b", 3))
    fake_yt.songs.update(a0=ago(days=300), a1=ago(days=300), a2=ago(days=300), b0=ago(hours=1))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.song_canaries == ["b0", "a0", "c1", "c2", "c3"]


def test_canary_is_dropped_after_failing_in_two_runs_or_once_as_removed(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c_flaky", "c_gone", "c_ok"]
    fake_yt.songs.update(c_ok=ago(days=30), c_flaky=ago(days=30))
    player(fake_yt, dead={"c_gone"}, fail={"w0", "c_flaky"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_one", "one failing"), CAT]
    fake_yt.albums["MPREb_one"] = album("MPREb_one", "one failing", UNIT_CREDIT, tracks=tracks_of("w", 1))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert not det.report.publish_blocked and seen.song_canaries == ["c_flaky", "c_ok"]  # (one passing failure)
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert seen.song_canaries == ["c_ok"]


def test_release_after_a_shown_block_is_still_asked(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1", "c2"]
    player(fake_yt, fail={"a0", "a1", "c1", "c2"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_a", "failing"), item("MPREb_b", "readable"), CAT]
    fake_yt.albums["MPREb_a"] = album("MPREb_a", "failing", UNIT_CREDIT, tracks=tracks_of("a", 2))
    fake_yt.albums["MPREb_b"] = album("MPREb_b", "readable", UNIT_CREDIT, tracks=tracks_of("b", 2))
    fake_yt.songs["b0"] = ago(hours=1)
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_b"] and not det.report.publish_blocked


# --- ARF8-8: lookups asked only to check are left out of the error ratio -----------------------------------------------
def test_probe_lookups_do_not_make_a_run_unhealthy(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["can"]
    fake_yt.songs["can"] = ago(days=30)
    flaky = {"left": 3}  # (one lookup: the client tries three times)
    original = fake_yt.get_song

    def get_song(video_id):
        if video_id == "r0":
            return DEAD
        if video_id == "can" and flaky["left"]:
            flaky["left"] -= 1
            raise SERVER_ERROR
        return original(video_id)

    fake_yt.get_song = get_song
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_rm", "removed track"), CAT]
    fake_yt.albums["MPREb_rm"] = album("MPREb_rm", "removed track", UNIT_CREDIT, tracks=tracks_of("r", 1))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert (det.report.publish_lookups, det.report.publish_errors) == (3, 2)
    assert (det.report.probe_lookups, det.report.probe_errors) == (2, 1)
    assert not det.report.unhealthy
    # (both sides of the ratio leave them out: 4 lookups of the run, 3 of them failed)
    assert RunReport(publish_lookups=6, publish_errors=3, probe_lookups=2).publish_unhealthy


# --- ARF8-5 / NB8-5: a songs-search outage is told across runs ----------------------------------------------------------
def test_songs_search_outage_makes_runs_unhealthy_after_hours(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.songs_empty = True  # (a soft block answers with nothing)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_so", "searched"), CAT]
    fake_yt.albums["MPREb_so"] = album("MPREb_so", "searched", UNIT_CREDIT, tracks=[mv("Lead", "mv_so"), trk("old_so")])
    fake_yt.songs.update(old_so=ago(days=300), mv_so=ago(days=60), atv_so=ago(hours=1))
    for hours in (0, 2, 4):  # (a waiting video is searched again every 2 hours)
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert not det.report.unhealthy and schedule.pair_fail_since == iso(NOW) and (det.report.pair_lookups, det.report.pair_probe_lookups) == (2, 1)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=6))
    assert det.report.pair_outage and det.report.unhealthy and "楽曲版の検索が失敗し続けている" in det.report.health_summary()
    fake_yt.songs_empty = False
    fake_yt.pairs["mv_so"] = "atv_so"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=8))
    assert [r.browse_id for r in releases] == ["MPREb_so"] and schedule.pair_fail_since == ""
    assert RunReport(pair_outage=True).publish_unhealthy


# --- SMS8-2 / SMS8-3: failing sources go last; ties are broken differently each run ------------------------------------
def test_sources_failing_before_are_polled_after_the_others(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, IDOLS, {})
    srcs = tab_sources(settings, IDOLS, "singles")
    for s in srcs[:9]:
        schedule.get(s.key)["errors"] = 1
        fake_yt.tabs[(s.artist.id, "singles")] = SERVER_ERROR
    start = len(fake_yt.calls)
    det, _ = run(settings, client, seen, schedule, IDOLS, sources=srcs)
    assert det.report.breaker_untried == [] and det.report.polled == len(srcs)
    polled = [c[1].removeprefix("MPAD") for c in fake_yt.calls[start:] if c[0] == "get_artist_albums"]
    assert polled[0] == srcs[9].artist.id  # (answered last time: asked first)


def test_equally_urgent_sources_are_ordered_differently_each_run(settings):
    from imas_ytm.scheduler import build_sources

    srcs = [s for s in build_sources(IDOLS, settings) if s.kind == "artist"]
    first = [s.key for s in select_due(srcs, ScheduleState(), settings, NOW, max_calls=None)]
    later = [s.key for s in select_due(srcs, ScheduleState(), settings, NOW + timedelta(minutes=15), max_calls=None)]
    assert sorted(first) == sorted(later) and first != later
    assert first == [s.key for s in select_due(srcs, ScheduleState(), settings, NOW, max_calls=None)]


# --- DC8-1: a refused mention, a refused title, a channel that refuses everything ------------------------------------------
class AutoModHook:
    def __init__(self, refuse):
        self.refuse = refuse
        self.sent = []

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        text = (content or "") + json.dumps(embeds or [], ensure_ascii=False)
        if any(word in text for word in self.refuse):
            raise PayloadError("Discord 400", status=400, body={"code": 200000, "message": "blocked by AutoMod"})
        self.sent.append({"content": content, "allow_mentions": allow_mentions})


def test_refused_mention_is_dropped_for_the_run_not_the_releases(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1), rel(2)], NOW)
    hook = AutoModHook(["<@&1>"])
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>")
    assert res.error is None and set(res.sent) == {"MPREb_1", "MPREb_2"} and res.dropped == []
    assert hook.sent and not any(m["allow_mentions"] for m in hook.sent)


def test_release_refused_while_nothing_gets_through_stays_pending(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    res = deliver(out, seen, settings, AutoModHook(["MPREb_1"]), NOW)  # (even its bare link)
    assert res.error and res.dropped == [] and [e["release"]["browse_id"] for e in seen.pending] == ["MPREb_1"]


# --- DC8-4: every NFKC look-alike of "#", ":" and "[" is folded --------------------------------------------------------------
def test_every_nfkc_look_alike_is_folded():
    alikes = [chr(c) for c in range(0x80, 0x10000) if unicodedata.normalize("NFKC", chr(c)) in ("#", ":", "[")]
    assert len(alikes) >= 7 and all(neutralize(c) in "#:[" for c in alikes)
    assert "##[" not in unicodedata.normalize("NFKC", neutralize("##" + chr(0xFE47) + "add-mask]x"))
