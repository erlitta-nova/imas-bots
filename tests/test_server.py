"""Running on a server of one's own: nothing is posted that cannot be recorded, and the scripts can be started."""

from __future__ import annotations

import json
import subprocess

import pytest

from conftest import ROOT, album, item
from test_detector import UNIT
from test_hardening import IDOLS, UNIT_CREDIT, RecordingWebhook, _unfinished_seed_state, cli_env  # noqa: F401
from test_round7 import ago

from imas_ytm import cli
from imas_ytm.config import load_settings
from imas_ytm.state import SeenState


@pytest.fixture
def server(cli_env, monkeypatch):  # noqa: F811
    fake, args, state = cli_env
    fake.tabs[(UNIT.id, "singles")] = [item("MPREb_new", "brand new"), item("MPREb_cat", "catalog", year=2019)]
    for a in IDOLS:
        fake.tabs[(a.id, "singles")] = [item(f"MPREb_cat_{a.id}", "catalog", year=2019)]
    fake.tabs[(UNIT.id, "albums")] = [item("MPREb_ualb", "unit album", year=2019)]
    fake.albums["MPREb_new"] = album("MPREb_new", "brand new", UNIT_CREDIT)
    _unfinished_seed_state(state, load_settings(ROOT / "config" / "settings.toml").search_queries, extra={"seeding": False})
    now = cli.utcnow()
    fake.songs["v_MPREb_new"] = now.isoformat()
    return fake, args, state


def posted():
    return [e["title"] for hook in RecordingWebhook.instances for m in hook.sent for e in m["embeds"] or []]


def test_nothing_is_posted_that_cannot_be_recorded(server, monkeypatch):
    """(On a full disk every run would post the same release again.)"""
    fake, args, state = server
    save = SeenState.save

    def full(self, path):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(SeenState, "save", full)
    for _ in range(2):
        with pytest.raises(OSError):
            cli.main([*args, "run", "--all"])
    assert posted() == []
    monkeypatch.setattr(SeenState, "save", save)
    assert cli.main([*args, "run", "--all"]) == 0
    assert posted() == ["brand new"] and sorted(p.name for p in state.iterdir()) == ["schedule.json", "seen.json", "songs_pool.json"]
    assert json.loads((state / "seen.json").read_text(encoding="utf-8"))["releases"]["MPREb_new"]["s"] == "notified"


def test_scripts_are_executable_and_have_unix_line_ends():
    listed = subprocess.run(["git", "ls-files", "-s", "--eol", "deploy"], cwd=ROOT, capture_output=True, text=True)
    lines = [line for line in listed.stdout.splitlines() if line.strip()]
    if listed.returncode or not lines:
        pytest.skip("not in a git checkout")
    for line in lines:
        assert "i/lf" in line, line
        assert line.split()[0] == ("100755" if line.endswith(".sh") else "100644"), line
