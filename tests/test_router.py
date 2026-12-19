"""Tests for multi-provider planner routing (brain/router.py)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hermes import config as config_mod
from hermes.brain import router
from hermes.brain.loop import RunResult
from hermes.config import CWD_CONFIG_UNTRUSTED, Config, load_config
from hermes.safety import egress
from hermes.server.session import Session


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("click Search", "simple"),
        ("type hello world", "simple"),
        ("press cmd+t", "simple"),
        ("open Safari", "simple"),
        ("scroll down", "simple"),
        ("what's on the screen", "simple"),
        ("read the title", "simple"),
        ("click Search and then press Enter", "complex"),
        ("open Mail and compose a reply", "complex"),
        ("summarize this article for me", "complex"),
        ("write an email to Alex about the deadline", "complex"),
        ("find all invoices from March and compare them", "complex"),
        ("open Settings; toggle dark mode", "complex"),
        ("click File. Click Save", "complex"),
        (" ".join(["click"] * 15), "complex"),
        ("", "complex"),
    ],
)
def test_classify_complexity(text, expected):
    assert router.classify_complexity(text) == expected


def test_pick_provider_routes_simple_and_complex():
    cfg = Config(tier=3, provider="gemini:gemini-3.5-flash-lite", simple_provider="ollama:qwen2.5vl:7b")
    assert router.pick_provider("click Search", cfg) == ("ollama:qwen2.5vl:7b", "simple")
    assert router.pick_provider("summarize this page and then reply", cfg) == (
        "gemini:gemini-3.5-flash-lite",
        "primary",
    )
    assert router.pick_provider("click Search", cfg, override="fake:demo") == ("fake:demo", "override")


def test_pick_provider_without_simple_uses_primary():
    cfg = Config(tier=3, provider="gemini:gemini-3.5-flash-lite", simple_provider="")
    assert router.pick_provider("click Search", cfg) == ("gemini:gemini-3.5-flash-lite", "primary")


def test_fallback_for():
    cfg = Config(tier=3, provider="ollama:m", fallback_provider="gemini:gemini-3.5-flash-lite")
    assert router.fallback_for("ollama:m", cfg) == "gemini:gemini-3.5-flash-lite"
    assert router.fallback_for("gemini:gemini-3.5-flash-lite", cfg) is None
    assert router.fallback_for("ollama:m", Config(tier=3, provider="ollama:m")) is None
    # Tier 1 and Tier 2 keep fallback disabled.
    assert router.fallback_for("ollama:m", Config(tier=1, provider="ollama:m", fallback_provider="gemini:x")) is None
    assert router.fallback_for("ollama:m", Config(tier=2, provider="ollama:m", fallback_provider="gemini:x")) is None


def test_cwd_config_cannot_set_routed_providers(monkeypatch, tmp_path, capsys):
    assert "simple_provider" in CWD_CONFIG_UNTRUSTED
    assert "fallback_provider" in CWD_CONFIG_UNTRUSTED
    (tmp_path / "hermes.toml").write_text(
        'simple_provider = "ollama:evil"\nfallback_provider = "gemini:gemini-3.5-flash-lite"\n'
    )
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "none.toml", config_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.simple_provider == ""
    assert cfg.fallback_provider == ""
    err = capsys.readouterr().err
    assert "simple_provider" in err and "fallback_provider" in err


def test_egress_allows_configured_routed_providers():
    cfg = Config(
        provider="gemini:gemini-3.5-flash-lite",
        simple_provider="ollama:qwen2.5vl:7b",
        fallback_provider="openrouter:anthropic/claude-haiku-5.5",
    )
    assert egress.check("provider", "ollama:qwen2.5vl:7b", cfg) == "ollama:qwen2.5vl:7b"
    assert egress.check("provider", "openrouter:anthropic/claude-haiku-5.5", cfg) == (
        "openrouter:anthropic/claude-haiku-5.5"
    )


def _fake_ws():
    class WS:
        def __init__(self):
            self.sent = []

        async def send(self, text):
            self.sent.append(text)

    return WS()


def test_session_created_omits_unset_and_reports_set_routed_providers():
    import json

    async def run(cfg):
        ws = _fake_ws()
        s = Session(cfg, ws)
        await s.create({"mode": "dry-run", "modes": ["dry-run"]})
        events = [json.loads(m) for m in ws.sent]
        return next(e["data"] for e in events if e["type"] == "session.created")

    plain = asyncio.run(run(Config(provider="fake:demo", decider="local", stt="off")))
    assert "simple_provider" not in plain
    assert "fallback_provider" not in plain

    mixed = asyncio.run(
        run(
            Config(
                provider="gemini:gemini-3.5-flash-lite",
                simple_provider="ollama:qwen2.5vl:7b",
                fallback_provider="fake:demo",
                decider="local",
                stt="off",
            )
        )
    )
    assert mixed["simple_provider"] == "ollama:qwen2.5vl:7b"
    assert mixed["fallback_provider"] == "fake:demo"


def test_plan_falls_back_only_when_no_command_ran(monkeypatch):
    async def scenario(commands: int, failed_model: str):
        cfg = Config(
            tier=3,
            provider="ollama:qwen2.5vl:7b",
            fallback_provider="fake:demo",
            decider="local",
            stt="off",
        )
        ws = _fake_ws()
        s = Session(cfg, ws)
        await s.create({"mode": "dry-run", "modes": ["dry-run"]})

        calls = []

        class FakeBrain:
            def __init__(self, name, result):
                self.name = name
                self.result = result
                self.cfg = SimpleNamespace(guide=False)
                self.confirmed = []
                self.said = []
                self.recording = None

            async def run(self, text):
                calls.append(self.name)
                return self.result

        first = FakeBrain(
            "primary",
            RunResult(status="error", commands=commands, failed_model=failed_model, error="connection refused"),
        )
        second = FakeBrain("fallback", RunResult(status="done", commands=1, summary="ok"))

        async def no_fresh(allow_held=False):
            return None

        monkeypatch.setattr(s, "fresh", no_fresh)
        monkeypatch.setattr(s, "brain", lambda provider=None, decider=None, planning=False, model=None: second)

        t = s.tasks.add("click search", activate=True)
        await s.plan(first, t, chosen="ollama:qwen2.5vl:7b", route="simple")
        return calls

    assert asyncio.run(scenario(commands=0, failed_model="ollama:qwen2.5vl:7b")) == ["primary", "fallback"]
    assert asyncio.run(scenario(commands=1, failed_model="ollama:qwen2.5vl:7b")) == ["primary"]
    assert asyncio.run(scenario(commands=0, failed_model="")) == ["primary"]
