"""Tests for Tier 1 supercharged instant commands, element clicking, and the desktop UI."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from hermes import instant
from hermes.config import CWD_CONFIG_UNTRUSTED, Config
from hermes.ui import check_latest_release, create_server, write_settings


def test_default_tier_is_two_and_untrusted_in_cwd():
    assert Config().tier == 2
    assert "tier" in CWD_CONFIG_UNTRUSTED
    assert "setup_complete" in CWD_CONFIG_UNTRUSTED
    assert "update_repo" in CWD_CONFIG_UNTRUSTED


@pytest.mark.parametrize(
    ("text", "platform", "app", "expected_lines"),
    [
        ("open browser", "linux", None, ['open "google-chrome"']),
        ("open browser", "windows", None, ['open "msedge"']),
        ("launch files", "linux", None, ['open "nautilus"']),
        ("start calculator", "windows", None, ['open "calc"']),
        ("open vs code", "linux", None, ['open "code"']),
        ("tab 2", "linux", None, ["press control+2"]),
        ("switch to the third tab", "windows", None, ["press control+3"]),
        ("first tab", "linux", None, ["press control+1"]),
        ("last tab", "linux", None, ["press control+9"]),
        ("reopen tab", "linux", "chrome", ["press control+shift+t"]),
        ("reopen tab", "linux", "notepad", None),  # browser-only
        ("address bar", "windows", "edge", ["press control+l"]),
        ("address bar", "windows", "notepad", None),  # browser-only
        ("close tab", "linux", None, ["press control+w"]),
        ("new window", "linux", None, ["press control+n"]),
        ("reset zoom", "linux", None, ["press control+0"]),
        ("scroll to top", "linux", None, ["press home"]),
        ("scroll to bottom", "windows", None, ["press end"]),
        ("copy", "linux", None, ["press control+c"]),
        ("paste", "windows", None, ["press control+v"]),
        ("cut", "linux", None, ["press control+x"]),
        ("select all", "linux", None, ["press control+a"]),
        ("redo", "linux", None, ["press control+y"]),
        ("save", "linux", None, ["press control+s"]),
        ("switch window", "linux", None, ["press alt+tab"]),
    ],
)
def test_tier1_instant_commands(text, platform, app, expected_lines):
    intent = instant.match(text, platform=platform, app=app)
    if expected_lines is None:
        assert intent is None
    else:
        assert intent is not None
        assert instant.plan(intent, 1280, 720, (640, 360)) == expected_lines


def test_tier1_match_element_clicks_non_secure_only():
    table = SimpleNamespace(
        elements={
            1: {"role": "AXButton", "title": "Search", "enabled": True},
            2: {"role": "AXSecureTextField", "title": "Password", "enabled": True},
            3: {"role": "AXButton", "title": "Disabled Save", "enabled": False},
            4: {"role": "AXLink", "label": "Downloads Folder", "enabled": True},
        }
    )
    click = instant.match_element("click Search", table)
    assert click is not None and instant.plan(click, 1280, 720) == ["press #1"]
    focus = instant.match_element("focus Downloads Folder", table)
    assert focus is not None and instant.plan(focus, 1280, 720) == ["focus #4"]
    assert instant.match_element("click Password", table) is None
    assert instant.match_element("click Disabled Save", table) is None
    assert instant.match_element("click Missing Button", table) is None


def test_write_settings_atomic_and_preserves_comments(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('# keep me\nmax_turns = 8\n\n[base_urls]\nollama = "http://localhost:11434/v1"\n')
    saved = write_settings(cfg_path, {"tier": 2, "simple_provider": "ollama:moondream", "update_repo": "acme/hermes"})
    assert saved["tier"] == 2
    text = cfg_path.read_text()
    assert "# keep me" in text
    assert "max_turns = 8" in text
    assert "tier = 2" in text
    assert 'simple_provider = "ollama:moondream"' in text
    assert 'update_repo = "acme/hermes"' in text
    assert "[base_urls]" in text


def test_check_latest_release_detects_newer_version(monkeypatch):
    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n=-1):
            return json.dumps(
                {
                    "tag_name": "v0.4.0",
                    "published_at": "2026-12-20T00:00:00Z",
                    "html_url": "https://github.com/acme/hermes/releases/tag/v0.4.0",
                }
            ).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=10.0: FakeResp())
    out = check_latest_release("acme/hermes", current_version="0.3.0")
    assert out["ok"] is True
    assert out["update_available"] is True
    assert out["latest_tag"] == "v0.4.0"
    assert out["downloads"]["linux_appimage"].endswith("/Hermes-linux-x86_64.AppImage")
    assert out["downloads"]["windows_msi"].endswith("/Hermes-windows-x64.msi")


def test_credentials_and_setup_complete_api(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg_path = tmp_path / "config.toml"
    env_path = tmp_path / ".env"
    server, url, token = create_server(config_path=cfg_path, env_path=env_path)
    base = url.split("/#token=", 1)[0]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:

        def post(path, payload):
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Hermes-Token": token},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return json.loads(resp.read().decode("utf-8"))

        saved = post("/api/credentials", {"vendor": "anthropic", "api_key": "sk-ant-test-secret"})
        assert saved == {"ok": True, "vendor": "anthropic", "env": "ANTHROPIC_API_KEY", "saved": True}
        assert "sk-ant-test-secret" not in json.dumps(saved)
        assert env_path.is_file()
        import sys

        if sys.platform != "win32":
            assert (env_path.stat().st_mode & 0o777) == 0o600

        done = post("/api/setup/complete", {"provider": "anthropic:claude-sonnet-4-5", "stt": "parakeet:v3"})
        assert done["ok"] is True
        assert done["setup_complete"] is True
        assert done["settings"]["tier"] == 2
        assert "setup_complete = true" in cfg_path.read_text(encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_desktop_voice_rms_and_effective_stt():
    import struct

    from hermes.ui.voice import _effective_stt_spec, pcm_rms

    assert pcm_rms(b"") == 0.0
    assert pcm_rms(struct.pack("<4h", 0, 0, 0, 0)) == 0.0
    assert pcm_rms(struct.pack("<4h", 1000, -1000, 1000, -1000)) == pytest.approx(1000.0)
    assert _effective_stt_spec(Config(stt="whisper-local")) == "whisper-local"


def test_desktop_ui_server_auth_settings_and_tier1_run(tmp_path):
    cfg_path = tmp_path / "config.toml"
    server, url, token = create_server(port=0, config_path=cfg_path)
    base = url.split("/#", 1)[0]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Unauthenticated API call refused
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"{base}/api/state", timeout=3)
        assert exc.value.code == 401

        # Authenticated state read
        req = urllib.request.Request(f"{base}/api/state", headers={"X-Hermes-Token": token})
        state = json.loads(urllib.request.urlopen(req, timeout=3).read())
        assert state["settings"]["tier"] == 2
        assert "linux_appimage" in state["downloads"]
        assert "windows_msi" in state["downloads"]

        # Tier 1 instant command
        req = urllib.request.Request(
            f"{base}/api/run",
            data=json.dumps({"text": "open browser"}).encode("utf-8"),
            headers={"X-Hermes-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        run = json.loads(urllib.request.urlopen(req, timeout=3).read())
        assert run["ok"] is True
        assert run["tier"] == 1
        assert run["commands"]

        # Save settings
        req = urllib.request.Request(
            f"{base}/api/settings",
            data=json.dumps({"tier": 2, "update_repo": "acme/hermes"}).encode("utf-8"),
            headers={"X-Hermes-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        saved = json.loads(urllib.request.urlopen(req, timeout=3).read())
        assert saved["ok"] is True
        assert saved["settings"]["tier"] == 2
        assert saved["downloads"]["repo"] == "acme/hermes"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)
