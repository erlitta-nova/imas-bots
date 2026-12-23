"""A release whose upload times a block (YouTube's bot check) kept from being read is asked again in the next runs."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import NOW, album, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, tab_sources
from test_round7 import SERVER_ERROR, ago, credit, player, tracks_of, trk
from test_round9 import CAT
from test_round10 import mv
from test_round11 import _canaries, _copy_on_unit_singles, _new_album_with_lead, elsewhere

from imas_ytm.scheduler import build_sources

IDOL = IDOLS[0]
BLOCK = {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}


def switch(fake_yt):
    """Turns YouTube's bot check on and off."""
    original, state = fake_yt.get_song, {"on": True}

    def get_song(video_id):
        if state["on"]:
            fake_yt.calls.append(("get_song", video_id))
            return BLOCK
        return original(video_id)

    fake_yt.get_song = get_song
    return state


@pytest.fixture
def waiting(settings, client, fake_yt):
    """A new solo single listed without a year (its listing alone does not show it is new), found in a run in
    which upload times are blocked. Its tab is not due again for hours."""
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, IDOL], {})
    block = switch(fake_yt)
    fake_yt.tabs[(IDOL.id, "singles")] = [item("MPREb_solo", "new solo", year=None), item("MPREb_solo_cat", "old", year=2019)]
    fake_yt.albums["MPREb_solo"] = album("MPREb_solo", "new solo", credit(IDOL), year=None)
    fake_yt.songs["v_MPREb_solo"] = ago(hours=1)

    def attempt(minutes, *, listed=False):
        srcs = tab_sources(settings, [IDOL], "singles") if listed else []
        return run(settings, client, seen, schedule, [UNIT, IDOL], sources=srcs, now=NOW + timedelta(minutes=minutes))

    det, releases = attempt(0, listed=True)
    assert releases == [] and det.report.publish_blocked and seen.releases["MPREb_solo"]["s"] == "retry"
    return seen, schedule, block, attempt


def test_blocked_release_is_asked_again_in_the_next_runs_until_it_can_be_read(waiting):
    seen, schedule, block, attempt = waiting
    before = json.dumps(seen.to_json(), ensure_ascii=False, sort_keys=True)
    for minutes in (28, 59, 90):  # (runs drift by a few minutes)
        det, releases = attempt(minutes)
        assert releases == [] and det.report.stats["orphan_retry"] == 1 and det.report.publish_blocked
    assert json.dumps(seen.to_json(), ensure_ascii=False, sort_keys=True) == before  # (no commit for each attempt)
    block["on"] = False
    det, releases = attempt(120)
    assert [r.browse_id for r in releases] == ["MPREb_solo"] and not det.report.unhealthy
    assert "MPREb_solo" not in schedule.albums


def test_in_a_lasting_block_the_release_is_asked_every_two_hours_again(waiting, fake_yt):
    _, _, block, attempt = waiting
    fake_yt.albums["MPREb_solo"]["tracks"] += tracks_of("more", 4)  # (more than a single: never announced without a date)
    fake_yt.albums["MPREb_solo"]["trackCount"] = 5
    asked = [m for m in range(30, 24 * 60 + 1, 30) if attempt(m)[0].report.stats["orphan_retry"]]
    assert asked == [*range(30, 12 * 60, 30), *range(13 * 60 + 30, 24 * 60 + 1, 120)]  # (each failed run mails the operator)
    block["on"] = False
    _, releases = attempt(25 * 60 + 30)
    assert [r.browse_id for r in releases] == ["MPREb_solo"]


def test_two_runs_right_after_each_other_ask_once(waiting):
    _, _, block, attempt = waiting
    block["on"] = False
    det, releases = attempt(5)  # (GitHub's own schedule fires as well)
    assert releases == [] and det.report.stats["orphan_retry"] == 0
    _, releases = attempt(30)
    assert [r.browse_id for r in releases] == ["MPREb_solo"]


def test_blocked_attempt_put_off_by_the_run_is_made_in_the_next_one(settings, waiting):
    _, _, block, attempt = waiting
    block["on"] = False
    limit, settings.max_enrich_per_run = settings.max_enrich_per_run, 0
    det, releases = attempt(30)
    assert releases == [] and det.report.stats["deferred"] == 1
    settings.max_enrich_per_run = limit
    _, releases = attempt(60)
    assert [r.browse_id for r in releases] == ["MPREb_solo"]


def test_a_page_that_fails_after_a_block_is_asked_every_two_hours(fake_yt, waiting):
    seen, schedule, block, attempt = waiting
    page, fake_yt.albums["MPREb_solo"] = fake_yt.albums["MPREb_solo"], SERVER_ERROR
    block["on"] = False
    det, _ = attempt(30)
    assert det.report.stats["orphan_retry"] == 1 and "bl" not in schedule.albums["MPREb_solo"]
    fake_yt.albums["MPREb_solo"] = page
    for minutes in (60, 90, 120, 149):
        det, releases = attempt(minutes)
        assert releases == [] and det.report.stats["orphan_retry"] == 0
    _, releases = attempt(150)
    assert [r.browse_id for r in releases] == ["MPREb_solo"]


def test_a_track_that_fails_while_others_answer_does_not_hurry_the_release(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    original = fake_yt.get_song
    fake_yt.get_song = lambda v: BLOCK if v == "odd" else original(v)  # (one track only: lookups work)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_part", "partly read"), CAT]
    fake_yt.albums["MPREb_part"] = album("MPREb_part", "partly read", UNIT_CREDIT, tracks=[trk("read"), trk("odd")])
    fake_yt.songs["read"] = ago(days=300)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_part"]["s"] == "retry" and not det.report.publish_blocked
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(minutes=30))
    assert det.report.stats["orphan_retry"] == 0
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=2))
    assert det.report.stats["orphan_retry"] == 1


def test_once_lookups_work_again_the_wait_for_a_song_version_is_not_hurried(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    block = switch(fake_yt)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_mv", "lead single", year=None), CAT]
    fake_yt.albums["MPREb_mv"] = album("MPREb_mv", "lead single", UNIT_CREDIT, year=None,
                                       tracks=[mv("Lead", "mv_lead"), trk("bside")])
    fake_yt.songs.update(bside=ago(days=300), mv_lead=ago(days=1))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.publish_blocked and schedule.albums["MPREb_mv"]["bl"]
    block["on"] = False
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(minutes=30))
    assert det.report.stats["orphan_retry"] == 1 and seen.releases["MPREb_mv"]["s"] == "retry"  # (its song is not found yet)
    assert "bl" not in schedule.albums["MPREb_mv"]
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(minutes=60))
    assert det.report.stats["orphan_retry"] == 0


def test_a_release_that_comes_to_wait_for_its_twins_tab_is_not_hurried(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, IDOL], {})
    switch(fake_yt)
    seen.mark("MPREb_twin", title="Same Name", status="notified", via=f"{IDOL.id}:singles", when=NOW - timedelta(days=20))
    fake_yt.tabs[(IDOL.id, "singles")] = [item("MPREb_twin", "Same Name")]  # (still listed: another release)
    _copy_on_unit_singles(fake_yt, IDOL, "Same Name")
    unit = tab_sources(settings, [UNIT], "singles")
    run(settings, client, seen, schedule, [UNIT, IDOL], sources=unit)
    assert schedule.albums["MPREb_copy"]["bl"]
    fake_yt.tabs[(IDOL.id, "singles")] = SERVER_ERROR  # (is the twin still there?)
    det, _ = run(settings, client, seen, schedule, [UNIT, IDOL], sources=unit, now=NOW + timedelta(minutes=30))
    assert det.report.stats["relink_wait"] == 1
    det, _ = run(settings, client, seen, schedule, [UNIT, IDOL], sources=[], now=NOW + timedelta(minutes=60))
    assert det.report.stats["orphan_retry"] == 0


def test_a_block_does_not_hurry_a_release_with_nothing_left_to_read(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    down = {"on": False}
    player(fake_yt, fail={"p_glow"}, down=down)
    fake_yt.songs["orig_glow"] = ago(days=900)  # (its song is known to be old: it waits for a version of its own)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "orig_glow")]
    for hours in range(3):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
    down["on"] = True
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert det.report.publish_blocked and seen.releases["MPREb_nb"]["s"] == "retry"
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3, minutes=30))
    assert det.report.stats["orphan_retry"] == 0


def test_searches_that_list_a_waiting_release_in_turn_do_not_rewrite_the_record(settings, client, fake_yt):
    settings.search_queries = ["THE IDOLM@STER", "THE IDOLM@STER SERIES X"]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    brand, series = [s for s in build_sources([UNIT], settings) if s.kind == "search"]
    va = [{"name": "Various Artists", "id": None}]
    hit = item("MPREb_va", "THE IDOLM@STER SERIES X 02", artists=va)
    seen.baselined |= {brand.key, series.key}
    fake_yt.searches = {brand.query: [hit], series.query: [hit]}
    fake_yt.albums["MPREb_va"] = album("MPREb_va", hit["title"], va)
    fake_yt.songs["v_MPREb_va"] = ago(hours=1)
    block = switch(fake_yt)

    def attempt(minutes, source):
        return run(settings, client, seen, schedule, [UNIT], sources=[source], now=NOW + timedelta(minutes=minutes))

    attempt(0, series)
    before = json.dumps(seen.to_json(), ensure_ascii=False, sort_keys=True)
    for minutes, source in ((30, brand), (60, series), (90, brand)):
        attempt(minutes, source)
        assert json.dumps(seen.to_json(), ensure_ascii=False, sort_keys=True) == before, minutes
    settings.search_queries = [brand.query]  # (the series query is taken out: the one that lists it takes over)
    attempt(120, brand)
    assert seen.releases["MPREb_va"]["v"] == brand.key
    block["on"] = False
    _, releases = attempt(150, brand)
    assert [r.browse_id for r in releases] == ["MPREb_va"]
