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


def test_desktop_voice_rms_and_effective_stt(monkeypatch):
    import struct

    from hermes.ui import voice
    from hermes.ui.voice import _effective_stt_spec, pcm_rms

    assert pcm_rms(b"") == 0.0
    assert pcm_rms(struct.pack("<4h", 0, 0, 0, 0)) == 0.0
    assert pcm_rms(struct.pack("<4h", 1000, -1000, 1000, -1000)) == pytest.approx(1000.0)
    assert _effective_stt_spec(Config(stt="whisper-local")) == "whisper-local"

    # Without httpx, parakeet:v3 must fall back to a configured Gemini key
    monkeypatch.setattr(voice, "_has_httpx", lambda: False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-placeholder")
    assert _effective_stt_spec(Config(stt="parakeet:v3")) == f"gemini:{voice.DEFAULT_GEMINI_MODEL}"


def test_parse_sha256sums_and_republished_release_detection(tmp_path, monkeypatch):
    from hermes.ui import parse_sha256sums

    digest_a = "a" * 64
    digest_b = "b" * 64
    sums = parse_sha256sums(f"{digest_a}  Hermes-linux-amd64.deb\n{digest_b} *Hermes-windows-x64.exe\nnot-a-sum\n")
    assert sums == {
        "Hermes-linux-amd64.deb": digest_a,
        "Hermes-windows-x64.exe": digest_b,
    }

    stamp = tmp_path / "installed_release.json"
    stamp.write_text(
        json.dumps(
            {
                "tag": "v1.0.0",
                "asset_name": "Hermes-linux-amd64.deb",
                "digest": f"sha256:{digest_a}",
                "updated_at": "2026-12-19T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n=-1):
            return json.dumps(
                {
                    "tag_name": "v1.0.0",
                    "published_at": "2026-12-19T10:00:00Z",
                    "html_url": "https://github.com/acme/hermes/releases/tag/v1.0.0",
                    "assets": [
                        {
                            "name": "Hermes-linux-amd64.deb",
                            "digest": f"sha256:{digest_b}",
                            "updated_at": "2026-12-19T12:00:00Z",
                        }
                    ],
                }
            ).encode("utf-8")

    monkeypatch.setattr("hermes.ui._select_update_asset", lambda: ("deb", "Hermes-linux-amd64.deb"))
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=10.0: FakeResp())
    out = check_latest_release("acme/hermes", current_version="1.0.0", installed_stamp_path=stamp)
    assert out["ok"] is True
    assert out["update_available"] is True
    assert out["asset_name"] == "Hermes-linux-amd64.deb"


def test_download_and_install_update_verifies_sha256(tmp_path, monkeypatch):
    import hashlib

    from hermes.ui import download_and_install_update

    payload = b"fake-deb-binary-content"
    good_sha = hashlib.sha256(payload).hexdigest()
    bad_sha = "0" * 64
    stamp = tmp_path / "installed_release.json"
    dest = tmp_path / "dl"

    monkeypatch.setattr("hermes.ui._select_update_asset", lambda: ("deb", "Hermes-linux-amd64.deb"))
    monkeypatch.setattr(
        "hermes.ui.check_latest_release",
        lambda repo, timeout=15.0, installed_stamp_path=None: {
            "ok": True,
            "latest_tag": "v1.0.0",
            "asset_digest": f"sha256:{good_sha}",
            "asset_updated_at": "2026-12-19T12:00:00Z",
        },
    )

    def make_urlopen(sums_sha: str):
        def _fake(req, timeout=120.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            body = f"{sums_sha}  Hermes-linux-amd64.deb\n".encode("utf-8") if url.endswith("SHA256SUMS") else payload

            class R:
                def __init__(self):
                    self._sent = False

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def geturl(self):
                    return url

                def read(self, _n=-1):
                    if self._sent:
                        return b""
                    self._sent = True
                    return body

            return R()

        return _fake

    # Mismatch must raise and leave no file behind
    monkeypatch.setattr("urllib.request.urlopen", make_urlopen(bad_sha))
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        download_and_install_update("acme/hermes", dest_dir=dest, installed_stamp_path=stamp, run_installer=False)
    assert not (dest / "Hermes-linux-amd64.deb").exists()

    # Verified download succeeds and writes stamp
    monkeypatch.setattr("urllib.request.urlopen", make_urlopen(good_sha))
    res = download_and_install_update("acme/hermes", dest_dir=dest, installed_stamp_path=stamp, run_installer=False)
    assert res["ok"] is True
    assert res["sha256"] == good_sha
    assert (dest / "Hermes-linux-amd64.deb").read_bytes() == payload
    saved_stamp = json.loads(stamp.read_text(encoding="utf-8"))
    assert saved_stamp["sha256"] == good_sha


def test_tier2_voice_includes_tier1_then_falls_back_to_llm(monkeypatch):
    from hermes.ui import voice

    vc = voice.VoiceController()
    llm_calls: list[str] = []
    executed: list[str] = []

    monkeypatch.setattr(voice, "_execute_instant_lines", lambda lines: (executed.extend(lines) or True, "instant ok"))
    monkeypatch.setattr(
        voice,
        "_call_llm_json",
        lambda spec, text, cfg: llm_calls.append(text) or {"action": "say", "note": "42"},
    )

    cfg = Config(tier=2, provider="gemini:gemini-3.5-flash-lite")

    # Tier 1 instant command must run immediately with ZERO LLM calls
    ok, note = vc._dispatch_command("open browser", cfg)
    assert ok is True
    assert note == "instant ok"
    assert executed == ['open "google-chrome"']
    assert llm_calls == []

    # Non-instant request falls through to LLM in Tier 2
    ok2, note2 = vc._dispatch_command("what is the answer to life", cfg)
    assert ok2 is True
    assert note2 == "42"
    assert llm_calls == ["what is the answer to life"]

    # Unsafe shell target must be refused
    ok3, note3 = voice._execute_llm_action({"action": "open", "target": "firefox; rm -rf /"})
    assert ok3 is False
    assert "unsafe" in note3.lower()

    # Non-command background chatter returns silent ignore
    ok4, note4 = voice._execute_llm_action({"action": "ignore", "note": ""})
    assert ok4 is True and note4 == ""


def test_voice_resolve_open_target_finds_folders(tmp_path, monkeypatch):
    from hermes.ui import voice

    desktop = tmp_path / "Desktop"
    proj = desktop / "ProjectHub"
    proj.mkdir(parents=True)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    assert voice._resolve_open_target("Project Hub") == ("path", str(proj))
    assert voice._resolve_open_target("folder Downloads") == ("path", str(downloads))
    assert voice._resolve_open_target("my downloads folder") == ("path", str(downloads))
    assert voice._resolve_open_target("https://example.com") == ("url", "https://example.com")
    assert voice._resolve_open_target("bad; rm -rf /") is None


def test_ui_html_and_shortcut_icon_assets():
    from pathlib import Path

    from hermes.ui import HTML_PATH, SYMBOL_PATH

    html = HTML_PATH.read_text(encoding="utf-8")
    assert "color-scheme: light" in html
    assert "color-scheme: dark" in html
    assert "appearance: none" in html
    assert 'id="btnInstallUpdate"' in html
    assert 'id="btnOpenSetup"' in html
    assert 'id="setRepo"' not in html
    assert "Updates Repository" not in html
    assert 'id="tierMatrix"' not in html
    assert "data-tier=" not in html
    assert "Step 1 of 2" in html
    assert 'id="capabilitiesList"' in html
    assert "What HERMES Can Do" in html
    assert 'id="logBox"' in html
    assert 'id="brainBadge"' in html
    assert "gemini-3.5-flash-lite" in html
    assert "gemini-2.5-flash" not in html
    assert SYMBOL_PATH.is_file()

    icon_path = Path(__file__).resolve().parents[1] / "assets" / "hermes-icon-transparent.png"
    assert icon_path.is_file()
    from PIL import Image

    img = Image.open(icon_path).convert("RGBA")
    # Corners must be completely transparent (black symbol only, no white box)
    assert img.getpixel((0, 0))[3] == 0
    assert img.getpixel((img.width - 1, 0))[3] == 0


def test_log_entries_toast_rule_and_focus_existing(tmp_path, monkeypatch):
    from hermes.ui import voice

    # Log file parses heard / executed / ignored / error entries (newest first)
    log_file = tmp_path / "desktop.log"
    monkeypatch.setattr(voice, "LOG_PATH", log_file)
    voice._log("voice heard (tier 2): 'random chatter'")
    voice._log("voice ignored non-command chatter")
    voice._log("voice heard (tier 2): 'open brave'")
    voice._log("voice[done] focused brave")
    entries = voice.read_log_entries(limit=10)
    assert [e["kind"] for e in entries] == ["executed", "heard", "ignored", "heard"]

    # _launch_resolved focuses existing window before spawning a new process
    spawned = []
    monkeypatch.setattr(voice, "_focus_existing_app", lambda b: True)
    monkeypatch.setattr(voice.subprocess, "Popen", lambda *a, **kw: spawned.append(a))
    ok, msg = voice._launch_resolved("bin", "brave-browser")
    assert ok is True and "focused" in msg and spawned == []

    # Hovering logo toast ONLY fires for valid executed commands (never ignored chatter)
    toasts: list[str] = []
    vc = voice.VoiceController(on_toast=toasts.append)
    monkeypatch.setattr(voice, "load_credentials", lambda: None)
    monkeypatch.setattr(voice, "load_config", lambda _p=None: Config(tier=2))
    monkeypatch.setattr(voice, "_effective_stt_spec", lambda _c: "gemini:gemini-3.5-flash-lite")
    monkeypatch.setattr(voice.time, "sleep", lambda _s: None)

    monkeypatch.setattr(voice, "_transcribe_pcm", lambda *_a: "blah blah")
    monkeypatch.setattr(vc, "_dispatch_command", lambda _t, _c: (True, ""))
    vc._handle_utterance(b"\x00" * 3200)
    assert toasts == []

    monkeypatch.setattr(voice, "_transcribe_pcm", lambda *_a: "open brave")
    monkeypatch.setattr(vc, "_dispatch_command", lambda _t, _c: (True, "focused brave"))
    vc._handle_utterance(b"\x00" * 3200)
    assert toasts == ["focused brave"]


def test_api_log_and_windows_launcher(tmp_path, monkeypatch):
    from pathlib import Path

    from hermes.ui import voice

    log_file = tmp_path / "desktop.log"
    monkeypatch.setattr(voice, "LOG_PATH", log_file)
    voice._log("voice heard (tier 2): 'open downloads'")
    voice._log("voice[done] opened Downloads")

    cfg_path = tmp_path / "config.toml"
    server, url, token = create_server(port=0, config_path=cfg_path)
    base = url.split("/#", 1)[0]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(f"{base}/api/log", headers={"X-Hermes-Token": token})
        data = json.loads(urllib.request.urlopen(req, timeout=3).read())
        assert data["ok"] is True
        assert len(data["entries"]) == 2
        assert data["entries"][0]["kind"] == "executed"
        assert data["entries"][1]["kind"] == "heard"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)

    cmd_path = Path(__file__).resolve().parents[1] / "clients" / "windows" / "packaging" / "hermes.cmd"
    assert "-m hermes.cli desktop" in cmd_path.read_text(encoding="utf-8")


def test_zero_api_browser_url_type_and_screenshot_click(monkeypatch):
    from hermes.ui import desktop, voice

    vc = voice.VoiceController()
    llm_calls: list[str] = []
    launched: list[list[str]] = []

    monkeypatch.setattr(
        voice, "_call_llm_json", lambda spec, text, cfg: llm_calls.append(text) or {"action": "say", "note": "x"}
    )
    monkeypatch.setattr(
        voice, "_find_browser_binary", lambda b: "/usr/bin/google-chrome" if "chrome" in b.lower() else None
    )
    monkeypatch.setattr(voice, "_get_uinput_keyboard", lambda: None)
    monkeypatch.setattr(voice, "_get_uinput_pointer", lambda: None)
    monkeypatch.setattr(voice.subprocess, "Popen", lambda argv, **_kw: launched.append(list(argv)))
    monkeypatch.setattr(
        voice.shutil,
        "which",
        lambda exe: "/usr/bin/xdotool" if exe == "xdotool" else ("/usr/bin/xdg-open" if exe == "xdg-open" else None),
    )

    cfg = Config(provider="gemini:gemini-3.5-flash-lite")

    # 1. "open YouTube in Chrome" runs locally with ZERO LLM call and targets Chrome directly
    ok, note = vc._dispatch_command("open YouTube in Chrome", cfg)
    assert ok is True and "YouTube" in note and "Google-chrome" in note or "Chrome" in note
    assert launched[-1] == ["/usr/bin/google-chrome", "https://www.youtube.com"]
    assert llm_calls == []

    # 2. "open Gmail" resolves locally with ZERO LLM call
    ok2, note2 = vc._dispatch_command("open Gmail", cfg)
    assert ok2 is True and "Gmail" in note2
    assert launched[-1] == ["xdg-open", "https://mail.google.com"]
    assert llm_calls == []

    # 3. "start typing hello world" types locally with ZERO LLM call
    ok3, note3 = vc._dispatch_command("start typing hello world", cfg)
    assert ok3 is True and "hello world" in note3
    assert launched[-1][:2] == ["/usr/bin/xdotool", "type"] and launched[-1][-1] == "hello world"
    assert llm_calls == []

    # 4. Screenshot-click command parsing & coordinate validation
    assert voice._parse_click_command("click Compose") == ("Compose", "left", False)
    assert voice._parse_click_command("double click the Gmail icon") == ("Gmail icon", "left", True)
    assert voice._parse_click_command("right click folder") == ("folder", "right", False)
    assert voice._parse_click_command("click") is None
    assert voice._validate_click_point({"action": "click", "x": 0.25, "y": 0.75}) == (0.25, 0.75)
    assert voice._validate_click_point({"action": "click", "x": 0.053, "y": 283.0}) == pytest.approx((0.053, 0.283))
    assert voice._validate_click_point({"action": "click", "x": 53.4, "y": 283.4}) == pytest.approx((0.0534, 0.2834))
    assert voice._validate_click_point({"action": "click", "x_1000": 53, "y_1000": 284}) == pytest.approx(
        (0.053, 0.284)
    )
    assert voice._validate_click_point({"action": "click", "x": 1500, "y": 200}) is None
    assert voice._validate_click_point({"action": "not_found", "note": "Can't find X"}) is None

    # 5. Hovering teardrop cursor defines all 7 states + shake curve
    assert set(desktop._TEARDROP_COLORS) == {"idle", "listening", "thinking", "working", "paused", "error", "done"}
    assert len(desktop._teardrop_polygon(48.0, 48.0, 21.0)) > 20
    assert desktop._error_shake_offset(0.05) != 0.0
    assert desktop._error_shake_offset(0.8) == 0.0

    # 6. uinput click preferred on Linux Wayland + Alt+F4 close blocked on Linux & Windows
    clicked = []

    class FakePtr:
        def click(self, nx, ny, *, button="left", double=False):
            clicked.append((nx, ny, button, double))

    monkeypatch.setattr(voice, "_get_uinput_pointer", lambda: FakePtr())
    ok_c, _ = voice._click_screen_point(0.052, 0.285, 1920, 1080)
    assert ok_c is True and clicked == [(0.052, 0.285, "left", False)]

    from pathlib import Path

    desktop_src = Path(desktop.__file__).read_text(encoding="utf-8")
    assert 'connect("delete-event"' in desktop_src
    assert 'protocol("WM_DELETE_WINDOW"' in desktop_src
    assert "Alt-F4" in desktop_src
    assert 'connect("destroy", do_exit)' not in desktop_src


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
