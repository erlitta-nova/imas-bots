"""Regression tests for the findings of the fourth review round."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, FakeYT, album, artist, item
from test_detector import UNIT, _baselined, run
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, cli_env, seed_with_missing_albums, tab_sources  # noqa: F401
from test_round4 import clock, finish_seed, give_everyone_a_catalog, load, tracks_of  # noqa: F401

import imas_ytm.cli as cli
from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.scheduler import interval_minutes
from imas_ytm.state import ScheduleState, SeenState, iso
from imas_ytm.webhook import PayloadError, WebhookError
from imas_ytm.ytm_client import YTMClient

ALERT = "https://discord.com/api/webhooks/2/alert"


def credit(a):
    return [{"name": a.name, "id": a.id}]


# --- NB1: a tab wrongly taken as missing does not announce its catalog when it reappears ----------
def test_reappearing_missing_tab_announces_only_what_went_live_after_it_was_missing(settings, client, fake_yt):
    seen, schedule, _ = seed_with_missing_albums(settings, client, fake_yt)
    idol = IDOLS[0]
    assert f"{idol.id}:albums" in seen.missing_tabs
    fake_yt.tabs[(idol.id, "albums")] = [item("MPREb_was_there", "listed all along", kind="アルバム"),
                                         item("MPREb_new_alb", "new album", kind="アルバム")]
    for bid, title in (("MPREb_was_there", "listed all along"), ("MPREb_new_alb", "new album")):
        fake_yt.albums[bid] = album(bid, title, credit(idol), kind="アルバム")
    fake_yt.songs["v_MPREb_was_there"] = (NOW - timedelta(days=10)).isoformat()  # recent, but before the miss
    fake_yt.songs["v_MPREb_new_alb"] = (NOW + timedelta(days=1)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT, *IDOLS],
                      sources=tab_sources(settings, [idol], "albums"), now=NOW + timedelta(days=2))
    assert [r.browse_id for r in releases] == ["MPREb_new_alb"]
    assert seen.releases["MPREb_was_there"]["s"] == "baseline"


# --- E2E4-5: a new channel's first poll is cut off at the seed start --------------------------------
def test_first_poll_of_a_new_channel_ignores_releases_from_before_the_seed(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    seen.seed_at = iso(NOW - timedelta(days=3))
    newcomer = artist(96, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_before", "before the bot"), item("MPREb_after", "after")]
    for bid in ("MPREb_before", "MPREb_after"):
        fake_yt.albums[bid] = album(bid, bid, credit(newcomer))
    fake_yt.songs["v_MPREb_before"] = (NOW - timedelta(days=5)).isoformat()
    fake_yt.songs["v_MPREb_after"] = (NOW - timedelta(days=1)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer],
                      sources=tab_sources(settings, [newcomer], "singles"))
    assert [r.browse_id for r in releases] == ["MPREb_after"]
    assert seen.releases["MPREb_before"]["s"] == "baseline"


# --- RH-8: a music video's upload time can prove a first-poll release fresh --------------------------
def test_music_video_upload_time_proves_a_release_fresh_but_never_old(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(95, "new idol (CV.someone)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_mv", "mv only"), item("MPREb_mv_old", "old mv")]
    for bid, vid in (("MPREb_mv", "omv1"), ("MPREb_mv_old", "omv2")):
        fake_yt.albums[bid] = album(bid, bid, credit(newcomer),
                                    tracks=[{"title": "mv", "videoId": vid, "videoType": "MUSIC_VIDEO_TYPE_OMV"}])
    fake_yt.songs["omv1"] = (NOW - timedelta(days=1)).isoformat()
    fake_yt.songs["omv2"] = (NOW - timedelta(days=300)).isoformat()
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == []  # (the songs search may not have caught up yet: their song versions are awaited)
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=1, hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_mv"]
    assert seen.releases["MPREb_mv_old"]["s"] == "retry"
    # Without an Art Track the music video is the release itself: its upload time tells once its song
    # version was awaited long enough (on this first poll of the channel, an old one is part of its catalog).
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(days=4, hours=1))
    assert seen.releases["MPREb_mv_old"]["s"] == "baseline" and "r" not in seen.releases["MPREb_mv_old"]


# --- ARF4-2: a known album that is gone is not taken for an outage -----------------------------------
def test_dead_album_canary_is_skipped_and_remembered(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    catalog = f"MPREb_cat_{UNIT.id}"
    fake_yt.albums[catalog] = album(catalog, "catalog", UNIT_CREDIT, year=2019)
    seen.mark("MPREb_removed", title="taken down", status="notified", via=f"{UNIT.id}:singles",
              when=NOW - timedelta(days=1))  # the best-ranked canary, but its page is gone
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_broken", "broken page")]
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert (det.report.album_canary_probes, det.report.album_canary_ok) == (2, 1)
    assert schedule.album_canaries["dead"] == ["MPREb_removed"]
    assert seen.releases["MPREb_broken"]["f"] == 1 and not det.report.unhealthy
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert (det.report.album_canary_probes, det.report.album_canary_ok) == (1, 1)


# --- ARF4-3 / E2E4-2: a deadline cut is no strike, and the next attempt resumes ------------------------
def test_freshness_cut_by_the_deadline_resumes_without_a_strike(settings, fake_yt):
    t = {"now": 0.0}

    class Slow(FakeYT):
        def get_song(self, video_id):
            t["now"] += 100
            return super().get_song(video_id)

    yt = Slow()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, srcs = _baselined(settings, client, yt, [UNIT], {})
    for i in range(6):
        yt.songs[f"s{i}"] = (NOW - (timedelta(hours=2) if i == 2 else timedelta(days=200))).isoformat()
    yt.tabs[(UNIT.id, "singles")] = [item("MPREb_long", "long CD")]
    yt.albums["MPREb_long"] = album("MPREb_long", "long CD", UNIT_CREDIT, tracks=tracks_of("s", 6))
    t["now"] = 0.0
    det = Detector(settings, merge_watchlist([UNIT], seen), client, seen, schedule, NOW,
                   deadline=150, clock=lambda: t["now"])
    det.poll(srcs)
    assert det.process_candidates() == []
    entry, counter = seen.releases["MPREb_long"], schedule.albums["MPREb_long"]
    assert entry["s"] == "retry" and not entry.get("f") and "u" not in counter
    assert counter["rd"] == ["s0", "s5"] and not counter["pe"]  # the rest is asked next time
    asked = yt.count("get_song")
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_long"]
    assert yt.count("get_song") - asked <= 4


def test_unreadable_upload_time_is_judged_on_what_was_read_after_seven_days(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    original = fake_yt.get_song

    def get_song(video_id):
        if video_id == "w1":
            raise YTMusicServerError("Server returned HTTP 503: Service Unavailable.")
        return original(video_id)

    fake_yt.get_song = get_song
    fake_yt.songs["w0"] = (NOW - timedelta(days=200)).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_half", "half readable")]
    fake_yt.albums["MPREb_half"] = album("MPREb_half", "half readable", UNIT_CREDIT, tracks=tracks_of("w", 2))
    for hours in (0, 12, 25, 24 * 6):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=hours))
        assert seen.releases["MPREb_half"]["s"] == "retry"  # (the unread one may be the new song)
    # Refused for a week while other lookups answer: taken as undated, judged on what was read.
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert releases == [] and seen.releases["MPREb_half"]["s"] == "stale"


# --- ARF4-4: a retry that no source lists any more is still judged ---------------------------------------
def test_orphaned_retry_is_judged_on_its_stored_rules(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_orphan", "dropped from the listing")]
    run(settings, client, seen, schedule, [UNIT], sources=srcs)  # its album page fails
    assert seen.releases["MPREb_orphan"]["s"] == "retry"
    fake_yt.tabs[(UNIT.id, "singles")] = [item(f"MPREb_cat_{UNIT.id}", "catalog", year=2019)]
    fake_yt.albums["MPREb_orphan"] = album("MPREb_orphan", "dropped from the listing", UNIT_CREDIT)
    fake_yt.songs["v_MPREb_orphan"] = (NOW - timedelta(hours=1)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert releases == []  # retried at most every two hours
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=3))
    assert [r.browse_id for r in releases] == ["MPREb_orphan"] and det.report.stats["orphan_retry"] == 1


# --- E2E4-6: a failing source is retried sooner than its normal interval -----------------------------------
def test_error_backoff_never_exceeds_the_normal_interval(settings):
    src = tab_sources(settings, [IDOLS[0]], "albums")[0]
    base = interval_minutes(src, {"missing": True}, settings, NOW)
    assert base > 240
    assert [interval_minutes(src, {"missing": True, "errors": e}, settings, NOW) for e in (1, 2, 3)] == [60, 120, 240]
    assert interval_minutes(src, {"missing": True, "errors": 30}, settings, NOW) == base


# --- DC4-1: Discord failures in the commands are reported, not raised ---------------------------------------
class Refusing(RecordingWebhook):
    status: int | None = 503
    refuse = ("alert",)

    def __init__(self, url, **kw):
        super().__init__(url, **kw)
        self.url = url

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        if any(self.url.endswith(r) for r in self.refuse):
            raise WebhookError(f"Discord {self.status}", status=self.status)
        super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)


@pytest.mark.parametrize("status,refuse,expected", [
    (503, ("abc",), cli.EXIT_DELIVERY), (404, ("abc",), cli.EXIT_CONFIG),
    (404, ("alert",), cli.EXIT_CONFIG), (503, (), cli.EXIT_OK),
])
def test_test_webhook_checks_both_webhooks_and_never_raises(cli_env, monkeypatch, status, refuse, expected):
    _, args, _ = cli_env
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    monkeypatch.setattr(Refusing, "status", status)
    monkeypatch.setattr(Refusing, "refuse", refuse)
    monkeypatch.setattr(cli, "DiscordWebhook", Refusing)
    assert cli.main(args + ["test-webhook"]) == expected
    assert len(RecordingWebhook.instances) == 2  # both were tried


def test_preview_prints_the_embed_and_reports_a_failed_send(cli_env, monkeypatch, capsys):
    fake, args, _ = cli_env
    fake.albums["MPREb_p"] = album("MPREb_p", "preview me", UNIT_CREDIT)
    fake.songs["v_MPREb_p"] = (NOW - timedelta(days=1)).isoformat()
    assert cli.main(args + ["preview", "MPREb_p"]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["embeds"][0]["title"].startswith("preview me")
    monkeypatch.setattr(Refusing, "refuse", ("abc",))
    monkeypatch.setattr(cli, "DiscordWebhook", Refusing)
    assert cli.main(args + ["preview", "MPREb_p", "--send"]) == cli.EXIT_DELIVERY


# --- DC4-2 / DC4-3: notices survive a broken alert webhook, which fails the run ------------------------------
def test_notices_are_kept_while_the_alert_webhook_is_broken(settings, monkeypatch):
    schedule = ScheduleState()
    cli._send_notices(settings, cli.AlertChannel(), schedule, ["unset: only logged"])
    assert schedule.notices == []
    cli._send_notices(settings, cli.AlertChannel(misconfigured=True), schedule, ["kept"])
    assert schedule.notices == ["kept"]
    monkeypatch.setattr(Refusing, "status", 404)
    monkeypatch.setattr(cli, "DiscordWebhook", Refusing)
    alert = cli.AlertChannel(url=ALERT)
    cli._send_notices(settings, alert, schedule, ["also kept"])
    assert alert.unusable and schedule.notices == ["kept", "also kept"]


def test_message_refused_by_discord_is_dropped_not_retried_forever(settings, monkeypatch):
    sent = []

    class Picky:
        refuse = "bad"

        def __init__(self, url, **kw):
            pass

        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if self.refuse in content:
                raise PayloadError("Discord 400", status=400, body={"code": 50035, "errors": {"content": {}}})
            sent.append(content)

    monkeypatch.setattr(cli, "DiscordWebhook", Picky)
    schedule = ScheduleState()
    alert = cli.AlertChannel(url=ALERT)
    cli._send_notices(settings, alert, schedule, ["bad"])
    assert not alert.unusable and not alert.failed and schedule.notices == []
    assert len(sent) == 1 and "1 件" in sent[0]  # (a message with nothing from YouTube got through)
    # Refused for its "content" whatever it is: nothing is shown to get through, so nothing is dropped.
    Picky.refuse = ""
    alert = cli.AlertChannel(url=ALERT)
    cli._send_notices(settings, alert, schedule, ["bad"])
    assert alert.failed and schedule.notices == ["bad"]


def test_dead_alert_webhook_fails_the_run_with_a_config_error(cli_env, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    finish_seed(args, state)
    schedule = ScheduleState.load(state / "schedule.json")
    schedule.notices = ["waiting"]
    schedule.save(state / "schedule.json")
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", ALERT)
    monkeypatch.setattr(Refusing, "status", 404)
    monkeypatch.setattr(cli, "DiscordWebhook", Refusing)
    assert cli.main(args + ["run"]) == cli.EXIT_CONFIG
    # (kept, and moved from the volatile cache to seen.json)
    assert SeenState.load(state / "seen.json").notices == ["waiting"]
    assert ScheduleState.load(state / "schedule.json").notices == []


# --- DC4-4: notices show up on the GitHub Actions run page ----------------------------------------------------
def test_notices_become_escaped_annotations_in_github_actions(settings, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    cli._send_notices(settings, cli.AlertChannel(), ScheduleState(), ["quiet"])
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cli._send_notices(settings, cli.AlertChannel(), ScheduleState(), ["50% done\nnext\rline ::error::x"])
    assert capsys.readouterr().out == "::warning::50%25 done%0Anext%0Dline ::error::x\n"


# --- DC4-5: the kept notices are capped, and what was dropped is counted ----------------------------------------
def test_kept_notices_are_capped_with_a_running_count():
    kept = cli._trim_notices([f"n{i}" for i in range(60)])
    assert len(kept) == cli.NOTICES_KEPT and kept[0] == "n11" and kept[-1] == "ほか 11 件のお知らせを破棄しました"
    kept = cli._trim_notices(kept + [f"m{i}" for i in range(5)])
    assert len(kept) == cli.NOTICES_KEPT and kept[-2] == "m4" and kept[-1] == "ほか 16 件のお知らせを破棄しました"
    assert cli._trim_notices(["a", "b"]) == ["a", "b"]


# --- DC4-6: the start message is retried until it is delivered ----------------------------------------------------
def test_start_message_is_retried_and_comes_before_the_first_release(cli_env, clock, monkeypatch):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)

    class NoStart(RecordingWebhook):
        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if content and content.startswith("📡"):
                raise WebhookError("Discord 503", status=503)
            super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)

    monkeypatch.setattr(cli, "DiscordWebhook", NoStart)
    codes = []
    for _ in range(5):
        codes.append(cli.main(args + ["run"]))
        if not load(state)["seeding"]:
            break
    assert codes[-1] == cli.EXIT_DELIVERY and load(state)["start_pending"] is True

    monkeypatch.setattr(cli, "DiscordWebhook", RecordingWebhook)
    clock["now"] = NOW + timedelta(hours=2)
    fake.tabs[(UNIT.id, "singles")] = [item("MPREb_first", "first new single"), *fake.tabs[(UNIT.id, "singles")]]
    fake.albums["MPREb_first"] = album("MPREb_first", "first new single", UNIT_CREDIT)
    fake.songs["v_MPREb_first"] = (NOW + timedelta(hours=1)).isoformat()
    RecordingWebhook.instances = []
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_OK
    sent = [m for h in RecordingWebhook.instances for m in h.sent]
    assert sent[0]["content"].startswith("📡") and sent[1]["embeds"][0]["title"].startswith("first new single")
    assert load(state)["start_pending"] is False
    RecordingWebhook.instances = []
    clock["now"] = NOW + timedelta(hours=3)
    cli.main(args + ["run"])
    assert not any((m["content"] or "").startswith("📡") for h in RecordingWebhook.instances for m in h.sent)


# --- NB2: failed sources are retried in seed mode only for a few hours ---------------------------------------------
def test_seed_retry_window_closes_after_a_few_hours(cli_env, clock):
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    flaky = IDOLS[4]
    fake.tabs[(flaky.id, "singles")] = YTMusicServerError("Server returned HTTP 500: Internal Server Error.")
    cli.main(args + ["run"])
    assert load(state)["seeding"] is True
    clock["now"] = NOW + timedelta(hours=4)
    cli.main(args + ["run"])
    seen = load(state)
    assert seen["seeding"] is False and f"{flaky.id}:singles" in seen["silent_first"]
    assert seen["seed_at"] == iso(NOW)
