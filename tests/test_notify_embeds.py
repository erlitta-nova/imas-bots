from __future__ import annotations

from datetime import timedelta

import pytest
import requests

from conftest import NOW

from imas_ytm.embeds import batch_embeds, build_embed, embed_size, escape_md
from imas_ytm.models import Release, Track, extract_year
from imas_ytm.notify import collect_outbox, deliver
from imas_ytm.state import SeenState, iso
from imas_ytm.webhook import DiscordWebhook, WebhookError


def rel(n: int, **kw) -> Release:
    base = dict(
        browse_id=f"MPREb_{n}",
        title=f"Release {n}",
        kind="シングル",
        year=2026,
        artists=[{"name": "ストレイライト", "id": "UC_9lRSEV-FmR2w67H7kURrA"}],
        brand="SHINY",
        track_count=1,
        tracks=[Track(title="t", duration="3:00")],
        detected_at=iso(NOW),
        source="UC:singles",
        source_name="ストレイライト",
    )
    base.update(kw)
    return Release(**base)


class FakeWebhook:
    def __init__(self, fail: Exception | None = None):
        self.sent: list[dict] = []
        self.fail = fail

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        if self.fail:
            raise self.fail
        self.sent.append({"content": content, "embeds": embeds, "allow_mentions": allow_mentions})


def test_extract_year_variants():
    assert extract_year({"views": "2026年"}) == 2026
    assert extract_year({"type": "2024年"}) == 2024
    assert extract_year({"year": "2025"}) == 2025
    assert extract_year({"views": "再生回数 2026 回"}) is None
    assert extract_year({"type": "シングル"}) is None


def test_escape_md():
    assert escape_md("*(Asterisk)") == "\\*(Asterisk)"
    assert escape_md("a_b|c") == "a\\_b\\|c"


def test_embed_limits_and_track_truncation(settings):
    tracks = [Track(title="とても長い曲名" * 10, duration="4:00") for _ in range(60)]
    e = build_embed(rel(1, title="T" * 400, tracks=tracks, track_count=60), settings)
    assert len(e["title"]) <= 256
    value = e["fields"][0]["value"]
    assert len(value) <= 1024 and value.endswith("曲") and "…ほか" in value
    assert e["color"] == 0x8DBBFF
    assert e["image"]["url"] if e.get("image") else True


def test_compilation_shows_track_artists(settings):
    r = rel(2, artists=[{"name": "V.A.", "id": None}], tracks=[Track(title="Song", artists=["佐久間まゆ (CV:牧野由依)"])])
    e = build_embed(r, settings)
    assert "佐久間まゆ" in e["fields"][0]["value"]
    assert "url" not in e["author"]


def test_batches_respect_count_and_size(settings):
    pairs = [(i, build_embed(rel(i), settings)) for i in range(23)]
    batches = batch_embeds(pairs)
    assert [len(b) for b in batches] == [10, 10, 3]
    big = [(i, {"title": "x" * 256, "description": "d" * 2500}) for i in range(5)]
    for b in batch_embeds(big):
        assert sum(embed_size(e) for _, e in b) <= 6000


def test_deliver_success_marks_notified(settings):
    seen = SeenState()
    seen.mark("MPREb_1", title="x", status="pending", via="s", when=NOW)
    hook = FakeWebhook()
    out, dropped = collect_outbox(seen, [rel(1)], NOW)
    res = deliver(out, seen, settings, hook, NOW, mention="<@&1>", dropped=dropped)
    assert res.sent == ["MPREb_1"] and seen.pending == []
    assert seen.releases["MPREb_1"]["s"] == "notified"
    assert hook.sent[0]["content"] == "<@&1>" and hook.sent[0]["allow_mentions"] is True


def test_deliver_failure_queues_and_retries(settings):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1), rel(2)], NOW)
    res = deliver(out, seen, settings, FakeWebhook(fail=WebhookError("boom")), NOW)
    assert res.error and set(res.queued) == {"MPREb_1", "MPREb_2"}
    snapshot = list(seen.pending)

    later = NOW + timedelta(minutes=30)
    out, _ = collect_outbox(seen, [rel(3)], later)
    assert [r.browse_id for r in out] == ["MPREb_1", "MPREb_2", "MPREb_3"]
    res = deliver(out, seen, settings, FakeWebhook(fail=WebhookError("boom")), later)
    assert seen.pending[:2] == snapshot  # unchanged entries: no seen.json commit on every failed run
    assert seen.pending[0]["queued_at"] == iso(NOW) and seen.pending[2]["queued_at"] == iso(later)

    out, _ = collect_outbox(seen, [], later)
    hook = FakeWebhook()
    deliver(out, seen, settings, hook, later)
    assert seen.pending == [] and len(hook.sent[0]["embeds"]) == 3


def test_overflow_stays_queued(settings):
    settings.max_notifications_per_run = 2
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(i) for i in range(5)], NOW)
    res = deliver(out, seen, settings, FakeWebhook(), NOW)
    assert len(res.sent) == 2 and len(seen.pending) == 3 and res.error is None


def test_old_pending_entries_are_dropped(settings):
    seen = SeenState()
    seen.pending = [{"release": rel(1).to_json(), "queued_at": iso(NOW - timedelta(days=20)), "attempts": 9}]
    out, dropped = collect_outbox(seen, [], NOW)
    assert out == [] and dropped == ["MPREb_1"]


def test_dry_run_does_not_touch_state(settings, capsys):
    seen = SeenState()
    out, _ = collect_outbox(seen, [rel(1)], NOW)
    deliver(out, seen, settings, None, NOW, dry_run=True)
    assert "Release 1" in capsys.readouterr().out
    assert seen.pending == [] and "MPREb_1" not in seen.releases


def test_deliver_requires_webhook_outside_dry_run(settings):
    with pytest.raises(ValueError):
        deliver([rel(1)], SeenState(), settings, None, NOW)


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.posts = 0

    def post(self, url, json=None, params=None, timeout=None):
        self.posts += 1
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


URL = "https://discord.com/api/webhooks/1/abc"


def test_webhook_retries_429_then_succeeds(monkeypatch):
    sleeps = []
    monkeypatch.setattr("imas_ytm.webhook.time.sleep", lambda s: sleeps.append(s))
    sess = FakeSession([FakeResponse(429, {"retry_after": 1.5}), FakeResponse(200, {"id": "1"})])
    DiscordWebhook(URL, session=sess).send(content="hi")
    assert sess.posts == 2 and sleeps == [1.5]


def test_webhook_404_is_permanent(monkeypatch):
    monkeypatch.setattr("imas_ytm.webhook.time.sleep", lambda s: None)
    sess = FakeSession([FakeResponse(404, {"message": "Unknown Webhook"})])
    with pytest.raises(WebhookError):
        DiscordWebhook(URL, session=sess).send(content="hi")
    assert sess.posts == 1


def test_webhook_network_error_retries(monkeypatch):
    monkeypatch.setattr("imas_ytm.webhook.time.sleep", lambda s: None)
    sess = FakeSession([requests.ConnectionError("x"), FakeResponse(204)])
    DiscordWebhook(URL, session=sess).send(content="hi")
    assert sess.posts == 2


def test_webhook_rejects_non_discord_url():
    with pytest.raises(ValueError):
        DiscordWebhook("https://example.com/hook")
