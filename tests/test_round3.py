"""Regression tests for the third review round."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, ROOT, FakeYT, album, artist, cid, item
from test_detector import UNIT, _baselined, artist_sources, run, seed_all
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, cli_env, tab_sources  # noqa: F401
from test_notify_embeds import FakeResponse, FakeSession, rel

import imas_ytm.cli as cli
from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.embeds import minimal_embed
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.scheduler import build_sources
from imas_ytm.state import ScheduleState, SeenState
from imas_ytm.webhook import DiscordWebhook, PayloadError
from imas_ytm.ytm_client import FetchError, YTMClient

UNITS = [artist(500 + i, f"unit{i}", kind="unit") for i in range(14)]


class BlockAfter(FakeYT):
    """Answers normally for the first ``n`` browse requests, then without 'contents' (KeyError)."""

    def __init__(self, n: int, flaky: set[tuple[str, int]] | None = None):
        super().__init__()
        self.n = n
        self.browse = 0

    def get_artist_albums(self, browse_id, params, limit=100, order=None):
        self.browse += 1
        if self.browse > self.n:
            self.calls.append(("get_artist_albums", browse_id, params))
            raise KeyError("contents")
        return super().get_artist_albums(browse_id, params, limit, order)


def _client(yt):
    return YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)


# --- R1: evidence must come after the misses ---------------------------------------------------
def test_block_starting_mid_seed_marks_nothing_missing(settings):
    yt = BlockAfter(10)
    for u in UNITS:
        yt.tabs[(u.id, "singles")] = [item(f"MPREb_{u.id}", "s", year=2020)]
        yt.tabs[(u.id, "albums")] = [item(f"MPREb_a{u.id}", "a", year=2020, kind="アルバム")]
    seen, schedule = SeenState(), ScheduleState()
    det, _ = run(settings, _client(yt), seen, schedule, UNITS, sources=artist_sources(settings, UNITS), seed=True)
    assert det.report.breakage_suspected and det.report.unhealthy
    assert not seen.missing_tabs
    assert det.report.canary_probes > 0  # an early tab was asked again, after the misses


def test_one_odd_answer_during_the_seed_does_not_demote_a_tab(settings, fake_yt, client):
    for u in UNITS[:3]:
        fake_yt.tabs[(u.id, "singles")] = [item(f"MPREb_{u.id}", "s", year=2020)]
        fake_yt.tabs[(u.id, "albums")] = [item(f"MPREb_a{u.id}", "a", year=2020, kind="アルバム")]
    flaky = UNITS[1]
    real = fake_yt.tabs[(flaky.id, "singles")]
    fake_yt.tabs[(flaky.id, "singles")] = KeyError("contents")  # one odd answer
    seen, schedule = SeenState(), ScheduleState()
    srcs = artist_sources(settings, UNITS[:3])
    det, _ = run(settings, client, seen, schedule, UNITS[:3], sources=srcs, seed=True)
    assert det.report.pending_misses == 1 and f"{flaky.id}:singles" not in seen.baselined
    fake_yt.tabs[(flaky.id, "singles")] = real
    run(settings, client, seen, schedule, UNITS[:3], sources=[s for s in srcs if s.key not in seen.baselined], seed=True)
    assert f"{flaky.id}:singles" in seen.baselined and not seen.missing_tabs


# --- R2 / RH-1: the seed completes only by coverage, failures get a silent first poll ----------------
def test_outage_never_completes_the_seed(cli_env):
    fake, args, state = cli_env
    for a in [UNIT, *IDOLS]:
        fake.tabs[(a.id, "singles")] = KeyError("contents")
        fake.tabs[(a.id, "albums")] = KeyError("contents")
    for q in cli.load_settings(ROOT / "config" / "settings.toml").search_queries:
        fake.searches[q] = FetchError("blocked")
    for _ in range(6):
        assert cli.main(args + ["run"]) == cli.EXIT_UNHEALTHY
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is True and not seen["baselined"]
    assert not any("開始" in (m["content"] or "") for h in RecordingWebhook.instances for m in h.sent)


def test_source_failing_during_the_seed_gets_a_silent_first_poll(cli_env):
    fake, args, state = cli_env
    for a in [UNIT, *IDOLS]:
        fake.tabs[(a.id, "singles")] = [item(f"MPREb_{a.id}", "old", year=2020)]
        fake.tabs[(a.id, "albums")] = [item(f"MPREb_a{a.id}", "old", year=2020, kind="アルバム")]
    flaky = IDOLS[3]
    recent = [item("MPREb_recent", "released 10 days ago")]  # existing release, inside max_age_days
    fake.tabs[(flaky.id, "singles")] = FetchError("HTTP 500")
    for attempt in range(3):  # retried in seed mode, then left to its first poll
        seen = json.loads((state / "seen.json").read_text(encoding="utf-8")) if attempt else None
        assert attempt == 0 or seen["seeding"] is True
        cli.main(args + ["run"])
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    # (the search queries answered with empty lists: nothing was recorded for them either)
    assert seen["seeding"] is False and f"{flaky.id}:singles" in seen["silent_first"]

    fake.tabs[(flaky.id, "singles")] = recent
    fake.albums["MPREb_recent"] = album("MPREb_recent", "released 10 days ago", [{"name": flaky.name, "id": flaky.id}])
    fake.songs["v_MPREb_recent"] = (NOW - timedelta(days=10)).isoformat()
    assert cli.main(args + ["run", "--all"]) == 0
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["releases"]["MPREb_recent"]["s"] == "baseline"  # went live before the seed started
    assert f"{flaky.id}:singles" not in seen["silent_first"]
    assert not any(m["embeds"] for m in RecordingWebhook.instances[-1].sent)


# --- R4: seen.json from before missing_tabs ----------------------------------------------------
def test_legacy_state_migrates_missing_tabs_from_the_schedule(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    assert f"{UNIT.id}:albums" in seen.missing_tabs
    legacy = SeenState(releases=seen.releases, baselined=seen.baselined, missing_tabs_known=False)
    det, _ = run(settings, client, legacy, schedule, [UNIT], sources=srcs)
    assert det.report.failures == 0 and legacy.missing_tabs == {f"{UNIT.id}:albums"}


# --- R8 / R6: canaries -------------------------------------------------------------------------
def test_failing_tabs_are_not_used_as_canaries(settings, client, fake_yt):
    good, dead = artist(601, "good unit", kind="unit"), artist(602, "dead brand", kind="brand")
    for a in (good, dead):
        fake_yt.tabs[(a.id, "singles")] = [item(f"MPREb_s{a.id}", "s", year=2020)]
        fake_yt.tabs[(a.id, "albums")] = [item(f"MPREb_a{a.id}", "a", year=2020, kind="アルバム")] * 1
    fake_yt.tabs[(dead.id, "albums")] = [item(f"MPREb_a{dead.id}_{i}", "a", year=2020, kind="アルバム") for i in range(9)]
    seen, schedule = SeenState(), ScheduleState()
    seed_all(settings, client, seen, schedule, [good, dead], artist_sources(settings, [good, dead]))
    schedule.sources[f"{dead.id}:albums"]["errors"] = 4  # terminated channel, biggest tab
    fake_yt.tabs[(dead.id, "albums")] = FetchError("HTTP 404")
    newcomer = artist(603, "new idol", kind="idol")  # no albums tab
    det, _ = run(settings, client, seen, schedule, [good, dead, newcomer], sources=tab_sources(settings, [newcomer], "albums"))
    assert not det.report.breakage_suspected and det.report.canary_ok == 1 and det.report.pending_misses == 1


def test_no_canary_after_the_deadline(settings, client, fake_yt):
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_ua", "a", year=2020, kind="アルバム")]  # a canary exists
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(603, "new idol", kind="idol")
    watch = merge_watchlist([UNIT, newcomer], seen)
    clock = iter([0.0] + [10_000.0] * 50)  # the only source is polled in time, then the deadline passes
    det = Detector(settings, watch, client, seen, schedule, NOW, deadline=100.0, clock=lambda: next(clock))
    det.poll(tab_sources(settings, [newcomer], "albums"))
    assert det.report.canary_probes == 0 and not det.report.breakage_suspected
    assert det.report.deferred_misses == 1 and det.report.failures == 0


# --- RL-1 / RL-2: several first-poll listers -----------------------------------------------------
def _two_newcomers(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    a, b = artist(701, "idol a (CV.x)", kind="idol"), artist(702, "idol b (CV.y)", kind="idol")
    duet = item("MPREb_duet", "duet single from months ago")
    for x in (a, b):
        fake_yt.tabs[(x.id, "singles")] = [duet]
    return seen, schedule, a, b, duet


def test_co_first_polled_channel_cannot_vouch_on_its_next_poll(settings, client, fake_yt):
    seen, schedule, a, b, _ = _two_newcomers(settings, client, fake_yt)
    fake_yt.albums["MPREb_duet"] = album("MPREb_duet", "duet", [{"name": a.name, "id": a.id}], tracks=[])  # undated
    srcs = tab_sources(settings, [a, b], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, a, b], sources=srcs)
    assert releases == [] and seen.releases["MPREb_duet"]["r"] == "late-nodate"
    assert set(seen.releases["MPREb_duet"]["o"]) == {f"{a.id}:singles", f"{b.id}:singles"}
    _, releases = run(settings, client, seen, schedule, [UNIT, a, b], sources=srcs[1:], now=NOW + timedelta(hours=4))
    assert releases == []


def test_late_listed_by_a_second_channel_later_is_remembered(settings, client, fake_yt):
    seen, schedule, a, b, _ = _two_newcomers(settings, client, fake_yt)
    fake_yt.albums["MPREb_duet"] = album("MPREb_duet", "duet", [{"name": a.name, "id": a.id}], tracks=[])
    run(settings, client, seen, schedule, [UNIT, a, b], sources=tab_sources(settings, [a], "singles"))
    run(settings, client, seen, schedule, [UNIT, a, b], sources=tab_sources(settings, [b], "singles"))  # b's first poll
    _, releases = run(settings, client, seen, schedule, [UNIT, a, b], sources=tab_sources(settings, [b], "singles"))
    assert releases == []  # b's second poll does not count as "a channel with a history"


def test_retry_keeps_every_first_poll_lister(settings, client, fake_yt):
    seen, schedule, a, b, _ = _two_newcomers(settings, client, fake_yt)
    srcs = tab_sources(settings, [a, b], "singles")
    run(settings, client, seen, schedule, [UNIT, a, b], sources=srcs)  # get_album fails
    assert seen.releases["MPREb_duet"]["s"] == "retry"
    assert set(seen.releases["MPREb_duet"]["o"]) == {f"{a.id}:singles", f"{b.id}:singles"}
    fake_yt.albums["MPREb_duet"] = album("MPREb_duet", "duet", [{"name": a.name, "id": a.id}], tracks=[])
    _, releases = run(settings, client, seen, schedule, [UNIT, a, b], sources=srcs[::-1], now=NOW + timedelta(hours=1))
    assert releases == [] and seen.releases["MPREb_duet"]["s"] == "baseline"


# --- RH-3: a search listing proves nothing -------------------------------------------------------------
def test_search_co_listing_does_not_lift_the_first_poll_rule(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    search = [s for s in build_sources([UNIT], settings) if s.kind == "search"]
    fake_yt.searches["THE IDOLM@STER"] = [item("MPREb_cat", "THE IDOLM@STER old", year=2015)]
    run(settings, client, seen, schedule, [UNIT], sources=search, seed=True)
    newcomer = artist(9, "THE IDOLM@STER unit", kind="unit")
    old = item("MPREb_o", "THE IDOLM@STER months old", artists=[{"name": newcomer.name, "id": newcomer.id}])
    fake_yt.searches["THE IDOLM@STER"] = [old]
    fake_yt.tabs[(newcomer.id, "singles")] = [old]
    fake_yt.albums["MPREb_o"] = album("MPREb_o", "THE IDOLM@STER months old", [{"name": newcomer.name, "id": newcomer.id}], tracks=[])
    for order in (search + tab_sources(settings, [newcomer], "singles"), tab_sources(settings, [newcomer], "singles") + search):
        s2, sch2 = SeenState(releases=dict(seen.releases), baselined=set(seen.baselined)), ScheduleState()
        _, releases = run(settings, client, s2, sch2, [UNIT, newcomer], sources=order)
        assert releases == [], order[0].key


# --- RL-6 / RH-4: an empty first listing -----------------------------------------------------------------
def test_empty_first_listing_keeps_the_first_poll_rule(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(9, "new idol", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = []  # soft block
    srcs = tab_sources(settings, [newcomer], "singles")
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert f"{newcomer.id}:singles" not in seen.baselined
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_cat", "this year, undated")]
    fake_yt.albums["MPREb_cat"] = album("MPREb_cat", "this year, undated", [{"name": newcomer.name, "id": newcomer.id}], tracks=[])
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(hours=4))
    assert releases == [] and seen.releases["MPREb_cat"]["s"] == "baseline"


def test_empty_answer_keeps_a_known_missing_tab_missing(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "albums")] = []
    run(settings, client, seen, schedule, [UNIT], sources=tab_sources(settings, [UNIT], "albums"))
    assert f"{UNIT.id}:albums" in seen.missing_tabs


# --- RL-3: freshness probes ------------------------------------------------------------------------------
def test_new_songs_anywhere_on_a_ten_track_album_are_found(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    tracks = [{"title": f"t{i}", "videoId": f"v{i}", "videoType": "MUSIC_VIDEO_TYPE_ATV"} for i in range(10)]
    for i in range(10):
        fresh = i in (1, 2, 6, 7)
        fake_yt.songs[f"v{i}"] = (NOW - (timedelta(hours=2) if fresh else timedelta(days=120))).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cd", "CD")]
    fake_yt.albums["MPREb_cd"] = album("MPREb_cd", "CD", UNIT_CREDIT, tracks=tracks)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_cd"]


# --- RL-7: failures at the tail of a run are not blamed on the album ----------------------------------------
def test_throttled_tail_does_not_strike(settings, fake_yt):
    class Throttled(FakeYT):
        """get_album works for the first two requests of a run, then is throttled."""

        budget = 2

        def get_album(self, browse_id):
            Throttled.budget -= 1
            if Throttled.budget < 0:
                self.calls.append(("get_album", browse_id))
                raise YTMusicServerError("Server returned HTTP 429: Too Many Requests.")
            return super().get_album(browse_id)

    yt = Throttled()
    yt.__dict__.update(fake_yt.__dict__)
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, srcs = _baselined(settings, client, yt, [UNIT], {})
    seen.mark("MPREb_old", title="t", status="retry", via=srcs[0].key, when=NOW)
    yt.albums["MPREb_old"] = album("MPREb_old", "t", UNIT_CREDIT)
    for h in range(4):
        Throttled.budget = 2
        yt.tabs[(UNIT.id, "singles")] = [*[item(f"MPREb_h{h}_{i}", "x") for i in range(2)], item("MPREb_old", "t")]
        for i in range(2):
            yt.albums[f"MPREb_h{h}_{i}"] = album(f"MPREb_h{h}_{i}", "x", UNIT_CREDIT)
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))
        assert det.report.album_canary_probes and not det.report.album_canary_ok  # throttled too
    assert seen.releases["MPREb_old"]["s"] == "retry" and not seen.releases["MPREb_old"].get("f")
    Throttled.budget = 5
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=5))
    assert [r.browse_id for r in releases] == ["MPREb_old"]


# --- Discord ---------------------------------------------------------------------------------------------------
def test_webhook_posts_to_api_v10():
    class Recorder(FakeSession):
        def post(self, url, **kw):
            self.url = url
            return super().post(url, **kw)

    session = Recorder([FakeResponse(200, {})])
    DiscordWebhook("https://discord.com/api/webhooks/1/abc", session=session).send(content="x")
    assert session.url == "https://discord.com/api/v10/webhooks/1/abc"


@pytest.mark.parametrize("body,expected", [
    ({"embeds": ["0"]}, True),  # legacy shape: one embed rejected
    ({"content": ["Must be 2000 or fewer in length."]}, True),
    ({"username": ["Username cannot contain discord"]}, False),
    ({"code": 50035, "errors": {"embeds": {"0": {}}}, "message": "Invalid Form Body"}, True),
    ({"code": 220001, "message": "Webhooks posted to forum channels must have a thread_name or thread_id"}, False),
    (None, None),
])
def test_payload_error_classification(body, expected):
    assert PayloadError("400", status=400, body=body).message_specific is expected


class SilentRejection:
    """Rejects the release titled BAD with an unparseable body (e.g. a proxy error page)."""

    def __init__(self):
        self.sent = []

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        if any(e.get("title") == "BAD" for e in embeds or []) or (content and "BAD" in content):
            raise PayloadError("400", status=400, body=None)
        self.sent.append([e.get("title") for e in embeds or []])


class SilentRejectionOfTheLink(SilentRejection):
    def send(self, *, content=None, embeds=None, allow_mentions=False):
        if content and "MPREb_1" in content:
            raise PayloadError("400", status=400, body=None)
        super().send(content=content, embeds=embeds, allow_mentions=allow_mentions)


def test_unexplained_rejection_still_isolates_the_bad_release(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1, title="BAD"), rel(2), rel(3)], NOW)
    res = deliver(out, seen, settings, SilentRejection(), NOW)
    assert set(res.sent) == {"MPREb_1", "MPREb_2", "MPREb_3"} and res.error is None  # (BAD as a bare link)
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1, title="BAD"), rel(2), rel(3)], NOW)
    res = deliver(out, seen, settings, SilentRejectionOfTheLink(), NOW)
    assert set(res.sent) == {"MPREb_2", "MPREb_3"} and res.dropped == ["MPREb_1"] and res.error is None
    assert res.notices  # the operator learns about the dropped release


def test_minimal_embed_has_nothing_a_config_value_could_break(settings):
    assert set(minimal_embed(rel(1), settings)) == {"title", "url"}


def test_invalid_brand_color_is_a_config_error(tmp_path):
    text = (ROOT / "config" / "settings.toml").read_text(encoding="utf-8")
    bad = tmp_path / "settings.toml"
    bad.write_text(text.replace('color = "#', 'color = "#F', 1), encoding="utf-8")
    with pytest.raises(ValueError):
        cli.load_settings(bad)


def test_delivery_failure_alerts_the_operator(cli_env, monkeypatch):
    fake, args, state = cli_env
    for a in [UNIT, *IDOLS]:
        fake.tabs[(a.id, "singles")] = [item(f"MPREb_{a.id}", "old", year=2020)]
        fake.tabs[(a.id, "albums")] = [item(f"MPREb_a{a.id}", "old", year=2020, kind="アルバム")]
    assert cli.main(args + ["run"]) == 0
    fake.tabs[(UNIT.id, "singles")] = [item("MPREb_new", "THE IDOLM@STER SHINY COLORS NEW")]
    fake.albums["MPREb_new"] = album("MPREb_new", "THE IDOLM@STER SHINY COLORS NEW", UNIT_CREDIT)

    from imas_ytm.webhook import WebhookError

    class Dead(RecordingWebhook):
        def send(self, *, content=None, embeds=None, allow_mentions=False):
            if embeds:
                raise WebhookError("Discord 404: Unknown Webhook")
            super().send(content=content, embeds=embeds)

    monkeypatch.setattr(cli, "DiscordWebhook", Dead)
    monkeypatch.setenv("DISCORD_ALERT_WEBHOOK_URL", "https://discord.com/api/webhooks/2/alert")
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_DELIVERY
    alerts = [m["content"] for h in RecordingWebhook.instances for m in h.sent if m["content"]]
    assert any("Discord への通知に失敗" in a for a in alerts)
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert [p["release"]["browse_id"] for p in seen["pending"]] == ["MPREb_new"]
