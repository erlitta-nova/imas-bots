"""Collaborations with other artists, and songs whose idols are not linked to their channels."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import NOW, ROOT, album, artist, item
from test_blocked_retry import switch
from test_detector import UNIT, _baselined, run
from test_hardening import cli_env, tab_sources  # noqa: F401
from test_round4 import clock, finish_seed, give_everyone_a_catalog, load  # noqa: F401

from imas_ytm.config import load_artists, load_settings
from imas_ytm.relevance import IdolNames, idol_brands, is_full_name, search_result_is_imas, strict_release_is_imas
from imas_ytm.scheduler import build_sources, idol_searches, interval_minutes, select_due
from imas_ytm.state import ScheduleState

UME = artist(900, "花海佑芽", brand="GAKUEN", kind="idol", poll=False)
TERU = artist(901, "天道 輝 (CV.仲村宗悟)", brand="SideM", kind="idol")
HARUKA = artist(902, "天海春香 (CV.中村繪里子)", brand="765AS", kind="idol")
LABEL = artist(903, "Bandai Namco Game Music", brand="SERIES", kind="brand", strict=True)
IDOLS = [UME, TERU, HARUKA]
CAMELLIA = {"name": "かめりあ", "id": "UCcamellia"}
QUERY = "アイドルマスター"
DON = "どんどこ🥁どんタスティック!!!（feat. 花海佑芽）"


@pytest.fixture(scope="module")
def real():
    settings = load_settings(ROOT / "config" / "settings.toml")
    artists = load_artists(ROOT / "config" / "artists.json")
    return settings, IdolNames(settings, artists), {a.id for a in artists}


@pytest.mark.parametrize("title,artists,idols", [
    # real ones
    (DON, [("かめりあ", "UCx"), ("太鼓の達人", "UCy")], ["花海佑芽"]),
    ("SYMPHONY", [("天海春香", None), ("島村卯月", None), ("春日未来", None)], ["天海春香", "島村卯月", "春日未来"]),
    ("Binary Star", [("三浦あずさ (CV: たかはし智秋)", None), ("秋月律子 (CV: 若林直美)", None)], ["三浦あずさ", "秋月律子"]),
    ("POPLINKS TUNE!!!!!", [("天海春香、島村卯月、春日未来、天道 輝、櫻木真乃 from THE IDOLM@STER POPLINKS", None)],
     ["天海春香", "島村卯月", "春日未来", "天道輝", "桜木真乃"]),
    ("碧空ノ一路", [("脇山珠美 (CV: 嘉山未紗)", "UCz")], ["脇山珠美"]),
    ("おめざめめーめー", [("遊佐こずえ (CV: 花谷麻妃)", None)], ["遊佐こずえ"]),  # (no channel of her own is watched)
    ("春と光", [("初星学園", "UCieSasSDeMIP4m5xGNIwT1Q"), ("花海佑芽", "UCBAerC0-LzusY7ysLr_Lerw")], ["花海佑芽"]),
    # variants
    ("Song (ft. 天道輝 & 花海佑芽)", [("someone", "UCx")], ["天道輝", "花海佑芽"]),
    ("Song × 天海 春香", [("someone", "UCx")], ["天海春香"]),
    ("Ｓｏｎｇ（ｆｅａｔ．宮本ﾌﾚﾃﾞﾘｶ）", [("someone", "UCx")], ["宮本フレデリカ"]),
    ("Song", [("天海春香", "UCa"), ("花海佑芽", "UCb")], ["天海春香", "花海佑芽"]),
    ("Song", [("天海春香", None)], ["天海春香"]),
    ("Song", [("かめりあ", "UCx"), ("花海佑芽", "UCBAerC0-LzusY7ysLr_Lerw")], ["花海佑芽"]),  # (her own channel)
    ("Song", [("かめりあ", "UCx"), ("Ume Hanami", "UCBAerC0-LzusY7ysLr_Lerw")], ["花海佑芽"]),
    ("Song", [("ロコ (CV.中村温姫)、ジュリア (CV.愛美)", None)], ["ジュリア", "ロコ"]),
    ("Song", [("エミリー スチュアート", None)], ["エミリースチュアート"]),
    ("Song (feat. イヴ＝サンタクロース)", [("someone", "UCx")], ["イヴサンタクロース"]),
    ("夏祭りfeat.花海佑芽(CV.松田彩音)", [("someone", "UCx")], ["花海佑芽"]),
    ("Song (feat. 花海佑芽と花海咲季)", [("someone", "UCx")], ["花海佑芽", "花海咲季"]),
    ("DISCOVERY COVERAGE (feat. 花海佑芽)", [("someone", "UCx")], ["花海佑芽"]),
    ("花海佑芽 × かめりあ「夏祭り」", [("someone", "UCx")], ["花海佑芽"]),
    ("花海佑芽 × かめりあ「Stay with me」", [("someone", "UCx")], ["花海佑芽"]),
    ("LOVE☆AI", [("大和亜季 (CV: 村中 知)", None)], ["大和亜季"]),  # (her credit is beyond doubt)
    ("カバーガール", [("大和亜季", None)], ["大和亜季"]),
    ("リカバー", [("大和亜季", None)], ["大和亜季"]),
    ("Song", [("天海春香", None), ("Ai Otsuka", "UCx")], ["天海春香"]),
    ("Song (feat. 城ケ崎美嘉, 桜木真乃, 黒崎ちとせ)", [("someone", "UCx")], ["城ケ崎美嘉", "桜木真乃", "黒崎ちとせ"]),
    ("Song", [("宮本ﾌﾚﾃﾞﾘｶ（ＣＶ：髙野麻美）", "UCz")], ["宮本フレデリカ"]),
    # real ones of others
    ("Fighting My Way(カラオケ) [原曲歌手:初星学園 & 花海咲季]", [("歌っちゃ王", "UCx")], []),
    ("世界一可愛い私（カラオケ）[藤田ことね]", [("カラオケまねきねこ", "UCx")], []),
    ("ライラ", [("LONGMAN", "UCx")], []),
    ("運命の残光", [("ピエール・ヒライシ", "UCx")], []),
    ("ストレイライト (Retune)", [("LYRA", "UCx")], []),
    ("シャニムニ花火（feat. ピノキオピー）", [("太鼓の達人", "UCy")], []),
    # namesakes, covers
    ("演歌", [("関裕美", "UCenka")], []),
    ("Song (feat. 関裕美子)", [("someone", "UCx")], []),
    ("Song (feat. 大関裕美)", [("someone", "UCx")], []),
    ("花海佑芽", [("someone", "UCx")], []),  # (a title alone tells nothing)
    ("Song feat. 天海春香 (cover)", [("someone", "UCx")], []),
    ("Song feat. 天海春香 [AI]", [("someone", "UCx")], []),
    ("夏祭り (feat. AI天海春香)", [("someone", "UCx")], []),
    ("夏祭り (feat. 天海春香 AIボイス)", [("someone", "UCx")], []),
    ("SYMPHONY (AI Cover)", [("天海春香", None)], []),
    ("SYMPHONY COVER", [("天海春香", None)], []),
    ("夏祭り (ピアノカバー) feat. 天海春香", [("someone", "UCx")], []),
    ("GO MY WAY!! オリジナルカバー", [("天海春香", None)], []),
    ("カバーソング feat. 天海春香", [("someone", "UCx")], []),
    ("ディスカバー・ミー！", [("天海春香", None)], ["天海春香"]),
    ("READY!!", [("天海春香 AI", None)], []),
    ("READY!! (feat. 天海春香) 弾いてみた", [("someone", "UCx")], []),
    ("夏祭り", [("ロコ", None)], []),
    ("夏祭り", [("レトラ", None)], []),
    ("Song", [("someone", "UCx"), ("siqlo", "UCBAerC0-LzusY7ysLr_Lerw")], []),  # (merged into her channel)
    ("天海春香 / Song (feat. someone)", [("someone", "UCx")], []),
    ("Song (feat. 天海春香) オルゴール", [("someone", "UCx")], []),
    ("Song", [("天海春香", None), ("someone", "UCS6PKU9iXo9LmAcCRQN-j0g")], []),
])
def test_idols_taking_part_in_a_release(real, title, artists, idols):
    settings, names, known = real
    credits = [{"name": n, "id": i} for n, i in artists]
    assert names.of(settings, title, credits) == idols
    assert search_result_is_imas(settings, title, credits, known, names) is bool(idols)
    assert strict_release_is_imas(settings, title, credits, "UClabel", known, names) is bool(idols)


@pytest.mark.parametrize("name,full", [
    ("天道 輝", True), ("関裕美", True), ("宮本フレデリカ", True), ("エミリー スチュアート", True), ("メアリー・コクラン", True),
    ("アスラン＝ベルゼビュート Ⅱ世", True), ("ロコ", False), ("ナターリア", False), ("詩花", False), ("takafujinasu", False),
    ("プロデューサーさん", False), ("Takafuji Nasu", False),
])
def test_full_names(name, full):
    assert is_full_name(name) is full


def test_every_idol_is_known(real):
    settings, names, _ = real
    assert len(settings.idols) == 343 and {"高垣 楓", "樋口 円香", "遊佐 こずえ", "眉見 鋭心", "音無 小鳥"} <= set(settings.idols)
    single = {n for n in settings.idols if not is_full_name(n)}
    assert single == {"アナスタシア", "クラリス", "ケイト", "ナターリア", "ヘレン", "ライラ", "ジュリア", "ロコ", "ピエール", "レトラ",
                      "玲音", "詩花", "亜夜"}
    queries = [s.query for s in idol_searches(load_artists(ROOT / "config" / "artists.json"), settings)]
    assert len(queries) == len(set(queries)) == 330 and set(settings.idols) - single == set(queries)


def test_no_idol_at_all(settings):
    assert IdolNames(settings, []).of(settings, DON, [CAMELLIA]) == []


def test_idols_the_bot_added_itself_are_no_idols_by_name(settings):
    """(The other singer of a crossover: every release of hers would pass for IM@S.)"""
    guest = replace(artist(910, "高坂穂乃果 (CV.新田恵海)", kind="idol", strict=True), auto=True)
    assert idol_brands(settings, [guest, UME]) == {"花海佑芽": "GAKUEN"}
    assert IdolNames(settings, [guest]).of(settings, "Song", [{"name": guest.name, "id": guest.id}]) == []


@pytest.mark.parametrize("named,brand", [
    (["天海春香"], "765AS"), (["天海春香", "島村卯月", "春日未来"], "SERIES"), (["天海春香", "如月千早", "島村卯月"], "765AS"),
    (["花海佑芽"], "GAKUEN"), (["ロコ"], "MILLION"), ([], None),
])
def test_brand_of_a_collaboration(real, named, brand):
    assert real[1].brand(named) == brand


def test_label_accepts_a_watched_channel_only_under_its_name(real):
    settings, names, known = real
    label = {"name": "Bandai Namco Game Music", "id": "UC20fWjXikdp2u3O2KGpmVVw"}
    for name, ok in (("初星学園", True), ("someone merged", False)):
        assert strict_release_is_imas(
            settings, "Boss Battle", [label, {"name": name, "id": "UCieSasSDeMIP4m5xGNIwT1Q"}], label["id"], known, names) is ok


def test_searches_for_idols(settings):
    twice = artist(904, "天海春香(CV:中村繪里子)", kind="idol")
    settings.search_idol_names = True
    found = idol_searches([*IDOLS, twice, UNIT], settings)
    assert [s.key for s in found] == ["search:花海佑芽", "search:天道 輝", "search:天海春香"]  # (polled or not, once each)
    assert all(s.cost(settings) == 1 and not s.is_group for s in found)
    assert {interval_minutes(s, {}, settings, NOW) for s in found} == {720}
    assert [s.key for s in build_sources(IDOLS, settings) if s.kind == "search"][-3:] == [s.key for s in found]
    settings.search_queries = ["天海春香"]
    assert "search:天海春香" not in [s.key for s in idol_searches(IDOLS, settings)]
    settings.search_idol_names = False
    assert idol_searches(IDOLS, settings) == []


@pytest.mark.parametrize("interval, hours", [(720, [0, 12, 24, 36, 48]), (1440, [0, 24, 48]), (2880, [0, 48])])
def test_idols_are_searched_for_from_the_turn_of_the_japanese_day(settings, interval, hours):
    """Songs come out at 0:00: found soon, their play counts still show that they are new."""
    settings.search_idol_names, settings.intervals["search_idol"] = True, interval
    ume = idol_searches([UME], settings)[0]
    midnight = datetime(2026, 12, 8, tzinfo=timezone(timedelta(hours=9)))
    midnight += timedelta(days=midnight.toordinal() % 2)  # (every other day is counted from day 0)
    schedule = ScheduleState()
    schedule.get(ume.key).update(last=(midnight - timedelta(minutes=30)).isoformat(), errors=0)
    due = []
    for half in range(98):
        now = midnight + timedelta(minutes=30 * half + 2)
        if select_due([ume], schedule, settings, now, max_calls=None):
            schedule.get(ume.key).update(last=now.isoformat())
            due.append(half / 2)
    assert due == hours


@pytest.mark.parametrize("errors, hour, tries", [(1, 0, {30: False, 60: True}), (3, 3, {60: False, 210: False, 240: True})])
def test_failed_idol_search_is_tried_again_later_and_later(settings, errors, hour, tries):
    settings.search_idol_names = True
    ume = idol_searches([UME], settings)[0]
    schedule = ScheduleState()
    failed = datetime(2026, 12, 9, hour, 2, tzinfo=timezone(timedelta(hours=9)))
    schedule.get(ume.key).update(last=failed.isoformat(), errors=errors)
    assert {m: bool(select_due([ume], schedule, settings, failed + timedelta(minutes=m), max_calls=None)) for m in tries} == tries


def test_new_idol_searches_do_not_hold_up_the_channels(settings):
    settings.search_idol_names = True
    many = [artist(1000 + n, f"天海春{chr(0x4E00 + n)}", kind="idol", poll=False) for n in range(50)]
    schedule = ScheduleState()
    srcs = build_sources([UNIT, *many], settings)
    for s in srcs:
        if s.kind == "artist":
            schedule.get(s.key).update(last=(NOW - timedelta(minutes=25 if s.tab == "singles" else 55)).isoformat(), latest_year=2026)
    due = select_due(srcs, schedule, settings, NOW, max_calls=5)
    assert {s.key for s in due if s.kind == "artist"} == {f"{UNIT.id}:singles", f"{UNIT.id}:albums"}


@pytest.fixture
def watched(settings, client, fake_yt):
    """Upload times are refused; ``poll(hours)`` polls the idols' searches and the label's tabs."""
    settings.search_idol_names = True
    people = [UNIT, *IDOLS, LABEL]
    seen, schedule, _ = _baselined(settings, client, fake_yt, [UNIT, LABEL], {})
    switch(fake_yt)
    sources = [*idol_searches(people, settings), *tab_sources(settings, [LABEL], "singles")]
    seen.baselined |= {s.key for s in sources}

    def poll(hours=0):
        det, releases = run(settings, client, seen, schedule, people, sources=sources, now=NOW + timedelta(hours=hours))
        return det, releases

    poll.seen = seen
    return poll


def _publish(fake_yt, bid, title, artists, *, search=None, label=False, plays="再生回数 12 回"):
    it = item(bid, title, artists=artists)
    if search:
        fake_yt.searches.setdefault(search, []).insert(0, it)
    if label:
        fake_yt.tabs[(LABEL.id, "singles")].insert(0, it)
    fake_yt.albums[bid] = album(bid, title, artists)
    for t in fake_yt.albums[bid]["tracks"]:
        t["views"] = plays


def test_collaboration_on_a_label_is_announced_under_the_idols_brand(watched, fake_yt):
    _publish(fake_yt, "MPREb_don", DON, [CAMELLIA, {"name": LABEL.name, "id": LABEL.id}], label=True)
    _publish(fake_yt, "MPREb_ost", "ACE COMBAT 8", [{"name": LABEL.name, "id": LABEL.id}], label=True)
    det, releases = watched()
    assert [(r.browse_id, r.brand) for r in releases] == [("MPREb_don", "GAKUEN")]
    assert watched.seen.releases["MPREb_ost"]["s"] == "filtered" and det.report.notices == []


def test_song_with_unlinked_idols_is_found_by_their_names(watched, fake_yt):
    credits = [{"name": "天海春香", "id": None}, {"name": "花海佑芽", "id": None}]
    _publish(fake_yt, "MPREb_sym", "SYMPHONY", credits, search="花海佑芽")
    _publish(fake_yt, "MPREb_sym", "SYMPHONY", credits, search="天海春香")
    _, releases = watched()
    assert [r.title for r in releases] == ["SYMPHONY"] and watched(24)[1] == []


def test_hits_of_other_artists_leave_no_trace(watched, fake_yt):
    """(Hundreds of them: they would only swell the state file.)"""
    for n, year in enumerate((2026, 2025, 2012)):
        fake_yt.searches.setdefault("花海佑芽", []).append(item(f"MPREb_x{n}", "unrelated", year=year, artists=[CAMELLIA]))
    before = dict(watched.seen.releases)
    det, releases = watched()
    assert releases == [] and watched.seen.releases == before and det.report.enrich_attempts == 0


def test_first_search_for_an_idol_records_no_other_artists(watched, fake_yt, settings):
    watched.seen.baselined.discard("search:花海佑芽")
    fake_yt.searches["花海佑芽"] = [item("MPREb_x", "unrelated", year=2012, artists=[CAMELLIA]),
                                  item("MPREb_o", "THE IDOLM@STER 花海佑芽", year=2012, artists=[])]
    watched()
    assert "MPREb_x" not in watched.seen.releases and watched.seen.releases["MPREb_o"]["s"] == "baseline"
    assert "search:花海佑芽" in watched.seen.baselined


@pytest.mark.parametrize("plays, on_top, told_at", [
    ("再生回数 12 回", False, 0), ("再生回数 12 回", True, 1),  # (judged before the others: they may be a catalog)
    ("再生回数 50万 回", False, 13), ("再生回数 50万 回", True, 13),
])
def test_first_poll_of_a_label_does_not_hide_the_collaboration(watched, fake_yt, plays, on_top, told_at):
    """(Its other releases are many, but none is an IM@S release: no catalog was merged into it.)"""
    watched.seen.baselined.discard(f"{LABEL.id}:singles")
    watched.seen.mark("MPREb_o0", title="turned down before", status="filtered", via="search:x", when=NOW - timedelta(days=40))
    own = [{"name": LABEL.name, "id": LABEL.id}]
    names = [("MPREb_don", DON, [CAMELLIA, *own]), *((f"MPREb_o{n}", f"soundtrack {n}", own) for n in range(8))]
    for bid, title, artists in reversed(names) if on_top else names:
        _publish(fake_yt, bid, title, artists, label=True, plays=plays)
    told = {h: [(r.browse_id, bool(r.caution)) for r in watched(h)[1]] for h in (0, 1, 13)}
    assert {h: t for h, t in told.items() if t} == {told_at: [("MPREb_don", told_at == 13)]}


def test_first_poll_counts_what_a_search_turned_down_before(watched, fake_yt):
    """(It is judged again by the rules of the channel, after the collaboration above it.)"""
    watched.seen.baselined.discard(f"{LABEL.id}:singles")
    for n in range(3):
        _publish(fake_yt, f"MPREb_o{n}", f"soundtrack {n}", [{"name": LABEL.name, "id": LABEL.id}], label=True)
    watched.seen.mark("MPREb_o0", title="soundtrack 0", status="filtered", via="search:x", when=NOW - timedelta(days=40))
    _publish(fake_yt, "MPREb_don", DON, [CAMELLIA], label=True)
    assert watched()[1] == [] and [r.browse_id for r in watched(1)[1]] == ["MPREb_don"]


def test_many_idol_songs_on_the_first_poll_of_a_label_are_recorded_silently(watched, fake_yt):
    watched.seen.baselined.discard(f"{LABEL.id}:singles")
    for n in range(4):
        _publish(fake_yt, f"MPREb_c{n}", f"song {n} (feat. 花海佑芽)", [CAMELLIA], label=True, plays="再生回数 50万 回")
    assert [watched(h)[1] for h in (0, 13, 26)] == [[], [], []]


def test_doubtful_songs_of_many_idols_are_told_over_several_runs(watched, fake_yt, settings):
    """(The first day: every missed song of the year turns up at once.)"""
    for n in range(7):
        idol = ("花海佑芽", "天道 輝", "天海春香")[n % 3]
        _publish(fake_yt, f"MPREb_{n}", f"song {n}", [{"name": idol, "id": None}], search=idol, plays="再生回数 5万 回")
    assert watched()[1] == []
    told = [[r.browse_id for r in watched(h)[1]] for h in (13, 15.5)]
    assert [len(t) for t in told] == [5, 2] and len({b for t in told for b in t}) == 7


def test_song_named_like_one_of_the_labels_catalog_is_new(watched, fake_yt):
    watched.seen.mark("MPREb_l1", title="Spark", status="baseline", via=f"{LABEL.id}:singles", when=NOW - timedelta(days=9))
    watched.seen.mark("MPREb_l2", title="Spark", status="filtered", via="search:x", when=NOW - timedelta(days=9))
    _publish(fake_yt, "MPREb_sp", "Spark", [{"name": "天海春香", "id": None}], search="天海春香")
    assert [r.browse_id for r in watched()[1]] == ["MPREb_sp"]


def test_channel_of_an_idol_is_added_from_her_song_but_not_her_guests(watched, fake_yt):
    own, guest = "UC1c4RJJf3tUgl7TkbU2HU0B", "UC1c4RJJf3tUgl7TkbU2HU0C"
    _publish(fake_yt, "MPREb_k", "ジュビリー", [{"name": "天海春香 (CV.中村繪里子)", "id": own},
                                          {"name": "高坂穂乃果 (CV.新田恵海)", "id": guest}], search="天海春香")
    assert len(watched()[1]) == 1 and set(watched.seen.auto_artists) == {own}


def test_waiting_hit_of_an_idol_search_is_judged_again(watched, fake_yt):
    _publish(fake_yt, "MPREb_pop", "SYMPHONY", [{"name": "天海春香", "id": None}], search="天海春香", plays="再生回数 5万 回")
    assert watched()[1] == [] and watched.seen.releases["MPREb_pop"]["s"] == "retry"
    fake_yt.searches.clear()  # (it drifted out of the hits)
    _, releases = watched(13)
    assert [bool(r.caution) for r in releases] == [True]


def test_searches_without_hits_are_not_unread_sources(cli_env):
    """The start message counts the sources that could not be read: a search for an idol often finds nothing."""
    fake, args, state = cli_env
    give_everyone_a_catalog(fake)
    config = Path(args[args.index("--config-dir") + 1])
    (config / "idols.json").write_text((ROOT / "config" / "idols.json").read_text(encoding="utf-8"), encoding="utf-8")
    finish_seed(args, state)
    seen = load(state)
    assert f"search:{QUERY}" in seen["silent_first"]  # (an ordinary search without a hit is broken)
    assert "search:天海 春香" not in {*seen["silent_first"], *seen["baselined"]}
