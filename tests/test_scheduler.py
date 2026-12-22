from __future__ import annotations

from datetime import timedelta

from conftest import NOW, artist

from imas_ytm.scheduler import build_sources, interval_minutes, select_due
from imas_ytm.state import ScheduleState, iso

GROUP = artist(1, "unit", kind="unit")
SOLO = artist(2, "idol", kind="idol")
OFF = artist(3, "off", kind="idol", poll=False)


def test_build_sources_skips_non_polled(settings):
    keys = [s.key for s in build_sources([GROUP, SOLO, OFF], settings)]
    assert f"{GROUP.id}:singles" in keys and f"{SOLO.id}:albums" in keys
    assert not any(k.startswith(OFF.id) for k in keys)
    assert "search:THE IDOLM@STER" in keys


def test_intervals_by_tier(settings):
    srcs = {s.key: s for s in build_sources([GROUP, SOLO], settings)}
    g = srcs[f"{GROUP.id}:singles"]
    s = srcs[f"{SOLO.id}:albums"]
    assert interval_minutes(g, {}, settings, NOW) == 30  # unknown year -> active
    assert interval_minutes(g, {"latest_year": 2019}, settings, NOW) == 240
    assert interval_minutes(s, {"latest_year": 2026}, settings, NOW) == 1440
    # an idol without an albums tab may debut there: checked at the dormant pace, not weekly
    assert interval_minutes(s, {"missing": True}, settings, NOW) == 2880
    g_albums = srcs[f"{GROUP.id}:albums"]
    assert interval_minutes(g_albums, {"missing": True}, settings, NOW) == 720  # a unit's first album


def test_due_with_slack_and_priority(settings):
    srcs = build_sources([GROUP, SOLO], settings)
    sched = ScheduleState()
    for s in srcs:
        sched.get(s.key)["last"] = iso(NOW - timedelta(minutes=22))
        sched.get(s.key)["latest_year"] = 2026
    due = [s.key for s in select_due(srcs, sched, settings, NOW, max_calls=None)]
    # 30-min group singles source is due 22 min later (10 min slack); 60-min albums and solo sources are not
    assert due == [f"{GROUP.id}:singles"]


def test_budget_prefers_groups(settings):
    srcs = build_sources([SOLO, GROUP], settings)
    due = select_due(srcs, ScheduleState(), settings, NOW, max_calls=2)
    assert all(s.is_group for s in due)
    assert len(due) == 2


def test_force_all_ignores_schedule(settings):
    srcs = build_sources([GROUP, SOLO], settings)
    sched = ScheduleState()
    for s in srcs:
        sched.get(s.key)["last"] = iso(NOW)
    assert len(select_due(srcs, sched, settings, NOW, max_calls=None, force_all=True)) == len(srcs)
