"""Regression tests for the round-8 review findings."""

from __future__ import annotations

import logging
import unicodedata
from datetime import timedelta

from conftest import NOW, album, artist, item
from test_detector import UNIT, _baselined, run
from test_hardening import UNIT_CREDIT, RecordingWebhook, cli_env, tab_sources  # noqa: F401
from test_round4 import clock, finish_seed, give_everyone_a_catalog, load, tracks_of  # noqa: F401
from test_round7 import ALERT, OMV, SERVER_ERROR, _alert_hooks, _unhealthy_run, ago, credit, player, trk

import imas_ytm.cli as cli
import imas_ytm.detector as detector
from imas_ytm.detector import Detector, RunReport
from imas_ytm.safeout import neutralize
from imas_ytm.state import ScheduleState, iso
from imas_ytm.webhook import PayloadError, WebhookError

KEY = f"{UNIT.id}:singles"
CAT = item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)


# --- ARF7-1 / NB7-1: a music video is judged by its song version, found with a songs search ------------------------------
def test_music_video_without_a_song_version_waits_a_day_and_proves_only_a_recent_upload(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_newmv", "new lead"), item("MPREb_oldmv", "old lead"), CAT]
    for bid, mv in (("MPREb_newmv", "mv_new"), ("MPREb_oldmv", "mv_old")):
        fake_yt.albums[bid] = album(bid, bid, UNIT_CREDIT, tracks=[trk(mv, OMV), *tracks_of(f"{mv}_o", 2)])
        fake_yt.songs.update({f"{mv}_o0": ago(days=300), f"{mv}_o1": ago(days=300)})
    fake_yt.songs.update(mv_new=ago(days=3), mv_old=ago(days=20))  # no song version found for either
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    assert seen.releases["MPREb_newmv"]["s"] == seen.releases["MPREb_oldmv"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_newmv"]
    assert releases[0].published_at == ago(days=3).replace("+00:00", "Z")
    # A video weeks old may still be a new song's (videos premiere well before their songs): its song
    # version is awaited for days, then the Art Tracks decide.
    assert seen.releases["MPREb_oldmv"]["s"] == "retry"
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert (seen.releases["MPREb_oldmv"]["s"], seen.releases["MPREb_oldmv"]["r"]) == ("stale", "date")
    assert len(det.report.notices) == 1 and "MPREb_oldmv" in det.report.notices[0]


def test_music_video_with_its_art_track_in_the_release_is_not_searched(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cov", "covered"), CAT]
    tracks = [
        {"title": "Shiny Song", "videoId": "mv_shiny", "videoType": OMV},
        {"title": "Shiny Song (Off Vocal)", "videoId": "atv_shiny_ov", "videoType": "MUSIC_VIDEO_TYPE_ATV"},
        {"title": "Twin", "videoId": "mv_twin", "videoType": OMV},
        {"title": "ＴＷＩＮ", "videoId": "atv_twin", "videoType": "MUSIC_VIDEO_TYPE_ATV"},
    ]
    fake_yt.albums["MPREb_cov"] = album("MPREb_cov", "covered", UNIT_CREDIT, tracks=tracks)
    fake_yt.songs.update(mv_shiny=ago(days=2), atv_shiny_ov=ago(days=300), mv_twin=ago(days=2), atv_twin=ago(days=300))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and (seen.releases["MPREb_cov"]["s"], seen.releases["MPREb_cov"]["r"]) == ("stale", "date")
    assert not [c for c in fake_yt.calls if c[0] == "search"]


def test_song_searches_have_a_budget_per_run(settings, client, fake_yt, monkeypatch):
    monkeypatch.setattr(detector, "MV_PAIRS_PER_RUN", 1)
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_m1", "m one"), item("MPREb_m2", "m two"), CAT]
    for bid, mv in (("MPREb_m1", "mv1"), ("MPREb_m2", "mv2")):
        fake_yt.albums[bid] = album(bid, bid, UNIT_CREDIT, tracks=[trk(mv, OMV), trk(f"{mv}_atv")])
        fake_yt.songs.update({f"{mv}_atv": ago(days=300), f"{mv}_song": ago(days=300), mv: ago(days=300)})
        fake_yt.pairs[mv] = f"{mv}_song"
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert client.pair_lookups == 1
    assert sorted(seen.releases[b]["s"] for b in ("MPREb_m1", "MPREb_m2")) == ["retry", "stale"]
    # (the clock of the deferred one starts all the same, or its waits would never begin: ARF9-3)
    deferred = next(b for b in ("MPREb_m1", "MPREb_m2") if seen.releases[b]["s"] == "retry")
    assert seen.releases[deferred]["ud"] == iso(NOW)


def test_failing_songs_search_alone_makes_the_run_unhealthy():
    # (outnumbered by upload-time lookups that work)
    assert RunReport(publish_lookups=20, pair_lookups=4, pair_errors=3).publish_unhealthy
    assert not RunReport(publish_lookups=20, pair_lookups=4, pair_errors=2).publish_unhealthy
    assert "楽曲版の検索 3/4 件失敗" in RunReport(pair_lookups=4, pair_errors=3).health_summary()


# --- NB7-2 / ARF7-6: a lasting player block with a lost cache does not silence the bot -------------------------------------
def test_new_release_is_announced_without_an_upload_time_during_a_lasting_player_block(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1", "c2"]  # answered before (durable)
    fake_yt.songs.update(c1=ago(days=30), c2=ago(days=40))
    player(fake_yt, down={"on": True})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_blk", "during the block"), CAT]
    fake_yt.albums["MPREb_blk"] = album("MPREb_blk", "during the block", UNIT_CREDIT)
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_blk"]["s"] == "retry" and det.report.publish_blocked
    det, releases = run(settings, client, seen, ScheduleState(), [UNIT], sources=srcs, now=NOW + timedelta(hours=13))
    assert [r.browse_id for r in releases] == ["MPREb_blk"] and releases[0].published_at is None
    assert det.report.publish_blocked and det.report.unhealthy  # (still reported)


# --- NB7-7 / ARF7-5: one failing probe proves nothing; dead canaries are dropped; the old one migrates ---------------------
def test_one_failing_probe_does_not_report_a_block_and_dead_canaries_are_dropped(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c_dead", "c_ok"]
    fake_yt.songs.update(c_ok=ago(days=30))
    player(fake_yt, dead={"c_dead"}, fail={"w0"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_one", "one failing"), CAT]
    fake_yt.albums["MPREb_one"] = album("MPREb_one", "one failing", UNIT_CREDIT, tracks=tracks_of("w", 1))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert not det.report.publish_blocked and seen.song_canaries == ["c_ok"]


def test_lone_canary_is_asked_twice_before_a_block_is_reported(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1"]
    fake_yt.songs.update(c1=ago(days=30))
    flaky = {"left": 3}  # (one failed lookup: the client tries three times)
    original = fake_yt.get_song

    def get_song(video_id):
        if video_id == "w0":
            raise SERVER_ERROR
        if video_id == "c1" and flaky["left"]:
            flaky["left"] -= 1
            raise SERVER_ERROR
        return original(video_id)

    fake_yt.get_song = get_song
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_one", "one failing"), CAT]
    fake_yt.albums["MPREb_one"] = album("MPREb_one", "one failing", UNIT_CREDIT, tracks=tracks_of("w", 1))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert not det.report.publish_blocked and seen.song_canaries == ["c1"]
    flaky["left"] = 99  # it keeps failing: a block
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert det.report.publish_blocked


def test_song_canary_of_an_earlier_version_moves_to_seen_json(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    schedule.song_canary = "old_canary"
    Detector(settings, {}, client, seen, schedule, NOW)
    assert seen.song_canaries == ["old_canary"] and schedule.song_canary == ""


# --- NB7-8: a release none of whose tracks ever answered is not announced after the wait ----------------------------------
def test_release_whose_tracks_all_fail_is_not_announced_after_a_week(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1"]
    fake_yt.songs.update(c1=ago(days=30))
    player(fake_yt, dead={"p0", "p1"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_allgone", "all removed"), CAT]
    fake_yt.albums["MPREb_allgone"] = album("MPREb_allgone", "all removed", UNIT_CREDIT, tracks=tracks_of("p", 2))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_allgone"]["s"] == "retry"
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert releases == [] and (seen.releases["MPREb_allgone"]["s"], seen.releases["MPREb_allgone"]["r"]) == ("stale", "nodate")
    assert len(det.report.notices) == 1


# --- SMS7-1 / SMS7-2 / NB7-5: relink on the whole title, its year and its credits -------------------------------------
def test_relink_needs_the_whole_title_and_the_same_year(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    long = "THE IDOLM@STER MILLION LIVE! M@STER SPARKLE 2 " + "x" * 40
    seen.mark("MPREb_vol1", title=long + " 01", status="notified", via=KEY, when=NOW - timedelta(days=10))
    seen.mark("MPREb_vol5_old", title=long + " 05", status="notified", via=KEY, when=NOW - timedelta(days=10))
    seen.mark("MPREb_lastyear", title="Song C", status="baseline", via=KEY, when=NOW - timedelta(days=300),
              extra={"y": 2025})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_vol2", long + " 02"), item("MPREb_c26", "Song C"),
                                          item("MPREb_vol5", long + " 05"), CAT]
    for bid, title in (("MPREb_vol2", long + " 02"), ("MPREb_c26", "Song C"), ("MPREb_vol5", long + " 05")):
        fake_yt.albums[bid] = album(bid, title, UNIT_CREDIT)
        fake_yt.songs[f"v_{bid}"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert sorted(r.browse_id for r in releases) == ["MPREb_c26", "MPREb_vol2"]
    assert seen.releases["MPREb_vol5"]["r"] == "relink"  # a long title re-listed: its whole title is known
    # A title stored cut at 80 characters (by an earlier version) could be any volume's.
    cut = (long + " 03")[:80]
    seen.releases["MPREb_legacy"] = {"t": cut, "s": "notified", "v": KEY, "d": "2026-11-20"}
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cut", cut), CAT]
    fake_yt.albums["MPREb_cut"] = album("MPREb_cut", cut, UNIT_CREDIT)
    fake_yt.songs["v_MPREb_cut"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_cut"]


def test_relink_of_a_release_known_from_another_channel_needs_its_credit(settings, client, fake_yt):
    other = artist(3, "other unit", kind="unit")
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT, other], {})
    srcs = tab_sources(settings, [UNIT], "singles")
    okey = f"{other.id}:singles"
    seen.mark("MPREb_split_old", title="Split Single", status="notified", via=okey, when=NOW - timedelta(days=5))
    seen.mark("MPREb_name_old", title="Same Name", status="notified", via=okey, when=NOW - timedelta(days=5))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_split_new", "Split Single"), item("MPREb_name_new", "Same Name"), CAT]
    fake_yt.albums["MPREb_split_new"] = album("MPREb_split_new", "Split Single", [*UNIT_CREDIT, *credit(other)])
    fake_yt.albums["MPREb_name_new"] = album("MPREb_name_new", "Same Name", UNIT_CREDIT)
    fake_yt.songs.update(v_MPREb_split_new=ago(hours=1), v_MPREb_name_new=ago(hours=1))
    _, releases = run(settings, client, seen, schedule, [UNIT, other], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_name_new"]  # another artist's release of that name
    assert (seen.releases["MPREb_split_new"]["s"], seen.releases["MPREb_split_new"]["r"]) == ("stale", "relink")


def test_relink_suspicion_survives_a_retry_without_a_listing(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.mark("MPREb_tw", title="Song D", status="notified", via=KEY, when=NOW - timedelta(days=10))
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_re", "Song D"), CAT]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)  # its album page fails
    assert seen.releases["MPREb_re"]["s"] == "retry" and seen.releases["MPREb_re"]["rl"] == "MPREb_tw"
    fake_yt.tabs[(UNIT.id, "singles")] = [CAT]
    fake_yt.albums["MPREb_re"] = album("MPREb_re", "Song D", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_re"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert releases == [] and (seen.releases["MPREb_re"]["s"], seen.releases["MPREb_re"]["r"]) == ("stale", "relink")


# --- ARF7-7 / E2E6-5: orphans keep their rules and their source ------------------------------------------------------------
def test_unwatched_orphan_keeps_its_first_poll_rules(settings, client, fake_yt):
    settings.search_queries = []
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    gone = artist(97, "removed channel")
    since = iso(NOW - timedelta(days=1))
    seen.mark("MPREb_orph", title="orphan", status="retry", via=f"{gone.id}:singles", when=NOW, extra={"o": 1, "nb": since})
    run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3))
    entry = seen.releases["MPREb_orph"]
    assert (entry["s"], entry["r"], entry["o"], entry["nb"]) == ("stale", "unwatched", 1, since)


def test_orphan_judged_by_search_rules_keeps_its_removed_source_when_retried(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    gone = artist(98, "島村卯月 (CV.大橋彩香)", kind="idol")
    seen.mark("MPREb_va3", title="THE IDOLM@STER V.A.", status="retry", via=f"{gone.id}:singles", when=NOW)
    run(settings, client, seen, schedule, [UNIT], sources=[], now=NOW + timedelta(hours=3))  # its page fails
    assert seen.releases["MPREb_va3"]["s"] == "retry" and seen.releases["MPREb_va3"]["v"] == f"{gone.id}:singles"


# --- DC7-1 / DC7-3: AutoMod refusals are about the message; fullwidth look-alikes are defused ------------------------------
def test_automod_refusal_is_about_the_message():
    for code in (200000, 200001, 240000, 50006):
        assert PayloadError("Discord 400", status=400, body={"code": code, "message": "blocked"}).message_specific is True


def test_fullwidth_look_alikes_cannot_form_workflow_commands():
    fullwidth = chr(0xFF03) * 2 + chr(0xFF3B) + "error]x"

    def folded(text):  # as a runner that folds fullwidth forms may read it
        return unicodedata.normalize("NFKC", text)

    assert "##[" not in folded(neutralize(fullwidth))
    fmt = cli.SafeFormatter("%(levelname)s %(message)s")
    colons = chr(0xFF1A) + chr(0xFE55)
    record = logging.LogRecord("imas_ytm", logging.INFO, __file__, 1, "%s", (f"a\n{colons}error title=x::boom\n{fullwidth}",), None)
    lines = folded(fmt.format(record)).split("\n")
    assert not any(line.lstrip().startswith("::") for line in lines) and "##[" not in "\n".join(lines)


# --- DC7-4: a deleted alert webhook that exists again is trusted only once a post gets through --------------------------------
def test_alert_webhook_that_exists_again_is_trusted_only_after_a_post(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    alert = {"check": False, "error": WebhookError("Discord 404", status=404, body={"code": 10015})}
    monkeypatch.setattr(cli, "DiscordWebhook", _alert_hooks(alert))
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    assert _unhealthy_run(fake, args) == cli.EXIT_UNHEALTHY
    since = load(state)["alert_dead"]
    assert since.startswith("gone:")
    alert["check"] = True  # a webhook answers at that URL again, but posts are still refused
    clock["now"] = NOW + timedelta(hours=1)
    assert cli.main(args + ["run"]) != cli.EXIT_OK
    assert load(state)["alert_dead"] == since
    alert["error"] = None
    RecordingWebhook.instances.clear()
    clock["now"] = NOW + timedelta(hours=2)
    assert cli.main(args + ["run"]) == cli.EXIT_OK
    assert load(state)["alert_dead"] == ""
    sent = [m["content"] for h in RecordingWebhook.instances for m in h.sent if m["content"]]
    assert any("から拒否されていました" in s for s in sent)
