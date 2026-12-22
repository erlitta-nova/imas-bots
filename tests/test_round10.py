"""Regression tests for the round-10 review findings."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, album, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, cli_env, tab_sources  # noqa: F401
from test_notify_embeds import rel
from test_round4 import clock, give_everyone_a_catalog, load, tracks_of  # noqa: F401
from test_round7 import ATV, DEAD, OMV, SERVER_ERROR, ago, player, trk
from test_round9 import ACAT, AKEY, CAT, KEY, AutoModHook, _blocked, with_albums_tab

import imas_ytm.cli as cli
from imas_ytm.detector import RunReport
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.scheduler import build_sources, select_due
from imas_ytm.state import ScheduleState, SeenState, iso, title_hash
from imas_ytm.webhook import PayloadError, WebhookError

ALERT = "https://discord.com/api/webhooks/2/alert"
OTHER_UNIT = [{"name": "another unit", "id": "UCanother_unit_xxxxxxxxx"}]
BRAND = [{"name": "THE IDOLM@STER", "id": "UCbrand_channel_xxxxxxxx"}]


def mv(title, video_id, artists=None):
    t = {"title": title, "videoId": video_id, "videoType": OMV}
    if artists is not None:
        t["artists"] = artists
    return t


def searches(fake_yt, start):
    return [c for c in fake_yt.calls[start:] if c[0] == "search"]


# --- ARF9-1 / E2E-A: the same title on another release waits for the release's own song version -------------------------
def test_new_song_sharing_an_old_songs_title_waits_for_its_own_song_version(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_ns", "new single"), CAT]
    fake_yt.albums["MPREb_ns"] = album("MPREb_ns", "new single", UNIT_CREDIT, tracks=[mv("Merry", "mv_ns", UNIT_CREDIT)])
    fake_yt.song_extra.append(  # (an older, different song of the same name by the same unit)
        {"videoId": "old_merry", "videoType": ATV, "title": "Merry", "album": {"id": "MPREb_2023"}, "artists": UNIT_CREDIT})
    fake_yt.songs.update(old_merry=ago(days=900), mv_ns=ago(days=2), atv_ns=ago(hours=1))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_ns"]["s"] == "retry"
    start = len(fake_yt.calls)
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert seen.releases["MPREb_ns"]["s"] == "retry" and searches(fake_yt, start) == []  # (searched every 2 h)
    fake_yt.pairs["mv_ns"] = "atv_ns"  # its own song version is indexed now
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_ns"]


def test_brand_channel_credited_on_a_release_does_not_make_another_units_song_its_own(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_best", "best of"), CAT]
    fake_yt.albums["MPREb_best"] = album("MPREb_best", "best of", UNIT_CREDIT + BRAND,
                                         tracks=[mv("Merry Merry", "mv_b", UNIT_CREDIT), trk("old_b")])
    fake_yt.song_extra.append(
        {"videoId": "other_mm", "videoType": ATV, "title": "Merry Merry", "album": {"id": "MPREb_x"}, "artists": OTHER_UNIT + BRAND})
    fake_yt.songs.update(other_mm=ago(days=900), old_b=ago(days=400), mv_b=ago(days=3))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_best"]  # (by its video, as for a song not found)


# --- ARF9-2: a recent video keeps holding the verdict in runs that skip its track ---------------------------------------
def test_recent_video_holds_the_verdict_also_in_runs_that_do_not_ask_it(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    player(fake_yt, dead={"atv_r"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r", "pre-listed"), CAT]
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "pre-listed", UNIT_CREDIT, tracks=[mv("Recent", "mv_r"), trk("re_r")])
    fake_yt.pairs["mv_r"] = "atv_r"
    fake_yt.songs.update(re_r=ago(days=300), mv_r=ago(days=20))
    for at in (timedelta(0), timedelta(days=1, hours=1), timedelta(days=7, hours=1), timedelta(days=7, hours=1, minutes=30),
               timedelta(days=7, hours=2)):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert seen.releases["MPREb_r"]["s"] == "retry", at


# --- ARF9-3 / E2E-B: a waiting video is searched every 2 hours and its upload time read once ---------------------------
def test_waiting_video_is_searched_every_two_hours_and_read_once(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_w", "waiting"), CAT]
    fake_yt.albums["MPREb_w"] = album("MPREb_w", "waiting", UNIT_CREDIT, tracks=[mv("Lead", "mv_w"), trk("old_w")])
    fake_yt.songs.update(old_w=ago(days=300), mv_w=ago(days=60))
    start = len(fake_yt.calls)
    minutes = [0, 30, 60, 90, 120, 150, 24 * 60 + 60, 24 * 60 + 90, 24 * 60 + 120, 24 * 60 + 190]
    for m in minutes:
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(minutes=m))
        assert seen.releases["MPREb_w"]["s"] == "retry"
    calls = fake_yt.calls[start:]
    lookups = [c for c in calls if c[0] == "search"]
    assert len(lookups) == 2 * 4  # (title with artist, then alone) at 0, 2 h, 1 d 1 h, 1 d 3 h 10 min
    assert sum(1 for c in calls if c == ("get_song", "mv_w")) == 1


# --- ARF9-4: a failed or empty songs search is no "not found": the video proves nothing --------------------------------
def test_video_proves_nothing_while_the_songs_search_fails(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.songs_empty = True
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_rl", "re-listed single"), CAT]
    fake_yt.albums["MPREb_rl"] = album("MPREb_rl", "re-listed single", UNIT_CREDIT, tracks=[mv("Lead", "mv_rl"), trk("old_rl")])
    fake_yt.songs.update(old_rl=ago(days=70), mv_rl=ago(days=5), atv_rl=ago(days=70))
    for at in (timedelta(0), timedelta(days=1, hours=1), timedelta(days=4, hours=1)):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_rl"]["s"] == "retry", at
    fake_yt.songs_empty = False
    fake_yt.pairs["mv_rl"] = "atv_rl"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=5))
    assert releases == [] and (seen.releases["MPREb_rl"]["s"], seen.releases["MPREb_rl"]["r"]) == ("stale", "date")


# --- ARF9-3: the wait of a release deferred by the run's budgets starts at once and is kept -------------------------
def test_wait_of_a_deferred_release_is_kept_across_runs(settings, client, fake_yt, monkeypatch):
    import imas_ytm.detector as detector

    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_df", "deferred"), CAT]
    fake_yt.albums["MPREb_df"] = album("MPREb_df", "deferred", UNIT_CREDIT, tracks=[mv("Lead", "mv_df"), trk("old_df")])
    fake_yt.songs.update(old_df=ago(days=300), mv_df=ago(days=60))
    monkeypatch.setattr(detector, "MV_PAIRS_PER_RUN", 0)  # (no songs search fits in any run)
    for days in (0, 3, 6):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=days))
        assert (seen.releases["MPREb_df"]["s"], seen.releases["MPREb_df"]["ud"]) == ("retry", iso(NOW))


# --- NB8-1: a songs-search outage longer than a week does not close a release with a music video ------------------
def test_release_with_a_video_waits_for_the_songs_search_to_come_back(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.songs_empty = True
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_so", "lead single"), CAT]
    fake_yt.albums["MPREb_so"] = album("MPREb_so", "lead single", UNIT_CREDIT, tracks=[mv("Lead", "mv_so"), trk("old_so")])
    fake_yt.songs.update(old_so=ago(days=300), mv_so=ago(days=1), atv_so=ago(days=1))
    for at in (timedelta(0), timedelta(days=4, hours=1), timedelta(days=7, hours=1), timedelta(days=10)):
        _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + at)
        assert releases == [] and seen.releases["MPREb_so"]["s"] == "retry", at
    fake_yt.songs_empty = False
    fake_yt.pairs["mv_so"] = "atv_so"
    # (a run that does not ask the video again, failing for days, keeps waiting too)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=10, hours=3))
    assert releases == [] and seen.releases["MPREb_so"]["s"] == "retry"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=10, hours=7))
    assert [r.browse_id for r in releases] == ["MPREb_so"]


# --- ARF9-5: one failing canary asked in two rounds counts once ----------------------------------------------------------
def test_one_failing_canary_asked_twice_is_not_a_block(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c_priv", "c_dead1", "c_dead2"]
    player(fake_yt, dead={"c_dead1", "c_dead2", "a0", "a1", "b0", "b1"})
    original = fake_yt.get_song
    fake_yt.get_song = lambda v: {"playabilityStatus": {"status": "LOGIN_REQUIRED"}} if v == "c_priv" else original(v)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_a", "removed a"), item("MPREb_b", "removed b"), CAT]
    fake_yt.albums["MPREb_a"] = album("MPREb_a", "removed a", UNIT_CREDIT, tracks=tracks_of("a", 2))
    fake_yt.albums["MPREb_b"] = album("MPREb_b", "removed b", UNIT_CREDIT, tracks=tracks_of("b", 2))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert not det.report.publish_blocked
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=13))
    assert releases == []


# --- ARF9-6: "video unavailable" answers are no failures in the ratio ---------------------------------------------------
def test_unavailable_answers_do_not_make_a_run_unhealthy(settings, client, fake_yt):
    assert not RunReport(publish_lookups=3, publish_errors=3, publish_gone=3).publish_unhealthy
    assert RunReport(publish_lookups=3, publish_errors=3).publish_unhealthy
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c_ok"]
    fake_yt.songs["c_ok"] = ago(days=30)
    player(fake_yt, dead={"p0", "p1", "p2"})  # (pre-listed: not playable yet)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_pre", "pre-listed album"), CAT]
    fake_yt.albums["MPREb_pre"] = album("MPREb_pre", "pre-listed album", UNIT_CREDIT, tracks=tracks_of("p", 3))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.publish_gone == 3 and not det.report.unhealthy


# --- E2E-B: tracks of a release still waiting do not rewrite the canaries --------------------------------------------
def test_reads_of_a_waiting_release_leave_a_full_canary_list_alone(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.song_canaries = ["c1", "c2", "c3", "c4", "c5"]
    fake_yt.songs.update(c1=ago(days=30), w0=ago(days=300))
    player(fake_yt, fail={"w1"})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_wt", "half readable"), CAT]
    fake_yt.albums["MPREb_wt"] = album("MPREb_wt", "half readable", UNIT_CREDIT, tracks=tracks_of("w", 2))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert seen.releases["MPREb_wt"]["s"] == "retry" and seen.song_canaries == ["c1", "c2", "c3", "c4", "c5"]


# --- E2E-D: two songs-search failures far apart are no outage ------------------------------------------------------------
def test_songs_search_failures_far_apart_are_no_outage(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.songs_empty = True
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_fa", "far apart"), CAT]
    fake_yt.albums["MPREb_fa"] = album("MPREb_fa", "far apart", UNIT_CREDIT, tracks=[mv("Lead", "mv_fa"), trk("old_fa")])
    fake_yt.songs.update(old_fa=ago(days=300), mv_fa=ago(days=60))
    for hours in (0, 7):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert (det.report.pair_lookups, det.report.pair_probe_lookups) == (2, 1)  # (the search canary fails too)
        assert not det.report.pair_outage and not det.report.unhealthy


# --- NB8-4: an album at the top of its tab is not announced during a block ------------------------------------------
def test_album_is_not_announced_without_upload_times_during_a_block(settings, client, fake_yt):
    seen, schedule, srcs = _blocked(settings, client, fake_yt)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_coll", "re-added collection"), CAT]
    fake_yt.albums["MPREb_coll"] = album("MPREb_coll", "re-added collection", UNIT_CREDIT, tracks=tracks_of("k", 10))
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=13))
    assert releases == [] and seen.releases["MPREb_coll"]["s"] == "retry"


# --- SMS9-1 / SMS9-2 / SMS9-3: re-listings recognized on emptied tabs, long tabs, and legacy cut titles -----------------
def test_relink_twin_whose_tab_answers_empty_is_taken_for_gone_after_the_wait(settings, client, fake_yt):
    from test_round7 import credit

    idol = IDOLS[0]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, idol], {})
    srcs = tab_sources(settings, [UNIT], "singles")
    seen.mark("MPREb_only", title="Only Song", status="notified", via=f"{idol.id}:singles", when=NOW - timedelta(days=20))
    fake_yt.tabs[(idol.id, "singles")] = []  # (her only single left her tab; the copy is not indexed there yet)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_copy", "Only Song"), CAT]
    fake_yt.albums["MPREb_copy"] = album("MPREb_copy", "Only Song", UNIT_CREDIT + credit(idol))
    fake_yt.songs["v_MPREb_copy"] = ago(hours=1)  # (a new upload)
    for hours in (0, 2):  # (her tab is read once in each run to check: it answers without any release)
        run(settings, client, seen, schedule, [UNIT, idol], sources=srcs, now=NOW + timedelta(hours=hours))
    entry = seen.releases["MPREb_copy"]
    assert (entry["s"], entry["rl"], entry["rv"]) == ("retry", "MPREb_only", 2)
    _, releases = run(settings, client, seen, schedule, [UNIT, idol], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert releases == [] and (seen.releases["MPREb_copy"]["s"], seen.releases["MPREb_copy"]["r"]) == ("stale", "relink")


def test_relink_twin_missing_from_a_long_tab_sorted_newest_first_has_left_it(settings, client, fake_yt):
    seen, schedule, srcs = with_albums_tab(settings, client, fake_yt)
    seen.mark("MPREb_big", title="Big Tab Song", status="notified", via=AKEY, when=NOW - timedelta(days=20), extra={"y": 2026})
    long_tab = [item(f"MPREb_l{i}", f"album {i}", year=2026 - i // 15, kind="アルバム") for i in range(100)]
    fake_yt.tabs[(UNIT.id, "albums")] = long_tab  # (100 releases: only part of the catalog, back to 2020)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_bigcopy", "Big Tab Song"), CAT]
    fake_yt.albums["MPREb_bigcopy"] = album("MPREb_bigcopy", "Big Tab Song", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_bigcopy"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_bigcopy"]["r"] == "relink"


def test_legacy_title_cut_at_80_characters_gets_its_fingerprint_from_the_listing(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    full = "THE IDOLM@STER SHINY COLORS " + "x" * 70
    seen.releases["MPREb_legacy"] = {"t": full[:80], "s": "notified", "d": "2026-11-01", "v": KEY}
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_legacy", full), CAT]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)
    entry = seen.releases["MPREb_legacy"]
    assert (entry["h"], entry["y"]) == (title_hash(full), 2026)
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cut_copy", full), CAT]
    fake_yt.albums["MPREb_cut_copy"] = album("MPREb_cut_copy", full, UNIT_CREDIT)
    fake_yt.songs["v_MPREb_cut_copy"] = ago(hours=1)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert releases == [] and seen.releases["MPREb_cut_copy"]["r"] == "relink"


# --- SMS8-3: a cache lost before every run neither starves solo channels nor keeps the seed open ----------------------
def test_sources_whose_last_poll_was_lost_keep_their_pace(settings):
    srcs = [s for s in build_sources([UNIT, *IDOLS], settings) if s.kind == "artist"]
    known = {s.key for s in srcs}
    first = select_due(srcs, ScheduleState(), settings, NOW, max_calls=None, known=known)
    assert 0 < len(first) < len(srcs)  # (not all at once)
    polled: Counter = Counter()
    for i in range(48):  # a day of runs, the cache lost before each
        now = NOW + timedelta(minutes=30 * i)
        polled.update(s.key for s in select_due(srcs, ScheduleState(), settings, now, max_calls=None, known=known))
    assert set(polled) == known  # (every interval here is at most a day)
    assert polled[f"{UNIT.id}:singles"] == 48 and all(polled[f"{a.id}:albums"] <= 2 for a in IDOLS)
    new = select_due(srcs, ScheduleState(), settings, NOW, max_calls=None, known=known - {srcs[-1].key})
    assert srcs[-1] in new  # (never polled: as soon as possible)


def test_seed_finishes_when_the_cache_is_lost_before_every_run(cli_env, clock):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    for a in IDOLS[:10]:
        for tab in ("singles", "albums"):
            fake.tabs[(a.id, tab)] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    cli.main(args + ["run"])
    assert load(state)["seeding"] is True and load(state)["seed_failed"]
    for hours in range(4, 10):
        (state / "schedule.json").unlink(missing_ok=True)
        clock["now"] = NOW + timedelta(hours=hours)
        cli.main(args + ["run"])
        if not load(state)["seeding"]:
            break
    seen = load(state)
    assert seen["seeding"] is False and "seed_failed" not in seen
    assert f"{IDOLS[0].id}:singles" in seen["silent_first"]


# --- DC9-1: a channel that refuses everything costs few requests per run --------------------------------------------------
class CountingHook:
    def __init__(self, refuse=lambda content, embeds: True, body=None):
        self.refuse, self.body = refuse, body or {"code": 200000, "message": "blocked by AutoMod"}
        self.posts = []
        self.sent = []

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        self.posts.append({"content": content, "embeds": embeds, "allow_mentions": allow_mentions})
        if self.refuse(content or "", embeds or []):
            raise PayloadError("Discord 400", status=400, body=self.body)
        self.sent.append(self.posts[-1])


def test_channel_refusing_everything_costs_about_ten_requests(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(n) for n in range(30)], NOW)
    hook = CountingHook()
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>")
    assert res.error and res.dropped == [] and len(seen.pending) == 30
    assert len(hook.posts) <= 10
    # The two refused in every form go behind the others, so they cannot hold them back.
    assert [e["release"]["browse_id"] for e in seen.pending][-2:] == ["MPREb_0", "MPREb_1"]
    assert all(("rx" in e) == (e["release"]["browse_id"] in ("MPREb_0", "MPREb_1")) for e in seen.pending)


def test_release_refused_in_every_form_is_dropped_without_posting_it_again(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1), rel(2)], NOW)
    hook = CountingHook(lambda content, embeds: "MPREb_1" in content + str(embeds))
    res = deliver(out, seen, settings, hook, NOW)
    assert res.sent == ["MPREb_2"] and res.dropped == ["MPREb_1"]
    assert len(hook.posts) == 1 + 4 + 1  # (the message, the four forms of the refused one, the other one)


def test_refusal_of_the_embeds_alone_keeps_the_mention(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    hook = CountingHook(lambda content, embeds: bool(embeds), body={"code": 50035, "errors": {"embeds": {"0": {}}}})
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>")
    assert res.sent == ["MPREb_1"] and len(hook.posts) == 3 and hook.sent[0]["allow_mentions"]
    assert not res.mention_refused


def test_unexplained_refusal_of_a_mention_is_tried_again_with_it(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    fails = {"left": 1}

    def flaky(content, embeds):
        fails["left"] -= 1
        return fails["left"] >= 0

    hook = CountingHook(flaky, body=None)
    hook.body = None
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>")
    assert res.sent == ["MPREb_1"] and hook.sent[0]["allow_mentions"] and not res.mention_refused


# --- DC9-2 / DC9-3 / DC9-4: start message, a lone refused release, the drop notice ------------------------------------
def test_start_message_refused_for_what_it_says_does_not_hold_releases_back():
    assert cli._post_start(AutoModHook(["IM@S"]), "📡 IM@S 新譜ウォッチを開始しました") == (None, True, None)
    error, delivered, notice = cli._post_start(AutoModHook(["📡"]), "📡 IM@S 新譜ウォッチを開始しました")
    assert error is None and not delivered and "省略しました" in notice

    class Down:
        def send(self, **kw):
            raise WebhookError("Discord 503", status=503)

    error, delivered, notice = cli._post_start(Down(), "📡 start")
    assert error and not delivered and notice is None


def test_lone_release_refused_for_a_day_is_given_up_once_the_channel_takes_a_message(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1, audio_playlist_id="OLAK5uy_one")], NOW)
    hook = CountingHook(lambda content, embeds: "OLAK5uy_one" in content + str(embeds) or "Release 1" in content + str(embeds))
    res = deliver(out, seen, settings, hook, NOW)
    assert res.error and seen.pending[0]["rx"] == iso(NOW)
    later = NOW + timedelta(hours=25)
    out, _ = collect_outbox(seen, [], later)
    res = deliver(out, seen, settings, hook, later)
    assert res.error is None and res.dropped == ["MPREb_1"] and seen.pending == []
    assert hook.sent[-1]["content"].startswith("🎵 新譜の通知を 1 件")
    assert "MPREb_1" in res.notices[0] and "OLAK5uy_one" not in res.notices[0]  # (not the link Discord refused)
    # A start message Discord took in the same run shows already that the channel takes messages.
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(2)], NOW)
    hook = CountingHook(lambda content, embeds: "MPREb_2" in content + str(embeds) or "Release 2" in content + str(embeds))
    res = deliver(out, seen, settings, hook, NOW, delivered=True)
    assert res.dropped == ["MPREb_2"] and "MPREb_2" not in res.notices[0]  # (its link holds the browseId)


# --- DC9-5: a notice refused once without a reason is tried again before it is dropped -------------------------------
def test_notice_refused_once_without_a_reason_is_sent_again(settings, monkeypatch):
    sent = []
    fails = {"left": 1}

    class Flaky:
        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if fails["left"] > 0:
                fails["left"] -= 1
                raise PayloadError("Discord 400: <html>", status=400, body=None)
            sent.append(content)

    monkeypatch.setattr(cli, "DiscordWebhook", Flaky)
    seen = SeenState()
    alert = cli.AlertChannel(url=ALERT)
    cli._send_notices(settings, alert, seen, ["the only record of a lost release"])
    assert seen.notices == [] and any("the only record" in m for m in sent)


def test_no_probe_message_after_the_alert_channel_failed(settings, monkeypatch):
    posts = []

    class Down:
        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            posts.append(content)
            if len(posts) <= 2:  # (the message of both, then the first notice alone)
                raise PayloadError("Discord 400", status=400, body={"code": 200000})
            raise WebhookError("Discord 503", status=503)

    monkeypatch.setattr(cli, "DiscordWebhook", Down)
    seen = SeenState()
    alert = cli.AlertChannel(url=ALERT)
    cli._send_notices(settings, alert, seen, ["poison", "next"])
    assert alert.failed and len(posts) == 3 and seen.notices == ["poison", "next"]


# --- DC9-6: a mention Discord refuses is reported (at most weekly) ---------------------------------------------------
def test_refused_mention_is_reported(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    res = deliver(out, seen, settings, AutoModHook(["<@&1>"]), NOW, mention="<@&1>")
    assert res.sent == ["MPREb_1"] and res.mention_refused


# --- DC9-3 / DC9-6 at the command line: the start message counts as delivered; a refused mention is told weekly ---------
def _after_seed(cli_env, clock):
    from test_round4 import finish_seed

    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    return fake, args, state


def _new_release(fake, bid, title, at):
    fake.tabs[(UNIT.id, "singles")] = [item(bid, title), item(f"MPREb_{UNIT.id}", "old", year=2020)]
    fake.albums[bid] = album(bid, title, UNIT_CREDIT)
    fake.songs[f"v_{bid}"] = (at - timedelta(hours=1)).isoformat()


def test_release_refused_in_every_form_after_the_start_message_is_dropped_at_once(cli_env, clock, monkeypatch):
    import json

    fake, args, state = _after_seed(cli_env, clock)
    data = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    data["start_pending"] = True
    (state / "seen.json").write_text(json.dumps(data), encoding="utf-8")

    class Refusing(RecordingWebhook):
        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if "MPREb_poison" in (content or "") + json.dumps(embeds or []):
                raise PayloadError("Discord 400", status=400, body={"code": 200000, "message": "blocked"})
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    monkeypatch.setattr(cli, "DiscordWebhook", Refusing)
    clock["now"] = NOW + timedelta(days=1)
    _new_release(fake, "MPREb_poison", "Poison", clock["now"])
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_OK
    seen = load(state)
    assert seen["releases"]["MPREb_poison"]["s"] == "undeliverable" and seen["pending"] == []
    assert seen.get("start_pending") in (None, False)


def test_refused_mention_is_told_at_most_weekly(cli_env, clock, monkeypatch):
    import json

    fake, args, state = _after_seed(cli_env, clock)
    monkeypatch.setenv("DISCORD_MENTION", "<@&1>")

    class AutoMod(RecordingWebhook):
        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if "<@&1>" in (content or ""):
                raise PayloadError("Discord 400", status=400, body={"code": 200000, "message": "blocked"})
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    monkeypatch.setattr(cli, "DiscordWebhook", AutoMod)
    told = []
    for day in (1, 2, 9):
        clock["now"] = NOW + timedelta(days=day)
        _new_release(fake, f"MPREb_d{day}", f"day {day}", clock["now"])
        assert cli.main(args + ["run", "--all"]) == cli.EXIT_OK
        assert load(state)["releases"][f"MPREb_d{day}"]["s"] == "notified"
        told.append(json.loads((state / "schedule.json").read_text(encoding="utf-8"))["mention_notice"])
    assert told == [iso(NOW + timedelta(days=1))] * 2 + [iso(NOW + timedelta(days=9))]


# --- SMS8-3 at the command line: a lost cache does not make a run poll every channel ----------------------------------
def test_run_after_a_lost_cache_polls_only_the_channels_due(cli_env, clock):
    fake, args, state = _after_seed(cli_env, clock)
    (state / "schedule.json").unlink()
    clock["now"] = NOW + timedelta(hours=1)
    start = len(fake.calls)
    assert cli.main(args + ["run"]) == cli.EXIT_OK
    polled = {(c[1], c[2]) for c in fake.calls[start:] if c[0] == "get_artist_albums"}
    tabs = [k for k in load(state)["baselined"] if not k.startswith("search:")]
    assert len(tabs) == 26 and 0 < len(polled) < len(tabs) // 2


# --- DC10-1: a refused mention together with a refused release does not stall the rest ------------------------------
def test_refused_mention_and_a_refused_release_in_one_batch_do_not_stall_the_others(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1, title="Poison"), rel(2), rel(3)], NOW)
    res = deliver(out, seen, settings, AutoModHook(["<@&1>", "Poison"]), NOW, mention="<@&1>")
    assert res.error is None and set(res.sent) == {"MPREb_1", "MPREb_2", "MPREb_3"}  # (the poisoned one as a bare link)
