"""Cross-platform desktop UI for Linux and Windows.

Runs a tiny stdlib-only HTTP server strictly on ``127.0.0.1`` with a fresh
per-launch bearer token and strict Content-Security-Policy. No extra pip or
Cargo dependencies are required, so it works identically inside both the Linux
AppImage and Windows embeddable-Python MSI.

Features:
- Rounded floating window with light/dark theme
- Tier 1 (default: instant commands, app opening, tab switching, fast element
  clicks), Tier 2 (local/fast AI), and Tier 3 (full combo + fallback + Live)
- Settings editor persisting safely to ``~/.config/hermes/config.toml``
  (atomic write, ``0600`` perms, never writes API keys to disk)
- GitHub Release update checker showing an in-app banner when a newer version
  is published, plus direct Linux AppImage & Windows MSI download links
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .. import __version__, instant, update
from ..brain import router
from ..config import (
    CONFIG_PATHS,
    CREDENTIAL_ENV_MAP,
    Config,
    delete_credential,
    load_config,
    load_credentials,
    save_credential,
)

HTML_PATH = Path(__file__).with_name("index.html")
SYMBOL_PATH = Path(__file__).with_name("symbol.png")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
MAX_BODY_BYTES = 64 * 1024
ALLOWED_KEYS = (
    "tier",
    "setup_complete",
    "provider",
    "simple_provider",
    "fallback_provider",
    "live_provider",
    "decider",
    "stt",
    "update_repo",
)

PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "anthropic": {
        "label": "Claude (Anthropic)",
        "provider": "anthropic:claude-sonnet-4-5",
        "stt": "parakeet:v3",
        "env": "ANTHROPIC_API_KEY",
        "placeholder": "sk-ant-...",
    },
    "openai": {
        "label": "OpenAI",
        "provider": "openai:gpt-6-luna",
        "stt": "openai:gpt-4o-mini-transcribe",
        "env": "OPENAI_API_KEY",
        "placeholder": "sk-...",
    },
    "gemini": {
        "label": "Gemini (Google)",
        "provider": "gemini:gemini-3.5-flash-lite",
        "stt": "gemini:gemini-3.5-flash-lite",
        "env": "GEMINI_API_KEY",
        "placeholder": "AIza...",
    },
    "openrouter": {
        "label": "OpenRouter",
        "provider": "openrouter:anthropic/claude-haiku-5.5",
        "stt": "parakeet:v3",
        "env": "OPENROUTER_API_KEY",
        "placeholder": "sk-or-...",
    },
    "deepseek": {
        "label": "DeepSeek",
        "provider": "deepseek:deepseek-flash",
        "stt": "deepseek:asr",
        "env": "DEEPSEEK_API_KEY",
        "placeholder": "sk-...",
    },
    "ollama": {
        "label": "Local (Ollama)",
        "provider": "ollama:qwen2.5vl:3b",
        "stt": "whisper-local",
        "env": "",
        "placeholder": "No API key needed",
    },
}


def _current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _effective_repo(cfg: Config) -> str:
    raw = (getattr(cfg, "update_repo", "") or "").strip()
    if raw and REPO_PATTERN.match(raw):
        return raw
    return update.FEED_REPO


def download_links(repo: str) -> dict[str, str]:
    base = f"https://github.com/{repo}/releases/latest/download"
    return {
        "repo": repo,
        "releases_page": f"https://github.com/{repo}/releases/latest",
        "ubuntu_deb": f"{base}/Hermes-linux-amd64.deb",
        "linux_appimage": f"{base}/Hermes-linux-x86_64.AppImage",
        "windows_exe": f"{base}/Hermes-windows-x64.exe",
        "windows_msi": f"{base}/Hermes-windows-x64.msi",
        "checksums": f"{base}/SHA256SUMS",
        "latest_json": f"{base}/latest.json",
    }


def _parse_semver(tag: str) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (tag or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


INSTALLED_RELEASE_FILE = Path.home() / ".config" / "hermes" / "installed_release.json"
MAX_INSTALLER_BYTES = 250 * 1024 * 1024  # 250 MiB safety cap


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``<64-hex>  <filename>`` lines from SHA256SUMS."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        m = re.match(r"^\s*([0-9a-fA-F]{64})\s+\*?(\S+)\s*$", line)
        if m:
            out[m.group(2)] = m.group(1).lower()
    return out


def _select_update_asset() -> tuple[str, str]:
    """Return ``(install_kind, asset_filename)`` for the current platform/install."""
    if sys.platform == "win32":
        return "exe", "Hermes-windows-x64.exe"
    if os.environ.get("APPIMAGE"):
        return "appimage", "Hermes-linux-x86_64.AppImage"
    if Path("/usr/lib/hermes/hermes").is_dir() or shutil.which("dpkg"):
        return "deb", "Hermes-linux-amd64.deb"
    return "appimage", "Hermes-linux-x86_64.AppImage"


def _read_installed_release(path: Path | None = None) -> dict[str, Any]:
    target = path if path is not None else INSTALLED_RELEASE_FILE
    if not target.is_file():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_installed_release(info: dict[str, Any], path: Path | None = None) -> None:
    target = path if path is not None else INSTALLED_RELEASE_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")


def _check_github_https(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in update.GITHUB_HOSTS:
        raise RuntimeError(f"Refused non-GitHub HTTPS URL: {url}")


def check_latest_release(
    repo: str,
    current_version: str = __version__,
    *,
    timeout: float = 10.0,
    installed_stamp_path: Path | None = None,
) -> dict[str, Any]:
    """Check GitHub Releases API (HTTPS only, no cookies/auth/ids) for a newer tag or republished asset."""
    if not REPO_PATTERN.match(repo):
        return {
            "ok": False,
            "current": current_version,
            "update_available": False,
            "error": f"Invalid GitHub repository name: {repo!r} (expected owner/repo).",
            "downloads": download_links(update.FEED_REPO),
        }
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": update.USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"GitHub returned HTTP {resp.status}")
            raw = resp.read(256 * 1024)
        data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "current": current_version,
            "update_available": False,
            "repo": repo,
            "error": f"No published release found at {repo} (HTTP {exc.code}).",
            "downloads": download_links(repo),
        }
    except Exception as exc:
        return {
            "ok": False,
            "current": current_version,
            "update_available": False,
            "repo": repo,
            "error": f"Could not check GitHub updates: {exc}",
            "downloads": download_links(repo),
        }
    tag = str(data.get("tag_name") or "").strip()
    latest = _parse_semver(tag)
    current = _parse_semver(current_version)
    newer = bool(latest and current and latest > current)

    # Also detect a republished asset on the same tag (e.g. v1.0.0 rebuilt on push).
    kind, asset_name = _select_update_asset()
    asset_digest = ""
    asset_updated_at = ""
    for asset in data.get("assets") or []:
        if isinstance(asset, dict) and asset.get("name") == asset_name:
            asset_updated_at = str(asset.get("updated_at") or "")
            asset_digest = str(asset.get("digest") or "")
            break
    stamp = _read_installed_release(installed_stamp_path)
    if not newer and stamp and stamp.get("asset_name") == asset_name:
        if asset_digest and stamp.get("digest") and asset_digest != stamp.get("digest"):
            newer = True
        elif asset_updated_at and stamp.get("updated_at") and asset_updated_at != stamp.get("updated_at"):
            newer = True
    elif not newer and not stamp and asset_updated_at:
        # Compare remote asset timestamp against our installed package mtime (grace 120s).
        try:
            from datetime import datetime, timezone

            remote_dt = datetime.fromisoformat(asset_updated_at.replace("Z", "+00:00"))
            pkg_file = Path(__file__)
            local_dt = datetime.fromtimestamp(pkg_file.stat().st_mtime, tz=timezone.utc)
            if (remote_dt - local_dt).total_seconds() > 120:
                newer = True
        except Exception:
            pass

    html_url = str(data.get("html_url") or "")
    if not html_url.startswith(f"https://github.com/{repo}/"):
        html_url = download_links(repo)["releases_page"]
    return {
        "ok": True,
        "repo": repo,
        "current": current_version,
        "latest_tag": tag,
        "latest_version": tag.lstrip("v"),
        "published_at": str(data.get("published_at") or ""),
        "asset_name": asset_name,
        "install_kind": kind,
        "asset_digest": asset_digest,
        "asset_updated_at": asset_updated_at,
        "notes_url": html_url,
        "update_available": newer,
        "downloads": download_links(repo),
    }


def download_and_install_update(
    repo: str,
    *,
    timeout: float = 120.0,
    dest_dir: Path | None = None,
    installed_stamp_path: Path | None = None,
    run_installer: bool = True,
) -> dict[str, Any]:
    """Download the matching installer from GitHub Releases, verify SHA-256, and launch install."""
    import hashlib
    import tempfile

    if not REPO_PATTERN.match(repo):
        raise ValueError(f"Invalid GitHub repository name: {repo!r}")

    info = check_latest_release(repo, timeout=15.0, installed_stamp_path=installed_stamp_path)
    if not info.get("ok"):
        raise RuntimeError(info.get("error") or "Could not reach GitHub Releases")

    tag = info["latest_tag"]
    kind, asset_name = _select_update_asset()
    base = f"https://github.com/{repo}/releases/download/{tag}"
    sums_url = f"{base}/SHA256SUMS"
    asset_url = f"{base}/{asset_name}"
    _check_github_https(sums_url)
    _check_github_https(asset_url)

    def _fetch(u: str, max_bytes: int) -> bytes:
        req = urllib.request.Request(u, headers={"User-Agent": update.USER_AGENT}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _check_github_https(resp.geturl())
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(64 * 1024)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    raise RuntimeError("Download exceeded safety size limit")
                chunks.append(buf)
        return b"".join(chunks)

    sums = parse_sha256sums(_fetch(sums_url, 256 * 1024).decode("utf-8", "replace"))
    expected = sums.get(asset_name)
    if not expected:
        raise RuntimeError(f"SHA256SUMS does not list {asset_name}; refusing unverified update.")

    payload = _fetch(asset_url, MAX_INSTALLER_BYTES)
    actual = hashlib.sha256(payload).hexdigest().lower()
    if actual != expected:
        raise RuntimeError(f"SHA-256 mismatch for {asset_name}; refusing corrupted download.")

    out_dir = dest_dir if dest_dir is not None else Path(tempfile.gettempdir()) / "hermes-update"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / asset_name
    target.write_bytes(payload)

    _write_installed_release(
        {
            "tag": tag,
            "asset_name": asset_name,
            "sha256": actual,
            "digest": info.get("asset_digest") or f"sha256:{actual}",
            "updated_at": info.get("asset_updated_at") or "",
        },
        path=installed_stamp_path,
    )

    msg = f"Downloaded & verified {asset_name} ({actual[:12]}…)."
    if run_installer:
        if kind == "deb":
            if shutil.which("pkexec"):
                subprocess.Popen(["pkexec", "apt", "install", "-y", str(target)])
                msg = f"Verified {asset_name}. Complete the password prompt to finish updating, then reopen HERMES."
            else:
                msg = f"Verified {asset_name} at {target}. Run: sudo apt install -y {target}"
        elif kind == "appimage":
            cur = os.environ.get("APPIMAGE")
            if cur and Path(cur).exists():
                os.chmod(target, 0o755)
                shutil.move(str(target), cur)
                msg = "Updated AppImage! Click Exit and reopen HERMES to run the new version."
            else:
                os.chmod(target, 0o755)
                msg = f"Downloaded & verified {target}."
        elif kind == "exe":
            subprocess.Popen([str(target)])
            msg = f"Verified {asset_name} and launched the installer."

    return {
        "ok": True,
        "tag": tag,
        "asset_name": asset_name,
        "install_kind": kind,
        "sha256": actual,
        "path": str(target),
        "message": msg,
    }


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value))


def write_settings(config_path: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Safely update allowed top-level keys in config.toml (atomic, 0600 perms)."""
    clean: dict[str, Any] = {}
    for key in ALLOWED_KEYS:
        if key not in updates:
            continue
        val = updates[key]
        if key == "tier":
            tier = int(val)
            if tier not in (1, 2, 3):
                raise ValueError("tier must be 1, 2, or 3")
            clean[key] = tier
        elif key == "setup_complete":
            clean[key] = bool(val)
        elif key == "update_repo":
            repo = str(val or "").strip()
            if repo and not REPO_PATTERN.match(repo):
                raise ValueError("update_repo must be empty or 'owner/repo'")
            clean[key] = repo
        else:
            text = str(val or "").strip()
            if "\n" in text or "\r" in text or len(text) > 256:
                raise ValueError(f"invalid value for {key}")
            clean[key] = text

    existing_lines: list[str] = []
    if config_path.is_file():
        existing_lines = config_path.read_text(encoding="utf-8-sig").splitlines()

    # Replace top-level assignments in place; preserve everything else (tables/comments).
    written: set[str] = set()
    out_lines: list[str] = []
    in_table = False
    for line in existing_lines:
        stripped = line.strip()
        if stripped.startswith("[") and not stripped.startswith("[["):
            # Flush any new keys right before the first TOML table header.
            if not in_table:
                for k, v in clean.items():
                    if k not in written:
                        out_lines.append(f"{k} = {_toml_value(v)}")
                        written.add(k)
            in_table = True
            out_lines.append(line)
            continue
        if not in_table and "=" in line and not stripped.startswith("#"):
            lhs = line.split("=", 1)[0].strip().replace("-", "_")
            if lhs in clean:
                out_lines.append(f"{lhs} = {_toml_value(clean[lhs])}")
                written.add(lhs)
                continue
        out_lines.append(line)

    for k, v in clean.items():
        if k not in written:
            out_lines.append(f"{k} = {_toml_value(v)}")

    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".tmp")
    tmp.write_text("\n".join(out_lines).rstrip() + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(config_path)
    return clean


def _preview_command(text: str, cfg: Config, *, platform: str, app: str | None) -> dict[str, Any]:
    """Run Tier 1 instant matching and report which tier would handle `text`."""
    intent = instant.match(text, platform=platform, app=app or None)
    if intent is not None:
        try:
            lines = instant.plan(intent, 1280, 720, (640, 360))
        except instant.InstantError as exc:
            return {"ok": False, "tier": 1, "route": "instant", "commands": [], "message": str(exc)}
        return {
            "ok": True,
            "tier": 1,
            "route": f"Tier 1 · Instant ({intent.kind})",
            "commands": lines,
            "message": f"Matched immediately with no model call: {', '.join(lines)}",
        }
    if cfg.tier == 1:
        return {
            "ok": True,
            "tier": 1,
            "route": "Tier 1 · Instant only",
            "commands": [],
            "message": (
                "No Tier 1 instant command matched. Try 'open browser', 'open files', "
                "'next tab', 'tab 2', 'new tab', 'address bar', 'scroll down', 'copy', "
                "'paste', 'find', or switch to Tier 2/3 in Settings for AI planning."
            ),
        }
    spec, route = router.pick_provider(text, cfg)
    return {
        "ok": True,
        "tier": cfg.tier,
        "route": f"Tier {cfg.tier} · {route} ({spec})",
        "commands": [],
        "message": f"Would route to {spec} ({route}) via the HERMES brain.",
    }


def _make_handler(
    token: str,
    config_path: Path,
    *,
    env_path: Path | None = None,
    voice_controller: Any = None,
    on_setup_done: Any = None,
    on_update_status: Any = None,
):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").split(":", 1)[0].strip("[]").lower()
            return host in ("127.0.0.1", "localhost")

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: dict[str, Any]) -> None:
            self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def _authed(self) -> bool:
            got = self.headers.get("X-Hermes-Token") or ""
            return secrets.compare_digest(got, token)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("request too large")
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("expected JSON object")
            return data

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                self._json(HTTPStatus.FORBIDDEN, {"error": "loopback only"})
                return
            parsed = urlsplit(self.path)
            if parsed.path in ("/", "/index.html"):
                html = HTML_PATH.read_text(encoding="utf-8")
                self._send(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")
                return
            if not self._authed():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "missing or invalid token"})
                return
            if parsed.path == "/api/state":
                from .voice import check_brain_running

                cfg = load_config(config_path if config_path.exists() else None)
                repo = _effective_repo(cfg)
                voice_info = (
                    voice_controller.status()
                    if voice_controller is not None
                    else {"active": False, "state": "idle", "last_text": "", "last_note": "", "backend": None}
                )
                self._json(
                    HTTPStatus.OK,
                    {
                        "version": __version__,
                        "platform": _current_platform(),
                        "config_path": str(config_path),
                        "setup_complete": bool(cfg.setup_complete),
                        "brain_running": bool(voice_info.get("brain_running"))
                        if "brain_running" in voice_info
                        else check_brain_running(),
                        "settings": {k: getattr(cfg, k) for k in ALLOWED_KEYS},
                        "keys_present": {
                            vendor: bool(cfg.api_key(vendor)) for vendor in CREDENTIAL_ENV_MAP if vendor != "groq"
                        }
                        | {"groq": bool(os.environ.get("GROQ_API_KEY"))},
                        "provider_defaults": PROVIDER_DEFAULTS,
                        "voice": voice_info,
                        "downloads": download_links(repo),
                    },
                )
                return
            if parsed.path == "/api/log":
                from .voice import LOG_PATH, read_log_entries

                qs = parse_qs(parsed.query)
                try:
                    limit = int((qs.get("limit") or ["100"])[0])
                except ValueError:
                    limit = 100
                self._json(HTTPStatus.OK, {"ok": True, "path": str(LOG_PATH), "entries": read_log_entries(limit)})
                return
            if parsed.path == "/api/updates":
                cfg = load_config(config_path if config_path.exists() else None)
                qs = parse_qs(parsed.query)
                override = (qs.get("repo") or [""])[0].strip()
                repo = override if override and REPO_PATTERN.match(override) else _effective_repo(cfg)
                info = check_latest_release(repo)
                if callable(on_update_status):
                    try:
                        on_update_status(bool(info.get("update_available")), str(info.get("latest_tag") or ""))
                    except Exception:
                        pass
                self._json(HTTPStatus.OK, info)
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host():
                self._json(HTTPStatus.FORBIDDEN, {"error": "loopback only"})
                return
            if not self._authed():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "missing or invalid token"})
                return
            parsed = urlsplit(self.path)
            try:
                body = self._read_json()
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if parsed.path == "/api/settings":
                try:
                    saved = write_settings(config_path, body)
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                cfg = load_config(config_path if config_path.exists() else None)
                repo = _effective_repo(cfg)
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "saved": saved,
                        "settings": {k: getattr(cfg, k) for k in ALLOWED_KEYS},
                        "downloads": download_links(repo),
                    },
                )
                return
            if parsed.path == "/api/credentials":
                vendor = str(body.get("vendor") or "").strip().lower()
                api_key = str(body.get("api_key") or "").strip()
                try:
                    if body.get("delete"):
                        env_name = delete_credential(vendor, env_path)
                        self._json(HTTPStatus.OK, {"ok": True, "vendor": vendor, "env": env_name, "saved": False})
                    else:
                        env_name = save_credential(vendor, api_key, env_path)
                        self._json(HTTPStatus.OK, {"ok": True, "vendor": vendor, "env": env_name, "saved": True})
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            if parsed.path == "/api/setup/complete":
                updates = dict(body)
                updates["setup_complete"] = True
                if "tier" not in updates:
                    updates["tier"] = 2
                try:
                    saved = write_settings(config_path, updates)
                except ValueError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if callable(on_setup_done):
                    try:
                        on_setup_done()
                    except Exception:
                        pass
                cfg = load_config(config_path if config_path.exists() else None)
                self._json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "saved": saved,
                        "setup_complete": bool(cfg.setup_complete),
                        "settings": {k: getattr(cfg, k) for k in ALLOWED_KEYS},
                    },
                )
                return
            if parsed.path == "/api/voice/toggle":
                if voice_controller is None:
                    self._json(
                        HTTPStatus.OK,
                        {
                            "ok": False,
                            "active": False,
                            "state": "idle",
                            "last_note": "Voice listener is available in `hermes desktop`.",
                        },
                    )
                    return
                want = body.get("active")
                if want is None:
                    active = voice_controller.toggle()
                elif bool(want):
                    voice_controller.start()
                    active = True
                else:
                    voice_controller.stop()
                    active = False
                self._json(HTTPStatus.OK, {"ok": True, **voice_controller.status(), "active": active})
                return
            if parsed.path == "/api/updates/install":
                cfg = load_config(config_path if config_path.exists() else None)
                override = str(body.get("repo") or "").strip()
                repo = override if override and REPO_PATTERN.match(override) else _effective_repo(cfg)
                try:
                    result = download_and_install_update(repo)
                except Exception as exc:
                    self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                    return
                if callable(on_update_status):
                    try:
                        on_update_status(False, str(result.get("tag") or ""))
                    except Exception:
                        pass
                self._json(HTTPStatus.OK, result)
                return
            if parsed.path == "/api/run":
                text = str(body.get("text") or "").strip()
                if not text:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "empty command"})
                    return
                app = str(body.get("app") or "").strip() or None
                cfg = load_config(config_path if config_path.exists() else None)
                self._json(
                    HTTPStatus.OK,
                    _preview_command(text, cfg, platform=_current_platform(), app=app),
                )
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


def create_server(
    *,
    port: int = 0,
    config_path: str | Path | None = None,
    token: str | None = None,
    env_path: str | Path | None = None,
    voice_controller: Any = None,
    on_setup_done: Any = None,
    on_update_status: Any = None,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create the local UI HTTP server and return ``(server, url, token)``."""
    tok = token or secrets.token_urlsafe(24)
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    epath = Path(env_path).expanduser() if env_path else None
    server = ThreadingHTTPServer(
        ("127.0.0.1", port),
        _make_handler(
            tok,
            cfg_path,
            env_path=epath,
            voice_controller=voice_controller,
            on_setup_done=on_setup_done,
            on_update_status=on_update_status,
        ),
    )
    host, actual_port = server.server_address[:2]
    url = f"http://{host}:{actual_port}/#token={tok}"
    return server, url, tok


def _open_window(url: str) -> None:
    """Prefer a standalone frameless app window when Chromium/Chrome/Edge exists."""
    for bin_name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "msedge"):
        exe = shutil.which(bin_name)
        if exe:
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=460,720"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                pass
    webbrowser.open(url)


def serve_ui(*, port: int = 0, config_path: str | Path | None = None, open_browser: bool = True) -> int:
    load_credentials()
    server, url, _token = create_server(port=port, config_path=config_path)
    print(f"HERMES UI running at {url}", flush=True)
    print("Press Ctrl+C to close.", flush=True)
    if open_browser:
        _open_window(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
