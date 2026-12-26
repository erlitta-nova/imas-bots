"""While YouTube refuses every upload time, a channel's listing alone shows that a release is new."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import NOW, ROOT, album, artist, cid, item
from test_blocked_retry import switch
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, tab_sources
from test_round7 import SERVER_ERROR, ago, credit, tracks_of
from test_round9 import CAT, KEY
from test_round10 import mv

from imas_ytm.config import load_artists, load_settings
from imas_ytm.embeds import build_embed
from imas_ytm.relevance import foreign_credit
from imas_ytm.scheduler import Source
from imas_ytm.state import ScheduleState
from imas_ytm.ytm_client import SORTED_PARAMS

IDOL = IDOLS[0]


@pytest.fixture
def blocked(settings, client, fake_yt):
    """``list_(*items)`` fills the unit's singles tab, ``poll(hours)`` runs with upload times blocked."""
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT, IDOL], {})
    block = switch(fake_yt)

    class Env:
        pass

    env = Env()
    env.seen, env.schedule, env.srcs, env.block = seen, schedule, srcs, block

    def list_(*items, tab="singles", tracks=1, year=2026, **kw):
        fake_yt.tabs[(UNIT.id, tab)] = [*items, CAT]
        for it in items:
            fake_yt.albums.setdefault(it["browseId"], album(
                it["browseId"], it["title"], UNIT_CREDIT, year=year, tracks=tracks_of(it["browseId"], tracks), **kw))

    def poll(hours=0.0, sources=None, schedule=None):
        det, releases = run(settings, client, seen, schedule or env.schedule, [UNIT, IDOL],
                            sources=srcs if sources is None else sources, now=NOW + timedelta(hours=hours))
        return det, [r.browse_id for r in releases], releases

    env.list, env.poll = list_, poll
    return env


@pytest.mark.parametrize("tab,tracks", [("singles", 1), ("singles", 6), ("albums", 15)])
def test_release_listed_as_new_is_announced_at_once_during_a_block(blocked, settings, tab, tracks):
    if tab == "albums":  # (the unit had an album before)
        blocked.seen.missing_tabs.discard(f"{UNIT.id}:albums")
        blocked.seen.mark("MPREb_alb", title="old album", status="baseline", via=f"{UNIT.id}:albums", when=NOW - timedelta(days=9))
    blocked.list(item("MPREb_new", "brand new"), tab=tab, tracks=tracks)
    det, told, releases = blocked.poll()
    assert told == ["MPREb_new"] and releases[0].published_at is None
    # The run did its job: neither the operator nor GitHub is told of a failure.
    assert det.report.publish_blocked and not det.report.unhealthy and det.report.stats["undated_new"] == 1
    assert [f["name"] for f in build_embed(releases[0], settings)["fields"]] == ["収録曲", "ブランド"]
    assert blocked.poll(0.5)[1] == []  # (once)


def test_upload_time_is_not_part_of_the_notification(blocked, settings, fake_yt):
    blocked.block["on"] = False
    blocked.list(item("MPREb_new", "brand new"))
    fake_yt.songs["MPREb_new0"] = ago(hours=1)
    _, told, releases = blocked.poll()
    assert told == ["MPREb_new"] and releases[0].published_at
    assert [f["name"] for f in build_embed(releases[0], settings)["fields"]] == ["収録曲", "ブランド"]


def test_without_a_block_the_listing_is_not_enough(blocked, fake_yt):
    blocked.block["on"] = False
    blocked.list(item("MPREb_re", "re-added"))
    fake_yt.songs["MPREb_re0"] = ago(days=200)
    assert blocked.poll()[1] == [] and blocked.seen.releases["MPREb_re"]["s"] == "stale"


@pytest.mark.parametrize("listed,page", [(2025, 2025), (None, None), (None, 2026), (2025, 2026)])
def test_release_not_listed_under_this_year_waits_for_upload_times_first(blocked, listed, page):
    """(Its play counts are not known here.)"""
    blocked.list(item("MPREb_y", "of another year", year=listed), year=page)
    det, told, _ = blocked.poll()
    assert told == [] and blocked.seen.releases["MPREb_y"]["s"] == "retry"
    assert det.report.publish_blocked and not det.report.unhealthy  # (nothing the operator could do)
    assert blocked.poll(11)[1] == []
    _, told, releases = blocked.poll(13)
    assert told == ["MPREb_y"] and releases[0].caution


def test_warning_is_shown_with_the_notification(blocked, settings):
    blocked.list(item("MPREb_y", "of last year", year=2025), year=2025, tracks=6)
    blocked.poll()
    _, _, releases = blocked.poll(13)
    fields = {f["name"]: f["value"] for f in build_embed(releases[0], settings)["fields"]}
    assert fields["⚠️ 注意"] == "以前からある作品か、別の版かもしれません"


def test_release_with_the_title_of_a_known_one_is_told_with_a_warning(blocked):
    """(Two different singles of November 2026 have one title.)"""
    blocked.seen.mark("MPREb_old", title="Ｓａｍｅ  name", status="stale", via="search:x", when=NOW - timedelta(days=9),
                      extra={"y": 2026})
    blocked.list(item("MPREb_copy", "same NAME"), tracks=5)
    assert blocked.poll()[1] == [] and blocked.seen.releases["MPREb_copy"]["s"] == "retry"
    _, told, releases = blocked.poll(13)
    assert told == ["MPREb_copy"] and releases[0].caution


def test_legacy_title_cut_at_80_characters_counts_as_the_same(blocked):
    long = "THE IDOLM@STER " + "x" * 80
    blocked.seen.releases["MPREb_old"] = {"t": long[:80], "d": "2026-01-01", "s": "baseline", "v": KEY}
    blocked.list(item("MPREb_copy", long), tracks=5)
    assert blocked.poll()[1] == []


def test_two_new_releases_of_one_title_are_not_both_trusted(blocked):
    blocked.list(item("MPREb_a", "twice listed"), item("MPREb_b", "twice listed"))
    assert blocked.poll()[1] == ["MPREb_a"]
    assert blocked.seen.releases["MPREb_b"]["s"] == "retry"


def test_releases_of_one_title_that_wait_do_not_hold_each_other_up(blocked, fake_yt):
    blocked.list(item("MPREb_a", "twice listed"), item("MPREb_b", "twice listed"))
    tracks = [fake_yt.albums[b]["tracks"][0] for b in ("MPREb_a", "MPREb_b")]
    for t in tracks:
        t["isAvailable"] = False
    assert blocked.poll()[1] == []
    for t in tracks:
        t["isAvailable"] = True
    assert blocked.poll(0.5)[1] == ["MPREb_a"] and blocked.seen.releases["MPREb_b"]["s"] == "retry"


def test_release_a_search_turned_down_is_trusted_once_its_channel_lists_it(blocked):
    blocked.seen.mark("MPREb_new", title="brand new", status="filtered", via="search:x", when=NOW - timedelta(days=1))
    blocked.list(item("MPREb_new", "brand new"))
    assert blocked.poll()[1] == ["MPREb_new"]


def test_several_new_releases_are_announced_together(blocked):
    blocked.list(*(item(f"MPREb_{n}", f"volume {n}") for n in "321"), tracks=5)
    det, told, _ = blocked.poll()
    assert sorted(told) == ["MPREb_1", "MPREb_2", "MPREb_3"] and not det.report.unhealthy


def test_release_that_cannot_be_played_yet_waits(blocked, fake_yt):
    blocked.list(item("MPREb_pre", "announced for a later day"), tracks=6)
    tracks = fake_yt.albums["MPREb_pre"]["tracks"]
    for t in tracks[1:]:
        t["isAvailable"] = False
    for playable in (1, 3):  # (the lead songs may be out before the album)
        tracks[playable - 1]["isAvailable"] = tracks[1]["isAvailable"] = playable == 3
        tracks[0]["isAvailable"] = True
        det, told, _ = blocked.poll(playable)
        assert told == [] and not det.report.unhealthy, playable
    tracks[3]["isAvailable"] = True
    assert blocked.poll(4)[1] == ["MPREb_pre"]


def test_search_hit_waits_until_its_channel_lists_it(blocked, settings, fake_yt):
    query = settings.search_queries[0]
    blocked.seen.baselined.add(f"search:{query}")
    search = [Source(key=f"search:{query}", kind="search", name="search", query=query)]
    fake_yt.searches[query] = [item("MPREb_new", "THE IDOLM@STER brand new", artists=UNIT_CREDIT)]
    fake_yt.albums["MPREb_new"] = album("MPREb_new", "THE IDOLM@STER brand new", UNIT_CREDIT)
    det, told, _ = blocked.poll(0, sources=search)
    assert told == [] and not det.report.unhealthy
    blocked.list(item("MPREb_new", "THE IDOLM@STER brand new"))
    assert blocked.poll(1)[1] == ["MPREb_new"]


@pytest.mark.parametrize("albums", [1, 3, 4])
def test_first_albums_of_a_channel(blocked, albums):
    """(A tab taken for missing by mistake would bring its whole catalog: more than a few are recorded silently.)"""
    blocked.list(*(item(f"MPREb_{n}", f"album {n}") for n in range(albums)), tab="albums", tracks=9)
    det, told, _ = blocked.poll()
    assert told == [] and not det.report.unhealthy
    det, told, releases = blocked.poll(13)
    assert len(told) == (albums if albums <= 3 else 0) and all(r.caution for r in releases) and det.report.notices == []
    assert blocked.seen.releases["MPREb_0"]["s"] == ("pending" if albums <= 3 else "baseline")


@pytest.mark.parametrize("albums", [1, 4])
def test_what_came_with_a_first_album_is_remembered(blocked, albums):
    """(Its tab is polled once a day only, and the cache may be lost.)"""
    blocked.list(*(item(f"MPREb_{n}", f"album {n}") for n in range(albums)), tab="albums", tracks=9)
    assert blocked.poll()[1] == []
    _, told, releases = blocked.poll(13, sources=[], schedule=ScheduleState())
    assert told == (["MPREb_0"] if albums == 1 else []) and all(r.caution for r in releases)
    assert blocked.seen.releases["MPREb_0"]["s"] == ("pending" if albums == 1 else "baseline")


@pytest.mark.parametrize("plays, caution", [("再生回数 12 回", False), ("再生回数 5万 回", True)])
def test_first_poll_does_not_count_what_another_first_poll_recorded(blocked, settings, fake_yt, plays, caution):
    """A new unit brings four songs (recorded silently); her channel, added later, lists them and a solo."""
    member = IDOLS[0]
    credit = [{"name": UNIT.name, "id": UNIT.id}, {"name": member.name, "id": member.id}]
    songs = [item(f"MPREb_u{n}", f"unit song {n}", artists=credit) for n in range(4)]
    solo = item("MPREb_solo", "her solo", artists=credit[1:])
    for it, views in [*((s, "再生回数 5万 回") for s in songs), (solo, plays)]:
        fake_yt.albums[it["browseId"]] = album(it["browseId"], it["title"], it["artists"])
        fake_yt.albums[it["browseId"]]["tracks"][0]["views"] = views
    unit, hers = tab_sources(settings, [UNIT], "singles"), tab_sources(settings, [member], "singles")
    blocked.seen.baselined -= {unit[0].key, hers[0].key}
    fake_yt.tabs[(UNIT.id, "singles")], fake_yt.tabs[(member.id, "singles")] = songs, [solo, *songs]
    assert [blocked.poll(h, sources=unit)[1] for h in (0, 13)] == [[], []]
    assert {blocked.seen.releases[s["browseId"]]["r"] for s in songs} == {"late-nodate"}
    told = [r for h in (20, 21, 34) for r in blocked.poll(h, sources=hers)[2]]
    assert [(r.browse_id, bool(r.caution)) for r in told] == [("MPREb_solo", caution)]
    # Her channel is no witness for the unit's songs, now that it has a history.
    assert {(blocked.seen.releases[s["browseId"]]["s"], *blocked.seen.releases[s["browseId"]]["ol"]) for s in songs} == {
        ("baseline", hers[0].key)}
    blocked.seen.mark("MPREb_u0", title="unit song 0", status="stale", via="x", when=NOW)
    assert "ol" not in blocked.seen.releases["MPREb_u0"]  # (it belongs to that verdict)


def test_crowd_of_a_first_poll_is_not_forgotten_when_the_others_are_judged(blocked, fake_yt):
    blocked.list(*(item(f"MPREb_{n}", f"album {n}") for n in range(4)), tab="albums", tracks=9)
    for t in fake_yt.albums["MPREb_0"]["tracks"]:
        t["isAvailable"] = False
    assert [blocked.poll(h)[1] for h in (0, 13)] == [[], []]
    assert {n: blocked.seen.releases[f"MPREb_{n}"]["s"] for n in range(2)} == {0: "retry", 1: "baseline"}
    for t in fake_yt.albums["MPREb_0"]["tracks"]:
        t["isAvailable"] = True
    assert blocked.poll(24)[1] == [] and blocked.seen.releases["MPREb_0"]["s"] == "baseline"


def test_single_that_cannot_be_played_yet_goes_on_waiting(blocked, fake_yt):
    blocked.list(item("MPREb_pre", "out next week"))
    fake_yt.albums["MPREb_pre"]["tracks"][0]["isAvailable"] = False
    assert [blocked.poll(h)[1] for h in (0, 13, 40)] == [[], [], []]


def test_release_of_music_videos_only_waits(blocked, fake_yt):
    """It may be a new video of an old song."""
    blocked.list(item("MPREb_mv", "Old Song"))
    fake_yt.albums["MPREb_mv"]["tracks"] = [mv("Old Song", "mv_old")]
    fake_yt.pairs["mv_old"] = "atv_old"  # (its song version is found, but cannot be read)
    det, told, _ = blocked.poll()
    assert told == [] and det.report.publish_blocked and not det.report.unhealthy


def test_first_poll_of_a_channel_proves_nothing(blocked):
    blocked.seen.baselined.discard(KEY)
    blocked.list(item("MPREb_new", "brand new"))
    det, told, _ = blocked.poll()
    assert told == [] and blocked.seen.releases["MPREb_new"]["s"] == "retry" and not det.report.unhealthy


def test_release_read_as_old_before_the_block_waits(blocked, fake_yt):
    """One of its songs answered with an old upload time (its other one failed): the listing does not outweigh that."""
    blocked.block["on"] = False
    blocked.list(item("MPREb_half", "half readable"), tracks=2)
    fake_yt.songs["MPREb_half0"] = ago(days=200)
    original = fake_yt.get_song
    fake_yt.get_song = lambda v: {"playabilityStatus": {"status": "LOGIN_REQUIRED"}} if v == "MPREb_half1" else original(v)
    assert blocked.poll()[1] == []
    blocked.block["on"] = True
    for schedule in (None, ScheduleState()):  # (also when the cache was lost)
        det, told, _ = blocked.poll(1, schedule=schedule)
        assert told == [] and not det.report.unhealthy


@pytest.mark.parametrize("releases", [5, 6, 20])
def test_many_releases_at_once_on_a_channel(blocked, releases):
    """A busy day of the artist, or the catalog of another one of that very name, merged into the channel."""
    blocked.list(*(item(f"MPREb_{n}", f"THE IDOLM@STER SHINY COLORS Song for Prism 長い題名の作品 {n}") for n in range(releases)))
    _, told, sent = blocked.poll()
    assert len(told) == (5 if releases == 5 else 0) and not any(r.caution for r in sent)
    if releases == 5:
        return
    det, told, sent = blocked.poll(13)
    assert len(told) == 5 and all(r.caution for r in sent)
    held = releases - 5
    assert all(f"{held} 件現れた" in n for n in det.report.notices) and det.report.notices
    named = sum(n.count("」https://") for n in det.report.notices)
    assert named == min(held, 12) and ("ほか 3 件" in det.report.notices[-1]) is (held == 15)
    assert all(len(n) < 600 for n in det.report.notices)  # (longer ones are cut)
    assert blocked.poll(14)[0].report.notices == []


def test_old_releases_that_came_along_show_a_merged_catalog(blocked):
    """Two of this year on top of older ones: the old ones are closed at once, the others stay suspect."""
    blocked.list(*(item(f"MPREb_{n}", f"foreign {n}") for n in range(2)),
                 *(item(f"MPREb_o{n}", f"foreign old {n}", year=2024 - n) for n in range(5)), tracks=6)
    for hours in (0, 0.5, 11):
        assert blocked.poll(hours)[1] == [], hours
    assert blocked.seen.releases["MPREb_o0"]["s"] == "stale"
    _, told, sent = blocked.poll(13)
    assert len(told) == 2 and all(r.caution for r in sent)


def test_releases_that_have_waited_for_days_do_not_count_as_a_batch(blocked):
    blocked.list(*(item(f"MPREb_{n}", f"of unknown year {n}", year=None) for n in range(5)), year=None, tracks=5)
    assert blocked.poll()[1] == []
    blocked.list(item("MPREb_new", "brand new"), *(item(f"MPREb_{n}", f"of unknown year {n}", year=None) for n in range(5)))
    assert blocked.poll(6)[1] == []  # (the same day: six on one day are too many)
    blocked.seen.releases["MPREb_new"]["d"] = "2026-12-09"  # (had it come a day later)
    assert blocked.poll(7)[1] == ["MPREb_new"]


def test_release_a_search_knew_long_ago_is_not_new_below_newer_ones(blocked):
    blocked.seen.mark("MPREb_old", title="old one", status="filtered", via="search:x", when=NOW - timedelta(days=200))
    blocked.seen.mark("MPREb_above", title="newer", status="notified", via=KEY, when=NOW - timedelta(days=60))
    blocked.list(item("MPREb_above", "newer"), item("MPREb_old", "old one"), tracks=5)
    for hours in (0, 13):
        assert blocked.poll(hours)[1] == [], hours


@pytest.mark.parametrize("days,told", [(1, ["MPREb_new"]), (3, ["MPREb_new"]), (5, [])])
def test_release_listed_below_one_announced_a_few_days_ago_is_new(blocked, days, told):
    blocked.seen.mark("MPREb_above", title="yesterday's", status="notified", via=KEY, when=NOW - timedelta(days=days))
    blocked.list(item("MPREb_above", "yesterday's"), item("MPREb_new", "brand new"))
    assert blocked.poll()[1] == told


def test_release_listed_below_one_that_turned_out_old_is_not_trusted(blocked):
    """(Yesterday a release came in above everything and was old: the order of this tab tells little.)"""
    blocked.seen.mark("MPREb_above", title="re-added", status="stale", via=KEY, when=NOW - timedelta(days=1))
    blocked.list(item("MPREb_above", "re-added"), item("MPREb_new", "brand new"), tracks=5)
    assert blocked.poll()[1] == []


def test_release_listed_below_one_that_waits_is_new(blocked):
    blocked.list(item("MPREb_u", "of unknown year", year=None), item("MPREb_new", "brand new"))
    for hours in (0, 0.5):
        assert blocked.poll(hours)[1] == ([] if hours else ["MPREb_new"])


def test_single_below_one_announced_the_day_before_is_still_announced_after_the_wait(blocked):
    """(The one above used to wait as well, and so did not count as known.)"""
    blocked.seen.mark("MPREb_ep", title="yesterday's", status="notified", via=KEY, when=NOW - timedelta(days=1))
    blocked.list(item("MPREb_ep", "yesterday's"), item("MPREb_u", "of unknown year", year=None), year=None)
    assert blocked.poll()[1] == [] and blocked.poll(13)[1] == ["MPREb_u"]


def test_release_listed_below_one_that_waited_for_days_is_new(blocked, fake_yt):
    """An EP listed five days before it can be played, and a single of its release day below it."""
    blocked.list(item("MPREb_ep", "listed early"), tracks=6)
    for t in fake_yt.albums["MPREb_ep"]["tracks"]:
        t["isAvailable"] = False
    assert blocked.poll()[1] == []
    for t in fake_yt.albums["MPREb_ep"]["tracks"]:
        t["isAvailable"] = True
    blocked.list(item("MPREb_ep", "listed early"), item("MPREb_new", "of that day"))
    assert sorted(blocked.poll(24 * 5)[1]) == ["MPREb_ep", "MPREb_new"]


@pytest.mark.parametrize("days,told", [(0, ["MPREb_new"]), (30, [])])
def test_release_listed_below_one_that_is_no_imas_release(blocked, days, told):
    """(A singer's own single on a channel with both.) Turned down for its artist: that says nothing of its age."""
    blocked.seen.mark("MPREb_own", title="her own", status="filtered", via=KEY, when=NOW - timedelta(days=days))
    blocked.list(item("MPREb_own", "her own"), item("MPREb_new", "brand new"))
    assert blocked.poll()[1] == told


def test_wait_does_not_age_what_was_announced_shortly_before_it(blocked, fake_yt):
    blocked.seen.mark("MPREb_above", title="of that week", status="notified", via=KEY, when=NOW - timedelta(days=2))
    blocked.list(item("MPREb_above", "of that week"), item("MPREb_pre", "playable days later"), tracks=5)
    for t in fake_yt.albums["MPREb_pre"]["tracks"]:
        t["isAvailable"] = False
    assert blocked.poll()[1] == []
    for t in fake_yt.albums["MPREb_pre"]["tracks"]:
        t["isAvailable"] = True
    assert blocked.poll(24 * 5)[1] == ["MPREb_pre"]


def test_title_that_differs_only_in_punctuation_is_the_same(blocked):
    blocked.seen.mark("MPREb_old", title="VOY@GER【SideM盤】", status="baseline", via=KEY, when=NOW - timedelta(days=90))
    blocked.list(item("MPREb_copy", "VOY@GER (SideM盤)"), tracks=5)
    assert blocked.poll()[1] == []


def test_titles_of_punctuation_only_are_told_apart(blocked):
    blocked.seen.mark("MPREb_old", title="!!!", status="baseline", via=KEY, when=NOW - timedelta(days=90))
    blocked.list(item("MPREb_new", "???"))
    assert blocked.poll()[1] == ["MPREb_new"]


def test_long_titles_of_a_series_are_told_apart_by_their_fingerprints(blocked):
    series = "THE IDOLM@STER " + "x" * 80
    blocked.seen.mark("MPREb_1", title=series + " 01", status="baseline", via=KEY, when=NOW - timedelta(days=90))
    blocked.list(item("MPREb_2", series + " 02"), item("MPREb_1b", series + " 01"), tracks=5)
    assert blocked.poll()[1] == ["MPREb_2"]


def test_passing_errors_are_no_bot_check(blocked, fake_yt):
    """The lookups fail for a moment, then work again in the same run."""
    blocked.block["on"] = False
    blocked.seen.song_canaries = ["c1", "c2", "c3"]
    blocked.list(item("MPREb_late", "listed late"), item("MPREb_fine", "readable"))
    fake_yt.songs.update(MPREb_late0=ago(days=200), MPREb_fine0=ago(hours=1), c1=ago(days=60), c2=ago(days=61), c3=ago(days=62))
    original, left = fake_yt.get_song, {"n": 12}

    def get_song(video_id):
        if left["n"]:
            left["n"] -= 1
            raise SERVER_ERROR
        return original(video_id)

    fake_yt.get_song = get_song
    assert blocked.poll()[1] == ["MPREb_fine"] and blocked.seen.releases["MPREb_late"]["s"] == "retry"
    assert blocked.poll(0.5)[1] == [] and blocked.seen.releases["MPREb_late"]["s"] == "stale"


def test_release_is_trusted_only_in_a_run_whose_listing_shows_it(blocked, settings, fake_yt):
    """(Its tab may have dropped it since, or list it under a new browseId.)"""
    solo = tab_sources(settings, [IDOL], "singles")
    fake_yt.tabs[(IDOL.id, "singles")] = [item("MPREb_solo", "solo song"), item(f"MPREb_cat_{IDOL.id}", "catalog", year=2019)]
    fake_yt.albums["MPREb_solo"] = SERVER_ERROR  # (its page cannot be read at first)
    assert blocked.poll(0, sources=solo)[1] == []
    fake_yt.albums["MPREb_solo"] = album("MPREb_solo", "solo song", credit(IDOL))
    assert blocked.poll(2, sources=[])[1] == []
    assert blocked.poll(4, sources=solo)[1] == ["MPREb_solo"]


def test_release_that_left_its_tab_is_not_announced(blocked, fake_yt):
    blocked.list(item("MPREb_x", "listed by mistake"), tracks=2)
    for t in fake_yt.albums["MPREb_x"]["tracks"]:
        t["isAvailable"] = False
    assert blocked.poll()[1] == []
    for t in fake_yt.albums["MPREb_x"]["tracks"]:
        t["isAvailable"] = True
    blocked.list(item("MPREb_x2", "listed by mistake (new)"), tracks=2)
    assert blocked.poll(6)[1] == ["MPREb_x2"]
    assert blocked.poll(14)[1] == []


@pytest.mark.parametrize("day,told", [(3, ["MPREb_dec"]), (20, [])])
def test_release_of_late_december_is_still_new_after_new_year(blocked, settings, client, day, told):
    blocked.list(item("MPREb_dec", "year end"))
    now = datetime(2027, 1, day, 3, 0, tzinfo=timezone.utc)
    _, releases = run(settings, client, blocked.seen, blocked.schedule, [UNIT, IDOL], sources=blocked.srcs, now=now)
    assert [r.browse_id for r in releases] == told


def test_unsorted_listing_proves_nothing(blocked, fake_yt):
    """YouTube refuses to sort the tab: the first release is not the newest."""
    blocked.list(item("MPREb_x", "somewhere in the list"), tracks=5)
    original = fake_yt.get_artist_albums

    def get_artist_albums(browse_id, params, **kw):
        if params in SORTED_PARAMS.values():
            raise KeyError("contents")
        return original(browse_id, params, **kw)

    fake_yt.get_artist_albums = get_artist_albums
    assert blocked.poll()[1] == [] and blocked.seen.releases["MPREb_x"]["s"] == "retry"
    blocked.list(item("MPREb_s", "a single"), item("MPREb_x", "somewhere in the list"))
    assert blocked.poll(1)[1] == []
    _, told, releases = blocked.poll(14)
    assert sorted(told) == ["MPREb_s", "MPREb_x"] and all(r.caution for r in releases)


def test_release_that_never_can_be_played_is_given_up_with_a_notice(blocked, fake_yt):
    blocked.list(item("MPREb_u", "never out"), tracks=5)
    for t in fake_yt.albums["MPREb_u"]["tracks"]:
        t["isAvailable"] = False
    assert blocked.poll()[1] == [] and blocked.poll(24 * 29)[1] == []
    det, told, _ = blocked.poll(24 * 31)
    assert told == [] and blocked.seen.releases["MPREb_u"]["s"] == "stale" and "「never out」" in det.report.notices[0]


@pytest.mark.parametrize("plays,status,warned", [("再生回数 40 回", "pending", True), ("再生回数 3万 回", "stale", False)])
def test_release_added_among_older_ones(blocked, fake_yt, plays, status, warned):
    """Its place tells it is old; hardly played songs leave a doubt."""
    blocked.seen.mark("MPREb_known", title="known", status="baseline", via=KEY, when=NOW - timedelta(days=60))
    blocked.list(item("MPREb_known", "known"), item("MPREb_mid", "added below"), tracks=5)
    fake_yt.albums["MPREb_mid"]["tracks"] = [dict(t, views=plays) for t in fake_yt.albums["MPREb_mid"]["tracks"]]
    assert blocked.poll()[1] == []
    _, told, releases = blocked.poll(13)
    assert blocked.seen.releases["MPREb_mid"]["s"] == status and [bool(r.caution) for r in releases] == ([True] if warned else [])


def test_new_release_listed_under_last_year_is_told_by_its_plays(blocked, fake_yt):
    """(Twelve solo albums of July 2026 are listed under 2025.)"""
    blocked.list(item("MPREb_solo", "solo album", year=2025), year=2025, tracks=9)
    for n, t in enumerate(fake_yt.albums["MPREb_solo"]["tracks"]):
        t["views"] = "再生回数 75万 回" if n == 0 else "再生回数 12 回"
    _, told, releases = blocked.poll()
    assert told == ["MPREb_solo"] and not releases[0].caution


def test_another_edition_with_the_same_title(blocked, fake_yt):
    blocked.seen.mark("MPREb_old", title="same name", status="notified", via=KEY, when=NOW - timedelta(days=1))
    blocked.list(item("MPREb_ed", "same name"), item("MPREb_old", "same name"), tracks=5)
    for t in fake_yt.albums["MPREb_ed"]["tracks"]:
        t["views"] = "再生回数 12 回"
    assert blocked.poll()[1] == []
    _, told, releases = blocked.poll(13)
    assert told == ["MPREb_ed"] and releases[0].caution


def test_release_that_left_its_tab_for_days(blocked, fake_yt):
    """Replaced under another browseId: the known title tells. Gone altogether: old, or told with a warning."""
    blocked.list(*(item(f"MPREb_{k}", f"song {k}", year=2025) for k in "abc"), year=2025, tracks=5)
    for k, plays in (("a", "12"), ("b", "9000"), ("c", "12")):
        fake_yt.albums[f"MPREb_{k}"]["tracks"] = [
            dict(t, isAvailable=False, views=f"再生回数 {plays} 回") for t in fake_yt.albums[f"MPREb_{k}"]["tracks"]]
    assert blocked.poll()[1] == []
    for k in "abc":
        fake_yt.albums[f"MPREb_{k}"]["tracks"] = [dict(t, isAvailable=True) for t in fake_yt.albums[f"MPREb_{k}"]["tracks"]]
    blocked.seen.mark("MPREb_c2", title="song c", status="notified", via=KEY, when=NOW)
    assert blocked.poll(24, sources=[])[1] == []  # (its tab may list it again)
    assert blocked.poll(24 * 4, sources=[])[1] == ["MPREb_a"]
    assert {k: blocked.seen.releases[f"MPREb_{k}"]["s"] for k in "abc"} == {"a": "pending", "b": "stale", "c": "stale"}


def test_release_that_got_popular_while_it_waited(blocked, fake_yt):
    """Few plays when it was first seen (below a known one) count, however many it has after the wait."""
    blocked.seen.mark("MPREb_known", title="known", status="baseline", via=KEY, when=NOW - timedelta(days=60))
    blocked.list(item("MPREb_known", "known"), item("MPREb_mid", "below it"), tracks=5)
    for hours, plays, told in ((0, "再生回数 40 回", []), (13, "再生回数 3万 回", ["MPREb_mid"])):
        for t in fake_yt.albums["MPREb_mid"]["tracks"]:
            t["views"] = plays
        assert blocked.poll(hours)[1] == told


def test_first_album_named_after_a_known_single(blocked):
    blocked.seen.mark("MPREb_single", title="same name", status="baseline", via=KEY, when=NOW - timedelta(days=60))
    blocked.list(item("MPREb_deb", "same name"), tab="albums", tracks=9)
    assert blocked.poll()[1] == []
    _, told, releases = blocked.poll(13)
    assert told == ["MPREb_deb"] and releases[0].caution


def test_solo_release_found_between_polls_of_its_tab_is_announced_when_listed(blocked, settings, client, fake_yt):
    fake_yt.tabs[(IDOL.id, "singles")] = [item("MPREb_solo", "solo song"), item(f"MPREb_cat_{IDOL.id}", "catalog", year=2019)]
    fake_yt.albums["MPREb_solo"] = album("MPREb_solo", "solo song", credit(IDOL))
    det, told, _ = blocked.poll(0, sources=tab_sources(settings, [IDOL], "singles"))
    assert told == ["MPREb_solo"] and not det.report.unhealthy


# --- releases of another artist whose catalog YouTube Music merged into a watched channel --------------------------------
def _credited(fake_yt, bid, name, *more):
    fake_yt.albums[bid]["artists"] = [{"name": name, "id": UNIT.id}, *more]


@pytest.mark.parametrize("on", [True, False])  # (whether upload times are refused)
def test_release_credited_under_another_name_is_not_announced(blocked, fake_yt, on):
    blocked.block["on"] = on
    blocked.list(item("MPREb_1", "In Concert: Oceans"), item("MPREb_2", "In Concert: Family"), item("MPREb_new", "brand new"))
    for bid in ("MPREb_1", "MPREb_2", "MPREb_new"):
        fake_yt.songs[f"{bid}0"] = ago(hours=1)
    for bid in ("MPREb_1", "MPREb_2"):
        _credited(fake_yt, bid, "Straylight Orchestra")
    det, told, _ = blocked.poll()
    assert told == ["MPREb_new"] and blocked.seen.releases["MPREb_1"]["s"] == "filtered"
    assert len(det.report.notices) == 1 and "別の名義（Straylight Orchestra）の作品が 2 件" in det.report.notices[0]
    assert "「In Concert: Oceans」https://" in det.report.notices[0]
    assert blocked.poll(0.5)[0].report.notices == []


@pytest.mark.parametrize("name", ["ストレイライト", "ｽﾄﾚｲ ﾗｲﾄ", "ストレイライト(芹沢あさひ, 黛 冬優子, 和泉愛依)", "ストレイライト （CV．someone）", "！？"])
def test_same_artist_written_differently(blocked, fake_yt, name):
    blocked.list(item("MPREb_new", "brand new"))
    _credited(fake_yt, "MPREb_new", name)
    assert blocked.poll()[1] == ["MPREb_new"]


def test_renamed_channel_still_announces_its_imas_releases(blocked, fake_yt):
    """(An IM@S title, or another watched artist in the credits, speaks for the release.)"""
    blocked.list(item("MPREb_t", "THE IDOLM@STER SHINY COLORS 01"), item("MPREb_c", "brand new"), item("MPREb_o", "credited otherwise"))
    _credited(fake_yt, "MPREb_t", "STRAYLIGHT")
    _credited(fake_yt, "MPREb_c", "STRAYLIGHT", {"name": IDOL.name, "id": IDOL.id})
    fake_yt.albums["MPREb_o"]["artists"] = [{"name": "シャイニーカラーズ", "id": None}]
    assert sorted(blocked.poll()[1]) == ["MPREb_c", "MPREb_o", "MPREb_t"]


def test_watched_names_are_the_channels_names():
    """The credits of 2025-2026 on channels whose releases need not name IM@S in their title: a wrong name in
    artists.json (コメティック was listed as "No 1 feel alone") would keep all of them from being announced."""
    settings = load_settings(ROOT / "config" / "settings.toml")
    watched = {a.id: a for a in load_artists(ROOT / "config" / "artists.json")}
    trusted = {i for i, a in watched.items() if not a.strict}
    credits = json.loads((ROOT / "tests" / "data" / "credits_2026.json").read_text(encoding="utf-8"))
    told = {}
    for channel, names in credits.items():
        for name in names:
            foreign = foreign_credit(settings, "Untitled", [{"id": channel, "name": name}], channel, watched[channel].name, trusted)
            told.setdefault(bool(foreign), set()).add(name)
    assert told[True] == {"ROCO", "Eternal Harmony", "ETERNAL HARMONY", "Julia"} and len(told[False]) > 60


def test_a_namesake_with_a_channel_of_its_own_is_told(settings):
    """YouTube Music lists "Olympus (Greek Meditation)" on the channel of エターナルハーモニー."""
    from imas_ytm.relevance import IdolNames

    unit, other, outside = cid("u"), cid("i"), cid("z")
    settings.idols = {"花海佑芽": "GAKUEN"}
    idols = IdolNames(settings, [artist("u", "エターナルハーモニー")])

    def foreign(title, *credit):
        return foreign_credit(settings, title, [{"name": n, "id": i} for n, i in credit], unit, "エターナルハーモニー",
                              {unit, other}, idols)

    assert foreign("Olympus (Greek Meditation)", ("Eternal Harmony", outside)) == "Eternal Harmony"
    assert foreign("THE IDOLM@STER LIVE THE@TER HARMONY 04", ("someone", outside)) is None
    assert foreign("a song", ("another unit", other), ("composer", outside)) is None
    assert foreign("a song", ("エターナルハーモニー", unit), ("composer", outside)) is None
    assert foreign("a song", ("天海春香、島村卯月", None)) is None  # (a credit without a link tells nothing)
    assert foreign("a song (feat. 花海佑芽)", ("かめりあ", outside)) is None
    assert foreign("a song") is None
