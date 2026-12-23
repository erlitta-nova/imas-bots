"""Regression tests for the findings of the third review round."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import requests
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, FakeYT, album, artist, item
from test_detector import UNIT, _baselined, artist_sources, run, seed_all
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, cli_env, seed_with_missing_albums, tab_sources  # noqa: F401
from test_notify_embeds import rel

import imas_ytm.cli as cli
from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.notify import collect_outbox
from imas_ytm.scheduler import build_sources
from imas_ytm.state import ScheduleState, SeenState, iso
from imas_ytm.webhook import DiscordWebhook, WebhookError
from imas_ytm.ytm_client import YTMClient

ATV = "MUSIC_VIDEO_TYPE_ATV"


def tracks_of(prefix: str, n: int) -> list[dict]:
    return [{"title": f"t{i}", "videoId": f"{prefix}{i}", "videoType": ATV} for i in range(n)]


@pytest.fixture
def clock(monkeypatch):
    t = {"now": NOW}
    monkeypatch.setattr(cli, "utcnow", lambda: t["now"])
    return t


def load(state) -> dict:
    return json.loads((state / "seen.json").read_text(encoding="utf-8"))


def give_everyone_a_catalog(fake):
    for a in [UNIT, *IDOLS]:
        fake.tabs[(a.id, "singles")] = [item(f"MPREb_{a.id}", "old", year=2020)]
        fake.tabs[(a.id, "albums")] = [item(f"MPREb_a{a.id}", "old", year=2020, kind="アルバム")]


def finish_seed(args, state, runs=5):
    for _ in range(runs):
        cli.main(args + ["run"])
        if not load(state)["seeding"]:
            return
    raise AssertionError("the seed did not finish")


# --- N1 / RL-6 / RH3-1: an empty answer during the seed records nothing -------------------------
def test_seed_does_not_baseline_an_empty_answer(settings, client, fake_yt):
    soft = IDOLS[0]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_u", "old", year=2020)]
    fake_yt.tabs[(soft.id, "singles")] = []  # soft block
    seen, schedule = SeenState(), ScheduleState()
    srcs = tab_sources(settings, [UNIT, soft], "singles")
    run(settings, client, seen, schedule, [UNIT, soft], sources=srcs, seed=True)
    assert f"{UNIT.id}:singles" in seen.baselined and f"{soft.id}:singles" not in seen.baselined


def test_soft_blocked_source_announces_only_what_went_live_after_the_seed(cli_env, clock):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    soft = IDOLS[2]
    fake.tabs[(soft.id, "singles")] = []  # answers empty all through the seed
    finish_seed(args, state)
    seen = load(state)
    assert f"{soft.id}:singles" in seen["silent_first"] and f"{soft.id}:singles" not in seen["baselined"]
    assert seen["seed_at"] == iso(NOW)

    clock["now"] = NOW + timedelta(days=1)
    credit = [{"name": soft.name, "id": soft.id}]
    fake.tabs[(soft.id, "singles")] = [item("MPREb_pre", "pre-dates the bot"), item("MPREb_post", "went live after")]
    fake.albums["MPREb_pre"] = album("MPREb_pre", "pre-dates the bot", credit)
    fake.albums["MPREb_post"] = album("MPREb_post", "went live after", credit)
    fake.songs["v_MPREb_pre"] = (NOW - timedelta(days=20)).isoformat()
    fake.songs["v_MPREb_post"] = (NOW + timedelta(hours=12)).isoformat()
    RecordingWebhook.instances = []
    assert cli.main(args + ["run", "--all"]) == 0
    seen = load(state)
    titles = [e["title"] for h in RecordingWebhook.instances for m in h.sent for e in (m["embeds"] or [])]
    assert titles == ["went live after"]
    assert seen["releases"]["MPREb_pre"]["s"] == "baseline" and f"{soft.id}:singles" not in seen["silent_first"]


# --- RH-8: a source failing during the seed is retried in seed mode -------------------------------
def test_seed_retries_a_failing_source_before_giving_it_a_first_poll(cli_env, clock):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    flaky = IDOLS[4]
    fake.tabs[(flaky.id, "singles")] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    cli.main(args + ["run"])
    assert load(state)["seeding"] is True
    fake.tabs[(flaky.id, "singles")] = [item("MPREb_flaky_old", "this year, before the bot")]
    clock["now"] = NOW + timedelta(minutes=30)
    cli.main(args + ["run"])
    seen = load(state)
    assert seen["seeding"] is False and f"{flaky.id}:singles" in seen["baselined"]
    assert f"{flaky.id}:singles" not in seen["silent_first"]
    assert seen["releases"]["MPREb_flaky_old"]["s"] == "baseline"  # recorded by the seed, not judged


# --- N5: tabs failing for days are still asked, so a lasting breakage stays visible --------------
def test_lasting_tab_breakage_stays_visible_after_every_canary_has_failed(settings, client, fake_yt):
    groups = [artist(700 + i, f"unit{i}", kind="unit") for i in range(4)]
    for a in groups:
        fake_yt.tabs[(a.id, "albums")] = [item(f"MPREb_al{a.id}", "album", year=2020, kind="アルバム")]
    seen, schedule, _ = _baselined(settings, client, fake_yt, groups, {})
    albums = tab_sources(settings, groups, "albums")
    for a in groups:
        fake_yt.tabs[(a.id, "albums")] = KeyError("contents")  # the albums parser broke
    newcomer = artist(799, "new idol", kind="idol")
    fake_yt.tabs[(newcomer.id, "albums")] = KeyError("contents")
    for day, src in enumerate(albums):  # each run polls one albums tab, so they all fail in turn
        det, _ = run(settings, client, seen, schedule, [*groups, newcomer], sources=[src],
                     now=NOW + timedelta(days=day))
        assert det.report.breakage_suspected, day
    # Every albums tab has failed now; a new tab's miss must still not be taken as "missing".
    det, _ = run(settings, client, seen, schedule, [*groups, newcomer],
                 sources=tab_sources(settings, [newcomer], "albums"), now=NOW + timedelta(days=5))
    assert det.report.canary_probes and det.report.breakage_suspected
    assert f"{newcomer.id}:albums" not in seen.missing_tabs


# --- N2: a canary timing out at the deadline defers the misses ----------------------------------
def test_canary_network_error_at_the_deadline_defers_instead_of_alerting(settings, fake_yt):
    t = {"now": 0.0}

    class Slow(FakeYT):
        def get_artist_albums(self, browse_id, params, limit=100, order=None):
            t["now"] += 100
            return super().get_artist_albums(browse_id, params, limit, order)

    yt = Slow()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None, clock=lambda: t["now"])
    seen, schedule, _ = _baselined(settings, client, yt, [UNIT, *IDOLS[:3]], {})
    for a in [UNIT, *IDOLS[:3]]:
        yt.tabs[(a.id, "singles")] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    newcomer = artist(98, "new idol", kind="idol")  # its singles tab does not exist (KeyError)
    t["now"] = 0.0
    watch = merge_watchlist([UNIT, *IDOLS[:3], newcomer], seen)
    det = Detector(settings, watch, client, seen, schedule, NOW, deadline=150, clock=lambda: t["now"])
    det.poll(tab_sources(settings, [newcomer], "singles"))
    assert det.report.canary_probes == 1 and not det.report.breakage_suspected
    assert det.report.deferred_misses == 1 and not det.report.unhealthy


# --- R4: an old seen.json without missing_tabs and a lost schedule cache ---------------------------
def test_legacy_state_with_a_lost_cache_does_not_turn_gaps_into_failures(settings, client, fake_yt):
    seen, _, _ = seed_with_missing_albums(settings, client, fake_yt)
    gaps = set(seen.missing_tabs)
    assert len(gaps) == len(IDOLS)
    legacy = SeenState(releases=seen.releases, baselined=seen.baselined, missing_tabs_known=False)
    det, _ = run(settings, client, legacy, ScheduleState(), [UNIT, *IDOLS],
                 sources=artist_sources(settings, [UNIT, *IDOLS]))
    assert det.report.failures == 0 and not det.report.breaker_untried and legacy.missing_tabs == gaps


# --- NEW-1: a silent-first source counts as a first-poll lister --------------------------------------
def test_silent_first_source_does_not_vouch_for_an_undated_release_it_listed(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=1))
    late, newcomer = IDOLS[5], artist(97, "new idol", kind="idol")
    seen.silent_first = {f"{late.id}:singles"}
    for a in (late, newcomer):
        fake_yt.tabs[(a.id, "singles")] = [item("MPREb_undated", "this year, no upload time")]
    fake_yt.albums["MPREb_undated"] = album("MPREb_undated", "this year, no upload time",
                                            [{"name": newcomer.name, "id": newcomer.id}], tracks=[])
    watch = [UNIT, late, newcomer]
    run(settings, client, seen, schedule, watch, sources=tab_sources(settings, [newcomer], "singles"))
    assert seen.releases["MPREb_undated"]["r"] == "late-nodate"
    run(settings, client, seen, schedule, watch, sources=tab_sources(settings, [late], "singles"),
        now=NOW + timedelta(hours=1))
    assert f"{late.id}:singles" in seen.releases["MPREb_undated"]["ol"]
    _, releases = run(settings, client, seen, schedule, watch, sources=tab_sources(settings, [late], "singles"),
                      now=NOW + timedelta(hours=2))
    assert releases == []


# --- RL-3 / RH-2: every Art Track is checked before a final "too old" ---------------------------------
@pytest.mark.parametrize("n,new_at", [(14, 8), (20, 9), (20, 18)])
def test_a_new_song_anywhere_on_a_long_album_is_found(settings, client, fake_yt, n, new_at):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    for i in range(n):
        fake_yt.songs[f"v{i}"] = (NOW - (timedelta(hours=3) if i == new_at else timedelta(days=200))).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_best", "best of")]
    fake_yt.albums["MPREb_best"] = album("MPREb_best", "best of", UNIT_CREDIT, tracks=tracks_of("v", n))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_best"]


# --- NEW-5: an unread upload time leaves the verdict open ------------------------------------------------
def test_unreadable_upload_time_is_retried_not_judged_stale(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    broken = {"v1"}
    original = fake_yt.get_song

    def get_song(video_id):
        if video_id in broken:
            raise YTMusicServerError("Server returned HTTP 503: Service Unavailable.")
        return original(video_id)

    fake_yt.get_song = get_song
    fake_yt.songs.update({"v0": (NOW - timedelta(days=200)).isoformat(), "v2": (NOW - timedelta(days=200)).isoformat(),
                          "v1": (NOW - timedelta(hours=2)).isoformat()})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cd", "CD")]
    fake_yt.albums["MPREb_cd"] = album("MPREb_cd", "CD", UNIT_CREDIT, tracks=tracks_of("v", 3))
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and seen.releases["MPREb_cd"]["s"] == "retry"
    broken.clear()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_cd"]


# --- NEW-3: a 4xx block that starts mid-run rejects nothing --------------------------------------------
def test_refusals_after_the_last_load_are_not_held_against_the_albums(settings, fake_yt):
    class BlockMidRun(FakeYT):
        allowed = 2

        def get_album(self, browse_id):
            BlockMidRun.allowed -= 1
            if BlockMidRun.allowed < 0:
                raise YTMusicServerError("Server returned HTTP 403: Forbidden.")
            return super().get_album(browse_id)

    yt = BlockMidRun()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, srcs = _baselined(settings, client, yt, [UNIT], {})
    for run_no in range(3):
        BlockMidRun.allowed = 2
        listed = [item(f"MPREb_r{run_no}_{i}", f"r{i}") for i in range(2)] + [item(f"MPREb_t{i}", f"t{i}") for i in range(3)]
        for it in listed:
            yt.albums[it["browseId"]] = album(it["browseId"], it["title"], UNIT_CREDIT)
        yt.tabs[(UNIT.id, "singles")] = listed
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=run_no))
        assert det.report.unhealthy  # the refusals count: nothing shows they are about the albums
    assert all(seen.releases[f"MPREb_t{i}"]["s"] == "retry" and not seen.releases[f"MPREb_t{i}"].get("x")
               for i in range(3))


# --- NEW-4: a search hit does not judge a release waiting for its channel ------------------------------
def test_search_hit_leaves_a_channel_retry_alone(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.mark("MPREb_r", title="plain title", status="retry", via=f"{UNIT.id}:singles", when=NOW, extra={"f": 1})
    schedule.albums["MPREb_r"] = {"ff": iso(NOW)}
    query = settings.search_queries[0]
    fake_yt.searches[query] = [item("MPREb_r", "plain title", artists=[{"name": UNIT.name, "id": UNIT.id}])]
    search = [s for s in build_sources([UNIT], settings) if s.key == f"search:{query}"]
    run(settings, client, seen, schedule, [UNIT], sources=search)
    entry = seen.releases["MPREb_r"]
    assert entry["s"] == "retry" and entry["v"] == f"{UNIT.id}:singles" and entry["f"] == 1
    assert "MPREb_r" in schedule.albums


# --- NEW-6: a retry entry does not flip between its listers ----------------------------------------------
def test_retry_keeps_its_channel_when_another_lists_it(settings, client, fake_yt):
    a, b = IDOLS[0], IDOLS[1]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, a, b], {})
    duet = item("MPREb_duet", "duet")  # its album page fails to load
    for x in (a, b):
        fake_yt.tabs[(x.id, "singles")] = [duet]
    run(settings, client, seen, schedule, [UNIT, a, b], sources=tab_sources(settings, [a], "singles"))
    first = dict(seen.releases["MPREb_duet"])
    run(settings, client, seen, schedule, [UNIT, a, b], sources=tab_sources(settings, [b], "singles"),
        now=NOW + timedelta(hours=1))
    assert seen.releases["MPREb_duet"]["v"] == first["v"] == f"{a.id}:singles"


# --- RH3-2: one album without upload times is not a health problem ----------------------------------------
def test_one_album_without_upload_times_is_not_unhealthy(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_six", "six tracks")]
    fake_yt.albums["MPREb_six"] = album("MPREb_six", "six tracks", UNIT_CREDIT, tracks=tracks_of("u", 6))
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_six"]
    assert det.report.publish_lookups == 6 and not det.report.publish_unhealthy


# --- DH-new-1: webhook tokens never reach logs or alerts ----------------------------------------------------
def test_network_error_does_not_leak_the_webhook_token():
    class Down:
        def post(self, url, **kw):
            raise requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}?wait=true")

    hook = DiscordWebhook("https://discord.com/api/webhooks/123/SeCrEtToKeN", session=Down(), max_retries=0)
    with pytest.raises(WebhookError) as info:
        hook.send(content="x")
    assert "SeCrEtToKeN" not in str(info.value)
    assert "SeCrEtToKeN" not in str(WebhookError("Discord 404 at https://discord.com/api/v10/webhooks/123/SeCrEtToKeN"))


# --- DH-new-2: a release that could not be sent for 14 days is reported -----------------------------------
def test_expired_pending_release_is_reported_and_closed():
    seen = SeenState()
    r = rel(1)
    seen.mark(r.browse_id, title=r.title, status="pending", via=r.source, when=NOW)
    seen.pending = [{"release": r.to_json(), "queued_at": iso(NOW - timedelta(days=15))}]
    notices: list[str] = []
    out, dropped = collect_outbox(seen, [], NOW, notices)
    assert out == [] and dropped == [r.browse_id] and len(notices) == 1
    assert seen.releases[r.browse_id]["s"] == "undeliverable"


# --- DH-new-3: notices are split, never cut, and kept when they cannot be sent -----------------------------
def test_notices_are_split_and_kept_until_sent(settings, monkeypatch):
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/2/alert")
    sent: list[str] = []
    fail = {"on": True}

    class Alert:
        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if fail["on"]:
                raise WebhookError("Discord 503")
            sent.append(content)

    monkeypatch.setattr(cli, "DiscordWebhook", Alert)
    schedule = ScheduleState()
    notices = [f"notice {i} " + "x" * 290 for i in range(12)]
    alert = cli._alert_channel()
    cli._send_notices(settings, alert, schedule, notices)
    assert schedule.notices == notices  # nothing lost
    fail["on"] = False
    cli._send_notices(settings, alert, schedule, [])
    assert schedule.notices == [] and len(sent) >= 2 and all(len(m) <= 2000 for m in sent)
    assert all(any(f"notice {i} " in m for m in sent) for i in range(12))


# --- DH-new-4: the alert URL is cleaned and checked ----------------------------------------------------------
def test_alert_url_with_a_trailing_newline_is_used(cli_env, monkeypatch):
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/2/alert\n")
    assert cli._alert_channel().url == "https://discord.com/api/webhooks/2/alert"


def test_invalid_alert_url_fails_the_run_visibly(cli_env, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://example.com/not-a-webhook")
    finish_seed(args, state)
    assert cli.main(args + ["run"]) == cli.EXIT_CONFIG
