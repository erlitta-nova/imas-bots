"""Regression tests for the second review round (seed lock-up, cold cache, retry intent, ...)."""

from __future__ import annotations

import json
import shutil
from datetime import timedelta

import pytest
from ytmusicapi.exceptions import YTMusicServerError

from conftest import NOW, ROOT, FakeYT, album, artist, cid, item
from test_detector import UNIT, _baselined, artist_sources, run, seed_all
from test_notify_embeds import rel
from test_review_fixes import EMBED_ERROR

import imas_ytm.cli as cli
from imas_ytm.detector import VANISHED_LIMIT
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.scheduler import build_sources
from imas_ytm.state import ScheduleState, SeenState
from imas_ytm.webhook import PayloadError
from imas_ytm.ytm_client import YTMClient

IDOLS = [artist(200 + i, f"idol{i} (CV.someone)", kind="idol") for i in range(12)]
UNIT_CREDIT = [{"name": "ストレイライト", "id": UNIT.id}]


def tab_sources(settings, artists, tab):
    return [s for s in artist_sources(settings, artists) if s.tab == tab]


def seed_with_missing_albums(settings, client, fake_yt):
    """UNIT has both tabs, the 12 idols only singles: a realistic seed."""
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2020, kind="アルバム")]
    for a in [UNIT, *IDOLS]:
        fake_yt.tabs[(a.id, "singles")] = [item(f"MPREb_s_{a.id}", "single", year=2020)]
    seen, schedule = SeenState(), ScheduleState()
    det = seed_all(settings, client, seen, schedule, [UNIT, *IDOLS], artist_sources(settings, [UNIT, *IDOLS]))
    return seen, schedule, det


# --- missing tabs are durable ----------------------------------------------------------------
def test_seed_records_missing_tabs_durably(settings, client, fake_yt):
    seen, schedule, det = seed_with_missing_albums(settings, client, fake_yt)
    assert not det.report.breakage_suspected and not det.report.unhealthy
    assert seen.missing_tabs == {f"{a.id}:albums" for a in IDOLS}
    assert seen.missing_tabs <= seen.baselined


def test_cold_cache_does_not_turn_known_missing_tabs_into_a_breakage(settings, client, fake_yt):
    seen, _, _ = seed_with_missing_albums(settings, client, fake_yt)
    schedule = ScheduleState()  # the actions cache was evicted
    det, releases = run(settings, client, seen, schedule, IDOLS, sources=tab_sources(settings, IDOLS, "albums"))
    assert releases == [] and det.report.failures == 0 and not det.report.unhealthy
    assert det.report.canary_probes == 0  # known gaps need no proof
    assert all(schedule.sources[f"{a.id}:albums"]["missing"] for a in IDOLS)


def test_known_missing_tab_that_appears_is_announced(settings, client, fake_yt):
    seen, schedule, _ = seed_with_missing_albums(settings, client, fake_yt)
    debut = IDOLS[0]
    fake_yt.tabs[(debut.id, "albums")] = [item("MPREb_1st", "1st album", kind="アルバム")]
    fake_yt.albums["MPREb_1st"] = album("MPREb_1st", "1st album", [{"name": debut.name, "id": debut.id}], kind="アルバム")
    fake_yt.songs["v_MPREb_1st"] = (NOW + timedelta(days=2)).isoformat()  # went live after it was found missing
    _, releases = run(settings, client, seen, schedule, IDOLS, sources=tab_sources(settings, [debut], "albums"),
                      now=NOW + timedelta(days=3))
    assert [r.browse_id for r in releases] == ["MPREb_1st"]
    assert f"{debut.id}:albums" not in seen.missing_tabs and f"{debut.id}:albums" not in seen.missing_since


# --- breakage needs proof, per tab type --------------------------------------------------------
def test_albums_parser_breakage_in_first_seed_keeps_seeding(settings, client, fake_yt):
    units = [artist(300 + i, f"unit{i}", kind="unit") for i in range(12)]
    for u in units:  # singles parse, every albums grid raises KeyError
        fake_yt.tabs[(u.id, "singles")] = [item(f"MPREb_{u.id}", "s", year=2020)]
    seen, schedule = SeenState(), ScheduleState()
    det, _ = run(settings, client, seen, schedule, units, sources=artist_sources(settings, units), seed=True)
    assert det.report.breakage_suspected and det.report.unhealthy
    assert not seen.missing_tabs and not any(k.endswith(":albums") for k in seen.baselined)


def test_resumed_seed_of_only_missing_tabs_uses_a_canary(settings, client, fake_yt):
    seen, schedule, _ = seed_with_missing_albums(settings, client, fake_yt)
    for a in IDOLS:  # pretend the first seed ran out of time before the idols' albums tabs
        seen.baselined.discard(f"{a.id}:albums")
        seen.missing_tabs.discard(f"{a.id}:albums")
    det, _ = run(settings, client, seen, schedule, [UNIT, *IDOLS], sources=tab_sources(settings, IDOLS, "albums"), seed=True)
    assert det.report.canary_ok == 1 and not det.report.breakage_suspected and det.report.reachable
    assert seen.missing_tabs == {f"{a.id}:albums" for a in IDOLS}


def test_resumed_seed_with_failing_canary_is_a_breakage(settings, client, fake_yt):
    seen, schedule, _ = seed_with_missing_albums(settings, client, fake_yt)
    for a in IDOLS:
        seen.baselined.discard(f"{a.id}:albums")
        seen.missing_tabs.discard(f"{a.id}:albums")
    fake_yt.tabs[(UNIT.id, "albums")] = KeyError("contents")  # the known-good tab breaks too
    det, _ = run(settings, client, seen, schedule, [UNIT, *IDOLS], sources=tab_sources(settings, IDOLS, "albums"), seed=True)
    assert det.report.breakage_suspected and det.report.failures == len(IDOLS)
    assert not any(f"{a.id}:albums" in seen.baselined for a in IDOLS)


def test_seed_where_nothing_lists_any_release_baselines_nothing(settings, client, fake_yt):
    units = [artist(400 + i, f"unit{i}", kind="unit") for i in range(3)]
    for u in units:
        fake_yt.tabs[(u.id, "singles")] = []  # soft block: valid but empty answers
    seen, schedule = SeenState(), ScheduleState()
    det, _ = run(settings, client, seen, schedule, units, sources=artist_sources(settings, units), seed=True)
    assert not det.report.reachable and not seen.baselined and not seen.missing_tabs


def test_vanished_tab_is_accepted_after_repeated_polls_while_others_parse(settings, client, fake_yt):
    other = artist(2, "シャイニーカラーズ", kind="brand")
    fake_yt.tabs[(other.id, "singles")] = [item("MPREb_bs", "s", year=2020)]
    fake_yt.tabs[(other.id, "albums")] = [item("MPREb_ba", "a", year=2020, kind="アルバム")]
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_us", "s", year=2020)]
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_ua", "a", year=2020, kind="アルバム")]
    seen, schedule = SeenState(), ScheduleState()
    run(settings, client, seen, schedule, [UNIT, other], sources=artist_sources(settings, [UNIT, other]), seed=True)

    fake_yt.tabs[(UNIT.id, "albums")] = KeyError("contents")  # its only album was taken down
    srcs = tab_sources(settings, [UNIT], "albums")
    for i in range(VANISHED_LIMIT + 2):  # many polls within hours: not enough on its own
        det, _ = run(settings, client, seen, schedule, [UNIT, other], sources=srcs, now=NOW + timedelta(hours=i))
        assert det.report.failures == 1 and det.report.canary_ok == 1  # the other albums tab still parses
    det, _ = run(settings, client, seen, schedule, [UNIT, other], sources=srcs, now=NOW + timedelta(days=3, hours=1))
    assert det.report.failures == 0 and f"{UNIT.id}:albums" in seen.missing_tabs
    assert det.report.notices  # the operator is told once
    det, _ = run(settings, client, seen, schedule, [UNIT, other], sources=srcs, now=NOW + timedelta(days=4))
    assert det.report.failures == 0 and not det.report.notices


def test_vanished_tab_without_evidence_stays_a_failure(settings, client, fake_yt):
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_us", "s", year=2020)]
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_ua", "a", year=2020, kind="アルバム")]
    seen, schedule = SeenState(), ScheduleState()
    run(settings, client, seen, schedule, [UNIT], sources=artist_sources(settings, [UNIT]), seed=True)
    fake_yt.tabs[(UNIT.id, "albums")] = KeyError("contents")
    for i in range(VANISHED_LIMIT + 2):  # nothing proves albums tabs still parse: never accepted
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=tab_sources(settings, [UNIT], "albums"),
                     now=NOW + timedelta(hours=i))
        assert det.report.failures == 1
    assert f"{UNIT.id}:albums" not in seen.missing_tabs


# --- seed completion in the CLI ------------------------------------------------------------------
class RecordingWebhook:
    instances: list = []

    def __init__(self, url, **kw):
        self.sent = []
        RecordingWebhook.instances.append(self)

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        self.sent.append({"content": content, "embeds": embeds})


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    text = (ROOT / "config" / "settings.toml").read_text(encoding="utf-8")
    (config / "settings.toml").write_text(text.replace("request_interval_sec = 0.7", "request_interval_sec = 0"), encoding="utf-8")
    entries = [{"id": UNIT.id, "name": UNIT.name, "brand": "SHINY", "kind": "unit"}]
    entries += [{"id": a.id, "name": a.name, "brand": "SHINY", "kind": "idol"} for a in IDOLS]
    (config / "artists.json").write_text(json.dumps({"artists": entries}), encoding="utf-8")
    fake = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda settings: YTMClient(yt=fake, request_interval_sec=0, sleep=lambda s: None))
    RecordingWebhook.instances = []
    monkeypatch.setattr(cli, "DiscordWebhook", RecordingWebhook)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.delenv("DISCORD_MENTION", raising=False)
    monkeypatch.delenv("DISCORD_ALERT_WEBHOOK_URL", raising=False)
    state = tmp_path / "state"
    state.mkdir()
    return fake, ["--config-dir", str(config), "--state-dir", str(state)], state


def _unfinished_seed_state(state, settings_queries, *, extra=None):
    baselined = [f"{UNIT.id}:singles", f"{UNIT.id}:albums"] + [f"{a.id}:singles" for a in IDOLS]
    baselined += [f"search:{q}" for q in settings_queries]
    data = {
        "version": 1, "seeding": True, "baselined": baselined, "missing_tabs": [],
        "releases": {"MPREb_ualb": {"t": "unit album", "s": "baseline", "d": "2026-12-08", "v": f"{UNIT.id}:albums"}},
        "auto_artists": {}, "pending": [], "created_at": "2026-12-08T00:00:00Z", "heartbeat": "2026-12-08",
    }
    data.update(extra or {})
    (state / "seen.json").write_text(json.dumps(data), encoding="utf-8")


def test_resumed_seed_of_missing_tabs_finishes(cli_env, monkeypatch):
    fake, args, state = cli_env
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)  # (3 hours after the seed started)
    queries = cli.load_settings(ROOT / "config" / "settings.toml").search_queries
    _unfinished_seed_state(state, queries)
    fake.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2020, kind="アルバム")]
    assert cli.main(args + ["run"]) == 0  # 12 idol albums tabs left, none exist: first miss
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is True and not seen["missing_tabs"]
    assert cli.main(args + ["run"]) == 0  # second miss, confirmed by a canary
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is False and len(seen["missing_tabs"]) == len(IDOLS)
    assert "開始" in RecordingWebhook.instances[-1].sent[0]["content"]


def test_resumed_seed_gives_up_on_sources_that_keep_failing(cli_env):
    fake, args, state = cli_env
    queries = cli.load_settings(ROOT / "config" / "settings.toml").search_queries
    _unfinished_seed_state(state, queries)
    fake.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2020, kind="アルバム")]
    from imas_ytm.ytm_client import FetchError

    for a in IDOLS:  # terminated channels: every request fails
        fake.tabs[(a.id, "albums")] = FetchError("HTTP 404")
    for runs in range(1, 11):
        cli.main(args + ["run"])
        seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
        if not seen["seeding"]:
            break
    assert seen["seeding"] is False and runs <= 6  # not stuck in seed mode forever
    assert not any(f"{a.id}:albums" in seen["baselined"] for a in IDOLS)  # left to normal first polls


# --- unjudged candidates keep their rules ---------------------------------------------------------
def test_deferred_first_poll_candidate_still_needs_a_fresh_date(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(9, "new idol (CV.x)", kind="idol")
    me = [{"name": newcomer.name, "id": newcomer.id}]
    fake_yt.tabs[(newcomer.id, "singles")] = [item("MPREb_a", "months old a"), item("MPREb_b", "months old b")]
    fake_yt.albums["MPREb_a"] = album("MPREb_a", "months old a", me, tracks=[])  # no upload time
    fake_yt.albums["MPREb_b"] = album("MPREb_b", "months old b", me, tracks=[])
    settings.max_enrich_per_run = 1
    srcs = tab_sources(settings, [newcomer], "singles")
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert releases == [] and seen.releases["MPREb_b"]["s"] == "retry"
    assert seen.releases["MPREb_b"]["o"] == [f"{newcomer.id}:singles"]  # still needs proof of freshness
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs, now=NOW + timedelta(hours=4))
    assert releases == [] and seen.releases["MPREb_b"]["s"] == "baseline"


def test_failed_regular_candidate_is_not_baselined_by_a_new_source(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(9, "new unit", kind="unit")
    r = item("MPREb_r", "new single")
    fake_yt.tabs[(UNIT.id, "singles")] = [r]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=tab_sources(settings, [UNIT], "singles"))
    assert seen.releases["MPREb_r"]["s"] == "retry" and "o" not in seen.releases["MPREb_r"]  # get_album failed

    fake_yt.tabs[(newcomer.id, "singles")] = [r]  # first poll of a new source lists it, UNIT not due
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "new single", UNIT_CREDIT, tracks=[])  # no upload time
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=tab_sources(settings, [newcomer], "singles"))
    assert [x.browse_id for x in releases] == ["MPREb_r"]


def test_late_nodate_baseline_is_rejudged_by_a_channel_with_history(settings, client, fake_yt):
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(9, "new idol", kind="idol")
    r = item("MPREb_r", "new single")
    fake_yt.tabs[(newcomer.id, "singles")] = [r]
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "new single", UNIT_CREDIT, tracks=[])
    run(settings, client, seen, schedule, [UNIT, newcomer], sources=tab_sources(settings, [newcomer], "singles"))
    assert seen.releases["MPREb_r"]["s"] == "baseline" and seen.releases["MPREb_r"]["r"] == "late-nodate"
    fake_yt.tabs[(UNIT.id, "singles")] = [r]
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=tab_sources(settings, [UNIT], "singles"))
    assert [x.browse_id for x in releases] == ["MPREb_r"]


def test_search_stale_with_an_old_upload_time_is_final(settings, client, fake_yt):
    channel = artist(5, "THE IDOLM@STER SHINY COLORS", kind="other")
    seen, schedule, _ = _baselined(settings, client, fake_yt, [channel], {})
    search = [s for s in build_sources([channel], settings) if s.kind == "search"]
    fake_yt.searches["THE IDOLM@STER"] = [item("MPREb_cat", "THE IDOLM@STER old", year=2015)]
    run(settings, client, seen, schedule, [channel], sources=search, seed=True)

    hit = item("MPREb_old", "THE IDOLM@STER SHINY COLORS catalog", artists=[{"name": "V.A.", "id": None}])
    fake_yt.searches["THE IDOLM@STER"] = [hit]
    fake_yt.albums["MPREb_old"] = album("MPREb_old", "THE IDOLM@STER SHINY COLORS catalog", [{"name": "V.A.", "id": None}])
    fake_yt.songs["v_MPREb_old"] = (NOW - timedelta(days=300)).isoformat()
    run(settings, client, seen, schedule, [channel], sources=search)
    assert seen.releases["MPREb_old"]["s"] == "stale" and seen.releases["MPREb_old"]["r"] == "date"

    del fake_yt.songs["v_MPREb_old"]  # the date lookup would fail now
    fake_yt.tabs[(channel.id, "singles")] = [hit]
    _, releases = run(settings, client, seen, schedule, [channel], sources=tab_sources(settings, [channel], "singles"))
    assert releases == [] and seen.releases["MPREb_old"]["s"] == "stale"


# --- album details that can never be loaded --------------------------------------------------------
class GoneAlbumYT(FakeYT):
    def get_album(self, browse_id):
        if browse_id.startswith("MPREb_gone"):
            self.calls.append(("get_album", browse_id))
            raise YTMusicServerError("Server returned HTTP 404: Not Found.\nRequested entity was not found.")
        return super().get_album(browse_id)


def test_permanently_rejected_albums_neither_alert_nor_block(settings):
    yt = GoneAlbumYT()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, srcs = _baselined(settings, client, yt, [UNIT], {})
    gone = [item(f"MPREb_gone{i}", f"gone {i}") for i in range(6)]
    yt.tabs[(UNIT.id, "singles")] = [*gone, item("MPREb_real", "real one")]
    yt.albums["MPREb_real"] = album("MPREb_real", "real one", UNIT_CREDIT)
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_real"]  # the breaker did not trip
    assert not det.report.unhealthy
    assert all(seen.releases[f"MPREb_gone{i}"]["f"] == 1 for i in range(6))  # refused while others loaded
    for h in range(1, 6):  # a page can answer 404 for a while after the release is listed: no hurry
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))
        # Nothing new loaded, but a known album (MPREb_real) probed at the end did: about these albums.
        assert det.report.album_canary_ok == 1 and not det.report.unhealthy
    assert all(seen.releases[f"MPREb_gone{i}"]["s"] == "retry" for i in range(6))
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert all(seen.releases[f"MPREb_gone{i}"]["s"] == "unavailable" for i in range(6))
    assert det.report.notices
    yt.calls.clear()
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=3))
    assert yt.count("get_album") == 0  # given up: not requested forever


def test_run_wide_album_refusal_alerts_and_loses_nothing(settings):
    yt = GoneAlbumYT()
    client = YTMClient(yt=yt, request_interval_sec=0, sleep=lambda s: None)
    seen, schedule, srcs = _baselined(settings, client, yt, [UNIT], {})
    yt.tabs[(UNIT.id, "singles")] = [item(f"MPREb_gone{i}", f"new {i}") for i in range(3)]  # every album 4xx
    for h in range(4):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))
        if h == 0:
            assert det.report.enrich_unhealthy  # a refusal of every album is reported
    assert all(seen.releases[f"MPREb_gone{i}"]["s"] == "retry" for i in range(3))  # kept, not given up


def test_album_failing_on_its_own_is_given_up(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    known = next(bid for bid, e in seen.releases.items() if e["s"] == "baseline")
    fake_yt.albums[known] = album(known, "old", UNIT_CREDIT)  # the album canary: it loads fine
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r", "broken page")]  # get_album always fails
    entries = []
    for h in range(0, 6 * 24, 6):  # failing in every run for six days
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))
        assert not det.report.unhealthy
        entries.append(dict(seen.releases["MPREb_r"]))
    assert seen.releases["MPREb_r"]["s"] == "retry" and seen.releases["MPREb_r"]["f"] == 3
    assert entries[2] == entries[-1]  # known bad: seen.json no longer changes on every run
    schedule.albums.clear()  # a lost cache does not restart the clock
    run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=7, hours=1))
    assert seen.releases["MPREb_r"]["s"] == "unavailable" and "MPREb_r" not in schedule.albums


def test_get_album_outage_alerts_and_gives_nothing_up(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r", "new")]  # every album fails, known ones too
    unhealthy = []
    for d in range(10):
        det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=d))
        unhealthy.append(det.report.album_outage)
    assert unhealthy == [False] + [True] * 9  # the second run in a row without any album alerts
    assert seen.releases["MPREb_r"]["s"] == "retry" and not seen.releases["MPREb_r"].get("f")
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "new", UNIT_CREDIT)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=10))
    assert [r.browse_id for r in releases] == ["MPREb_r"]


def test_album_failures_during_an_outage_do_not_count_as_strikes(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_r", "new")]  # get_album fails for everything
    for h in range(5):
        run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=h))
    assert seen.releases["MPREb_r"]["s"] == "retry" and "f" not in seen.releases["MPREb_r"]
    fake_yt.albums["MPREb_r"] = album("MPREb_r", "new", UNIT_CREDIT)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=6))
    assert [r.browse_id for r in releases] == ["MPREb_r"]


# --- freshness and its health ------------------------------------------------------------------------
def test_new_songs_between_reused_singles_are_fresh(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    ages = [timedelta(days=90), timedelta(days=80), timedelta(hours=3), timedelta(days=70), timedelta(days=60)]
    tracks = [{"title": f"t{i}", "videoId": f"v{i}", "videoType": "MUSIC_VIDEO_TYPE_ATV"} for i in range(5)]
    for i, age in enumerate(ages):
        fake_yt.songs[f"v{i}"] = (NOW - age).isoformat()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cd", "CD")]
    fake_yt.albums["MPREb_cd"] = album("MPREb_cd", "CD", UNIT_CREDIT, tracks=tracks)
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_cd"]


def test_upload_times_missing_everywhere_marks_the_run_unhealthy(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item(f"MPREb_{i}", f"t{i}") for i in range(2)]
    for i in range(2):
        tracks = [{"title": "t", "videoId": f"v{i}_{j}", "videoType": "MUSIC_VIDEO_TYPE_ATV"} for j in range(3)]
        fake_yt.albums[f"MPREb_{i}"] = album(f"MPREb_{i}", f"t{i}", UNIT_CREDIT, tracks=tracks)
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)  # get_song has no microformat date
    assert det.report.publish_lookups == 6 and det.report.publish_dated == 0
    assert det.report.publish_unhealthy and det.report.unhealthy


# --- Discord delivery ----------------------------------------------------------------------------------
class WebhookWideRejection:
    """A forum-channel webhook: every request is refused, whatever the embeds say."""

    def __init__(self):
        self.calls = 0

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        self.calls += 1
        raise PayloadError("400", status=400, body={
            "code": 220001, "message": "Webhooks posted to forum channels must have a thread_name or thread_id"})


def test_webhook_wide_400_keeps_everything_queued(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1), rel(2), rel(3)], NOW)
    res = deliver(out, seen, settings, WebhookWideRejection(), NOW)
    assert res.error and res.dropped == [] and res.sent == []
    assert [e["release"]["browse_id"] for e in seen.pending] == ["MPREb_1", "MPREb_2", "MPREb_3"]
    assert not any(e.get("s") == "undeliverable" for e in seen.releases.values())


def test_bad_username_400_keeps_everything_queued(settings):
    class BadUsername(WebhookWideRejection):
        def send(self, **kw):
            raise PayloadError("400", status=400, body={"code": 50035, "errors": {"username": {"_errors": []}}})

    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    res = deliver(out, seen, settings, BadUsername(), NOW)
    assert res.error and len(seen.pending) == 1


class OneBadEmbed:
    def __init__(self):
        self.sent = []

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        titles = [e.get("title") for e in embeds or []]
        if "BAD" in titles and len(embeds[0]) > 3:
            raise PayloadError("400", status=400, body=EMBED_ERROR(titles.index("BAD")))
        self.sent.append({"content": content, "titles": titles, "allow_mentions": allow_mentions})


def test_split_batch_pings_only_once(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1), rel(2, title="BAD"), rel(3), rel(4)], NOW)
    hook = OneBadEmbed()
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>")
    assert set(res.sent) == {"MPREb_1", "MPREb_2", "MPREb_3", "MPREb_4"}
    assert [m["content"] for m in hook.sent].count("<@&1>") == 1
    assert hook.sent[0]["content"] == "<@&1>" and hook.sent[0]["allow_mentions"] is True
    assert all(m["allow_mentions"] is False for m in hook.sent[1:])
