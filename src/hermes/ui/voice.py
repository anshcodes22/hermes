"""Voice-only desktop listener for Linux (no terminal required).

Captures 16 kHz mono PCM16 from the default microphone using whichever system
tool is available (`pw-record`, `parec`, or `arecord`), detects utterances with
lightweight RMS energy endpointing, transcribes them using the configured STT
provider, and executes Tier 1 instant commands immediately. In Tier 2 / Tier 3,
Tier 1 always runs first; if no instant command matches, the configured LLM
provider plans a safe desktop action (open app/URL/folder, press shortcut,
scroll, or display a short answer).

All API keys are loaded strictly from the environment (populated from
`~/.config/hermes/.env` on desktop launch). Nothing is ever logged with secrets.
This module stays pure stdlib at import time so it runs on bare system Python 3.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from .. import instant
from ..config import Config, load_config, load_credentials

SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_BYTES = int(SAMPLE_RATE * FRAME_MS / 1000) * 2  # PCM16 mono
SPEECH_RMS_THRESHOLD = 350.0
SILENCE_END_FRAMES = 9  # ~0.9s silence ends utterance
MIN_SPEECH_FRAMES = 5  # ~0.5s minimum speech
MAX_UTTERANCE_FRAMES = 120  # ~12s hard cap per utterance

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
LOG_PATH = Path.home() / ".config" / "hermes" / "desktop.log"
_LOG_LOCK = threading.Lock()
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9+_ -]{1,48}$")
_SAFE_APP_RE = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
_SHELL_META_RE = re.compile(r"[;&|`$<>\\]")


def _log(message: str) -> None:
    """Append a timestamped diagnostic line to ~/.config/hermes/desktop.log (never secrets)."""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean = str(message).replace("\n", " ").replace("\r", " ")[:400]
    try:
        with _LOG_LOCK:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {clean}\n")
    except OSError:
        pass


def _is_wayland() -> bool:
    return os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


def detect_recorder() -> tuple[str, list[str]] | None:
    """Return ``(tool_name, argv)`` for raw 16 kHz mono PCM16 capture on stdout."""
    if shutil.which("pw-record"):
        return (
            "pw-record",
            ["pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1", "--format", "s16", "-"],
        )
    if shutil.which("parec"):
        return (
            "parec",
            ["parec", "--format=s16le", f"--rate={SAMPLE_RATE}", "--channels=1", "--raw"],
        )
    if shutil.which("arecord"):
        return (
            "arecord",
            ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(SAMPLE_RATE), "-c", "1"],
        )
    return None


def pcm_rms(frame: bytes) -> float:
    """Root-mean-square amplitude of a PCM16 little-endian audio frame."""
    count = len(frame) // 2
    if count == 0:
        return 0.0
    samples = struct.unpack_from(f"<{count}h", frame)
    total = sum(s * s for s in samples)
    return math.sqrt(total / count)


_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "browser": ("google-chrome", "chromium", "firefox", "brave-browser", "xdg-open"),
    "chrome": ("google-chrome", "chromium", "chromium-browser"),
    "firefox": ("firefox",),
    "files": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm"),
    "filemanager": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm"),
    "explorer": ("nautilus", "dolphin", "thunar", "nemo", "pcmanfm"),
    "calculator": ("gnome-calculator", "kcalc", "galculator", "bc"),
    "calc": ("gnome-calculator", "kcalc", "galculator"),
    "terminal": ("gnome-terminal", "konsole", "xfce4-terminal", "alacritty", "kitty", "x-terminal-emulator"),
    "vscode": ("code",),
    "code": ("code",),
    "settings": ("gnome-control-center", "systemsettings"),
}

_FOLDER_PREFIX_RE = re.compile(r"^(?:the|my|folder|directory|dir)\s+", re.IGNORECASE)
_FOLDER_SUFFIX_RE = re.compile(r"\s+(?:folder|directory|dir)$", re.IGNORECASE)


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _clean_open_label(target: str) -> str:
    raw = (target or "").strip().strip("\"'")
    while True:
        nxt = _FOLDER_PREFIX_RE.sub("", raw).strip()
        nxt = _FOLDER_SUFFIX_RE.sub("", nxt).strip()
        if nxt == raw:
            break
        raw = nxt
    return raw


def _search_user_folder(query: str) -> Path | None:
    """Resolve common folder names (e.g. 'Downloads', 'Project Hub') to a real local directory."""
    cleaned = _clean_open_label(query)
    if not cleaned:
        return None
    norm = _norm_name(cleaned)
    home = Path.home()
    std = {
        "home": home,
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "download": home / "Downloads",
        "documents": home / "Documents",
        "docs": home / "Documents",
        "pictures": home / "Pictures",
        "photos": home / "Pictures",
        "videos": home / "Videos",
        "music": home / "Music",
        "projects": home / "Projects",
    }
    if norm in std and std[norm].exists():
        return std[norm]

    roots = [home, home / "Desktop", home / "Documents", home / "Downloads", home / "Projects"]
    seen: set[Path] = set()
    partial: Path | None = None
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith(".") or entry in seen:
                continue
            seen.add(entry)
            if not entry.is_dir():
                continue
            enorm = _norm_name(entry.name)
            if enorm == norm:
                return entry
            if partial is None and len(norm) >= 4 and (norm in enorm or enorm in norm):
                partial = entry
            # Also check 1 level deeper under Desktop/Documents/Projects
            if root != home:
                try:
                    for sub in entry.iterdir():
                        if sub.name.startswith(".") or not sub.is_dir():
                            continue
                        snorm = _norm_name(sub.name)
                        if snorm == norm:
                            return sub
                        if partial is None and len(norm) >= 4 and (norm in snorm):
                            partial = sub
                except OSError:
                    continue
    return partial


def _resolve_open_target(target: str) -> tuple[str, str] | None:
    """Resolve an app name, URL, or folder label into ``('url'|'path'|'bin', value)``."""
    raw = (target or "").strip()
    if not raw or _SHELL_META_RE.search(raw):
        return None
    if raw.startswith(("http://", "https://")):
        return ("url", raw)
    expanded = os.path.expanduser(raw)
    if (raw.startswith(("~", "/", "./")) or os.path.sep in raw) and os.path.exists(expanded):
        return ("path", expanded)
    if os.path.isabs(expanded) and os.path.exists(expanded):
        return ("path", expanded)
    # Match exact executable on PATH first (e.g. "google-chrome", "code", "nautilus")
    if _SAFE_APP_RE.match(raw) and shutil.which(raw):
        return ("bin", raw)
    # Match common app aliases
    alias_key = _norm_name(_clean_open_label(raw))
    if alias_key in _APP_ALIASES:
        for exe in _APP_ALIASES[alias_key]:
            if shutil.which(exe):
                return ("bin", exe)
    # Match local user folders (e.g. "Downloads", "folder Downloads", "Project Hub")
    folder = _search_user_folder(raw)
    if folder is not None:
        return ("path", str(folder))
    # Retry cleaned binary name on PATH
    cleaned = _clean_open_label(raw)
    if _SAFE_APP_RE.match(cleaned) and shutil.which(cleaned):
        return ("bin", cleaned)
    return None


def _launch_resolved(kind: str, value: str) -> tuple[bool, str]:
    if kind == "bin":
        subprocess.Popen([value], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, f"opened {value}"
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", value], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        label = Path(value).name if kind == "path" else value
        return True, f"opened {label or value}"
    return False, "xdg-open not available"


def _list_top_folders() -> str:
    """List a short summary of user top-level folder names (no contents, no secrets)."""
    home = Path.home()
    names: list[str] = []
    for root in (home, home / "Desktop", home / "Documents"):
        if not root.is_dir():
            continue
        try:
            for p in sorted(root.iterdir()):
                if p.is_dir() and not p.name.startswith("."):
                    names.append(str(p))
                    if len(names) >= 24:
                        return ", ".join(names)
        except OSError:
            continue
    return ", ".join(names)


def _execute_instant_lines(lines: list[str]) -> tuple[bool, str]:
    """Best-effort execution of Tier 1 instant command lines on Linux."""
    ran: list[str] = []
    xdotool = shutil.which("xdotool")
    for line in lines:
        if line.startswith('open "') and line.endswith('"'):
            target = line[6:-1]
            resolved = _resolve_open_target(target)
            if resolved is None:
                return False, f"Not found locally: {target}"
            ok, msg = _launch_resolved(*resolved)
            if not ok:
                return False, msg
            ran.append(msg)
        elif line.startswith("press "):
            combo = line[6:].strip()
            if not xdotool:
                return False, f"Install xdotool to send shortcut '{combo}'"
            xkey = (
                combo.replace("control+", "ctrl+")
                .replace("command+", "super+")
                .replace("cmd+", "super+")
                .replace("return", "Return")
            )
            subprocess.Popen(
                [xdotool, "key", "--clearmodifiers", xkey], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            suffix = " (X11/XWayland windows only)" if _is_wayland() else ""
            ran.append(f"pressed {combo}{suffix}")
        elif line.startswith("scroll "):
            parts = line.split()
            if xdotool and len(parts) >= 5:
                dy = int(parts[4])
                btn = "5" if dy > 0 else "4"
                clicks = max(1, min(8, abs(dy) // 120))
                subprocess.Popen(
                    [xdotool, "click", "--repeat", str(clicks), btn],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                suffix = " (X11/XWayland windows only)" if _is_wayland() else ""
                ran.append(f"scrolled{suffix}")
            else:
                return False, "Install xdotool to scroll"
    return (True, ", ".join(ran)) if ran else (False, "No executable action")


def _extract_json_object(text: str) -> dict[str, object] | None:
    """Extract the first JSON object from an LLM reply (handles fenced code blocks)."""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _llm_system_prompt() -> str:
    folders = _list_top_folders()
    folder_hint = f"\nUser folders on this machine: {folders}\n" if folders else "\n"
    return (
        "You are HERMES, a fast Linux desktop voice assistant. "
        "The user may speak English, Hindi, or Hinglish. "
        "Reply with ONLY a single compact JSON object describing one safe action:\n"
        '- Open app, URL, or folder: {"action":"open","target":"/full/path/or/app","note":"Opening ..."}\n'
        "  (For URLs use https://..., for folders use the exact path below, for apps use binary name.)\n"
        '- Press keyboard shortcut: {"action":"press","keys":"control+t","note":"New tab"}\n'
        '- Scroll: {"action":"scroll","direction":"down","amount":5,"note":"Scrolling down"}\n'
        '- Direct short answer to a clear question: {"action":"say","note":"Short plain answer"}\n'
        '- Random background chatter, noise, or not a command/question: {"action":"ignore","note":""}'
        f"{folder_hint}"
        "Do NOT include markdown, shell commands, rm/sudo, or extra text outside the JSON."
    )


def _call_llm_json(spec: str, text: str, cfg: Config) -> dict[str, object]:
    """Ask the configured LLM provider for a single JSON desktop action via stdlib HTTPS."""
    vendor, _, model = (spec or "").partition(":")
    vendor = vendor.lower().strip()
    model = model.strip()
    sys_prompt = _llm_system_prompt()

    if vendor == "gemini":
        key = cfg.api_key("gemini")
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set")
        m = model or DEFAULT_GEMINI_MODEL
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        payload = {
            "system_instruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 180},
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        reply = " ".join(str(p.get("text") or "") for p in parts).strip()
    elif vendor == "anthropic":
        key = cfg.api_key("anthropic")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY not set")
        m = model or "claude-sonnet-4-5"
        payload = {
            "model": m,
            "max_tokens": 180,
            "system": sys_prompt,
            "messages": [{"role": "user", "content": text}],
        }
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        blocks = data.get("content") or []
        reply = " ".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict)).strip()
    elif vendor in ("openai", "openrouter", "deepseek", "ollama"):
        endpoints = {
            "openai": "https://api.openai.com/v1/chat/completions",
            "openrouter": "https://openrouter.ai/api/v1/chat/completions",
            "deepseek": "https://api.deepseek.com/v1/chat/completions",
            "ollama": "http://127.0.0.1:11434/v1/chat/completions",
        }
        default_models = {
            "openai": "gpt-6-luna",
            "openrouter": "anthropic/claude-haiku-5.5",
            "deepseek": "deepseek-flash",
            "ollama": "qwen2.5vl:3b",
        }
        url = endpoints[vendor]
        if vendor == "ollama" and getattr(cfg, "base_urls", None):
            base = str(cfg.base_urls.get("ollama") or "").rstrip("/")
            if base:
                url = f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if vendor != "ollama":
            key = cfg.api_key(vendor)
            if not key:
                raise RuntimeError(f"{vendor.upper()}_API_KEY not set")
            headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": model or default_models[vendor],
            "max_tokens": 180,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": text},
            ],
        }
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or [{}]
        reply = str((choices[0].get("message") or {}).get("content") or "").strip()
    else:
        raise RuntimeError(f"Unsupported Tier 2 provider '{spec}'")

    parsed = _extract_json_object(reply)
    if parsed is not None:
        return parsed
    return {"action": "say", "note": reply[:140] or "Done"}


def _effective_llm_spec(cfg: Config) -> str:
    """Pick the best configured LLM backend matching saved API keys."""
    for candidate in (getattr(cfg, "simple_provider", ""), getattr(cfg, "provider", "")):
        spec = (candidate or "").strip()
        if not spec:
            continue
        vendor = spec.split(":", 1)[0].lower()
        if vendor == "ollama" or cfg.api_key(vendor):
            return spec
    if cfg.api_key("gemini"):
        return f"gemini:{DEFAULT_GEMINI_MODEL}"
    if cfg.api_key("openai"):
        return "openai:gpt-6-luna"
    if cfg.api_key("anthropic"):
        return "anthropic:claude-sonnet-4-5"
    if cfg.api_key("openrouter"):
        return "openrouter:anthropic/claude-haiku-5.5"
    if cfg.api_key("deepseek"):
        return "deepseek:deepseek-flash"
    return f"gemini:{DEFAULT_GEMINI_MODEL}"


def _execute_llm_action(action_obj: dict[str, object]) -> tuple[bool, str]:
    """Safely validate and execute one JSON action returned by the Tier 2 planner."""
    action = str(action_obj.get("action") or "say").strip().lower()
    note = str(action_obj.get("note") or "").strip()[:140]

    if action == "ignore":
        return True, ""

    if action == "say":
        return True, note or "Done"

    if action == "open":
        target = str(action_obj.get("target") or "").strip()
        if not target or _SHELL_META_RE.search(target):
            return False, "Refused unsafe open target"
        resolved = _resolve_open_target(target)
        if resolved is None:
            return False, f"App/folder not found: {target}"
        ok, msg = _launch_resolved(*resolved)
        return (ok, note or msg) if ok else (False, msg)

    if action == "press":
        keys = str(action_obj.get("keys") or "").strip().lower()
        if not keys or not _SAFE_KEY_RE.match(keys):
            return False, f"Invalid key combo: {keys!r}"
        return _execute_instant_lines([f"press {keys}"])

    if action == "scroll":
        direction = str(action_obj.get("direction") or "down").strip().lower()
        try:
            amount = max(1, min(10, int(action_obj.get("amount") or 5)))
        except (TypeError, ValueError):
            amount = 5
        dy = amount * 120 if direction != "up" else -amount * 120
        return _execute_instant_lines([f"scroll at 0 0 {dy}"])

    return False, f"Unsupported action '{action}'"


def _pcm_to_wav(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _transcribe_pcm(pcm: bytes, stt_spec: str, cfg: Config) -> str:
    """Transcribe PCM16 audio via hermes.audio.stt when httpx is available, else stdlib HTTPS."""
    try:
        from ..audio.stt import make_stt

        stt = make_stt(stt_spec, cfg)
        return asyncio.run(stt.transcribe(pcm, SAMPLE_RATE)) or ""
    except ImportError:
        pass
    import base64

    wav_bytes = _pcm_to_wav(pcm, SAMPLE_RATE)
    vendor, _, model = stt_spec.partition(":")
    vendor = vendor.lower()
    if vendor == "gemini":
        key = cfg.api_key("gemini")
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set")
        m = model or DEFAULT_GEMINI_MODEL
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Transcribe this audio verbatim. Return only the spoken words, "
                                "or an empty string if there is only background noise, silence, or unintelligible chatter."
                            )
                        },
                        {
                            "inline_data": {
                                "mime_type": "audio/wav",
                                "data": base64.b64encode(wav_bytes).decode("ascii"),
                            }
                        },
                    ]
                }
            ]
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(300).decode("utf-8", "replace").replace("\n", " ")
            raise RuntimeError(f"Gemini STT HTTP {exc.code} ({m}): {detail[:120]}") from exc
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return " ".join(p.get("text", "") for p in parts).strip()
    if vendor in ("openai", "whisper-local"):
        boundary = "----HermesVoiceBoundary"
        url = (
            "http://127.0.0.1:8178/v1/audio/transcriptions"
            if vendor == "whisper-local"
            else "https://api.openai.com/v1/audio/transcriptions"
        )
        m = model or ("whisper-1" if vendor == "whisper-local" else "gpt-4o-mini-transcribe")
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if vendor == "openai":
            key = cfg.api_key("openai")
            if not key:
                raise RuntimeError("OPENAI_API_KEY not set")
            headers["Authorization"] = f"Bearer {key}"
        body = (
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="model"\r\n\r\n{m}\r\n'
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
                f"Content-Type: audio/wav\r\n\r\n"
            ).encode("utf-8")
            + wav_bytes
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return str(json.loads(resp.read().decode("utf-8")).get("text") or "").strip()
    raise RuntimeError(f"STT provider '{stt_spec}' requires httpx (pip install httpx)")


def _has_httpx() -> bool:
    try:
        import importlib.util

        return importlib.util.find_spec("httpx") is not None
    except Exception:
        return False


def _effective_stt_spec(cfg: Config) -> str:
    """Pick the best configured STT backend matching saved API keys and installed deps."""
    configured = (getattr(cfg, "stt", "") or "").strip()
    if configured:
        vendor = configured.split(":", 1)[0].lower()
        if vendor in ("whisper-local", "fake"):
            return configured
        if vendor in ("parakeet", "canary", "whisper"):
            if _has_httpx():
                return configured
            # Bare system Python without httpx cannot run local sherpa/stt backends;
            # fall through to a configured cloud key if available.
            _log(f"stt {configured!r} needs httpx; checking configured API keys")
        elif cfg.api_key(vendor):
            return configured
    if cfg.api_key("gemini"):
        return f"gemini:{DEFAULT_GEMINI_MODEL}"
    if cfg.api_key("openai"):
        return "openai:gpt-4o-mini-transcribe"
    if cfg.api_key("deepseek"):
        return "deepseek:asr"
    return "whisper-local"


class VoiceController:
    """Background voice listener driving the floating logo state and commands."""

    def __init__(
        self,
        *,
        on_state: Callable[[str], None] | None = None,
        config_path=None,
    ) -> None:
        self._on_state = on_state
        self._config_path = config_path
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._active = False
        self._state = "idle"
        self._last_text = ""
        self._last_note = ""
        self._backend: str | None = None

    def _set_state(self, state: str, note: str | None = None, text: str | None = None) -> None:
        with self._lock:
            self._state = state
            if note is not None:
                self._last_note = note
            if text is not None:
                self._last_text = text
        if note:
            _log(f"voice[{state}] {note}")
        if self._on_state is not None:
            try:
                self._on_state(state)
            except Exception:
                pass

    def status(self) -> dict[str, object]:
        with self._lock:
            return {
                "active": self._active,
                "state": self._state,
                "last_text": self._last_text,
                "last_note": self._last_note,
                "backend": self._backend,
            }

    def start(self) -> None:
        with self._lock:
            if self._active:
                return
            rec = detect_recorder()
            if rec is None:
                self._backend = None
                self._active = False
                self._state = "error"
                self._last_note = "No mic recorder found (install pipewire-bin, pulseaudio-utils, or alsa-utils)."
                return
            self._backend = rec[0]
            self._stop_event.clear()
            self._active = True
            self._thread = threading.Thread(target=self._run, args=(rec,), daemon=True, name="hermes-voice")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._active = False
            self._stop_event.set()
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._set_state("idle", note="Voice paused")

    def toggle(self) -> bool:
        if self.status()["active"]:
            self.stop()
            return False
        self.start()
        return bool(self.status()["active"])

    def _run(self, rec: tuple[str, list[str]]) -> None:
        tool, argv = rec
        self._set_state("listening", note=f"Listening via {tool}")
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            with self._lock:
                self._proc = proc
        except OSError as exc:
            with self._lock:
                self._active = False
            self._set_state("error", note=f"Could not start {tool}: {exc}")
            return

        stdout = proc.stdout
        if stdout is None:
            return

        speaking = False
        buf = bytearray()
        speech_frames = 0
        silence_frames = 0
        peak_rms = 0.0

        try:
            while not self._stop_event.is_set():
                chunk = stdout.read(FRAME_BYTES)
                if not chunk:
                    _log(f"voice recorder {tool} EOF")
                    break
                rms = pcm_rms(chunk)
                if rms >= SPEECH_RMS_THRESHOLD:
                    if not speaking:
                        speaking = True
                        buf.clear()
                        speech_frames = 0
                        silence_frames = 0
                        peak_rms = rms
                    elif rms > peak_rms:
                        peak_rms = rms
                    buf.extend(chunk)
                    speech_frames += 1
                    silence_frames = 0
                    if speech_frames >= MAX_UTTERANCE_FRAMES:
                        _log(f"voice utterance cap frames={speech_frames} peak_rms={peak_rms:.0f}")
                        self._handle_utterance(bytes(buf))
                        speaking = False
                        buf.clear()
                        peak_rms = 0.0
                elif speaking:
                    buf.extend(chunk)
                    silence_frames += 1
                    if silence_frames >= SILENCE_END_FRAMES:
                        if speech_frames >= MIN_SPEECH_FRAMES:
                            _log(f"voice utterance frames={speech_frames} peak_rms={peak_rms:.0f}")
                            self._handle_utterance(bytes(buf))
                        speaking = False
                        buf.clear()
                        speech_frames = 0
                        silence_frames = 0
                        peak_rms = 0.0
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                if not self._stop_event.is_set():
                    self._active = False
                    self._state = "idle"

    def _dispatch_command(self, text: str, cfg: Config) -> tuple[bool, str]:
        """Run Tier 1 instant matching first; in Tier 2/3 fall back to LLM action planning."""
        intent = instant.match(text, platform="linux", app=None)
        if intent is not None:
            try:
                lines = instant.plan(intent, 1280, 720, (640, 360))
                ok, note = _execute_instant_lines(lines)
                if ok or cfg.tier < 2:
                    return ok, note
                _log(f"tier1 miss ({note}); falling back to tier{cfg.tier} llm")
            except instant.InstantError as exc:
                if cfg.tier < 2:
                    return False, str(exc)

        if cfg.tier >= 2:
            spec = _effective_llm_spec(cfg)
            _log(f"tier{cfg.tier} llm plan via {spec}: {text!r}")
            try:
                action_obj = _call_llm_json(spec, text, cfg)
                _log(f"tier{cfg.tier} llm action: {action_obj}")
                return _execute_llm_action(action_obj)
            except urllib.error.HTTPError as exc:
                detail = exc.read(240).decode("utf-8", "replace").replace("\n", " ")
                return False, f"AI error HTTP {exc.code} ({spec}): {detail[:100]}"
            except Exception as exc:
                return False, f"AI error ({spec}): {str(exc)[:110]}"

        return False, f"No Tier 1 command matched: {text}"

    def _handle_utterance(self, pcm: bytes) -> None:
        self._set_state("thinking", note="Transcribing…")
        try:
            load_credentials()
            cfg = load_config(self._config_path if self._config_path and self._config_path.exists() else None)
            stt_spec = _effective_stt_spec(cfg)
            _log(f"voice stt via {stt_spec} bytes={len(pcm)}")
            text = _transcribe_pcm(pcm, stt_spec, cfg).strip()
        except Exception as exc:
            self._set_state("error", note=f"Voice STT error: {str(exc)[:120]}")
            time.sleep(1.5)
            if not self._stop_event.is_set():
                self._set_state("listening")
            return

        if not text:
            _log("voice stt returned empty text")
            if not self._stop_event.is_set():
                self._set_state("listening")
            return

        _log(f"voice heard (tier {cfg.tier}): {text!r}")
        self._set_state("working", text=text, note=f"Heard: {text}")
        ok, note = self._dispatch_command(text, cfg)
        if ok and not note:
            _log("voice ignored non-command chatter")
            if not self._stop_event.is_set():
                self._set_state("listening")
            return
        self._set_state("done" if ok else "error", note=note, text=text)
        time.sleep(1.5)
        if not self._stop_event.is_set():
            self._set_state("listening")
