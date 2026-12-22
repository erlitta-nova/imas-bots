from __future__ import annotations

from datetime import timedelta

from conftest import NOW, album, artist, cid, item

from imas_ytm.detector import Detector, merge_watchlist
from imas_ytm.scheduler import build_sources
from imas_ytm.state import ScheduleState, SeenState

UNIT = artist(1, "ストレイライト", brand="SHINY", kind="unit")
BRAND = artist(2, "シャイニーカラーズ", brand="SHINY", kind="brand")


def run(settings, client, seen, schedule, artists, *, now=NOW, seed=False, sources=None):
    watch = merge_watchlist(artists, seen)
    det = Detector(settings, watch, client, seen, schedule, now, seed=seed)
    srcs = sources if sources is not None else build_sources(list(watch.values()), settings)
    det.poll(srcs)
    releases = [] if seed else det.process_candidates()
    return det, releases


def artist_sources(settings, artists):
    return [s for s in build_sources(artists, settings) if s.kind == "artist"]


def seed_all(settings, client, seen, schedule, artists, sources):
    """Run the seed like the CLI does: resume with the sources not baselined yet (a tab miss is
    only accepted once it is seen twice)."""
    det, _ = run(settings, client, seen, schedule, artists, sources=sources, seed=True)
    for _ in range(3):
        left = [s for s in sources if s.key not in seen.baselined]
        if not left:
            break
        det, _ = run(settings, client, seen, schedule, artists, sources=left, seed=True)
    return det


def test_seed_baselines_without_notifying(settings, client, fake_yt):
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_old1", "One Live One Love"), item("MPREb_old2", "ECHOES 05")]
    seen, schedule = SeenState(), ScheduleState()
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=artist_sources(settings, [UNIT]), seed=True)
    assert releases == []
    assert seen.releases["MPREb_old1"]["s"] == "baseline"
    assert f"{UNIT.id}:singles" in seen.baselined
    assert fake_yt.count("get_album") == 0


def test_first_poll_after_seed_announces_only_provably_fresh_releases(settings, client, fake_yt):
    """A channel added (or auto-discovered) after the seed: old catalog is silent, a debut is not."""
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(7, "芹沢あさひ (CV.田中有紀)", kind="idol")
    fake_yt.tabs[(newcomer.id, "singles")] = [
        item("MPREb_debut", "debut single"),  # this year, uploaded yesterday -> announced
        item("MPREb_undated", "this year, no upload date"),  # no proof of freshness -> silent
        item("MPREb_spring", "this year, months ago"),  # uploaded long ago -> silent
        item("MPREb_2019", "old catalog", year=2019),  # old year -> silent, no network
    ]
    me = [{"name": newcomer.name, "id": newcomer.id}]
    fake_yt.albums["MPREb_debut"] = album("MPREb_debut", "debut single", me)
    fake_yt.albums["MPREb_undated"] = album("MPREb_undated", "this year, no upload date", me, tracks=[])
    fake_yt.albums["MPREb_spring"] = album("MPREb_spring", "this year, months ago", me)
    fake_yt.songs["v_MPREb_debut"] = (NOW - timedelta(days=1)).isoformat()
    fake_yt.songs["v_MPREb_spring"] = (NOW - timedelta(days=150)).isoformat()
    srcs = [s for s in artist_sources(settings, [newcomer]) if s.tab == "singles"]
    _, releases = run(settings, client, seen, schedule, [UNIT, newcomer], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_debut"]
    for bid in ("MPREb_undated", "MPREb_spring", "MPREb_2019"):
        assert seen.releases[bid]["s"] == "baseline"
    assert ("get_album", "MPREb_2019") not in fake_yt.calls


def test_new_release_is_detected_enriched_and_marked_pending(settings, client, fake_yt):
    srcs = artist_sources(settings, [UNIT])
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_old1", "old")]
    seen, schedule = SeenState(), ScheduleState()
    run(settings, client, seen, schedule, [UNIT], sources=srcs, seed=True)

    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_new", "S/N-GUL4R1TY"), item("MPREb_old1", "old")]
    fake_yt.albums["MPREb_new"] = album("MPREb_new", "S/N-GUL4R1TY", [{"name": "ストレイライト", "id": UNIT.id}])
    fake_yt.songs["v_MPREb_new"] = "2026-12-07T02:00:00-08:00"
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)

    assert [r.browse_id for r in releases] == ["MPREb_new"]
    rel = releases[0]
    assert rel.brand == "SHINY"
    assert rel.url == "https://music.youtube.com/playlist?list=OLAK5uy_MPREb_new"
    assert rel.thumbnail == "https://t/large"
    assert rel.published_at == "2026-12-07T10:00:00Z"
    assert seen.releases["MPREb_new"]["s"] == "pending"


def _baselined(settings, client, fake_yt, artists, tab_items):
    srcs = artist_sources(settings, artists)
    for a in artists:
        # A seed in which no listing returns anything is distrusted, so give every channel an old release.
        fake_yt.tabs[(a.id, "singles")] = list(tab_items.get(a.id, [item(f"MPREb_cat_{a.id}", "catalog", year=2019)]))
    seen, schedule = SeenState(), ScheduleState()
    seed_all(settings, client, seen, schedule, artists, srcs)
    return seen, schedule, srcs


def test_old_year_is_stale_without_network(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_relinked", "2019 release", year=2019)]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    assert seen.releases["MPREb_relinked"]["s"] == "stale"
    assert fake_yt.count("get_album") == 0


def test_old_publish_date_is_stale(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_x", "catalog", year=2026)]
    fake_yt.albums["MPREb_x"] = album("MPREb_x", "catalog", [{"name": "ストレイライト", "id": UNIT.id}])
    fake_yt.songs["v_MPREb_x"] = (NOW - timedelta(days=200)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    assert seen.releases["MPREb_x"]["s"] == "stale"


def test_same_release_on_two_channels_is_announced_once(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT, BRAND], {})
    new = item("MPREb_shared", "VOY@GER")
    fake_yt.tabs[(UNIT.id, "singles")] = [new]
    fake_yt.tabs[(BRAND.id, "singles")] = [new]
    fake_yt.albums["MPREb_shared"] = album(
        "MPREb_shared", "VOY@GER", [{"name": "シャイニーカラーズ", "id": BRAND.id}, {"name": "ストレイライト", "id": UNIT.id}]
    )
    _, releases = run(settings, client, seen, schedule, [UNIT, BRAND], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_shared"]
    assert fake_yt.count("get_album") == 1


def test_enrichment_failure_is_retried_later(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_flaky", "flaky")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)  # get_album raises
    assert releases == [] and seen.releases["MPREb_flaky"]["s"] == "retry"  # not judged yet

    fake_yt.albums["MPREb_flaky"] = album("MPREb_flaky", "flaky", [{"name": "ストレイライト", "id": UNIT.id}])
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(hours=1))
    assert [r.browse_id for r in releases] == ["MPREb_flaky"]


def test_strict_channel_filters_non_imas_releases(settings, client, fake_yt):
    mixed = artist(3, "市川雛菜 (CV.岡咲美保)", kind="idol", strict=True)
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [mixed, UNIT], {})
    fake_yt.tabs[(mixed.id, "singles")] = [item("MPREb_milgram", "だいすき"), item("MPREb_pr", "シャイニーPRオファー Vol.4")]
    fake_yt.albums["MPREb_milgram"] = album("MPREb_milgram", "だいすき", [{"name": "MILGRAM マヒル (CV: 岡咲美保)", "id": mixed.id}])
    # co-credited with a trusted (curated, non-strict) imas channel -> accepted
    fake_yt.albums["MPREb_pr"] = album(
        "MPREb_pr", "シャイニーPRオファー Vol.4", [{"name": "市川雛菜", "id": mixed.id}, {"name": "ストレイライト", "id": UNIT.id}]
    )
    _, releases = run(settings, client, seen, schedule, [mixed, UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_pr"]
    assert seen.releases["MPREb_milgram"]["s"] == "filtered"


def _search_setup(settings, client, fake_yt):
    seen, schedule = SeenState(), ScheduleState()
    srcs = [s for s in build_sources([UNIT], settings) if s.kind == "search"]
    fake_yt.searches["THE IDOLM@STER"] = [item("MPREb_oldhit", "THE IDOLM@STER old", year=2015)]
    run(settings, client, seen, schedule, [UNIT], sources=srcs, seed=True)
    assert "search:THE IDOLM@STER" in seen.baselined
    return seen, schedule, srcs


def test_search_accepts_various_artists_and_rejects_covers(settings, client, fake_yt):
    seen, schedule, srcs = _search_setup(settings, client, fake_yt)
    va = [{"name": "V.A.", "id": None}]
    cover = [{"name": "Crimson Craftsman", "id": cid("cover")}]
    fake_yt.searches["THE IDOLM@STER"] = [
        item("MPREb_va", "THE IDOLM@STER CINDERELLA MASTER NUMBER ONE!", kind="アルバム", artists=va),
        item("MPREb_cover", "THE IDOLM@STER CINDERELLA GIRLS Piano Works", kind="アルバム", artists=cover),
        item("MPREb_other", "Some Other Album", kind="アルバム", artists=va),
        item("MPREb_box", "THE IDOLM@STER オルゴール作品集", kind="アルバム", artists=va),
    ]
    fake_yt.albums["MPREb_va"] = album("MPREb_va", "THE IDOLM@STER CINDERELLA MASTER NUMBER ONE!", va, kind="アルバム")
    fake_yt.songs["v_MPREb_va"] = (NOW - timedelta(days=2)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_va"]
    assert releases[0].brand == "CINDERELLA"
    for bid in ("MPREb_cover", "MPREb_other", "MPREb_box"):
        assert seen.releases[bid]["s"] == "filtered"
    assert fake_yt.count("get_album") == 1  # junk rejected before any enrichment call


def test_search_hit_without_any_date_is_not_announced(settings, client, fake_yt):
    seen, schedule, srcs = _search_setup(settings, client, fake_yt)
    va = [{"name": "V.A.", "id": None}]
    fake_yt.searches["THE IDOLM@STER"] = [item("MPREb_nodate", "THE IDOLM@STER BEST", year=None, artists=va)]
    fake_yt.albums["MPREb_nodate"] = album("MPREb_nodate", "THE IDOLM@STER BEST", va, year=None, tracks=[])
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert releases == []
    assert seen.releases["MPREb_nodate"]["s"] == "stale"


def test_discovery_adds_idols_but_not_composers(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    idol = {"name": "芹沢あさひ (CV.田中有紀)", "id": cid("asahi")}
    composer = {"name": "作曲家", "id": cid("composer")}
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_d", "THE IDOLM@STER SHINY COLORS PR")]
    fake_yt.albums["MPREb_d"] = album(
        "MPREb_d",
        "THE IDOLM@STER SHINY COLORS PR",
        [{"name": "ストレイライト", "id": UNIT.id}, composer],
        tracks=[{"title": "t", "videoId": "v1", "videoType": "MUSIC_VIDEO_TYPE_ATV", "artists": [idol, composer]}],
    )
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert len(releases) == 1
    assert set(seen.auto_artists) == {cid("asahi")}
    assert seen.auto_artists[cid("asahi")]["kind"] == "idol"
    # auto-discovered channels are polled from the next run on, in strict mode
    watch = merge_watchlist([UNIT], seen)
    assert watch[cid("asahi")].strict and watch[cid("asahi")].auto


def test_missing_tab_and_vanished_tab(settings, client, fake_yt):
    srcs = [s for s in artist_sources(settings, [UNIT]) if s.tab == "albums"]
    seen, schedule = SeenState(), ScheduleState()
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_cat", "catalog", year=2019)]
    det = seed_all(settings, client, seen, schedule, [UNIT], artist_sources(settings, [UNIT]))
    entry = schedule.sources[f"{UNIT.id}:albums"]  # no albums tab -> KeyError, twice
    assert entry["missing"] is True and det.report.failures == 0
    assert f"{UNIT.id}:albums" in seen.baselined and f"{UNIT.id}:albums" in seen.missing_tabs  # empty baseline

    # the tab appears later with a first album that went live since: it is announced
    fake_yt.tabs[(UNIT.id, "albums")] = [item("MPREb_first", "1st album", kind="アルバム")]
    fake_yt.albums["MPREb_first"] = album("MPREb_first", "1st album", [{"name": "ストレイライト", "id": UNIT.id}], kind="アルバム")
    fake_yt.songs["v_MPREb_first"] = (NOW + timedelta(hours=12)).isoformat()
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, now=NOW + timedelta(days=1))
    assert [r.browse_id for r in releases] == ["MPREb_first"]

    # a tab that had items and now raises KeyError is a breakage, not a missing tab
    fake_yt.tabs[(UNIT.id, "albums")] = KeyError("contents")
    schedule.sources[f"{UNIT.id}:albums"] = {"count": 5, "last": "2026-12-01T00:00:00Z"}
    det, _ = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.failures == 1


def test_empty_list_after_non_empty_is_a_failure_and_keeps_state(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {UNIT.id: [item("MPREb_a", "a")]})
    fake_yt.tabs[(UNIT.id, "singles")] = []
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert det.report.failures == 1 and releases == []
    assert schedule.sources[f"{UNIT.id}:singles"]["count"] == 1


def test_new_source_baseline_does_not_swallow_a_candidate(settings, client, fake_yt):
    """A release first seen on a baselined source must not be silenced by a new source in the same run."""
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT], {})
    newcomer = artist(9, "Team.Sol", kind="unit")
    shared = item("MPREb_both", "HOPEFUL FE@THERS -Sol-")
    fake_yt.tabs[(newcomer.id, "singles")] = [shared]  # newcomer is not baselined yet
    fake_yt.tabs[(UNIT.id, "singles")] = [shared]
    fake_yt.albums["MPREb_both"] = album("MPREb_both", "HOPEFUL FE@THERS -Sol-", [{"name": "Team.Sol", "id": newcomer.id}])
    srcs = [s for s in artist_sources(settings, [newcomer, UNIT]) if s.tab == "singles"]  # newcomer polled first
    _, releases = run(settings, client, seen, schedule, [newcomer, UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_both"]


def test_seed_mode_baselines_everything(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_s", "s")]
    _, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs, seed=True)
    assert releases == [] and seen.releases["MPREb_s"]["s"] == "baseline"


def test_enrich_budget_defers_without_marking(settings, client, fake_yt):
    seen, schedule, srcs = _baselined(settings, client, fake_yt, [UNIT], {})
    settings.max_enrich_per_run = 1
    fake_yt.tabs[(UNIT.id, "singles")] = [item("MPREb_1", "one"), item("MPREb_2", "two")]
    fake_yt.albums["MPREb_1"] = album("MPREb_1", "one", [{"name": "ストレイライト", "id": UNIT.id}])
    fake_yt.albums["MPREb_2"] = album("MPREb_2", "two", [{"name": "ストレイライト", "id": UNIT.id}])
    det, releases = run(settings, client, seen, schedule, [UNIT], sources=srcs)
    assert [r.browse_id for r in releases] == ["MPREb_1"]
    assert seen.releases["MPREb_2"]["s"] == "retry" and det.report.stats["deferred"] == 1
