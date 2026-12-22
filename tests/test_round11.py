"""Regression tests for the round-11 review findings (the medium ones)."""

from __future__ import annotations

import json
from datetime import timedelta

from conftest import NOW, ROOT, album, artist, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, _unfinished_seed_state, cli_env, tab_sources  # noqa: F401
from test_notify_embeds import rel
from test_round4 import clock, load, tracks_of  # noqa: F401
from test_round7 import ATV, DEAD, OMV, SERVER_ERROR, ago, credit, player, trk
from test_round9 import ACAT, CAT
from test_round10 import CountingHook, mv

import imas_ytm.cli as cli
from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.scheduler import build_sources, interval_minutes, select_due
from imas_ytm.state import ScheduleState, SeenState, iso
from imas_ytm.webhook import WebhookError


def elsewhere(video_id, title, album_id, artists=UNIT_CREDIT):
    return {"videoId": video_id, "videoType": ATV, "title": title, "album": {"id": album_id}, "artists": artists}


# --- ARF10-1: a fresh version of the song on another release proves nothing when the song is old -----------------
def test_fresh_version_on_another_release_of_a_song_whose_video_is_old_proves_nothing(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_rl", "re-listed old single"), CAT]
    fake_yt.albums["MPREb_rl"] = album("MPREb_rl", "re-listed old single", UNIT_CREDIT, tracks=[mv("Spread", "mv_rl")])
    fake_yt.song_extra.append(elsewhere("comp_rl", "Spread", "MPREb_newcomp"))  # (on a compilation 3 days old)
    fake_yt.songs.update(mv_rl=ago(days=300), comp_rl=ago(days=3))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_rl"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and (seen.releases["MPREb_rl"]["s"], seen.releases["MPREb_rl"]["r"]) == ("stale", "date")


def test_old_version_of_the_song_elsewhere_counts_whichever_ranks_first(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_an", "anniversary single"), CAT]
    fake_yt.albums["MPREb_an"] = album("MPREb_an", "anniversary single", UNIT_CREDIT,
                                       tracks=[mv("Hello", "mv_an"), trk("bside_an")])
    fake_yt.song_extra += [elsewhere("comp_an", "Hello", "MPREb_newcomp"), elsewhere("orig_an", "Hello", "MPREb_2019")]
    fake_yt.songs.update(bside_an=ago(days=900), mv_an=ago(days=2), comp_an=ago(days=3), orig_an=ago(days=900))
    for minutes in (0, 70):  # (the second run judges from the search kept for 2 hours)
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(minutes=minutes))
        assert releases == [] and seen.releases["MPREb_an"]["s"] == "retry"
    assert schedule.albums["MPREb_an"]["pm"]["mv_an"][4] == ["orig_an"]
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_an"]["s"] == "stale"
    assert any("別のリリースの同じ曲名" in n for n in det.report.notices)


def test_new_song_found_on_its_new_single_proves_the_album_new(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_na", "new album"), CAT]
    fake_yt.albums["MPREb_na"] = album("MPREb_na", "new album", UNIT_CREDIT, tracks=[mv("Brand New", "mv_na"), trk("old_na")])
    fake_yt.song_extra.append(elsewhere("single_na", "Brand New", "MPREb_newsingle"))
    fake_yt.songs.update(old_na=ago(days=400), mv_na=ago(days=5), single_na=ago(days=5))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_na"]


def test_music_video_whose_date_cannot_be_read_for_a_moment_is_read_again_before_a_version_elsewhere_decides(
        settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = {"mv_rd"}
    player(fake_yt, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_rd", "re-delivered"), CAT]
    fake_yt.albums["MPREb_rd"] = album("MPREb_rd", "re-delivered", UNIT_CREDIT, tracks=[mv("Echo", "mv_rd")])
    fake_yt.song_extra.append(elsewhere("comp_rd", "Echo", "MPREb_newcomp"))
    fake_yt.songs.update(mv_rd=ago(days=300), comp_rd=ago(days=3))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_rd"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_rd"]["s"] == "stale"


def test_first_poll_release_is_not_proven_new_by_a_version_from_before_its_listing(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=30))
    newcomer = artist(93, "another new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_fp", "first poll")]
    fake_yt.albums["MPREb_fp"] = album("MPREb_fp", "first poll", credit(newcomer),
                                       tracks=[mv("Debut", "mv_fp", credit(newcomer)), trk("atv_fp")])
    fake_yt.song_extra.append(elsewhere("comp_fp", "Debut", "MPREb_comp", credit(newcomer)))
    # (Art Track from before the bot; the song on a compilation and its video ten days before the listing)
    fake_yt.songs.update(atv_fp=ago(days=40), mv_fp=ago(days=10), comp_fp=ago(days=10))
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == []
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert seen.releases["MPREb_fp"]["s"] == "baseline"


# --- ARF10-2 / NEW-1: a songs search failing for one title only is no outage ------------------------------------------
def test_songs_search_failing_for_one_title_only_is_taken_as_not_found(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_kf", "lead single"), CAT]
    fake_yt.albums["MPREb_kf"] = album("MPREb_kf", "lead single", UNIT_CREDIT, tracks=[mv("Lead KF", "mv_kf"), trk("old_kf")])
    fake_yt.pairs["mv_kf"] = KeyError("musicResponsiveListItemRenderer")  # (the parser fails on one of its hits)
    fake_yt.songs.update(old_kf=ago(days=300), mv_kf=ago(days=3))
    for hours in (0, 2, 4, 6, 8):
        det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert releases == [] and not det.report.pair_outage and not det.report.unhealthy
        assert schedule.pair_fail_since == "" and det.report.pair_probe_lookups == 1  # (the search canary answers)
    assert schedule.albums["MPREb_kf"]["pm"]["mv_kf"][1] == "none"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_kf"]  # (by its video, as for a song not found)


def test_songs_search_that_answered_in_the_run_needs_no_canary(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_k2", "double single"), CAT]
    fake_yt.albums["MPREb_k2"] = album("MPREb_k2", "double single", UNIT_CREDIT,
                                       tracks=[mv("Fine", "mv_ok"), mv("Broken", "mv_k2"), trk("atv_ok")])
    fake_yt.pairs.update(mv_ok="atv_ok", mv_k2=KeyError("musicResponsiveListItemRenderer"))
    fake_yt.songs.update(atv_ok=ago(days=300), mv_ok=ago(days=300), mv_k2=ago(days=3))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert (det.report.pair_lookups, det.report.pair_errors, det.report.pair_probe_lookups) == (2, 1, 0)
    assert schedule.albums["MPREb_k2"]["pm"]["mv_k2"][1] == "none"


def test_search_canary_is_left_out_of_the_error_ratio():
    from imas_ytm.detector import RunReport

    assert not RunReport(pair_lookups=5, pair_errors=3, pair_probe_lookups=1, pair_probe_errors=1).publish_unhealthy
    assert RunReport(pair_lookups=5, pair_errors=3).publish_unhealthy
    # (a canary that answers is no search of a song that answered: 3 of 5 failed)
    assert RunReport(pair_lookups=6, pair_errors=3, pair_probe_lookups=1, publish_lookups=10).publish_unhealthy


# --- NEW-3: reading the song's version elsewhere fails, or it is removed: the video proves nothing --------------------
def test_passing_error_reading_the_songs_version_elsewhere_does_not_let_its_video_decide(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = {"orig_oc"}
    player(fake_yt, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_oc", "anniversary video"), CAT]
    fake_yt.albums["MPREb_oc"] = album("MPREb_oc", "anniversary video", UNIT_CREDIT, tracks=[mv("Anthem", "mv_oc")])
    fake_yt.song_extra.append(elsewhere("orig_oc", "Anthem", "MPREb_orig"))
    fake_yt.songs.update(mv_oc=ago(days=3), orig_oc=ago(days=900))
    for at in (timedelta(0), timedelta(days=1, hours=1), timedelta(days=4, hours=1)):  # (still failing after 4 days)
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_oc"]["s"] == "retry", at
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=8))
    assert releases == [] and seen.releases["MPREb_oc"]["s"] == "stale"


def test_songs_version_removed_on_another_release_proves_nothing_before_the_long_wait(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    player(fake_yt, dead={"orig_og"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_og", "collection"), CAT]
    fake_yt.albums["MPREb_og"] = album("MPREb_og", "collection", UNIT_CREDIT, tracks=[mv("Hymn", "mv_og"), trk("old_og")])
    fake_yt.song_extra.append(elsewhere("orig_og", "Hymn", "MPREb_orig"))
    fake_yt.songs.update(old_og=ago(days=900), mv_og=ago(days=3))
    for at in (timedelta(0), timedelta(days=1, hours=1)):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_og"]["s"] == "retry", at
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_og"]["s"] == "stale"


# --- NEW-2 / SMS10-1: the relink wait on an emptied tab ---------------------------------------------------------------
def _twin_on_idol_tab(settings, client, fake_yt, title, *, albums_tab=False):
    idol = IDOLS[0]
    if albums_tab:
        fake_yt.tabs[(UNIT.id, "albums")] = [ACAT]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, idol], {})
    seen.mark("MPREb_twin", title=title, status="notified", via=f"{idol.id}:singles", when=NOW - timedelta(days=20))
    fake_yt.tabs[(idol.id, "singles")] = []  # (answers without any release while other tabs list theirs)
    return idol, seen, schedule


def test_album_named_after_a_single_whose_tab_answers_empty_is_not_taken_for_it(settings, client, fake_yt):
    idol, seen, schedule = _twin_on_idol_tab(settings, client, fake_yt, "Fighting My Way", albums_tab=True)
    srcs = tab_sources(settings, [UNIT], "albums")
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_alb", "Fighting My Way", kind="アルバム"), ACAT]
    fake_yt.albums["MPREb_alb"] = album("MPREb_alb", "Fighting My Way", UNIT_CREDIT + credit(idol), tracks=tracks_of("f", 6))
    fake_yt.songs.update({f"f{i}": ago(hours=1) for i in range(6)})
    for hours in (0, 2):
        run(settings, client, seen, schedule, [UNIT, idol], sources=srcs, now=NOW + timedelta(hours=hours))
    assert (seen.releases["MPREb_alb"]["rl"], seen.releases["MPREb_alb"]["rv"]) == ("MPREb_twin", 2)
    _, releases = run(settings, client, seen, schedule, [UNIT, idol], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_alb"]


def _copy_on_unit_singles(fake_yt, idol, title):
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_copy", title), CAT]
    fake_yt.albums["MPREb_copy"] = album("MPREb_copy", title, UNIT_CREDIT + credit(idol))
    fake_yt.songs["v_MPREb_copy"] = ago(hours=1)  # (a new upload)


def test_relink_twin_on_a_tab_accepted_as_empty_is_recognized(settings, client, fake_yt):
    idol, seen, schedule = _twin_on_idol_tab(settings, client, fake_yt, "Only Song")
    ikey = f"{idol.id}:singles"
    # (accepted as empty days ago; due in this run)
    schedule.get(ikey).update(count=0, errors=0, vanished_streak=31, vanished_ok=True, last=iso(NOW - timedelta(days=3)))
    _copy_on_unit_singles(fake_yt, idol, "Only Song")
    det, _ = run(settings, client, seen, schedule, [UNIT, idol], sources=tab_sources(settings, [UNIT, idol], "singles"))
    assert ikey in det._polled and ikey not in det._extra_listings
    assert (seen.releases["MPREb_copy"]["rl"], seen.releases["MPREb_copy"]["rv"]) == ("MPREb_twin", 1)
    fake_yt.tabs[(idol.id, "singles")] = SERVER_ERROR  # (its check fails in the last run of the wait)
    # (no tab is due: the copy is judged again as a retry no listing showed in this run)
    det, releases = run(settings, client, seen, schedule, [UNIT, idol], sources=[], now=NOW + timedelta(days=1, hours=1))
    assert det.report.stats["orphan_retry"] == 1
    assert releases == [] and (seen.releases["MPREb_copy"]["s"], seen.releases["MPREb_copy"]["r"]) == ("stale", "relink")


def test_relink_wait_evidence_survives_a_lost_cache(settings, client, fake_yt):
    idol, seen, schedule = _twin_on_idol_tab(settings, client, fake_yt, "Only Song")
    _copy_on_unit_singles(fake_yt, idol, "Only Song")
    srcs = tab_sources(settings, [UNIT], "singles")
    for hours in (0, 2):  # (her tab polled in these runs: it answers without any release)
        run(settings, client, seen, schedule, [UNIT, idol], sources=tab_sources(settings, [UNIT, idol], "singles"),
            now=NOW + timedelta(hours=hours))
    assert seen.releases["MPREb_copy"]["rv"] == 2
    fake_yt.tabs[(idol.id, "singles")] = SERVER_ERROR
    _, releases = run(settings, client, seen, ScheduleState(), [UNIT, idol], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert releases == [] and (seen.releases["MPREb_copy"]["s"], seen.releases["MPREb_copy"]["r"]) == ("stale", "relink")


# --- SMS10-2 / NEW-4: a seed with missing tabs ends with the cache lost before every run; a stuck seed is told ------------
def test_seed_with_missing_tabs_finishes_when_the_cache_is_lost_before_every_run(cli_env, clock):
    fake, args, state = cli_env
    fake.tabs[(UNIT.id, "singles")] = [item(f"MPREb_{UNIT.id}", "old", year=2020)]
    fake.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2020, kind="アルバム")]
    for a in IDOLS:  # (no albums tab yet)
        fake.tabs[(a.id, "singles")] = [item(f"MPREb_s_{a.id}", "single", year=2020)]
    cli.main(args + ["run"])
    seen = load(state)
    assert seen["seeding"] is True and len(seen["seed_missed"]) == len(IDOLS)
    (state / "schedule.json").unlink()
    clock["now"] = NOW + timedelta(minutes=30)
    cli.main(args + ["run"])
    seen = load(state)
    assert seen["seeding"] is False and "seed_missed" not in seen and len(seen["missing_tabs"]) == len(IDOLS)


def test_seed_still_open_half_a_day_after_it_started_fails_the_run(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/2/alert")
    _unfinished_seed_state(state, cli.load_settings(ROOT / "config" / "settings.toml").search_queries)  # (from 00:00)
    fake.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2020, kind="アルバム")]
    clock["now"] = NOW + timedelta(hours=10)  # (13:00)
    assert cli.main(args + ["run"]) == cli.EXIT_UNHEALTHY
    texts = [m["content"] or "" for h in RecordingWebhook.instances for m in h.sent]
    assert any("初回登録が 13 時間経っても終わっていません" in t for t in texts)
    clock["now"] = NOW + timedelta(hours=10, minutes=30)
    assert cli.main(args + ["run"]) == cli.EXIT_OK and load(state)["seeding"] is False


# --- SMS10-3: after a lost cache, a source whose run comes late is polled at the next one ---------------------------------
def test_sources_whose_last_poll_was_lost_are_polled_within_their_interval_despite_late_runs(settings):
    srcs = [s for s in build_sources([UNIT, *IDOLS], settings) if s.kind == "artist"]
    known = {s.key for s in srcs}
    schedule = ScheduleState()  # (lost once)
    first = {}
    for i in range(110):  # two days of runs, every other one 20 minutes late
        now = NOW + timedelta(minutes=30 * i + (20 if i % 2 else 0))
        for s in select_due(srcs, schedule, settings, now, max_calls=None, known=known):
            first.setdefault(s.key, now)
            schedule.get(s.key)["last"] = iso(now)
    late = [s.key for s in srcs
            if s.key not in first or first[s.key] - NOW > timedelta(minutes=interval_minutes(s, {}, settings, NOW) + 60)]
    assert late == []


# --- DC10-2: releases refused in every form keep their refusal time while pending ----------------------------------------
def test_releases_refused_in_every_form_do_not_rewrite_the_queue_every_run(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(n) for n in range(3)], NOW)
    hook = CountingHook()  # (refuses everything)
    deliver(out, seen, settings, hook, NOW)
    queues = []
    for k in (1, 2, 3):
        later = NOW + timedelta(minutes=30 * k)
        out, _ = collect_outbox(seen, [], later)
        deliver(out, seen, settings, hook, later)
        queues.append(json.dumps(seen.pending, sort_keys=True))
    assert queues[1] == queues[2] and all("rx" in e for e in seen.pending)


def test_lone_refused_release_keeps_its_refusal_time_through_a_run_that_cannot_try_it(settings):
    def poison(content, embeds):
        return "MPREb_1" in content + json.dumps(embeds) or "Release 1" in content + json.dumps(embeds)

    class Down:
        def send(self, **kw):
            raise WebhookError("Discord 503", status=503)

    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    deliver(out, seen, settings, CountingHook(poison), NOW)
    assert seen.pending[0]["rx"] == iso(NOW)
    later = NOW + timedelta(hours=12)
    out, _ = collect_outbox(seen, [], later)
    assert deliver(out, seen, settings, Down(), later).error and seen.pending[0]["rx"] == iso(NOW)
    later = NOW + timedelta(hours=25)
    out, _ = collect_outbox(seen, [], later)
    res = deliver(out, seen, settings, CountingHook(poison), later)
    assert res.dropped == ["MPREb_1"] and seen.pending == []


# --- DC10-3: a channel that refuses every YouTube Music link keeps a lone release -------------------------------------------
def test_lone_release_is_kept_when_the_channel_refuses_every_music_link(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    hook = CountingHook(lambda content, embeds: "music.youtube.com" in content + json.dumps(embeds))
    deliver(out, seen, settings, hook, NOW)
    later = NOW + timedelta(hours=25)
    out, _ = collect_outbox(seen, [], later)
    res = deliver(out, seen, settings, hook, later)
    assert res.error and res.dropped == [] and [e["release"]["browse_id"] for e in seen.pending] == ["MPREb_1"]
    assert any("music.youtube.com" in (p["content"] or "") and "1 件" in (p["content"] or "") for p in hook.posts)


# === round-11 verification: regressions of the fixes above ================================================================
def _old_collection_with_new_video(settings, client, fake_yt, bid="MPREb_ac", title="Anthem"):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item(bid, "anniversary collection"), CAT]
    fake_yt.albums[bid] = album(bid, "anniversary collection", UNIT_CREDIT, tracks=[mv(title, "mv_ac"), trk("old_ac")])
    fake_yt.song_extra.append(elsewhere("orig_ac", title, "MPREb_orig"))
    fake_yt.songs.update(old_ac=ago(days=900), mv_ac=ago(days=3), orig_ac=ago(days=900))
    return seen, schedule, srcs


# --- ARF11-1 / E2E11-1: a failing or missing search never erases a version found on another release ---------------------
def test_songs_search_failing_once_after_the_song_was_found_elsewhere_proves_nothing(settings, client, fake_yt):
    seen, schedule, srcs = _old_collection_with_new_video(settings, client, fake_yt)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_ac"]["el"] == {"mv_ac": ["orig_ac"]}
    fake_yt.pairs["mv_ac"] = KeyError("musicResponsiveListItemRenderer")  # (fails once, the canary answers)
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert releases == [] and seen.releases["MPREb_ac"]["s"] == "retry" and det.report.pair_probe_lookups == 0
    # (the cache lost too: what was found is kept with the release)
    fake_yt.song_extra.clear()  # (and a later search misses it)
    del fake_yt.pairs["mv_ac"]
    _, releases = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(days=2))
    assert releases == [] and seen.releases["MPREb_ac"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and (seen.releases["MPREb_ac"]["s"], seen.releases["MPREb_ac"]["r"]) == ("stale", "date")
    assert "el" not in seen.releases["MPREb_ac"]


def test_search_canary_asks_for_its_song_like_a_real_search(client, fake_yt):
    assert client.songs_search_works()
    assert fake_yt.calls == [("search", "THE IDOLM@STER")]  # (by its title: it is credited to the idols)
    fake_yt.searches["THE IDOLM@STER"] = [elsewhere("x", "Another Song", "MPREb_x")]
    assert not client.songs_search_works()  # (answers, but without its song)
    fake_yt.searches["THE IDOLM@STER"] = KeyError("contents")
    assert not client.songs_search_works()
    assert (client.pair_lookups, client.pair_errors) == (3, 2)


# --- ARF11-2 / E2E11-2: every older version found counts, and one not read yet holds the release -----------------------------
def test_older_version_elsewhere_that_cannot_be_read_for_a_moment_is_read_again(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = {"orig_rg"}
    player(fake_yt, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_rg", "re-released single"), CAT]
    fake_yt.albums["MPREb_rg"] = album("MPREb_rg", "re-released single", UNIT_CREDIT, tracks=[mv("Glow", "mv_rg")])
    fake_yt.song_extra += [elsewhere("best_rg", "Glow", "MPREb_newbest"), elsewhere("orig_rg", "Glow", "MPREb_2019")]
    fake_yt.songs.update(mv_rg=ago(hours=2), best_rg=ago(days=3), orig_rg=ago(days=900))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_rg"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert releases == [] and seen.releases["MPREb_rg"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_rg"]["s"] == "stale"


def test_old_version_ranked_after_several_fresh_ones_still_counts(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r4", "re-released single"), CAT]
    fake_yt.albums["MPREb_r4"] = album("MPREb_r4", "re-released single", UNIT_CREDIT, tracks=[mv("Rank", "mv_r4")])
    fake_yt.song_extra += [elsewhere(f"v{i}_r4", "Rank", f"MPREb_v{i}") for i in range(5)]
    fake_yt.songs.update({f"v{i}_r4": ago(days=2 + i) for i in range(4)}, v4_r4=ago(days=900), mv_r4=ago(hours=2))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_r4"]["s"] == "retry"


def test_first_poll_rule_looks_at_the_songs_age_not_at_the_version_found(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=30))
    newcomer = artist(92, "a third new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_fq", "first poll")]
    fake_yt.albums["MPREb_fq"] = album("MPREb_fq", "first poll", credit(newcomer),
                                       tracks=[mv("Debut Q", "mv_fq", credit(newcomer)), trk("atv_fq")])
    fake_yt.song_extra.append(elsewhere("comp_fq", "Debut Q", "MPREb_comp", credit(newcomer)))
    # (a compilation of 2 days, but the song's video ten days before the listing; its Art Track before the bot)
    fake_yt.songs.update(atv_fq=ago(days=40), mv_fq=ago(days=10), comp_fq=ago(days=2))
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == []
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert seen.releases["MPREb_fq"]["s"] == "baseline"


# --- E2E11-3: a music video that cannot be read, or an old one, never silently loses a new release --------------------------
def _best_of_with_new_lead(settings, client, fake_yt, mv_age):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_bo", "best of"), CAT]
    fake_yt.albums["MPREb_bo"] = album("MPREb_bo", "best of", UNIT_CREDIT, tracks=[mv("Starry Road", "mv_bo"), trk("old_bo")])
    fake_yt.song_extra.append(elsewhere("pre_bo", "Starry Road", "MPREb_presingle"))  # (its pre-release single)
    fake_yt.songs.update(old_bo=ago(days=900), pre_bo=ago(days=2), mv_bo=ago(**mv_age))
    return seen, schedule, srcs


def test_new_release_whose_video_cannot_be_read_is_judged_without_it_after_the_long_wait(settings, client, fake_yt):
    seen, schedule, srcs = _best_of_with_new_lead(settings, client, fake_yt, {"days": 3})
    player(fake_yt, fail={"mv_bo"})  # (an age gate: never readable)
    for at in (timedelta(0), timedelta(days=1, hours=1)):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_bo"]["s"] == "retry", at
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_bo"]


def test_fresh_version_elsewhere_outvoted_by_an_old_video_is_told(settings, client, fake_yt):
    seen, schedule, srcs = _best_of_with_new_lead(settings, client, fake_yt, {"days": 50})
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_bo"]["s"] == "stale"
    assert any("別のリリースの同じ曲名の曲としか見つからない" in n for n in det.report.notices)


# --- SMS11-1 / E2E11-4: rv stops at 2 (no seen.json write in every run of the wait) ---------------------------------------
def test_relink_wait_evidence_is_written_only_until_it_suffices(settings, client, fake_yt):
    idol, seen, schedule = _twin_on_idol_tab(settings, client, fake_yt, "Only Song")
    _copy_on_unit_singles(fake_yt, idol, "Only Song")
    srcs = tab_sources(settings, [UNIT], "singles")
    snapshots = []
    for hours in (0, 2, 4, 6, 8):
        run(settings, client, seen, schedule, [UNIT, idol], sources=srcs, now=NOW + timedelta(hours=hours))
        snapshots.append(json.dumps(seen.releases["MPREb_copy"], sort_keys=True))
    assert seen.releases["MPREb_copy"]["rv"] == 2 and len(set(snapshots[1:])) == 1


# --- SMS11-2: an empty extra read counts only with the proof the poll path needs ---------------------------------------
def test_new_release_named_after_a_single_is_not_taken_for_it_while_its_kind_of_tab_is_broken(settings, client, fake_yt):
    idol = IDOLS[0]
    fake_yt.tabs[(UNIT.id, "albums")] = [ACAT]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, idol], {})
    seen.mark("MPREb_dig", title="Song X", status="notified", via=f"{idol.id}:singles", when=NOW - timedelta(days=20))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ep", "Song X"), CAT]
    fake_yt.albums["MPREb_ep"] = album("MPREb_ep", "Song X", UNIT_CREDIT + credit(idol), tracks=tracks_of("e", 4))
    fake_yt.songs.update({f"e{i}": ago(hours=1) for i in range(4)})
    fake_yt.tabs[(idol.id, "singles")] = SERVER_ERROR  # (her tab cannot be checked: the EP waits)
    run(settings, client, seen, schedule, [UNIT, idol], sources=tab_sources(settings, [UNIT], "singles"))
    assert seen.releases["MPREb_ep"]["rl"] == "MPREb_dig"
    # Then every singles tab answers without releases (a break of that kind of tab); albums tabs list theirs.
    fake_yt.tabs[(UNIT.id, "singles")] = []
    fake_yt.tabs[(idol.id, "singles")] = []
    albums = tab_sources(settings, [UNIT], "albums")
    for hours in (3, 6):
        run(settings, client, seen, schedule, [UNIT, idol], sources=albums, now=NOW + timedelta(hours=hours))
    assert "rv" not in seen.releases["MPREb_ep"]
    _, releases = run(settings, client, seen, schedule, [UNIT, idol], sources=albums, now=NOW + timedelta(days=1, hours=2))
    assert [r.browse_id for r in releases] == ["MPREb_ep"]


def test_songs_search_failing_after_finding_this_releases_own_version_proves_nothing(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = {"atv_1"}
    player(fake_yt, fail=fail)  # (its own version found, but not read yet)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_tw", "re-listed single"), CAT]
    fake_yt.albums["MPREb_tw"] = album("MPREb_tw", "re-listed single", UNIT_CREDIT, tracks=[mv("One", "mv_1")])
    fake_yt.pairs["mv_1"] = "atv_1"
    fake_yt.songs.update(atv_1=ago(days=300), mv_1=ago(days=3))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_tw"]["s"] == "retry"
    fake_yt.pairs["mv_1"] = KeyError("musicResponsiveListItemRenderer")  # (then its search fails once)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert releases == [] and seen.releases["MPREb_tw"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=8))
    assert releases == [] and seen.releases["MPREb_tw"]["s"] == "stale"


# --- Round-11c: the regressions of the round-11b fixes -------------------------------------------------------------------
def test_search_canary_passes_on_an_answer_shaped_like_the_live_one(client, fake_yt):
    # (YouTube Music credits the song to the idols, and also lists its versions)
    fake_yt.searches["THE IDOLM@STER"] = [
        elsewhere("v1", "THE IDOLM@STER (M@STER VERSION -REMIX-)", "MPREb_v1", [{"name": "天海春香"}]),
        elsewhere("v2", "THE IDOLM@STER", "MPREb_v2", [{"name": "天海春香"}, {"name": "如月千早"}]),
    ]
    assert client.songs_search_works()
    fake_yt.searches["THE IDOLM@STER"] = fake_yt.searches["THE IDOLM@STER"][:1]
    assert client.songs_search_works()  # (a version of it will do)
    assert (client.pair_lookups, client.pair_errors) == (2, 0)


def test_music_video_single_is_not_held_by_an_older_song_of_its_title_seen_once(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ms", "new single"), CAT]
    fake_yt.albums["MPREb_ms"] = album("MPREb_ms", "new single", UNIT_CREDIT, tracks=[mv("Shine", "mv_ms")])
    fake_yt.song_extra.append(elsewhere("old_shine", "Shine", "MPREb_2019"))  # (another, older song of that title)
    fake_yt.songs.update(mv_ms=ago(hours=1), old_shine=ago(days=900))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and "el" not in seen.releases["MPREb_ms"]
    fake_yt.song_extra.clear()  # (later answers do not have it)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_ms"]


def _new_album_with_lead(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_nb", "new album"), CAT]
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new album", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb"), trk("old_nb")])
    fake_yt.songs.update(old_nb=ago(days=900), mv_nb=ago(hours=1), p_glow=ago(hours=2), s_glow=ago(hours=1))
    return seen, schedule, srcs


def test_removed_first_version_elsewhere_does_not_hide_a_playable_one_found_later(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, dead={"p_glow"})  # (a pre-listed page that never plays)
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_prelisted")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    fake_yt.song_extra[:] = [elsewhere("s_glow", "Glow", "MPREb_digital"), elsewhere("p_glow", "Glow", "MPREb_prelisted")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=2))
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_version_found_first_then_removed_gives_way_to_the_next_one_found(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    dead, fail = set(), {"mv_nb"}  # (its video behind a bot check for a while)
    player(fake_yt, dead=dead, fail=fail)
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_pre"), elsewhere("s_glow", "Glow", "MPREb_digital")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_nb"]["el"] == {"mv_nb": ["p_glow", "s_glow"]}
    dead.add("p_glow")  # (replaced by a re-upload; the cache lost; the search fails for a while)
    fail.clear()
    fake_yt.pairs["mv_nb"] = KeyError("musicResponsiveListItemRenderer")
    _, releases = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_removed_version_elsewhere_is_not_read_again_in_every_run(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, dead={"gone_glow"}, fail={"x_glow"})  # (x: a version that cannot be read for now)
    reads, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (reads.append(video_id), inner(video_id))[1]
    fake_yt.song_extra[:] = [elsewhere("s_glow", "Glow", "MPREb_digital"), elsewhere("gone_glow", "Glow", "MPREb_live"),
                             elsewhere("x_glow", "Glow", "MPREb_other")]
    for k in range(13):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(minutes=30 * k))
        assert releases == []
    assert reads.count("gone_glow") <= 2 and reads.count("x_glow") >= 13  # (that one is read again)


def test_old_version_read_once_still_counts_after_a_lost_cache_and_a_passing_error(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = set()
    player(fake_yt, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ob", "old best-of"), CAT]
    fake_yt.albums["MPREb_ob"] = album("MPREb_ob", "old best-of", UNIT_CREDIT, tracks=[mv("Anthem", "mv_ob"), trk("old_ob")])
    fake_yt.song_extra[:] = [elsewhere("best_ob", "Anthem", "MPREb_newbest"), elsewhere("orig_ob", "Anthem", "MPREb_2019")]
    fake_yt.songs.update(old_ob=ago(days=900), mv_ob=ago(days=2), best_ob=ago(days=3), orig_ob=ago(days=900))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_ob"]["eo"] == {"mv_ob": iso(NOW - timedelta(days=900))}
    fail.add("orig_ob")  # (the cache lost, and one passing error in the deciding run)
    _, releases = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and (seen.releases["MPREb_ob"]["s"], seen.releases["MPREb_ob"]["r"]) == ("stale", "date")
    assert "eo" not in seen.releases["MPREb_ob"]


def test_kind_of_tab_shown_broken_is_not_asked_again_in_the_same_run(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, IDOLS[:8], {})
    for idol in IDOLS[:8]:
        fake_yt.tabs[(idol.id, "singles")] = []
    det = Detector(settings, merge_watchlist(IDOLS[:8], seen), client, seen, schedule, NOW + timedelta(hours=1))
    assert det._tab_evidence("singles") == "no" and det.report.canary_probes == 3
    assert det._tab_evidence("singles") == "no" and det.report.canary_probes == 3
    det._seq += 1
    det._last_miss["singles"] = det._seq  # (news since: asked again)
    assert det._tab_evidence("singles") == "no" and det.report.canary_probes == 6


def test_version_found_first_that_cannot_be_read_gives_way_to_the_one_found_now(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, fail={"p_glow"})  # (made private: never read again, but not removed)
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_pre")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    fake_yt.song_extra[:] = [elsewhere("s_glow", "Glow", "MPREb_digital"), elsewhere("p_glow", "Glow", "MPREb_pre")]
    asked, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (asked.append(video_id), inner(video_id))[1]
    for at in (timedelta(hours=2), timedelta(days=1, hours=1)):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [], at  # (the one not read may be older: read again until the long wait)
    assert [v for v in dict.fromkeys(asked) if v.endswith("_glow")][0] == "s_glow"  # (what the search ranks first now)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_versions_kept_with_the_search_are_read_when_the_first_read_failed(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fail = {"orig_kp"}
    player(fake_yt, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_kp", "anniversary single"), CAT]
    fake_yt.albums["MPREb_kp"] = album("MPREb_kp", "anniversary single", UNIT_CREDIT, tracks=[mv("Hi", "mv_kp"), trk("b_kp")])
    fake_yt.song_extra += [elsewhere("comp_kp", "Hi", "MPREb_newcomp"), elsewhere("orig_kp", "Hi", "MPREb_2019")]
    fake_yt.songs.update(b_kp=ago(days=900), mv_kp=ago(days=2), comp_kp=ago(days=3), orig_kp=ago(days=900))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and "eo" not in seen.releases["MPREb_kp"]
    fail.clear()  # (the next run judges from the search kept for 2 hours)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(minutes=70))
    assert releases == [] and seen.releases["MPREb_kp"]["eo"] == {"mv_kp": iso(NOW - timedelta(days=900))}


# --- Round-11d: the low regressions of the round-11c fixes ------------------------------------------------------------
def test_oldest_date_is_written_once(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_w1", "old best-of"), CAT]
    fake_yt.albums["MPREb_w1"] = album("MPREb_w1", "old best-of", UNIT_CREDIT, tracks=[mv("Anthem", "mv_w1"), trk("old_w1")])
    fake_yt.songs.update(old_w1=ago(days=900), mv_w1=ago(days=2), best_w1=ago(days=3), v400_w1=ago(days=400),
                         orig_w1=ago(days=900))
    fake_yt.song_extra[:] = [elsewhere(v, "Anthem", f"MPREb_{v}") for v in ("best_w1", "v400_w1", "orig_w1")]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_w1"]["eo"] == {"mv_w1": iso(NOW - timedelta(days=400))}
    fake_yt.song_extra[:] = [elsewhere(v, "Anthem", f"MPREb_{v}") for v in ("orig_w1", "best_w1", "v400_w1")]
    before = json.dumps(seen.releases["MPREb_w1"], sort_keys=True)
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))  # (ranked otherwise)
    assert json.dumps(seen.releases["MPREb_w1"], sort_keys=True) == before


def test_only_version_elsewhere_that_answered_unavailable_once_is_asked_again_next_run(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    dead = {"p_glow"}  # (a pre-listed page, playing half an hour later)
    player(fake_yt, dead=dead)
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_prelisted")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    dead.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(minutes=30))
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_old_version_that_answered_unavailable_once_is_asked_again_before_a_fresh_one_proves_new(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    dead = {"orig_u1"}  # (a passing "video unavailable")
    player(fake_yt, dead=dead)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_u1", "anniversary single"), CAT]
    fake_yt.albums["MPREb_u1"] = album("MPREb_u1", "anniversary single", UNIT_CREDIT, tracks=[mv("Ode", "mv_u1"), trk("b_u1")])
    fake_yt.songs.update(b_u1=ago(days=900), mv_u1=ago(days=2), best_u1=ago(days=3), orig_u1=ago(days=900))
    fake_yt.song_extra[:] = [elsewhere("orig_u1", "Ode", "MPREb_2019")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    dead.clear()
    fake_yt.song_extra[:] = [elsewhere("best_u1", "Ode", "MPREb_newbest"), elsewhere("orig_u1", "Ode", "MPREb_2019")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=2))
    assert releases == [] and seen.releases["MPREb_u1"]["eo"] == {"mv_u1": iso(NOW - timedelta(days=900))}
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert releases == [] and seen.releases["MPREb_u1"]["s"] == "stale"


def test_extra_read_that_lists_releases_ends_a_remembered_no(settings, client, fake_yt):
    idols = IDOLS[:10]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, *idols], {})
    for k in (1, 2, 3):  # (the first canaries: their releases all taken down)
        schedule.sources[f"{idols[k].id}:singles"]["count"] = 5
        fake_yt.tabs[(idols[k].id, "singles")] = []
    fake_yt.tabs[(idols[0].id, "singles")] = []  # (polled in the run, empty too)
    unit_items = list(fake_yt.tabs[(UNIT.id, "singles")])
    for k in (4, 5, 6):  # (copies of their singles on the unit's tab; idol 6's tab still lists its catalog)
        seen.mark(f"MPREb_tw{k}", title=f"Song {k}", status="notified", via=f"{idols[k].id}:singles",
                  when=NOW - timedelta(days=30))
        if k != 6:
            fake_yt.tabs[(idols[k].id, "singles")] = []
        unit_items.insert(0, item(f"MPREb_c{k}", f"Song {k}"))
        fake_yt.albums[f"MPREb_c{k}"] = album(f"MPREb_c{k}", f"Song {k}", UNIT_CREDIT + credit(idols[k]),
                                              tracks=tracks_of(f"c{k}_", 1))
        fake_yt.songs[f"c{k}_0"] = ago(hours=1)
    fake_yt.tabs[(UNIT.id, "singles")] = unit_items
    srcs = tab_sources(settings, [UNIT], "singles") + tab_sources(settings, [idols[0]], "singles")
    run(settings, client, seen, schedule, [UNIT, *idols], sources=srcs, now=NOW + timedelta(hours=1))
    assert [seen.releases[f"MPREb_c{k}"].get("rv") for k in (4, 5)] == [1, 1]


def test_old_version_asked_again_before_a_fresh_one_proves_new_holds_the_release_while_unreadable(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    dead, fail = {"orig_u2"}, set()
    player(fake_yt, dead=dead, fail=fail)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_u2", "anniversary single"), CAT]
    fake_yt.albums["MPREb_u2"] = album("MPREb_u2", "anniversary single", UNIT_CREDIT, tracks=[mv("Ode", "mv_u2"), trk("b_u2")])
    fake_yt.songs.update(b_u2=ago(days=900), mv_u2=ago(days=2), best_u2=ago(days=3), orig_u2=ago(days=900))
    fake_yt.song_extra[:] = [elsewhere("orig_u2", "Ode", "MPREb_2019")]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    dead.clear()
    fail.add("orig_u2")  # (asked again: a bot check this time)
    fake_yt.song_extra[:] = [elsewhere("best_u2", "Ode", "MPREb_newbest"), elsewhere("orig_u2", "Ode", "MPREb_2019")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=2))
    assert releases == [] and seen.releases["MPREb_u2"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert releases == [] and seen.releases["MPREb_u2"]["eo"] == {"mv_u2": iso(NOW - timedelta(days=900))}


# --- Round-11e / E2E11c-1: a version elsewhere that can never be read does not hide the ones behind it ---------------------
def _judged_after(settings, client, fake_yt, versions, *times):
    """The new album whose lead is found on these other releases, run at each time: what each run announced."""
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in versions]
    told = []
    for at in times:
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        told.append([r.browse_id for r in releases])
    return seen, told


WAIT = (timedelta(0), timedelta(days=1, hours=1), timedelta(days=3, hours=18))  # (failing tracks are asked every 6 h)
LONG = timedelta(days=4, hours=1)


def test_version_that_can_never_be_read_does_not_hide_the_readable_one_behind_it(settings, client, fake_yt):
    player(fake_yt, fail={"p_glow"})  # (private, and ranked first in every search)
    _, told = _judged_after(settings, client, fake_yt, ["p_glow", "s_glow"], *WAIT, LONG)
    assert told == [[], [], [], ["MPREb_nb"]]  # (it may be the old one: the release is held for the long wait)


def test_several_versions_that_can_never_be_read_do_not_hide_the_readable_one_behind_them(settings, client, fake_yt):
    player(fake_yt, fail={"p_glow", "p2_glow"})
    _, told = _judged_after(settings, client, fake_yt, ["p_glow", "p2_glow", "s_glow"], *WAIT, LONG)
    assert told == [[], [], [], ["MPREb_nb"]]


def test_old_version_behind_one_that_cannot_be_read_tells_the_songs_age(settings, client, fake_yt):
    player(fake_yt, fail={"p_glow"})
    fake_yt.songs["orig_glow"] = ago(days=900)
    seen, told = _judged_after(settings, client, fake_yt, ["p_glow", "orig_glow", "s_glow"], *WAIT, LONG)
    entry = seen.releases["MPREb_nb"]
    assert told == [[]] * 4 and (entry["s"], entry["r"]) == ("stale", "date")


def test_versions_that_can_all_never_be_read_wait_as_before(settings, client, fake_yt):
    player(fake_yt, fail={"p_glow", "p2_glow"})
    seen, told = _judged_after(settings, client, fake_yt, ["p_glow", "p2_glow"], *WAIT, LONG)
    assert told == [[]] * 4 and seen.releases["MPREb_nb"]["s"] == "retry"


def test_removed_version_behind_one_that_cannot_be_read_does_not_make_the_song_removed(settings, client, fake_yt):
    # (a music video alone: with every version removed it would be judged by the video after the long wait)
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    player(fake_yt, fail={"p_glow"}, dead={"gone_glow"})
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "gone_glow")]
    for at in (*WAIT, LONG):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_nb"]["s"] == "retry", at


def test_old_version_failing_once_at_the_end_of_the_long_wait_still_counts(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.songs.update(mv_nb=ago(days=20), orig_glow=ago(days=900), best_glow=ago(days=3))
    for at in WAIT:  # (no version found yet, and the video is too old to tell)
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [], at
    fail = {"orig_glow"}  # (found at last, on the run that would judge: a passing error)
    player(fake_yt, fail=fail)
    fake_yt.song_extra[:] = [elsewhere("orig_glow", "Glow", "MPREb_2019"), elsewhere("best_glow", "Glow", "MPREb_best")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG + timedelta(hours=1))
    assert releases == [] and (seen.releases["MPREb_nb"]["s"], seen.releases["MPREb_nb"]["r"]) == ("stale", "date")


def test_player_outage_costs_one_read_a_run_however_many_versions_were_found(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)  # (a video alone: no Art Track fails before)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    versions = [f"v{i}_glow" for i in range(6)]
    player(fake_yt, fail={*versions, "mv_nb"})
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in versions]
    asked, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (asked.append(video_id), inner(video_id))[1]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [v for v in dict.fromkeys(asked) if v in versions] == versions[:1]


def test_outage_reads_one_version_of_each_release_however_long_it_lasts(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    versions = {k: [f"{k}{i}_glow" for i in range(4)] for k in ("a", "b")}
    player(fake_yt, fail={v for vs in versions.values() for v in vs} | {"mv_a", "mv_b"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_a", "video a", year=2025), item("MPREb_b", "video b", year=2025), CAT]
    for k, vs in versions.items():
        fake_yt.albums[f"MPREb_{k}"] = album(f"MPREb_{k}", f"video {k}", UNIT_CREDIT, year=2025,
                                              tracks=[mv(f"Song {k}", f"mv_{k}")])  # (last year's: no listing is trusted)
        fake_yt.song_extra += [elsewhere(v, f"Song {k}", f"MPREb_{v}") for v in vs]
    for at in WAIT:
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
    asked, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (asked.append(video_id), inner(video_id))[1]
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    counts = sorted(len([v for v in dict.fromkeys(asked) if v in vs]) for vs in versions.values())
    assert counts == [1, 1]  # (what failed during the outage tells nothing about a version)


def test_reading_the_versions_of_a_song_stops_at_the_deadline(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    versions = [f"v{i}_glow" for i in range(6)]
    player(fake_yt, fail={*versions})
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in versions]
    for at in WAIT:
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
    t, asked, inner = {"now": 0.0}, [], fake_yt.get_song

    def slow(video_id):  # (each failing read takes a minute, retries included)
        asked.append(video_id)
        t["now"] += 20.0
        return inner(video_id)

    fake_yt.get_song = slow
    det = Detector(settings, merge_watchlist([UNIT], seen), client, seen, schedule, NOW + LONG, deadline=100.0,
                   clock=lambda: t["now"])
    det.poll(srcs)
    assert det.process_candidates() == [] and seen.releases["MPREb_nb"]["s"] == "retry"
    assert [v for v in dict.fromkeys(asked) if v in versions] == versions[:2]


# --- The regressions of that fix: each version has its own clock ("vu") --------------------------------------------------
def _told(settings, client, seen, schedule, srcs, hours):
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
    return [r.browse_id for r in releases]


def _canaries(seen, fake_yt):
    seen.song_canaries = ["can1", "can2"]
    fake_yt.songs.update(can1=ago(days=900), can2=ago(days=800))


def test_old_version_behind_the_readable_new_one_still_counts_after_a_step(settings, client, fake_yt):
    player(fake_yt, fail={"p_glow"})
    fake_yt.songs["orig_glow"] = ago(days=900)
    seen, told = _judged_after(settings, client, fake_yt, ["p_glow", "s_glow", "orig_glow"], *WAIT, LONG)
    assert told == [[]] * 4 and seen.releases["MPREb_nb"]["s"] == "stale"


def test_unread_version_of_one_song_does_not_hold_another_song(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new album", UNIT_CREDIT,
                                       tracks=[mv("Glow", "mv_nb"), mv("Shine", "mv2_nb"), trk("old_nb")])
    player(fake_yt, fail={"p_glow"})
    fake_yt.songs.update(mv2_nb=ago(hours=1), s_shine=ago(hours=1), old_glow=ago(days=900))
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_p"), elsewhere("old_glow", "Glow", "MPREb_o")]
    for hours in (0, 1):  # (stepped past from the second run on)
        assert _told(settings, client, seen, schedule, srcs, hours) == []
    fake_yt.song_extra.append(elsewhere("s_shine", "Shine", "MPREb_s"))
    assert _told(settings, client, seen, schedule, srcs, 4) == ["MPREb_nb"]


def test_old_version_failing_for_most_of_a_day_around_the_end_of_the_long_wait_still_counts(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.songs.update(mv_nb=ago(days=20), orig_glow=ago(days=900), best_glow=ago(days=3))
    fail = {"orig_glow"}
    player(fake_yt, fail=fail)
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    fake_yt.song_extra[:] = [elsewhere("orig_glow", "Glow", "MPREb_2019"), elsewhere("best_glow", "Glow", "MPREb_best")]
    for hours in (90, 97, 103, 108):  # (found late, and failing for 18 hours)
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert releases == [] and seen.releases["MPREb_nb"]["s"] == "retry", hours
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=110))
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_old_version_read_behind_an_unreadable_one_is_kept_through_a_lost_cache(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fail = {"p_glow"}
    player(fake_yt, fail=fail)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "orig_glow", "s_glow")]
    for hours in (0, 1):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
    assert seen.releases["MPREb_nb"]["eo"] == {"mv_nb": iso(NOW - timedelta(days=900))}
    fail.add("orig_glow")  # (withdrawn since)
    schedule = ScheduleState()
    for at in (*WAIT[1:], LONG):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [], at
    assert seen.releases["MPREb_nb"]["s"] == "stale"


def test_each_run_reads_one_version_further_behind_the_unreadable_ones(settings, client, fake_yt):
    # (the old original is read long before the verdict: one failure in the deciding run cannot drop it)
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fail = {"p_glow", "p2_glow"}
    player(fake_yt, fail=fail)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "p2_glow", "orig_glow", "s_glow")]
    for hours in (0, 1, 2):
        assert "eo" not in seen.releases.get("MPREb_nb", {}), hours
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
    assert seen.releases["MPREb_nb"]["eo"] == {"mv_nb": iso(NOW - timedelta(days=900))}
    fail.add("orig_glow")
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_old_video_failing_once_in_the_deciding_run_still_counts(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.songs["mv_nb"] = ago(days=900)
    fail = {"p_glow"}  # (private for the whole wait; the new version is found only at its end)
    player(fake_yt, fail=fail)
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_p")]
    for at in WAIT:
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
    fake_yt.song_extra.append(elsewhere("s_glow", "Glow", "MPREb_s"))
    fail.add("mv_nb")
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "retry"
    fail.discard("mv_nb")
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG + timedelta(hours=7))
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_player_outage_is_not_taken_for_an_unreadable_version(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ou", "video", year=2025), CAT]  # (last year's: no listing is trusted)
    fake_yt.albums["MPREb_ou"] = album("MPREb_ou", "video", UNIT_CREDIT, year=2025, tracks=[mv("Glow", "mv_ou")])
    fake_yt.songs.update(mv_ou=ago(days=20), orig_glow=ago(days=900), best_glow=ago(days=3))
    fake_yt.song_extra[:] = [elsewhere("orig_glow", "Glow", "MPREb_2019"), elsewhere("best_glow", "Glow", "MPREb_best")]
    down, fail = {"on": True}, {"orig_glow"}
    player(fake_yt, down=down, fail=fail)
    for at in (*WAIT, timedelta(days=5)):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
    down["on"] = False  # (over, but the original fails once more)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=5, hours=1))
    assert releases == [] and seen.releases["MPREb_ou"]["s"] == "retry"
    fail.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=5, hours=8))
    assert releases == [] and seen.releases["MPREb_ou"]["s"] == "stale"


def test_runs_that_put_the_release_off_do_not_restart_the_day_of_an_unreadable_version(settings, client, fake_yt, monkeypatch):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, fail={"p_glow"})
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_p"), elsewhere("s_glow", "Glow", "MPREb_s")]
    for hours in range(0, 96, 8):
        monkeypatch.setattr("imas_ytm.detector.MV_PAIRS_PER_RUN", 0 if hours % 16 else 24)  # (other videos used it up)
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert releases == [], hours
    monkeypatch.setattr("imas_ytm.detector.MV_PAIRS_PER_RUN", 24)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_versions_that_can_never_be_read_do_not_count_as_an_outage(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cp", "compilation"), CAT]
    fake_yt.albums["MPREb_cp"] = album("MPREb_cp", "compilation", UNIT_CREDIT, tracks=[
        *(mv(f"Song {k}", f"mv_{k}") for k in range(3)), mv("Lost", "mv_l"), trk("old_cp")])
    fake_yt.songs.update(old_cp=ago(days=900), mv_l=ago(days=2), **{f"mv_{k}": ago(days=2) for k in range(3)},
                         **{f"orig_{k}": ago(days=900) for k in range(3)})
    private = {*(f"p_{k}" for k in range(3)), *(f"lost_{i}" for i in range(4))}
    player(fake_yt, fail=private)
    for k in range(3):  # (a private version first, then the readable old one)
        fake_yt.song_extra += [elsewhere(f"p_{k}", f"Song {k}", f"MPREb_p{k}"), elsewhere(f"orig_{k}", f"Song {k}", f"MPREb_o{k}")]
    fake_yt.song_extra += [elsewhere(f"lost_{i}", "Lost", f"MPREb_l{i}") for i in range(4)]  # (nothing but private ones)
    for hours in (0, 0.5, 1, 2, 3, 25, 26, 49, 97):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert not det.report.publish_unhealthy, hours
        assert (det.report.lookup_repeat_errors > 0) == (hours > 0), hours  # (the first failure of each counts)


def test_versions_that_cannot_be_read_behind_a_readable_one_do_not_count_as_an_outage(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    versions = ["s_glow", *(f"p{i}_glow" for i in range(5))]
    player(fake_yt, fail=set(versions[1:]))
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in versions]
    for hours in (0, 0.5, 1, 25):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert not det.report.publish_unhealthy, hours


def test_tracks_that_keep_failing_do_not_count_as_an_outage(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_kf", "best album"), CAT]
    fake_yt.albums["MPREb_kf"] = album("MPREb_kf", "best album", UNIT_CREDIT, tracks=[trk(v) for v in ("ok_kf", "x1", "x2", "x3", "x4")])
    fake_yt.songs["ok_kf"] = ago(days=900)
    player(fake_yt, fail={"x1", "x2", "x3", "x4"})
    unhealthy = [run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))[0].report.publish_unhealthy
                 for h in (0, 1, 2)]
    assert unhealthy == [True, False, False]


def test_version_failing_for_the_first_time_holds_only_its_own_song(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new album", UNIT_CREDIT,
                                       tracks=[mv("Shine", "mv2_nb"), mv("Glow", "mv_nb"), trk("old_nb")])
    fake_yt.songs.update(mv2_nb=ago(days=20))
    player(fake_yt, fail={"p_glow", "p_shine"})
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_p"), elsewhere("s_glow", "Glow", "MPREb_s")]
    for at in WAIT:
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
    fake_yt.song_extra.append(elsewhere("p_shine", "Shine", "MPREb_q"))  # (found at the end of the wait)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)
    assert [r.browse_id for r in releases] == ["MPREb_nb"]


def test_version_without_an_upload_time_does_not_stand_for_an_unreadable_one(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    fake_yt.songs["mv_nb"] = ago(days=900)
    player(fake_yt, fail={"p_glow"})
    fake_yt.song_extra[:] = [elsewhere("p_glow", "Glow", "MPREb_p"), elsewhere("dateless_glow", "Glow", "MPREb_d")]
    for at in (*WAIT, LONG):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_nb"]["s"] == "retry", at
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra.append(elsewhere("orig_glow", "Glow", "MPREb_o"))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG + timedelta(hours=7))
    assert releases == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_version_without_an_upload_time_found_first_stands_before_an_unreadable_one(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)  # (as when it is the only one found)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    player(fake_yt, fail={"p_glow"})
    fake_yt.song_extra[:] = [elsewhere("dateless_glow", "Glow", "MPREb_d"), elsewhere("p_glow", "Glow", "MPREb_p")]
    told = [run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)[1] for at in (*WAIT, LONG)]
    assert [len(r) for r in told] == [0, 0, 0, 1]


# --- What a player outage does to those clocks, and to telling it --------------------------------------------------------
def test_blocked_run_a_day_does_not_restart_the_day_of_an_unreadable_version(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    down = {"on": False}
    player(fake_yt, fail={"p_glow"}, down=down)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "s_glow")]
    told = []
    for hours in range(104):
        down["on"] = hours % 24 == 10
        told += [(hours, b) for b in _told(settings, client, seen, schedule, srcs, hours)]
    assert [b for _, b in told] == ["MPREb_nb"] and 96 <= told[0][0] <= 102


def test_outage_time_does_not_count_for_a_version_that_failed_shortly_before_it(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.songs["orig_glow"] = ago(days=900)
    down, fail = {"on": False}, {"orig_glow"}
    player(fake_yt, fail=fail, down=down)
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("orig_glow", "s_glow")]  # (found late)
    for hours in range(88, 121):
        down["on"] = 90 <= hours < 120
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    fail.clear()
    assert _told(settings, client, seen, schedule, srcs, 127) == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_version_failing_only_during_an_outage_starts_its_day_after_it(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    down = {"on": False}
    player(fake_yt, fail={"p_glow"}, down=down)
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "s_glow")]
    down["on"] = True
    for hours in range(6, 90, 6):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
        assert not schedule.albums["MPREb_nb"].get("vu"), hours
    down["on"] = False
    for hours in range(90, 114, 3):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    assert _told(settings, client, seen, schedule, srcs, 121) == ["MPREb_nb"]


def test_outage_is_told_while_only_releases_known_to_be_old_wait(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    down = {"on": False}
    player(fake_yt, fail={"p_glow"}, down=down)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "orig_glow")]
    for hours in range(8):
        down["on"] = 3 <= hours < 6
        detector, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert detector.report.unhealthy is down["on"], hours


def test_end_of_an_outage_is_not_taken_for_another_one(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    names = ("Glow", "Shine", "Bloom")
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new album", UNIT_CREDIT,
                                       tracks=[*(mv(n, f"mv_{n}") for n in names), trk("old_nb")])
    fake_yt.song_extra[:] = [elsewhere(f"{v}_{n}", n, f"MPREb_{v}{n}") for n in names for v in "ps"]
    fake_yt.songs.update({f"{v}_{n}": ago(hours=1) for n in names for v in ("mv", "s")})
    down = {"on": False}
    player(fake_yt, fail={f"p_{n}" for n in names}, down=down)
    for hours in range(7):
        down["on"] = 3 <= hours < 5  # (ends in a run without songs searches: they would outnumber the failures)
        detector, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert detector.report.unhealthy is down["on"], hours


def test_removed_version_failing_otherwise_does_not_hide_the_old_date_read_behind_it(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    down = {"on": False}
    player(fake_yt, dead={"g_glow"}, down=down)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("g_glow", "orig_glow")]
    for hours in (0, 6, 12, 18):
        down["on"] = hours == 18
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    down["on"] = False
    assert _told(settings, client, seen, schedule, srcs, 97) == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_removed_version_in_between_does_not_end_the_wait_for_an_unreadable_one(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, fail={"p_glow"}, dead={"g_glow"})
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "g_glow", "s_glow")]
    for at in WAIT:
        assert run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)[1] == [], at
    assert [r.browse_id for r in run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + LONG)[1]] == ["MPREb_nb"]


def test_long_unreadable_version_asked_last_does_not_stand_for_a_fresh_failure(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    fail = {"p_glow", "q_glow"}
    player(fake_yt, fail=fail)
    fake_yt.songs["mv_nb"] = ago(days=900)
    p, new, q = (elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "s_glow", "q_glow"))
    fake_yt.song_extra[:] = [p, q]
    for hours in (0, 1, 24, 60):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    fake_yt.song_extra[:] = [p, new, q]
    fail.add("mv_nb")  # (the old video, for some hours)
    for hours in (90, 97):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    fail.discard("mv_nb")
    assert _told(settings, client, seen, schedule, srcs, 104) == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_removed_version_found_late_does_not_hold_the_release_for_a_day(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    player(fake_yt, fail={"p_glow"}, dead={"g_glow"})
    p, removed, new = (elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "g_glow", "s_glow"))
    fake_yt.song_extra[:] = [p, new]
    for hours in (0, 25, 60):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    fake_yt.song_extra[:] = [p, removed, new]
    assert _told(settings, client, seen, schedule, srcs, 90) == []
    assert _told(settings, client, seen, schedule, srcs, 97) == ["MPREb_nb"]


def test_clock_of_a_version_stands_still_for_exactly_the_blocked_time(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.songs["orig_glow"] = ago(days=900)
    down, fail = {"on": False}, {"orig_glow"}
    player(fake_yt, fail=fail, down=down)
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("orig_glow", "s_glow")]
    for hours in (58, 59, *range(62, 114, 3)):
        down["on"] = 60 <= hours < 113
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
        blocked = max(0, hours - 59) if hours < 113 else 51
        assert schedule.albums["MPREb_nb"]["vu"]["orig_glow"] == iso(NOW + timedelta(hours=58 + blocked)), hours
    fail.clear()
    assert _told(settings, client, seen, schedule, srcs, 120) == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_removed_versions_alone_do_not_ask_the_canaries(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    player(fake_yt, dead={"g_glow"})
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("g_glow", "orig_glow")]
    asked, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (asked.append(video_id), inner(video_id))[1]
    for hours in (0, 1, 7, 8, 14):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
        if hours == 0:
            asked.clear()
    assert asked == ["g_glow"] * 2  # (every 6 h, and no canary)


def test_removed_version_that_now_fails_otherwise_holds_the_release_for_a_day(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    dead, fail = {"g_glow"}, set()
    player(fake_yt, fail=fail, dead=dead)
    g, new = (elsewhere(v, "Glow", f"MPREb_{v}") for v in ("g_glow", "s_glow"))
    fake_yt.song_extra[:] = [g]
    for hours in (0, 24, 60, 84):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    dead.clear()
    fail.add("g_glow")
    assert _told(settings, client, seen, schedule, srcs, 90) == []
    fake_yt.song_extra[:] = [g, new]
    for hours in (92, 97, 103, 113):
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    assert _told(settings, client, seen, schedule, srcs, 115) == ["MPREb_nb"]


def test_blocked_runs_that_put_the_release_off_do_not_count_for_the_clocks_either(settings, client, fake_yt, monkeypatch):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    fake_yt.songs["orig_glow"] = ago(days=900)
    down, fail = {"on": False}, {"orig_glow"}
    player(fake_yt, fail=fail, down=down)
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("orig_glow", "s_glow")]  # (found late)
    for hours in range(88, 127):
        down["on"] = 90 <= hours < 120
        monkeypatch.setattr("imas_ytm.detector.MV_PAIRS_PER_RUN", 0 if down["on"] and hours % 4 else 24)
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
    fail.clear()
    assert _told(settings, client, seen, schedule, srcs, 133) == [] and seen.releases["MPREb_nb"]["s"] == "stale"


def test_lone_canary_that_became_private_is_not_an_outage_while_a_release_waits(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    fake_yt.albums["MPREb_nb"] = album("MPREb_nb", "new video", UNIT_CREDIT, tracks=[mv("Glow", "mv_nb")])
    seen.song_canaries = ["mv_nb"]  # (a young install: its own video is the only one)
    fail = {"p_glow"}
    player(fake_yt, fail=fail)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("p_glow", "orig_glow")]
    for hours in range(12):
        if hours == 3:
            fail.add("mv_nb")
        detector, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert not detector.report.unhealthy, hours


def test_outage_reads_one_removed_version_a_run(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    removed = [f"g{i}_glow" for i in range(4)]
    down = {"on": False}
    player(fake_yt, dead=set(removed), down=down)
    fake_yt.songs["orig_glow"] = ago(days=900)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in (*removed, "orig_glow")]
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    asked, inner = [], fake_yt.get_song
    fake_yt.get_song = lambda video_id: (asked.append(video_id), inner(video_id))[1]
    down["on"] = True
    for hours in (7, 8, 14):
        asked.clear()
        assert _told(settings, client, seen, schedule, srcs, hours) == [], hours
        assert [v for v in dict.fromkeys(asked) if v in removed] == removed[:1], hours


def test_removed_version_that_stays_unreadable_does_not_hide_a_removed_one_that_came_back(settings, client, fake_yt):
    seen, schedule, srcs = _new_album_with_lead(settings, client, fake_yt)
    _canaries(seen, fake_yt)
    dead, fail = {"g_glow", "s_glow"}, set()
    player(fake_yt, fail=fail, dead=dead)
    fake_yt.song_extra[:] = [elsewhere(v, "Glow", f"MPREb_{v}") for v in ("g_glow", "s_glow", "x_glow")]
    dead.add("x_glow")
    assert _told(settings, client, seen, schedule, srcs, 0) == []
    dead -= {"g_glow", "s_glow"}
    fail.add("g_glow")  # (removed, then private for good; the one behind it can be played now)
    told = [(h, b) for h in range(6, 104) for b in _told(settings, client, seen, schedule, srcs, h)]
    assert [b for _, b in told] == ["MPREb_nb"] and 96 <= told[0][0] <= 102
