"""While YouTube refuses every upload time, the play counts show whether a release only a search finds is new."""

from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import NOW, album, item
from test_blocked_retry import switch
from test_detector import UNIT, _baselined, run
from test_hardening import UNIT_CREDIT
from test_listing_trust import blocked  # noqa: F401  (fixture)
from test_round10 import mv
from test_round7 import SERVER_ERROR, ago, player
from test_round9 import CAT, KEY

from imas_ytm.models import play_count
from imas_ytm.scheduler import Source

VA = [{"name": "Various Artists", "id": None}]
TITLE = "THE IDOLM@STER V.A. 01"


def track(title, plays, n=0):
    return {"title": title, "videoId": f"va{n}_{abs(hash(title)) % 10**6}", "videoType": "MUSIC_VIDEO_TYPE_ATV",
            "duration": "4:00", "views": plays, "artists": VA}


@pytest.fixture
def found(settings, client, fake_yt):
    """``poll(*tracks)``: a search finds a V.A. release with these tracks while upload times are refused."""
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    block = switch(fake_yt)
    query = settings.search_queries[0]
    seen.baselined.add(f"search:{query}")
    search = [Source(key=f"search:{query}", kind="search", name="search", query=query)]

    def poll(*tracks, hours=0, year=2026, bid="MPREb_va", title=TITLE):
        fake_yt.searches[query] = [item(bid, title, artists=VA, year=year)]
        fake_yt.albums[bid] = album(bid, title, VA, tracks=list(tracks), year=year)
        det, releases = run(settings, client, seen, schedule, [UNIT], sources=search, now=NOW + timedelta(hours=hours))
        return det, [r.browse_id for r in releases]

    poll.seen, poll.schedule, poll.block, poll.query = seen, schedule, block, query
    return poll


@pytest.mark.parametrize("text,plays", [
    ("再生回数 282 回", 282), ("再生回数 1万 回", 10_000), ("再生回数 2.2万 回", 22_000), ("再生回数 1.5億 回", 150_000_000),
    ("再生回数 1,234 回", 1234), ("99K plays", 99_000), ("1.2M plays", 1_200_000), ("12 minutes", 12), ("回", None), (None, None),
])
def test_play_count(text, plays):
    assert play_count(text) == plays


@pytest.mark.parametrize("tracks,told", [
    ([("New Song", "再生回数 12 回"), ("New Song (Off Vocal)", "再生回数 3 回")], True),
    ([("New Song", "再生回数 999 回")], True),
    ([("Old Song", "再生回数 1000 回")], False),
    ([("Old Song", "再生回数 1万 回"), ("Old Song (Off Vocal)", "再生回数 110 回")], False),  # (side tracks tell nothing)
    ([("Old Song", "再生回数 1万 回"), ("Old Song (Game Size)", "再生回数 90 回"), ("ドラマ「a」", "再生回数 90 回")], False),
    ([("Hit of Last Year", "再生回数 75万 回"), ("New Song", "再生回数 40 回")], True),  # (an album with an old song on it)
    ([("Hit of Last Year", "再生回数 75万 回"), ("New Song", None)], True),  # (not counted yet)
    ([("Song (GAME VERSION)", "再生回数 40 回")], True),  # (nothing but a side track: it is the release)
    ([("DRAMATIC STARS", "再生回数 2万 回"), ("DRAMATIC STARS (Off Vocal)", "再生回数 3 回")], False),
    ([("New Song", "多数"), ("Old Song", "再生回数 1万 回")], False),  # (a form not known)
])
def test_least_played_song_tells_whether_a_search_hit_is_new(found, tracks, told):
    det, releases = found(*(track(t, p, n) for n, (t, p) in enumerate(tracks)))
    assert releases == (["MPREb_va"] if told else [])
    assert det.report.publish_blocked and not det.report.unhealthy
    assert found.seen.releases["MPREb_va"]["s"] == ("pending" if told else "retry")
    if not told:  # (perhaps popular, perhaps old: said with a warning, after waiting for upload times)
        det, releases = found(*(track(t, p, n) for n, (t, p) in enumerate(tracks)), hours=13)
        assert releases == ["MPREb_va"] and det.releases[0].caution


@pytest.mark.parametrize("shown", [True, False])
def test_page_without_any_count_is_new_only_if_others_show_theirs(found, fake_yt, shown):
    """(YouTube may stop telling play counts, or the parser may stop finding them.)"""
    found.seen.releases[f"MPREb_cat_{UNIT.id}"].update(d="2026-11-01", y=2019)
    fake_yt.albums[f"MPREb_cat_{UNIT.id}"] = album(
        "x", "catalog", UNIT_CREDIT, tracks=[track("Known Song", "再生回数 3万 回" if shown else None)])
    assert found(track("New Song", None))[1] == (["MPREb_va"] if shown else [])
    if not shown:
        det, told = found(track("New Song", None), hours=13)
        assert told == ["MPREb_va"] and det.releases[0].caution


def test_new_releases_are_no_measure_of_whether_counts_are_shown(found, fake_yt):
    """The pages asked for that are of releases known for a while: new ones have no counts yet."""
    found.seen.releases[f"MPREb_cat_{UNIT.id}"].update(d="2026-11-01", y=2019)
    fake_yt.albums[f"MPREb_cat_{UNIT.id}"] = album("x", "catalog", UNIT_CREDIT, tracks=[track("Known", "再生回数 3万 回")])
    for n in range(3):
        found.seen.mark(f"MPREb_n{n}", title=f"new {n}", status="notified", via=KEY, when=NOW, extra={"y": 2026})
        fake_yt.albums[f"MPREb_n{n}"] = album("x", f"new {n}", UNIT_CREDIT, tracks=[track("Uncounted", None)])
    found.schedule.album_canaries["ok"] = [f"MPREb_n{n}" for n in range(3)]
    assert found(track("New Song", None))[1] == ["MPREb_va"]


def test_song_read_as_old_before_outweighs_play_counts(found, fake_yt):
    found.block["on"] = False
    songs = track("Old Song", "再生回数 5 回"), track("Other Song", "再生回数 5 回", 1)
    fake_yt.songs[songs[0]["videoId"]] = ago(days=200)
    player(fake_yt, fail={songs[1]["videoId"]})
    assert found(*songs)[1] == [] and found.seen.releases["MPREb_va"]["s"] == "retry"
    switch(fake_yt)
    assert found(*songs, hours=2)[1] == []


def test_upload_times_decide_when_they_can_be_read(found, fake_yt):
    found.block["on"] = False
    song = track("Hardly Known Song", "再生回数 5 回")
    fake_yt.songs[song["videoId"]] = ago(days=200)
    assert found(song)[1] == [] and found.seen.releases["MPREb_va"]["s"] == "stale"


def test_other_failures_are_no_reason_to_trust_play_counts(found, fake_yt):
    found.block["on"] = False
    player(fake_yt, down={"on": True})
    det, told = found(track("New Song", "再生回数 5 回"))
    assert told == [] and det.report.publish_blocked and det.report.unhealthy


@pytest.mark.parametrize("year,told", [(2025, ["MPREb_va"]), (None, ["MPREb_va"]), (2024, [])])
def test_search_hit_listed_under_another_year(found, year, told):
    assert found(track("New Song", "再生回数 5 回"), year=year)[1] == told


def test_search_hit_with_a_known_title_is_the_known_release(found):
    found.seen.mark("MPREb_old", title=TITLE, status="baseline", via=KEY, when=NOW - timedelta(days=30))
    assert found(track("New Song", "再生回数 5 回"))[1] == []
    det, told = found(track("New Song", "再生回数 5 回"), hours=13)
    assert told == [] and found.seen.releases["MPREb_va"]["s"] == "stale" and det.report.notices == []


def test_many_doubtful_search_hits_at_once_are_told_in_one_notice(settings, client, fake_yt, found):
    """(YouTube answers searches differently from one day to the next.)"""
    hits = [f"MPREb_h{n}" for n in range(8)]
    fake_yt.searches[found.query] = [item(b, f"THE IDOLM@STER V.A. {b}", artists=VA) for b in hits]
    for n, b in enumerate(hits):
        fake_yt.albums[b] = album(b, f"THE IDOLM@STER V.A. {b}", VA, tracks=[track("Old Song", "再生回数 1万 回", n)])
    search = [Source(key=f"search:{found.query}", kind="search", name="search", query=found.query)]
    for hours, told in ((0, 0), (13, 5)):
        det, releases = run(settings, client, found.seen, found.schedule, [UNIT], sources=search, now=NOW + timedelta(hours=hours))
        assert len(releases) == told
    assert len(det.report.notices) == 1 and "3 件" in det.report.notices[0]


@pytest.mark.parametrize("volumes", [3, 4])
def test_first_poll_of_a_new_query(settings, client, fake_yt, found, volumes):
    """A query added for a series: a few unknown volumes are told, a whole series is recorded silently."""
    found.seen.baselined.discard(f"search:{found.query}")
    hits = [f"MPREb_h{n}" for n in range(volumes)]
    fake_yt.searches[found.query] = [item(b, f"THE IDOLM@STER V.A. {b}", artists=VA) for b in hits]
    for n, b in enumerate(hits):
        fake_yt.albums[b] = album(b, f"THE IDOLM@STER V.A. {b}", VA, tracks=[track("Song", "再生回数 300 回", n)])
    search = [Source(key=f"search:{found.query}", kind="search", name="search", query=found.query)]
    told = []
    for hours in (0, 13):
        det, releases = run(settings, client, found.seen, found.schedule, [UNIT], sources=search, now=NOW + timedelta(hours=hours))
        told += releases
        assert not det.report.unhealthy and det.report.notices == []
    assert len(told) == (3 if volumes == 3 else 0)
    assert {found.seen.releases[b]["s"] for b in hits} == {"pending" if volumes == 3 else "baseline"}


def test_search_hit_that_waited_is_announced_once_it_can_be_played(found):
    songs = [dict(track(f"Song {n}", None if n else "再生回数 5 回", n), isAvailable=False) for n in range(3)]
    assert found(*songs)[1] == []
    assert found(*(dict(s, isAvailable=True) for s in songs), hours=2)[1] == ["MPREb_va"]


@pytest.mark.parametrize("version", ["unreadable", "not found yet"])
def test_music_video_only_release_of_a_search_is_told_by_its_plays(found, fake_yt, version):
    found.seen.song_canaries = ["c1", "c2"]
    if version == "unreadable":
        fake_yt.pairs["mv_x"] = "atv_x"
    assert found(dict(mv("Song (GAME VERSION)", "mv_x"), views="再生回数 40 回"))[1] == ["MPREb_va"]


def test_first_poll_is_told_by_play_counts(blocked, fake_yt):  # noqa: F811
    """(A channel added to the watchlist, or found by the bot: its older releases of this year must not be told.)"""
    blocked.seen.baselined.discard(KEY)
    blocked.list(item("MPREb_new", "brand new"), item("MPREb_old", "of last spring"))
    for bid, plays in (("MPREb_new", "再生回数 8 回"), ("MPREb_old", "再生回数 4万 回")):
        fake_yt.albums[bid]["tracks"][0]["views"] = plays
    det, told, _ = blocked.poll()
    assert told == ["MPREb_new"]
    _, told, releases = blocked.poll(13)
    assert told == ["MPREb_old"] and releases[0].caution  # (or popular from the start)


def test_play_counts_do_not_vouch_for_a_catalog_merged_into_a_channel(blocked, fake_yt):  # noqa: F811
    """(Songs of a little known artist of that name are hardly played, however old.)"""
    blocked.list(*(item(f"MPREb_{n}", f"foreign {n}") for n in range(6)))
    for n in range(6):
        fake_yt.albums[f"MPREb_{n}"]["tracks"][0]["views"] = "再生回数 27 回"
    assert blocked.poll()[1] == []
