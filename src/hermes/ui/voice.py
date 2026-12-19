"""Voice-only desktop listener for Linux (no terminal required).

Captures 16 kHz mono PCM16 from the default microphone using whichever system
tool is available (`pw-record`, `parec`, or `arecord`), detects utterances with
lightweight RMS energy endpointing, transcribes them using the configured STT
provider (`audio/stt.py`), and executes Tier 1 instant commands immediately.

All API keys are loaded strictly from the environment (populated from
`~/.config/hermes/.env` on desktop launch). Nothing is ever logged with secrets.
"""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
import subprocess
import threading
import time
from typing import Callable

from .. import instant
from ..config import Config, load_config, load_credentials

SAMPLE_RATE = 16000
FRAME_MS = 100
FRAME_BYTES = int(SAMPLE_RATE * FRAME_MS / 1000) * 2  # PCM16 mono
SPEECH_RMS_THRESHOLD = 420.0
SILENCE_END_FRAMES = 9  # ~0.9s silence ends utterance
MIN_SPEECH_FRAMES = 3  # ~0.3s minimum speech
MAX_UTTERANCE_FRAMES = 120  # ~12s hard cap per utterance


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


def _execute_instant_lines(lines: list[str]) -> tuple[bool, str]:
    """Best-effort execution of Tier 1 instant command lines on Linux."""
    ran: list[str] = []
    xdotool = shutil.which("xdotool")
    for line in lines:
        if line.startswith('open "') and line.endswith('"'):
            target = line[6:-1]
            if shutil.which(target):
                subprocess.Popen([target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ran.append(f"opened {target}")
            elif shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                ran.append(f"opened {target}")
            else:
                return False, f"App not found: {target}"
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
            ran.append(f"pressed {combo}")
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
                ran.append("scrolled")
            else:
                return False, "Install xdotool to scroll"
    return (True, ", ".join(ran)) if ran else (False, "No executable action")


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
    import json
    import urllib.request

    wav_bytes = _pcm_to_wav(pcm, SAMPLE_RATE)
    vendor, _, model = stt_spec.partition(":")
    vendor = vendor.lower()
    if vendor == "gemini":
        key = cfg.api_key("gemini")
        if not key:
            raise RuntimeError("GEMINI_API_KEY not set")
        m = model or "gemini-2.5-flash"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": "Transcribe this audio verbatim. Return only the spoken words."},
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
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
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


def _effective_stt_spec(cfg: Config) -> str:
    """Pick the best configured STT backend matching saved API keys."""
    configured = (getattr(cfg, "stt", "") or "").strip()
    if configured:
        vendor = configured.split(":", 1)[0].lower()
        if vendor in ("whisper-local", "parakeet", "canary", "whisper", "fake"):
            return configured
        if cfg.api_key(vendor):
            return configured
    if cfg.api_key("openai"):
        return "openai:gpt-4o-mini-transcribe"
    if cfg.api_key("gemini"):
        return "gemini:gemini-2.5-flash"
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

        try:
            while not self._stop_event.is_set():
                chunk = stdout.read(FRAME_BYTES)
                if not chunk:
                    break
                rms = pcm_rms(chunk)
                if rms >= SPEECH_RMS_THRESHOLD:
                    if not speaking:
                        speaking = True
                        buf.clear()
                        speech_frames = 0
                        silence_frames = 0
                    buf.extend(chunk)
                    speech_frames += 1
                    silence_frames = 0
                    if speech_frames >= MAX_UTTERANCE_FRAMES:
                        self._handle_utterance(bytes(buf))
                        speaking = False
                        buf.clear()
                elif speaking:
                    buf.extend(chunk)
                    silence_frames += 1
                    if silence_frames >= SILENCE_END_FRAMES:
                        if speech_frames >= MIN_SPEECH_FRAMES:
                            self._handle_utterance(bytes(buf))
                        speaking = False
                        buf.clear()
                        speech_frames = 0
                        silence_frames = 0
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

    def _handle_utterance(self, pcm: bytes) -> None:
        self._set_state("thinking", note="Transcribing…")
        try:
            load_credentials()
            cfg = load_config(self._config_path if self._config_path and self._config_path.exists() else None)
            stt_spec = _effective_stt_spec(cfg)
            text = _transcribe_pcm(pcm, stt_spec, cfg).strip()
        except Exception as exc:
            self._set_state("error", note=f"Voice STT error: {str(exc)[:120]}")
            time.sleep(1.0)
            if not self._stop_event.is_set():
                self._set_state("listening")
            return

        if not text:
            if not self._stop_event.is_set():
                self._set_state("listening")
            return

        self._set_state("working", text=text, note="Running command…")
        intent = instant.match(text, platform="linux", app=None)
        if intent is not None:
            try:
                lines = instant.plan(intent, 1280, 720, (640, 360))
                ok, note = _execute_instant_lines(lines)
                self._set_state("done" if ok else "error", note=note, text=text)
            except instant.InstantError as exc:
                self._set_state("error", note=str(exc), text=text)
        else:
            # Tier 2 / Tier 3 task acknowledged — full screen/brain actions run when brain is connected.
            self._set_state("done", note=f"Heard (Tier {cfg.tier}): {text}", text=text)
        time.sleep(0.9)
        if not self._stop_event.is_set():
            self._set_state("listening")
