"""Regression tests for the findings of the fifth review round."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, FakeYT, album, artist, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, _unfinished_seed_state, cli_env, tab_sources  # noqa: F401
from test_round4 import clock, finish_seed, give_everyone_a_catalog, load, tracks_of  # noqa: F401

import imas_ytm.cli as cli
from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.scheduler import interval_minutes, select_due
from imas_ytm.state import ScheduleState, iso
from imas_ytm.webhook import PayloadError, WebhookError
from imas_ytm.ytm_client import YTMClient

ATV, OMV = "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"
ALERT = "https://discord.com/api/webhooks/2/alert"
SERVER_ERROR = YTMusicServerError("Server returned HTTP 503: Service Unavailable.")


def credit(a):
    return [{"name": a.name, "id": a.id}]


def trk(video_id, kind=ATV):
    return {"title": video_id, "videoId": video_id, "videoType": kind}


def failing_songs(fake, ids):
    original = fake.get_song

    def get_song(video_id):
        if video_id in ids:
            raise SERVER_ERROR
        return original(video_id)

    fake.get_song = get_song


# --- ARF5-1 / NB-C: no give-up in the middle of a get_album outage -------------------------------
def test_album_is_given_up_only_on_evidence_from_the_same_run(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.mark("MPREb_late", title="slow page", status="retry", via=f"{UNIT.id}:singles", when=NOW - timedelta(days=8),
              extra={"f": 3, "fd": iso(NOW - timedelta(days=8))})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_late", "slow page")]
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)  # nothing loads at all
    assert seen.releases["MPREb_late"]["s"] == "retry" and not det.report.notices
    catalog = f"MPREb_cat_{UNIT.id}"
    fake_yt.albums[catalog] = album(catalog, "catalog", UNIT_CREDIT, year=2019)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert seen.releases["MPREb_late"]["s"] == "unavailable" and det.report.notices


def test_a_page_that_loads_clears_its_strikes(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.mark("MPREb_p", title="p", status="retry", via=f"{UNIT.id}:singles", when=NOW,
              extra={"f": 2, "fd": iso(NOW - timedelta(days=2))})
    failing_songs(fake_yt, {"p1"})
    fake_yt.songs["p0"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_p", "p")]
    fake_yt.albums["MPREb_p"] = album("MPREb_p", "p", UNIT_CREDIT, tracks=tracks_of("p", 2))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    entry = seen.releases["MPREb_p"]
    assert entry["s"] == "retry" and "f" not in entry and "fd" not in entry and entry["ud"] == iso(NOW)


# --- ARF5-2 / NB-B: a bot-check player response is a failed lookup ---------------------------------
def test_bot_check_player_response_does_not_bury_a_debut(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(91, "new idol (CV.someone)", kind="idol")
    original, blocked = fake_yt.get_song, {"on": True}

    def get_song(video_id):
        if blocked["on"]:
            return {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}}
        return original(video_id)

    fake_yt.get_song = get_song
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_debut", "debut")]
    fake_yt.albums["MPREb_debut"] = album("MPREb_debut", "debut", credit(newcomer))
    fake_yt.songs["v_MPREb_debut"] = (NOW - timedelta(hours=3)).isoformat()
    srcs = tab_sources(settings, [newcomer], "singles")
    det, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == [] and seen.releases["MPREb_debut"]["s"] == "retry"
    # (nothing ever answered: its own track is asked twice more, and a bot check twice is a block)
    assert det.report.publish_errors - det.report.probe_errors == 1 and det.report.probe_errors == 2
    assert det.report.publish_blocked
    blocked["on"] = False
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_debut"]


# --- ARF5-3: a new song linked to its music video is found ------------------------------------------
def test_new_lead_song_linked_to_its_music_video_is_found(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    for i in range(4):
        fake_yt.songs[f"o{i}"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.songs["lead_new"] = (NOW - timedelta(days=5)).isoformat()
    fake_yt.pairs["lead_new"] = "lead_new_song"  # its song version, found by a songs search
    fake_yt.songs["lead_new_song"] = (NOW - timedelta(days=5)).isoformat()
    fake_yt.songs["lead_old"] = (NOW - timedelta(days=30)).isoformat()
    fake_yt.pairs["lead_old"] = "lead_old_song"  # its song version is the old Art Track
    fake_yt.songs["lead_old_song"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_best", "best"), item("MPREb_best2", "best 2")]
    fake_yt.albums["MPREb_best"] = album("MPREb_best", "best", UNIT_CREDIT, tracks=[trk("lead_new", OMV), *tracks_of("o", 4)])
    fake_yt.albums["MPREb_best2"] = album("MPREb_best2", "best 2", UNIT_CREDIT, tracks=[trk("lead_old", OMV), *tracks_of("o", 4)])
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_best"]
    assert releases[0].published_at == iso(NOW - timedelta(days=5))
    assert seen.releases["MPREb_best2"]["s"] == "stale"  # judged by its song version


# --- ARF5-8 / SM5-2 / NB-G: a music video does not revive an old single --------------------------------
def test_music_video_proof_needs_a_recent_upload_and_a_matching_year(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(92, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_y25", "last year's single", year=2025),
                                              item("MPREb_late_mv", "mv weeks later")]
    fake_yt.albums["MPREb_y25"] = album("MPREb_y25", "last year's single", credit(newcomer), year=2025,
                                        tracks=[trk("mv25", OMV)])
    fake_yt.albums["MPREb_late_mv"] = album("MPREb_late_mv", "mv weeks later", credit(newcomer),
                                            tracks=[trk("mv_late", OMV)])
    fake_yt.songs["mv25"] = (NOW - timedelta(days=3)).isoformat()
    fake_yt.songs["mv_late"] = (NOW - timedelta(days=3)).isoformat()
    fake_yt.pairs["mv_late"] = "late_song"  # an MV uploaded for a single released two months ago
    fake_yt.songs["late_song"] = (NOW - timedelta(days=60)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer],
                      sources=tab_sources(settings, [newcomer], "singles"))
    assert releases == []
    assert seen.releases["MPREb_y25"]["r"] == "late-nodate"
    assert seen.releases["MPREb_late_mv"]["s"] == "baseline"


# --- NB-A: a failing music-video lookup leaves the verdict open ----------------------------------------
def test_failing_music_video_lookup_is_retried(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(93, "new idol (CV.someone)", kind="idol")
    failing = {"mv1_song"}  # the Art Track of its song version
    failing_songs(fake_yt, failing)
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_mvonly", "mv only")]
    fake_yt.albums["MPREb_mvonly"] = album("MPREb_mvonly", "mv only", credit(newcomer), tracks=[trk("mv1", OMV)])
    fake_yt.pairs["mv1"] = "mv1_song"
    fake_yt.songs.update(mv1=(NOW - timedelta(hours=5)).isoformat(), mv1_song=(NOW - timedelta(hours=5)).isoformat())
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == [] and seen.releases["MPREb_mvonly"]["s"] == "retry"
    failing.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_mvonly"]


# --- ARF5-4: tracks added to the album since the first attempt are asked --------------------------------
def test_resume_asks_tracks_added_since(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    failing_songs(fake_yt, {"r1"})
    fake_yt.songs["r0"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_grow", "growing")]
    fake_yt.albums["MPREb_grow"] = album("MPREb_grow", "growing", UNIT_CREDIT, tracks=tracks_of("r", 2))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert schedule.albums["MPREb_grow"]["rd"] == ["r0"] and schedule.albums["MPREb_grow"]["pe"] == ["r1"]
    fake_yt.albums["MPREb_grow"] = album("MPREb_grow", "growing", UNIT_CREDIT, tracks=[*tracks_of("r", 2), trk("added")])
    fake_yt.songs["added"] = (NOW - timedelta(hours=1)).isoformat()
    before = len(fake_yt.calls)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_grow"]
    asked = [c[1] for c in fake_yt.calls[before:] if c[0] == "get_song"]
    assert asked == ["added"]  # r0 was read before; r1 failed before, so it goes last


# --- ARF5-5 / NB-F: the 7-day clock survives a lost cache -------------------------------------------------
def test_undetermined_clock_survives_a_lost_cache(settings, client, fake_yt):
    seen, _, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    failing_songs(fake_yt, {"w1"})
    fake_yt.songs["w0"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_half", "half readable")]
    fake_yt.albums["MPREb_half"] = album("MPREb_half", "half readable", UNIT_CREDIT, tracks=tracks_of("w", 2))
    for days in (0, 3, 6):
        run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(days=days))
        assert seen.releases["MPREb_half"]["s"] == "retry" and seen.releases["MPREb_half"]["ud"] == iso(NOW)
    det, _ = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert seen.releases["MPREb_half"]["s"] == "stale" and any("MPREb_half" in n for n in det.report.notices)


# --- ARF5-6 / NB-E: the outage count is a run-level streak --------------------------------------------------
def test_album_outage_needs_runs_in_a_row_without_any_load(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_down", "page down")]
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert schedule.album_streak == 1 and not det.report.album_outage
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ok", "loads"), item("MPREb_down", "page down")]
    fake_yt.albums["MPREb_ok"] = album("MPREb_ok", "loads", UNIT_CREDIT, year=2019)
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert schedule.album_streak == 0
    del fake_yt.albums["MPREb_ok"]  # gone too: nothing loads again
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_down", "page down")]
    for hours, streak, outage in ((50, 1, False), (51, 2, True)):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert (schedule.album_streak, det.report.album_outage) == (streak, outage)


# --- ARF4-2 residual: dead canaries at the head rotate -------------------------------------------------------
def test_canaries_that_fail_together_are_tried_last_next_time(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    catalog = f"MPREb_cat_{UNIT.id}"
    fake_yt.albums[catalog] = album(catalog, "catalog", UNIT_CREDIT, year=2019)
    schedule.album_canaries["ok"] = ["MPREb_gone0", "MPREb_gone1", "MPREb_gone2"]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_broken", "broken")]
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert (det.report.album_canary_probes, det.report.album_canary_ok) == (3, 0)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert det.report.album_canary_ok == 1 and not det.report.album_outage
    assert schedule.album_canaries["ok"][0] == catalog


# --- ARF5-7: a retry whose source is no longer watched is judged under the search rules -------------------------
def test_orphan_of_an_unwatched_source_is_judged_by_the_search_rules(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    gone = artist(94, "removed channel")
    seen.mark("MPREb_va", title="THE IDOLM@STER V.A.", status="retry", via=f"{gone.id}:singles", when=NOW)
    fake_yt.albums["MPREb_va"] = album("MPREb_va", "THE IDOLM@STER SHINY COLORS V.A.", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_va"] = (NOW - timedelta(hours=4)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_va"]
    assert seen.releases["MPREb_va"]["v"] == f"search:{settings.search_queries[0]}"


# --- ARF5-9: polling leaves time for the candidates -----------------------------------------------------------
def test_slow_polling_leaves_time_to_judge_what_it_found(settings, fake_yt):
    t = {"now": 0.0}

    class SlowTabs(FakeYT):
        def get_artist_albums(self, browse_id, params, limit=100, order=None):
            t["now"] += 100
            return super().get_artist_albums(browse_id, params, limit, order)

    yt = SlowTabs()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, _ = _baselined(settings, client, yt, [UNIT, *IDOLS], {})
    yt.tabs[(UNIT.id, "singles")] = [item("MPREb_new", "new"), item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)]
    yt.albums["MPREb_new"] = album("MPREb_new", "new", UNIT_CREDIT)
    yt.songs["v_MPREb_new"] = (NOW - timedelta(hours=1)).isoformat()
    t["now"] = 0.0
    det = Detector(settings, merge_watchlist([UNIT, *IDOLS], seen), client, seen, schedule, NOW,
                   deadline=1000, clock=lambda: t["now"])
    det.poll(tab_sources(settings, [UNIT, *IDOLS], "singles"))
    assert det.report.skipped > 0
    assert [r.browse_id for r in det.process_candidates()] == ["MPREb_new"]


# --- SM5-1: failing sources retried early neither crowd out nor trip the breaker ---------------------------------
def test_retries_rank_behind_due_sources_and_do_not_trip_the_breaker(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, *IDOLS], {})
    sources = tab_sources(settings, [UNIT, *IDOLS], "singles")
    for s in sources:
        schedule.get(s.key).update(last=iso(NOW - timedelta(minutes=5)), errors=0)
    failing = IDOLS[:9]
    for a in failing:
        schedule.get(f"{a.id}:singles").update(last=iso(NOW - timedelta(minutes=70)), errors=1)
        fake_yt.tabs[(a.id, "singles")] = SERVER_ERROR
    healthy = tab_sources(settings, [IDOLS[11]], "singles")[0]
    due_healthy = healthy.key
    base = interval_minutes(healthy, schedule.get(due_healthy), settings, NOW)
    schedule.get(due_healthy)["last"] = iso(NOW - timedelta(minutes=base * 1.05))  # just due
    due = select_due(sources, schedule, settings, NOW, max_calls=None)
    assert due[0].key == due_healthy and len(due) == 10
    det, _ = run(settings, client, seen, schedule, [UNIT, *IDOLS], sources=due)
    assert not det.report.breaker_untried and det.report.repeat_failures == 9
    assert not det.report.poll_unhealthy
    # With nothing answering at all, repeat failures do trip it (requests that hang cost a minute each).
    det, _ = run(settings, client, seen, schedule, [UNIT, *IDOLS], sources=due[1:])
    assert det.report.breaker_untried == [due[-1].key] and det.report.repeat_failures == 9


# --- SM5-3 / NB-D: a tab with a history that comes back uses the regular rules -------------------------------------
def test_vanished_tab_with_a_history_announces_its_new_undated_release(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    key = f"{UNIT.id}:singles"
    seen.missing_tabs.add(key)
    seen.missing_since[key] = iso(NOW - timedelta(hours=1))  # a late vanish start (lost cache)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_back", "while away"), item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)]
    fake_yt.albums["MPREb_back"] = album("MPREb_back", "while away", UNIT_CREDIT, tracks=[])  # no upload time
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_back"]


# --- SM5-4 / NB2 -------------------------------------------------------------------------------------------------
def test_legacy_unfinished_seed_counts_from_its_real_start(cli_env, settings):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    _unfinished_seed_state(state, settings.search_queries)
    cli.main(args + ["run"])
    assert load(state)["seed_at"] == "2026-12-08T00:00:00Z"


def test_seed_finishes_after_the_window_even_if_the_cache_was_lost(cli_env, clock):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    for a in IDOLS[:10]:
        for tab in ("singles", "albums"):
            fake.tabs[(a.id, tab)] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    cli.main(args + ["run"])
    assert load(state)["seeding"] is True
    (state / "schedule.json").unlink()  # the failures are forgotten: they look untried again
    # Sources never tried are tried in a different order each run (failing ones go last), so the dead
    # ones cannot trip the breaker in every run; once each was tried, those failing after the window do
    # not hold the seed open.
    for hours in (4, 5, 6):
        clock["now"] = NOW + timedelta(hours=hours)
        cli.main(args + ["run"])
        if hours == 4:  # (artists.json lists the dead channels first: in that order they trip the breaker)
            assert load(state)["seeding"] is False
    seen = load(state)
    assert seen["seeding"] is False and f"{IDOLS[0].id}:singles" in seen["silent_first"]
    assert len(seen["baselined"]) == len(IDOLS) * 2 + 2 - 20


# --- DC5-1 / DC5-3: log lines hide tokens and cannot become workflow commands ---------------------------------------
def test_log_formatter_hides_tokens_and_defuses_workflow_commands():
    fmt = cli.SafeFormatter("%(levelname)s %(message)s")
    record = logging.LogRecord("urllib3.connection", logging.WARNING, __file__, 1,
                               "Failed to parse headers (url=%s)", ("https://discord.com/api/v10/webhooks/1/SeCrEt?wait=true",), None)
    assert "SeCrEt" not in fmt.format(record)
    record = logging.LogRecord("imas_ytm", logging.INFO, __file__, 1, "notified: %s",
                               ("Happy\n::add-mask::Happy\r  ::error title=x::boom ::stop-commands::t",), None)
    lines = fmt.format(record).split("\n")
    assert len(lines) == 4 and not any(line.lstrip().startswith("::") for line in lines)


# --- DC5-2: an unexplained 400 while nothing got through keeps the notices ---------------------------------------------
def test_unexplained_refusal_keeps_the_notices(settings, monkeypatch):
    class Html400:
        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            raise PayloadError("Discord 400: <html>Bad Request</html>", status=400, body=None)

    monkeypatch.setattr(cli, "DiscordWebhook", Html400)
    schedule = ScheduleState()
    cli._send_notices(settings, cli.AlertChannel(url=ALERT), schedule, ["keep me"])
    assert schedule.notices == ["keep me"]


# --- DC4-3: a dead alert webhook is remembered until it works again -------------------------------------------------------
def test_dead_alert_webhook_keeps_failing_calm_runs_until_fixed(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    status = {"alert": 404}

    class Hooks(RecordingWebhook):
        def __init__(self, url, **kw):
            super().__init__(url, **kw)
            self.url = url

        def check(self):
            return status["alert"] < 400

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if self.url.endswith("alert") and status["alert"] >= 400:
                raise WebhookError("Discord 404", status=status["alert"])
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    monkeypatch.setattr(cli, "DiscordWebhook", Hooks)
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    tabs = dict(fake.tabs)
    for key in tabs:
        fake.tabs[key] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_UNHEALTHY  # its alert hits the dead webhook
    fake.tabs.update(tabs)
    clock["now"] = NOW + timedelta(hours=1)
    assert cli.main(args + ["run"]) == cli.EXIT_CONFIG  # a calm run, nothing to send
    status["alert"] = 200
    clock["now"] = NOW + timedelta(hours=2)
    assert cli.main(args + ["run"]) == cli.EXIT_OK
    schedule = ScheduleState.load(state / "schedule.json")
    assert schedule.alert_dead == "" and schedule.notices == []


# --- DC5-4: releases wait for the start message ---------------------------------------------------------------------------
def test_releases_wait_for_the_start_message(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    finish_seed(args, state)  # a seed without a webhook: the start message waits
    baselined = sum(1 for e in load(state)["releases"].values() if e["s"] == "baseline")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    fail = {"on": True}

    class NoStart(RecordingWebhook):
        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if fail["on"] and content and content.startswith("📡"):
                raise WebhookError("Discord 503", status=503)
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    monkeypatch.setattr(cli, "DiscordWebhook", NoStart)
    clock["now"] = NOW + timedelta(hours=2)
    fake.tabs[(UNIT.id, "singles")] = [item("MPREb_first", "first"), *fake.tabs[(UNIT.id, "singles")]]
    fake.albums["MPREb_first"] = album("MPREb_first", "first", UNIT_CREDIT)
    fake.songs["v_MPREb_first"] = (NOW + timedelta(hours=1)).isoformat()
    RecordingWebhook.instances = []
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_DELIVERY
    seen = load(state)
    assert [e["release"]["browse_id"] for e in seen["pending"]] == ["MPREb_first"]
    fail["on"] = False
    clock["now"] = NOW + timedelta(hours=3)
    assert cli.main(args + ["run"]) == cli.EXIT_OK
    sent = [m for h in RecordingWebhook.instances for m in h.sent]
    assert sent[0]["content"].startswith("📡") and f"既存のリリース {baselined} 件" in sent[0]["content"]
    assert sent[1]["embeds"][0]["title"].startswith("first")


# --- DC5-5: preview of an album that cannot be loaded ----------------------------------------------------------------------
def test_preview_of_an_unloadable_album_reports_instead_of_crashing(cli_env):
    _, args, _ = cli_env
    assert cli.main(args + ["preview", "MPREb_nowhere"]) == cli.EXIT_UNHEALTHY


def test_status_prints_titles_on_one_line(cli_env, capsys):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    data = load(state)
    data["releases"]["MPREb_x"] = {"t": "a\n::error::b", "s": "notified", "d": "2026-12-08", "v": "x"}
    (state / "seen.json").write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    cli.main(args + ["status"])
    assert not any(line.startswith("::") for line in capsys.readouterr().out.splitlines())

