from __future__ import annotations

import json
import shutil

import pytest

from conftest import ROOT, FakeYT, album, cid, item

import imas_ytm.cli as cli
from imas_ytm.ytm_client import YTMClient

UNIT_ID = cid(1)


class RecordingWebhook:
    instances: list["RecordingWebhook"] = []

    def __init__(self, url, **kw):
        self.url = url
        self.sent = []
        RecordingWebhook.instances.append(self)

    def send(self, *, content=None, embeds=None, allow_mentions=False):
        self.sent.append({"content": content, "embeds": embeds})


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    shutil.copy(ROOT / "config" / "settings.toml", config / "settings.toml")
    text = (config / "settings.toml").read_text(encoding="utf-8").replace("request_interval_sec = 0.7", "request_interval_sec = 0")
    (config / "settings.toml").write_text(text, encoding="utf-8")
    (config / "artists.json").write_text(
        json.dumps({"artists": [{"id": UNIT_ID, "name": "ストレイライト", "brand": "SHINY", "kind": "unit"}]}),
        encoding="utf-8",
    )
    fake = FakeYT()
    monkeypatch.setattr(cli, "_client", lambda settings: YTMClient(yt=fake, request_interval_sec=0, sleep=lambda s: None))
    RecordingWebhook.instances = []
    monkeypatch.setattr(cli, "DiscordWebhook", RecordingWebhook)
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/abc")
    monkeypatch.delenv("DISCORD_MENTION", raising=False)
    monkeypatch.delenv("DISCORD_ALERT_WEBHOOK_URL", raising=False)
    args = ["--config-dir", str(config), "--state-dir", str(tmp_path / "state")]
    return fake, args, tmp_path / "state"


def test_seed_then_notify_end_to_end(env):
    fake, args, state = env
    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_old", "old")]

    assert cli.main(args + ["run"]) == 0  # no state -> seed
    assert RecordingWebhook.instances[-1].sent == []  # the missing albums tab is confirmed next run
    assert cli.main(args + ["run"]) == 0  # seed continues
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is False and f"{UNIT_ID}:albums" in seen["missing_tabs"]
    assert seen["releases"]["MPREb_old"]["s"] == "baseline"
    start_msg = RecordingWebhook.instances[-1].sent
    assert len(start_msg) == 1 and "開始" in start_msg[0]["content"]

    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_new", "THE IDOLM@STER SHINY COLORS NEW"), item("MPREb_old", "old")]
    fake.albums["MPREb_new"] = album("MPREb_new", "THE IDOLM@STER SHINY COLORS NEW", [{"name": "ストレイライト", "id": UNIT_ID}])
    assert cli.main(args + ["run", "--all"]) == 0
    sent = RecordingWebhook.instances[-1].sent
    assert sent[0]["embeds"][0]["title"] == "THE IDOLM@STER SHINY COLORS NEW"
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["releases"]["MPREb_new"]["s"] == "notified" and seen["pending"] == []

    # nothing new: nothing sent
    assert cli.main(args + ["run", "--all"]) == 0
    assert RecordingWebhook.instances[-1].sent == []


def test_run_without_webhook_fails_fast_after_seed(env, monkeypatch):
    fake, args, state = env
    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_old", "old")]
    monkeypatch.delenv("DISCORD_WEBHOOK_URL")
    assert cli.main(args + ["run"]) == 0  # seeding works without a webhook
    assert cli.main(args + ["run"]) == 0  # (two runs: the missing albums tab is confirmed)
    assert cli.main(args + ["run"]) == cli.EXIT_CONFIG


def test_dry_run_saves_nothing(env, capsys):
    fake, args, state = env
    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_old", "old")]
    assert cli.main(args + ["run", "--dry-run"]) == 0
    assert not (state / "seen.json").exists()


def test_unhealthy_run_exits_nonzero_but_keeps_state(env):
    fake, args, state = env
    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_old", "old")]
    fake.tabs[(UNIT_ID, "albums")] = [item("MPREb_alb", "alb", kind="アルバム")]
    fake.searches = {}
    assert cli.main(args + ["run"]) == 0
    from imas_ytm.ytm_client import FetchError

    boom = FetchError("blocked")
    fake.tabs[(UNIT_ID, "singles")] = boom
    fake.tabs[(UNIT_ID, "albums")] = boom
    for q in cli.load_settings(ROOT / "config" / "settings.toml").search_queries:
        fake.searches[q] = boom
    assert cli.main(args + ["run", "--all"]) == cli.EXIT_UNHEALTHY
    assert (state / "seen.json").exists()


def _set_run_minutes(args, minutes):
    config = args[args.index("--config-dir") + 1]
    path = __import__("pathlib").Path(config) / "settings.toml"
    text = path.read_text(encoding="utf-8")
    import re

    path.write_text(re.sub(r"max_run_minutes = [0-9.]+", f"max_run_minutes = {minutes}", text), encoding="utf-8")


def test_unfinished_seed_resumes_and_announces_start_once(env):
    fake, args, state = env
    fake.tabs[(UNIT_ID, "singles")] = [item("MPREb_old", "old")]
    _set_run_minutes(args, 0)  # time budget already used up: nothing gets polled
    assert cli.main(args + ["run"]) == 0
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is True and not seen["baselined"]
    assert RecordingWebhook.instances[-1].sent == []  # no start message yet

    _set_run_minutes(args, 20)
    assert cli.main(args + ["run"]) == 0  # resumes the seed
    assert cli.main(args + ["run"]) == 0  # confirms the missing albums tab
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is False and seen["releases"]["MPREb_old"]["s"] == "baseline"
    assert "開始" in RecordingWebhook.instances[-1].sent[0]["content"]


def test_failed_seed_posts_no_start_message(env):
    fake, args, state = env
    from imas_ytm.ytm_client import FetchError

    boom = FetchError("blocked")
    fake.tabs[(UNIT_ID, "singles")] = boom
    fake.tabs[(UNIT_ID, "albums")] = boom
    for q in cli.load_settings(ROOT / "config" / "settings.toml").search_queries:
        fake.searches[q] = boom
    assert cli.main(args + ["run"]) == cli.EXIT_UNHEALTHY
    assert RecordingWebhook.instances[-1].sent == []
    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert seen["seeding"] is True
