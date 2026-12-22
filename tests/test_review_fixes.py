"""Regression tests for issues found in the adversarial review."""

from __future__ import annotations

from datetime import timedelta

import pytest
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, FakeYT, album, artist, cid, item
from test_detector import UNIT, _baselined, artist_sources, run
from test_notify_embeds import FakeResponse, FakeSession, rel

from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.scheduler import build_sources
from imas_ytm.state import ScheduleState, SeenState
from imas_ytm.webhook import DiscordWebhook, PayloadError, WebhookError
from imas_ytm.ytm_client import DEFAULT_PARAMS, SORTED_PARAMS, FetchError, TabMissing, YTMClient

SHINY_CHANNEL = artist(5, "THE IDOLM@STER SHINY COLORS", kind="other")


# --- search verdicts must not hide channel releases ---------------------------------------
def test_search_rejection_does_not_hide_a_channel_release(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [SHINY_CHANNEL], {})
    fake_yt.searches["THE IDOLM@STER"] = []
    search_src = [s for s in build_sources([SHINY_CHANNEL], settings) if s.kind == "search"]
    run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=search_src, seed=True)

    hit = item("MPREb_hfl", "Happy Funny Lucky", artists=[{"name": SHINY_CHANNEL.name, "id": SHINY_CHANNEL.id}])
    fake_yt.searches["THE IDOLM@STER"] = [hit]
    run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=search_src)
    assert seen.releases["MPREb_hfl"]["s"] == "filtered"  # no IM@S keyword in the title

    fake_yt.tabs[(SHINY_CHANNEL.id, "singles")] = [hit]
    fake_yt.albums["MPREb_hfl"] = album("MPREb_hfl", "Happy Funny Lucky", [{"name": SHINY_CHANNEL.name, "id": SHINY_CHANNEL.id}])
    singles = [s for s in artist_sources(settings, [SHINY_CHANNEL]) if s.tab == "singles"]
    _, releases = run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=singles)
    assert [r.browse_id for r in releases] == ["MPREb_hfl"]
    # judged once by the channel: not re-judged forever
    _, again = run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=singles)
    assert again == []


def test_same_run_channel_listing_overrides_search_candidate(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [SHINY_CHANNEL], {})
    fake_yt.searches["THE IDOLM@STER"] = []
    srcs = build_sources([SHINY_CHANNEL], settings)
    search_first = [s for s in srcs if s.kind == "search"] + [s for s in srcs if s.key.endswith(":singles")]
    run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=[search_first[0]], seed=True)

    hit = item("MPREb_x", "Untitled-looking single", artists=[{"name": "someone", "id": cid("someone")}])
    fake_yt.searches["THE IDOLM@STER"] = [hit]
    fake_yt.tabs[(SHINY_CHANNEL.id, "singles")] = [hit]
    fake_yt.albums["MPREb_x"] = album("MPREb_x", "Untitled-looking single", [{"name": SHINY_CHANNEL.name, "id": SHINY_CHANNEL.id}])
    _, releases = run(settings, client, seen, schedule, [SHINY_CHANNEL], sources=search_first)
    assert [r.browse_id for r in releases] == ["MPREb_x"]


# --- health ------------------------------------------------------------------------------
def test_enrichment_outage_marks_the_run_unhealthy(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item(f"MPREb_{i}", f"t{i}") for i in range(4)]  # get_album always fails
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == [] and det.report.enrich_unhealthy and det.report.unhealthy


def test_empty_search_after_results_is_a_failure(settings, client, fake_yt):
    seen, schedule = SeenState(), ScheduleState()
    srcs = [s for s in build_sources([UNIT], settings) if s.kind == "search"]
    fake_yt.searches["THE IDOLM@STER"] = [item("MPREb_s", "THE IDOLM@STER X")]
    run(settings, client, seen, schedule, [UNIT], sources=srcs, seed=True)
    fake_yt.searches["THE IDOLM@STER"] = []
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.failures == 1


def test_mass_missing_tabs_are_treated_as_breakage(settings, client, fake_yt):
    artists = [artist(100 + i, f"idol{i}", kind="idol") for i in range(12)]
    seen, schedule = SeenState(), ScheduleState()  # every tab raises KeyError (parser broke)
    det, _ = run(settings, client, seen, schedule, artists, sources=artist_sources(settings, artists), seed=True)
    assert det.report.failures == 24 and det.report.unhealthy
    assert not seen.baselined
    assert not any(e.get("missing") for e in schedule.sources.values())


def test_single_miss_outside_seed_is_not_final(settings, client, fake_yt):
    newcomer = artist(8, "new idol", kind="idol")
    srcs = [s for s in artist_sources(settings, [newcomer]) if s.tab == "albums"]
    seen, schedule = SeenState(), ScheduleState()
    run(settings, client, seen, schedule, [newcomer], sources=srcs)
    key = f"{newcomer.id}:albums"
    assert key not in seen.baselined and not schedule.sources[key].get("missing")
    run(settings, client, seen, schedule, [newcomer], sources=srcs)
    assert key in seen.baselined and schedule.sources[key]["missing"] is True


def test_vanished_tab_detected_from_durable_state(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {UNIT.id: [item("MPREb_a", "a")]})
    schedule.sources.clear()  # cache lost: prev_count unknown
    fake_yt.tabs[(UNIT.id, "singles")] = KeyError("contents")
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.failures == 1


# --- client error classification ----------------------------------------------------------
class ServerErrorYT(FakeYT):
    def get_artist_albums(self, browse_id, params, limit=100, order=None):
        self.calls.append(("get_artist_albums", browse_id, params))
        if params == SORTED_PARAMS["singles"]:
            raise YTMusicServerError("Server returned HTTP 400: Bad Request.\nRequest contains an invalid argument.")
        return [item("MPREb_fb", "fallback")]


def test_http_400_on_sorted_params_falls_back_to_default_params():
    yt = ServerErrorYT()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    items = client.artist_releases(cid(1), "singles")
    assert [i["browseId"] for i in items] == ["MPREb_fb"]
    assert [c[2] for c in yt.calls] == [SORTED_PARAMS["singles"], DEFAULT_PARAMS["singles"]]  # no retries on 400


def _send_request(response_text: dict, status: int):
    # mimics ytmusicapi: message + None raises TypeError inside _send_request
    message = "Server returned HTTP " + str(status) + ": x.\n"
    error = response_text.get("error", {}).get("message")
    raise_it = message + error  # noqa: F841  (TypeError)


class TypeErrorYT(FakeYT):
    def __init__(self):
        super().__init__()
        self.n = 0

    def get_artist_albums(self, browse_id, params, limit=100, order=None):
        self.n += 1
        if self.n == 1:
            _send_request({}, 503)
        return [item("MPREb_ok", "ok")]


def test_typeerror_from_http_error_is_retried_not_tab_missing():
    yt = TypeErrorYT()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    assert [i["browseId"] for i in client.artist_releases(cid(1), "singles")] == ["MPREb_ok"]
    assert yt.n == 2


def test_parser_keyerror_is_still_tab_missing(fake_yt):
    client = YTMClient(yt=fake_yt, request_interval_sec=0, sleep=lambda s: None)
    with pytest.raises(TabMissing):
        client.artist_releases(cid(1), "albums")


# --- freshness ---------------------------------------------------------------------------
def test_freshness_uses_newest_art_track(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    tracks = [
        {"title": "lead (pre-released)", "videoId": "v_lead", "videoType": "MUSIC_VIDEO_TYPE_ATV"},
        {"title": "coupling", "videoId": "v_cw", "videoType": "MUSIC_VIDEO_TYPE_ATV"},
    ]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cd", "CD single")]
    fake_yt.albums["MPREb_cd"] = album("MPREb_cd", "CD single", [{"name": "ストレイライト", "id": UNIT.id}], tracks=tracks)
    fake_yt.songs["v_lead"] = (NOW - timedelta(days=90)).isoformat()
    fake_yt.songs["v_cw"] = (NOW - timedelta(hours=3)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_cd"]


# --- run budget --------------------------------------------------------------------------
def test_poll_breaker_and_deadline(settings, client, fake_yt):
    artists = [artist(200 + i, f"u{i}") for i in range(12)]
    for a in artists:
        fake_yt.tabs[(a.id, "singles")] = FetchError("blocked")
    srcs = [s for s in artist_sources(settings, artists) if s.tab == "singles"]
    watch = merge_watchlist(artists, SeenState())
    det = Detector(settings, watch, client, SeenState(), ScheduleState(), NOW)
    det.poll(srcs)
    assert fake_yt.count("get_artist_albums") == 8 and det.report.failures == 12 and det.report.unhealthy

    det = Detector(settings, watch, client, SeenState(), ScheduleState(), NOW, deadline=0.0, clock=lambda: 1.0)
    det.poll(srcs)
    assert det.report.polled == 0 and det.report.skipped == 12


# --- Discord -----------------------------------------------------------------------------
URL = "https://discord.com/api/webhooks/1/abc"


def test_long_discord_rate_limit_gives_up_quickly(monkeypatch):
    sleeps = []
    monkeypatch.setattr("imas_ytm.webhook.time.sleep", lambda s: sleeps.append(s))
    sess = FakeSession([FakeResponse(429, {"retry_after": 3600})])
    with pytest.raises(WebhookError):
        DiscordWebhook(URL, session=sess).send(content="hi")
    assert sleeps == []


def test_400_is_payload_error(monkeypatch):
    monkeypatch.setattr("imas_ytm.webhook.time.sleep", lambda s: None)
    with pytest.raises(PayloadError):
        DiscordWebhook(URL, session=FakeSession([FakeResponse(400, {"embeds": ["bad"]})])).send(content="x")


def EMBED_ERROR(index: int) -> dict:
    """What Discord answers when one embed is invalid."""
    return {"code": 50035, "errors": {"embeds": {str(index): {"title": {"_errors": [{"code": "BASE_TYPE_BAD"}]}}}},
            "message": "Invalid Form Body"}


class PickyWebhook:
    """Rejects any message containing the embed titled 'BAD'; rejects its minimal form too if strict
    ("link": its bare link as well)."""

    def __init__(self, strict: bool | str):
        self.strict = strict
        self.sent = []

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        titles = [e["title"] for e in embeds or []]
        if self.strict and content and ("BAD" in content or (self.strict == "link" and "MPREb_2" in content)):
            raise PayloadError("400", status=400, body={"code": 50035, "errors": {"content": {"_errors": []}}})
        if "BAD" in titles and (self.strict or len(embeds[0]) > 3):
            bad = titles.index("BAD")
            raise PayloadError("400", status=400, body=EMBED_ERROR(bad))
        self.sent.append(titles)


@pytest.mark.parametrize("strict", [False, True, "link"])
def test_one_rejected_embed_does_not_block_others(settings, strict):
    seen = SeenState()
    releases = [rel(1), rel(2, title="BAD"), rel(3)]
    out, _ = collect_outbox(seen, releases, NOW)
    hook = PickyWebhook(strict)
    res = deliver(out, seen, settings, hook, NOW)
    assert res.error is None and seen.pending == []
    # (refused with its title in every form: announced as a bare link)
    assert set(res.sent) == ({"MPREb_1", "MPREb_3"} if strict == "link" else {"MPREb_1", "MPREb_2", "MPREb_3"})
    if strict == "link":
        assert res.dropped == ["MPREb_2"] and seen.releases["MPREb_2"]["s"] == "undeliverable"
        assert res.notices and "BAD" not in res.notices[0]  # (Discord may refuse the title in a notice too)
