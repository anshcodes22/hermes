"""Always-on-top hovering HERMES logo with sideways Settings/Exit drawer.

Runs natively on both Linux (GTK 3 + optional WebKit2) and Windows (stdlib
tkinter, always-on-top overlay). No extra pip dependencies are required.

Behavior (both Linux and Windows):
- Always hovers on top of other apps as the compact black-on-white HERMES symbol
  pill (no text wordmark) with animated coral pulse rings reflecting voice state.
- On Ubuntu GNOME Wayland, defaults ``GDK_BACKEND=x11`` (when ``DISPLAY`` is
  available and not overridden) so XWayland honors ``set_keep_above(True)`` and
  the logo stays visible above Brave and other apps.
- Drag anywhere on screen to reposition.
- Click the logo to open a sideways drawer with ONLY two enlarged buttons:
  Settings (with a red/coral dot badge when an update is available) and Exit.
- Right-click the logo for a fallback menu (Settings / Exit).
- Briefly shows a floating text box above the logo ONLY when a valid command is
  executed (never for random chatter, silence, or "Transcribing…").
- Automatically starts the local HERMES brain (ws://127.0.0.1:8765/v1/session)
  when a Python runtime with brain dependencies is available and port 8765 is
  not already running, and stops it cleanly on Exit.
- Checks GitHub Releases in the background on startup and hourly.
- On first launch (before ``setup_complete = true``), automatically opens the
  first-run Setup Wizard asking for AI provider, API key (auto-saved to
  ``~/.config/hermes/.env`` with ``0600`` perms), and Tier (default Tier 2).
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from ..config import CONFIG_PATHS, load_config, load_credentials
from . import SYMBOL_PATH, _effective_repo, _open_window, check_latest_release, create_server
from .voice import (
    BRAIN_HOST,
    BRAIN_PORT,
    VoiceController,
    _is_wayland,
    _log,
    check_brain_running,
    find_brain_python,
)

ICON_SIZE = 54
CANVAS_SIZE = 96  # room for expanding concentric listening rings around the teardrop
UPDATE_CHECK_INTERVAL_SEC = 3600

# All 7 animated states for the hovering teardrop cursor (matching reference sheet):
#   idle, listening, thinking, working, paused, error, done
_TEARDROP_COLORS: dict[str, tuple[float, float, float]] = {
    "idle": (1.00, 0.41, 0.23),  # coral
    "listening": (1.00, 0.41, 0.23),
    "thinking": (1.00, 0.41, 0.23),
    "working": (1.00, 0.41, 0.23),
    "paused": (0.96, 0.65, 0.14),  # amber
    "error": (0.96, 0.25, 0.37),  # crimson-pink
    "done": (1.00, 0.41, 0.23),
}


def _teardrop_polygon(cx: float, cy: float, size: float = 20.0, steps: int = 18) -> list[tuple[float, float]]:
    """Sample the smooth teardrop cursor polygon pointing up-left (used by tkinter)."""
    # Exact same cubic Bezier geometry used by Cairo on Linux.
    p0 = (cx - 0.92 * size, cy - 0.92 * size)  # sharp tip (top-left)
    c1a, c1b, p1 = (
        (cx - 0.08 * size, cy - 0.72 * size),
        (cx + 1.05 * size, cy - 0.12 * size),
        (cx + 0.56 * size, cy + 0.56 * size),
    )
    c2a, c2b = (cx - 0.12 * size, cy + 1.05 * size), (cx - 0.72 * size, cy - 0.08 * size)

    def bez(a, b, c, d, t):
        mt = 1.0 - t
        return (
            mt * mt * mt * a[0] + 3 * mt * mt * t * b[0] + 3 * mt * t * t * c[0] + t * t * t * d[0],
            mt * mt * mt * a[1] + 3 * mt * mt * t * b[1] + 3 * mt * t * t * c[1] + t * t * t * d[1],
        )

    pts = [bez(p0, c1a, c1b, p1, i / steps) for i in range(steps + 1)]
    pts.extend(bez(p1, c2a, c2b, p0, i / steps) for i in range(1, steps))
    return pts


def _error_shake_offset(err_age_s: float) -> float:
    """One crisp damped horizontal shake lasting ~0.42s after entering error state."""
    if err_age_s < 0.0 or err_age_s > 0.42:
        return 0.0
    decay = 1.0 - (err_age_s / 0.42)
    return math.sin(err_age_s * 46.0) * 6.0 * decay


def _start_managed_brain() -> subprocess.Popen | None:
    """Start the local HERMES brain server in the background if not already running."""
    if check_brain_running(BRAIN_HOST, BRAIN_PORT):
        _log(f"brain already running on {BRAIN_HOST}:{BRAIN_PORT}")
        return None
    py = find_brain_python()
    if py is None:
        _log("brain runtime deps (httpx/websockets/PIL) not found in this Python; running standalone voice mode")
        return None
    try:
        env = os.environ.copy()
        repo_src = Path(__file__).resolve().parents[2]
        if repo_src.is_dir():
            prev = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{repo_src}{os.pathsep}{prev}" if prev else str(repo_src)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            [py, "-m", "hermes.cli", "serve", "--host", BRAIN_HOST, "--port", str(BRAIN_PORT), "--only-named-hosted"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=flags,
        )
        _log(f"brain started pid={proc.pid} python={py}")
        return proc
    except Exception as exc:
        _log(f"brain start failed: {exc}")
        return None


def _stop_managed_brain(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    _log("brain stopped")


def _run_gtk_desktop(*, port: int = 0, config_path: Path | None = None) -> int:
    import cairo
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, GLib, Gtk

    has_webkit = False
    WebKit2 = None
    try:
        gi.require_version("WebKit2", "4.1")
        from gi.repository import WebKit2 as _WK  # type: ignore

        WebKit2 = _WK
        has_webkit = True
    except Exception:
        try:
            gi.require_version("WebKit2", "4.0")
            from gi.repository import WebKit2 as _WK  # type: ignore

            WebKit2 = _WK
            has_webkit = True
        except Exception:
            has_webkit = False

    load_credentials()
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    cfg = load_config(cfg_path if cfg_path.exists() else None)
    wayland = _is_wayland()
    backend_name = os.environ.get("GDK_BACKEND", "auto")
    _log(
        f"desktop start os=linux backend={backend_name} wayland={wayland} "
        f"webkit={has_webkit} tier={cfg.tier} setup_complete={cfg.setup_complete}"
    )

    brain_proc = _start_managed_brain()

    import time as _time

    state_holder: dict[str, object] = {
        "voice": "idle",
        "phase": 0.0,
        "error_at": -10.0,
        "drawer_open": False,
        "update_available": False,
        "update_tag": "",
        "toast_timer": 0,
    }
    win_holder: dict[str, object] = {"panel": None, "webview": None, "view": None}
    stop_updates = threading.Event()
    widgets: dict[str, object] = {}

    def sync_window_size() -> None:
        win_obj = widgets.get("win")
        if win_obj is not None:
            try:
                win_obj.queue_resize()
                win_obj.resize(1, 1)
            except Exception:
                pass

    def show_toast(message: str, duration_ms: int = 3400) -> bool:
        lbl = widgets.get("toast_label")
        if lbl is None:
            return False
        text = (message or "").strip()
        if not text:
            return False
        if len(text) > 72:
            text = text[:69] + "…"
        old_timer = int(state_holder.get("toast_timer") or 0)
        if old_timer:
            try:
                GLib.source_remove(old_timer)
            except Exception:
                pass
            state_holder["toast_timer"] = 0
        lbl.set_text(text)
        lbl.set_visible(True)
        sync_window_size()

        def _hide_toast() -> bool:
            state_holder["toast_timer"] = 0
            lbl.set_visible(False)
            sync_window_size()
            return False

        state_holder["toast_timer"] = GLib.timeout_add(duration_ms, _hide_toast)
        return False

    def apply_update_badge(available: bool, tag: str) -> bool:
        state_holder["update_available"] = bool(available)
        state_holder["update_tag"] = tag or ""
        badge = widgets.get("update_badge")
        btn_s = widgets.get("btn_settings")
        if badge is not None:
            badge.set_visible(bool(available))
            badge.queue_draw()
        if btn_s is not None:
            tip = (
                f"Settings (Update available: {tag})"
                if available and tag
                else ("Settings (Update available)" if available else "Settings")
            )
            btn_s.set_tooltip_text(tip)
        if available:
            _log(f"update available tag={tag}")
        return False

    def on_update_status(available: bool, tag: str) -> None:
        GLib.idle_add(apply_update_badge, bool(available), str(tag or ""))

    def on_voice_state(st: str) -> None:
        if st == "error" and state_holder["voice"] != "error":
            state_holder["error_at"] = _time.monotonic()
        state_holder["voice"] = st

    # Hovering logo toast ONLY fires for valid executed commands (never chatter or noise).
    def on_command_toast(msg: str) -> None:
        GLib.idle_add(show_toast, msg)

    voice = VoiceController(on_state=on_voice_state, on_toast=on_command_toast, config_path=cfg_path)

    def start_voice_after_setup() -> None:
        voice.start()

    server, base_url, token = create_server(
        port=port,
        config_path=cfg_path,
        voice_controller=voice,
        on_setup_done=start_voice_after_setup,
        on_update_status=on_update_status,
    )
    server_url_root = base_url.split("/#token=", 1)[0]

    srv_thread = threading.Thread(target=server.serve_forever, daemon=True, name="hermes-ui-http")
    srv_thread.start()

    def _update_checker_loop() -> None:
        if stop_updates.wait(2.0):
            return
        while not stop_updates.is_set():
            try:
                cur_cfg = load_config(cfg_path if cfg_path.exists() else None)
                repo = _effective_repo(cur_cfg)
                info = check_latest_release(repo)
                if info.get("ok"):
                    on_update_status(bool(info.get("update_available")), str(info.get("latest_tag") or ""))
            except Exception as exc:
                _log(f"background update check failed: {exc}")
            if stop_updates.wait(UPDATE_CHECK_INTERVAL_SEC):
                return

    threading.Thread(target=_update_checker_loop, daemon=True, name="hermes-update-check").start()

    # Keep symbol.png strictly for window icon (hovering widget uses the coral teardrop cursor).
    _ = GdkPixbuf

    def open_panel(view: str) -> None:
        target_url = f"{server_url_root}/?view={view}#token={token}"
        _log(f"open_panel view={view} webkit={has_webkit}")
        if not has_webkit or WebKit2 is None:
            _open_window(target_url)
            return
        existing = win_holder["panel"]
        if existing is not None:
            try:
                wv_existing = win_holder["webview"]
                if wv_existing is not None and win_holder["view"] != view:
                    wv_existing.load_uri(target_url)
                    win_holder["view"] = view
                    existing.set_title("HERMES Setup" if view == "setup" else "HERMES Settings")
                existing.present()
                return
            except Exception:
                win_holder["panel"] = None
                win_holder["webview"] = None
                win_holder["view"] = None
        panel = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        panel.set_title("HERMES Setup" if view == "setup" else "HERMES Settings")
        panel.set_default_size(560, 720 if view == "setup" else 760)
        panel.set_position(Gtk.WindowPosition.CENTER)
        panel.set_icon_from_file(str(SYMBOL_PATH))
        wv = WebKit2.WebView()
        wv.load_uri(target_url)
        panel.add(wv)

        def _on_destroy(_w):
            win_holder["panel"] = None
            win_holder["webview"] = None
            win_holder["view"] = None

        panel.connect("destroy", _on_destroy)
        panel.show_all()
        win_holder["panel"] = panel
        win_holder["webview"] = wv
        win_holder["view"] = view

    # ==================== FLOATING HOVERING LOGO + ENLARGED SIDEWAYS DRAWER ====================
    css = Gtk.CssProvider()
    css.load_from_data(
        b"""
        window.hermes-float { background-color: transparent; }
        box.hermes-drawer {
            background-color: rgba(24, 26, 32, 0.96);
            border: 1px solid rgba(255, 255, 255, 0.18);
            border-radius: 999px;
            padding: 6px 8px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.38);
        }
        button.hermes-drawer-btn {
            background: transparent;
            background-image: none;
            border: 0;
            border-radius: 999px;
            color: #f9fafb;
            padding: 6px 13px;
            font-size: 18px;
            font-weight: 700;
            min-height: 38px;
            min-width: 40px;
        }
        button.hermes-drawer-btn:hover { background-color: rgba(255, 255, 255, 0.18); }
        button.hermes-exit-btn:hover { background-color: rgba(239, 68, 68, 0.90); color: #ffffff; }
        label.hermes-toast {
            background-color: rgba(20, 22, 28, 0.94);
            color: #f9fafb;
            border: 1px solid rgba(255, 255, 255, 0.16);
            border-radius: 10px;
            padding: 5px 10px;
            font-size: 12px;
            font-weight: 600;
        }
        """
    )
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    win.get_style_context().add_class("hermes-float")
    win.set_title("HERMES")
    win.set_decorated(False)
    win.set_resizable(True)
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_focus_on_map(False)
    win.set_app_paintable(True)
    win.stick()
    win.set_icon_from_file(str(SYMBOL_PATH))
    widgets["win"] = win

    screen = win.get_screen()
    visual = screen.get_rgba_visual()
    if visual is not None:
        win.set_visual(visual)

    def clear_bg(_w, cr):
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return False

    win.connect("draw", clear_bg)

    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    vbox.set_halign(Gtk.Align.END)
    vbox.set_valign(Gtk.Align.END)
    win.add(vbox)

    toast_label = Gtk.Label(label="")
    toast_label.get_style_context().add_class("hermes-toast")
    toast_label.set_halign(Gtk.Align.END)
    toast_label.set_line_wrap(True)
    toast_label.set_max_width_chars(32)
    toast_label.set_no_show_all(True)
    toast_label.set_visible(False)
    widgets["toast_label"] = toast_label
    vbox.pack_start(toast_label, False, False, 0)

    hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    hbox.set_valign(Gtk.Align.CENTER)
    hbox.set_halign(Gtk.Align.END)
    vbox.pack_start(hbox, False, False, 0)

    # Compact sideways drawer: ONLY enlarged Settings (with update dot badge) and Exit buttons
    drawer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    drawer.get_style_context().add_class("hermes-drawer")
    drawer.set_valign(Gtk.Align.CENTER)
    drawer.set_no_show_all(True)
    drawer.set_visible(False)

    is_x11_gdk = type(Gdk.Display.get_default()).__name__ == "X11Display"

    def set_drawer_open(want_open: bool) -> None:
        cur = bool(state_holder["drawer_open"])
        if cur == want_open:
            return
        state_holder["drawer_open"] = want_open
        wx, wy = win.get_position()
        if want_open:
            drawer.set_no_show_all(False)
            drawer.show_all()
            drawer.set_visible(True)
            badge = widgets.get("update_badge")
            if badge is not None:
                badge.set_visible(bool(state_holder["update_available"]))
            sync_window_size()
            if is_x11_gdk:
                nat_w = drawer.get_preferred_width()[1] + 6
                win.move(max(0, wx - nat_w), wy)
        else:
            nat_w = drawer.get_preferred_width()[1] + 6
            drawer.set_visible(False)
            sync_window_size()
            if is_x11_gdk:
                win.move(wx + nat_w, wy)
        _log(f"drawer open={want_open} pref_w={drawer.get_preferred_width()[1]}")

    settings_overlay = Gtk.Overlay()
    btn_settings = Gtk.Button(label="⚙")
    btn_settings.set_tooltip_text("Settings")
    btn_settings.get_style_context().add_class("hermes-drawer-btn")
    btn_settings.connect("clicked", lambda _b: (set_drawer_open(False), open_panel("settings")))
    settings_overlay.add(btn_settings)

    update_badge = Gtk.DrawingArea()
    update_badge.set_size_request(12, 12)
    update_badge.set_halign(Gtk.Align.END)
    update_badge.set_valign(Gtk.Align.START)
    update_badge.set_margin_top(3)
    update_badge.set_margin_end(4)
    update_badge.set_no_show_all(True)
    update_badge.set_visible(False)

    def draw_badge(_w, cr):
        if not state_holder["update_available"]:
            return False
        cr.set_source_rgba(0.98, 0.28, 0.22, 1.0)
        cr.arc(6, 6, 4.8, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.94)
        cr.set_line_width(1.2)
        cr.arc(6, 6, 4.8, 0, 2 * math.pi)
        cr.stroke()
        return False

    update_badge.connect("draw", draw_badge)
    settings_overlay.add_overlay(update_badge)
    settings_overlay.set_overlay_pass_through(update_badge, True)

    widgets["btn_settings"] = btn_settings
    widgets["update_badge"] = update_badge

    btn_exit = Gtk.Button(label="✕")
    btn_exit.set_tooltip_text("Exit HERMES")
    btn_exit.get_style_context().add_class("hermes-drawer-btn")
    btn_exit.get_style_context().add_class("hermes-exit-btn")

    def do_exit(_b=None) -> None:
        stop_updates.set()
        voice.stop()
        _stop_managed_brain(brain_proc)
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        Gtk.main_quit()

    btn_exit.connect("clicked", do_exit)
    drawer.pack_start(settings_overlay, False, False, 0)
    drawer.pack_start(btn_exit, False, False, 0)

    # Hovering coral teardrop cursor with all 7 animated states
    area = Gtk.DrawingArea()
    area.set_size_request(CANVAS_SIZE, CANVAS_SIZE)
    area.set_events(
        Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK
    )

    def _trace_teardrop(cr, cx: float, cy: float, size: float) -> None:
        cr.new_path()
        cr.move_to(cx - 0.92 * size, cy - 0.92 * size)
        cr.curve_to(
            cx - 0.08 * size,
            cy - 0.72 * size,
            cx + 1.05 * size,
            cy - 0.12 * size,
            cx + 0.56 * size,
            cy + 0.56 * size,
        )
        cr.curve_to(
            cx - 0.12 * size,
            cy + 1.05 * size,
            cx - 0.72 * size,
            cy - 0.08 * size,
            cx - 0.92 * size,
            cy - 0.92 * size,
        )
        cr.close_path()

    def draw_logo(_widget, cr):
        st = str(state_holder["voice"])
        phase = float(state_holder["phase"])
        shake = _error_shake_offset(_time.monotonic() - float(state_holder["error_at"])) if st == "error" else 0.0
        cx = CANVAS_SIZE / 2.0 + shake
        cy = CANVAS_SIZE / 2.0
        size = 21.0

        # 1. Soft background aura / state rings (matching uploaded reference states)
        if st == "listening":
            for k in (0.0, 0.34, 0.68):
                p = (phase + k) % 1.0
                r = 22.0 + p * 23.0
                alpha = (1.0 - p) * 0.68
                cr.set_source_rgba(1.0, 0.38, 0.20, alpha)
                cr.set_line_width(3.0)
                cr.arc(cx, cy, r, 0, 2 * math.pi)
                cr.stroke()
        elif st == "working":
            # Soft warm motion trail fading behind the teardrop tip
            for i, a in ((3, 0.10), (2, 0.18), (1, 0.28)):
                _trace_teardrop(cr, cx + i * 2.8, cy + i * 2.8, size * (1.0 - i * 0.06))
                cr.set_source_rgba(1.0, 0.44, 0.24, a)
                cr.fill()

        # Subtle dark drop shadow for crisp visibility over light or dark apps
        _trace_teardrop(cr, cx, cy + 2.5, size)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.26)
        cr.fill()

        # 2. Teardrop fill
        rgb = _TEARDROP_COLORS.get(st, _TEARDROP_COLORS["idle"])
        _trace_teardrop(cr, cx, cy, size)
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 1.0)
        cr.fill_preserve()

        # 3. Diagonal white shimmer sweep clipped inside the teardrop when thinking
        if st == "thinking":
            cr.save()
            cr.clip_preserve()
            sx = cx - size * 1.4 + phase * (size * 3.0)
            pat = cairo.LinearGradient(sx - 10, cy - size, sx + 14, cy + size)
            pat.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.0)
            pat.add_color_stop_rgba(0.5, 1.0, 1.0, 1.0, 0.62)
            pat.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
            cr.set_source(pat)
            cr.paint()
            cr.restore()
            _trace_teardrop(cr, cx, cy, size)

        # Glossy droplet highlight inside idle / listening / working
        if st in ("idle", "listening", "working", "thinking"):
            cr.save()
            cr.translate(cx - 2.0, cy - 1.5)
            cr.rotate(-0.65)
            cr.scale(1.0, 0.62)
            cr.arc(0, -4.5, 5.5, 0, 2 * math.pi)
            cr.set_source_rgba(1.0, 0.85, 0.78, 0.42)
            cr.fill()
            cr.restore()
            _trace_teardrop(cr, cx, cy, size)

        # 4. Crisp white outline
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
        cr.set_line_width(3.0)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()

        # 5. State glyphs inside the teardrop: pause (||), error (!), done (check)
        gcx, gcy = cx + 1.5, cy + 2.0
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if st == "paused":
            cr.set_line_width(3.4)
            cr.move_to(gcx - 4.0, gcy - 5.5)
            cr.line_to(gcx - 4.0, gcy + 5.5)
            cr.move_to(gcx + 4.0, gcy - 5.5)
            cr.line_to(gcx + 4.0, gcy + 5.5)
            cr.stroke()
        elif st == "error":
            cr.set_line_width(3.4)
            cr.move_to(gcx, gcy - 7.5)
            cr.line_to(gcx, gcy + 1.5)
            cr.stroke()
            cr.arc(gcx, gcy + 6.5, 1.9, 0, 2 * math.pi)
            cr.fill()
        elif st == "done":
            cr.set_line_width(3.2)
            cr.move_to(gcx - 6.0, gcy + 0.5)
            cr.line_to(gcx - 1.5, gcy + 5.2)
            cr.line_to(gcx + 7.0, gcy - 5.2)
            cr.stroke()
        return False

    area.connect("draw", draw_logo)

    hbox.pack_start(drawer, False, False, 0)
    hbox.pack_start(area, False, False, 0)

    def show_context_menu(ev) -> None:
        menu = Gtk.Menu()
        label = "Settings (Update available)" if state_holder["update_available"] else "Settings"
        item_settings = Gtk.MenuItem(label=label)
        item_settings.connect("activate", lambda _i: open_panel("settings"))
        item_exit = Gtk.MenuItem(label="Exit")
        item_exit.connect("activate", do_exit)
        menu.append(item_settings)
        menu.append(item_exit)
        menu.show_all()
        menu.popup_at_pointer(ev)

    drag = {"active": False, "moved": False, "start_x": 0.0, "start_y": 0.0}

    def on_press(_w, ev):
        if ev.button == 3:
            show_context_menu(ev)
            return True
        if ev.button != 1:
            return False
        drag["active"] = True
        drag["moved"] = False
        drag["start_x"] = ev.x_root
        drag["start_y"] = ev.y_root
        return True

    def on_motion(_w, ev):
        if not drag["active"] or drag["moved"]:
            return False
        dx = ev.x_root - drag["start_x"]
        dy = ev.y_root - drag["start_y"]
        if abs(dx) > 5 or abs(dy) > 5:
            drag["moved"] = True
            drag["active"] = False
            win.begin_move_drag(1, int(ev.x_root), int(ev.y_root), ev.time)
        return True

    def on_release(_w, ev):
        if ev.button != 1:
            return False
        was_active = drag["active"]
        was_moved = drag["moved"]
        drag["active"] = False
        drag["moved"] = False
        if was_active and not was_moved:
            set_drawer_open(not bool(state_holder["drawer_open"]))
        return True

    area.connect("button-press-event", on_press)
    area.connect("motion-notify-event", on_motion)
    area.connect("button-release-event", on_release)

    def tick() -> bool:
        state_holder["phase"] = (float(state_holder["phase"]) + 0.035) % 1.0
        area.queue_draw()
        return True

    GLib.timeout_add(45, tick)

    display = Gdk.Display.get_default()
    mon = display.get_primary_monitor() or display.get_monitor(0)
    if mon is not None:
        geo = mon.get_geometry()
        win.move(geo.x + geo.width - CANVAS_SIZE - 26, geo.y + geo.height - CANVAS_SIZE - 80)

    # Only allow quitting via clicking the hovering icon -> Exit button (block Alt+F4 / WM close).
    def _block_close(_w, _ev) -> bool:
        _log("ignored window close request (use Exit button)")
        return True

    def _block_alt_f4(_w, ev) -> bool:
        if ev.keyval in (Gdk.KEY_F4, Gdk.KEY_q, Gdk.KEY_Q) and (ev.state & Gdk.ModifierType.MOD1_MASK):
            if ev.keyval == Gdk.KEY_F4:
                _log("ignored Alt+F4 on hovering window (use Exit button)")
                return True
        return False

    win.connect("delete-event", _block_close)
    win.connect("key-press-event", _block_alt_f4)
    win.show_all()

    if not cfg.setup_complete:
        open_panel("setup")
    else:
        voice.start()

    try:
        Gtk.main()
    finally:
        stop_updates.set()
        voice.stop()
        _stop_managed_brain(brain_proc)
    return 0


def _run_tk_desktop(*, port: int = 0, config_path: Path | None = None) -> int:
    """Native always-on-top hovering HERMES logo + drawer on Windows via stdlib tkinter."""
    import time as _time
    import tkinter as tk

    load_credentials()
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    cfg = load_config(cfg_path if cfg_path.exists() else None)
    _log(f"desktop start os=windows backend=tkinter setup_complete={cfg.setup_complete}")

    brain_proc = _start_managed_brain()
    stop_updates = threading.Event()
    state_holder: dict[str, object] = {
        "voice": "idle",
        "phase": 0.0,
        "error_at": -10.0,
        "drawer_open": False,
        "update_available": False,
        "update_tag": "",
        "toast_after": None,
    }

    trans_color = "#010203"
    root = tk.Tk()
    root.title("HERMES")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=trans_color)
    try:
        root.wm_attributes("-transparentcolor", trans_color)
    except tk.TclError:
        pass

    toast_var = tk.StringVar(value="")
    toast_lbl = tk.Label(
        root,
        textvariable=toast_var,
        bg="#181a20",
        fg="#f9fafb",
        font=("Segoe UI", 9, "bold"),
        padx=10,
        pady=5,
        wraplength=240,
        relief="solid",
        bd=1,
    )

    row = tk.Frame(root, bg=trans_color)
    row.pack(anchor="e")

    drawer = tk.Frame(row, bg="#181a20", padx=8, pady=6, highlightthickness=1, highlightbackground="#3a3d45")

    def show_toast(msg: str) -> None:
        text = (msg or "").strip()
        if not text:
            return
        if len(text) > 72:
            text = text[:69] + "…"
        if state_holder["toast_after"] is not None:
            try:
                root.after_cancel(state_holder["toast_after"])
            except Exception:
                pass
        toast_var.set(text)
        toast_lbl.pack(before=row, anchor="e", pady=(0, 4))
        state_holder["toast_after"] = root.after(3400, lambda: toast_lbl.pack_forget())

    def on_voice_state(st: str) -> None:
        if st == "error" and state_holder["voice"] != "error":
            state_holder["error_at"] = _time.monotonic()
        state_holder["voice"] = st

    # Hovering logo toast ONLY fires for valid executed commands (never chatter or noise).
    def on_command_toast(msg: str) -> None:
        root.after(0, lambda m=msg: show_toast(m))

    voice = VoiceController(on_state=on_voice_state, on_toast=on_command_toast, config_path=cfg_path)

    def apply_update_badge(available: bool, tag: str) -> None:
        state_holder["update_available"] = bool(available)
        state_holder["update_tag"] = tag or ""
        badge_canvas.delete("all")
        if available:
            badge_canvas.create_oval(1, 1, 11, 11, fill="#fa4738", outline="#ffffff", width=1.2)
            badge_canvas.place(relx=1.0, rely=0.0, anchor="ne", x=-2, y=2)
        else:
            badge_canvas.place_forget()

    def on_update_status(available: bool, tag: str) -> None:
        root.after(0, lambda a=bool(available), t=str(tag or ""): apply_update_badge(a, t))

    server, base_url, token = create_server(
        port=port,
        config_path=cfg_path,
        voice_controller=voice,
        on_setup_done=voice.start,
        on_update_status=on_update_status,
    )
    server_url_root = base_url.split("/#token=", 1)[0]
    threading.Thread(target=server.serve_forever, daemon=True, name="hermes-ui-http").start()

    def open_panel(view: str) -> None:
        target_url = f"{server_url_root}/?view={view}#token={token}"
        _log(f"open_panel view={view} browser=window")
        _open_window(target_url)

    def toggle_drawer(want: bool | None = None) -> None:
        target = (not bool(state_holder["drawer_open"])) if want is None else want
        if target == bool(state_holder["drawer_open"]):
            return
        state_holder["drawer_open"] = target
        if target:
            drawer.pack(side="left", before=canvas, padx=(0, 6))
        else:
            drawer.pack_forget()
        _log(f"drawer open={target}")

    def do_exit() -> None:
        stop_updates.set()
        voice.stop()
        _stop_managed_brain(brain_proc)
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        root.destroy()

    settings_wrap = tk.Frame(drawer, bg="#181a20")
    settings_wrap.pack(side="left", padx=(0, 4))
    btn_settings = tk.Button(
        settings_wrap,
        text="⚙",
        command=lambda: (toggle_drawer(False), open_panel("settings")),
        bg="#181a20",
        fg="#f9fafb",
        activebackground="#323640",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        font=("Segoe UI Symbol", 15, "bold"),
        width=3,
        cursor="hand2",
    )
    btn_settings.pack(ipadx=4, ipady=2)

    badge_canvas = tk.Canvas(settings_wrap, width=12, height=12, bg="#181a20", highlightthickness=0)

    btn_exit = tk.Button(
        drawer,
        text="✕",
        command=do_exit,
        bg="#181a20",
        fg="#f9fafb",
        activebackground="#ef4444",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        font=("Segoe UI", 14, "bold"),
        width=3,
        cursor="hand2",
    )
    btn_exit.pack(side="left", ipadx=4, ipady=2)

    canvas = tk.Canvas(root, width=CANVAS_SIZE, height=CANVAS_SIZE, bg=trans_color, highlightthickness=0)
    canvas.pack(side="right")

    def draw_logo() -> None:
        canvas.delete("all")
        st = str(state_holder["voice"])
        phase = float(state_holder["phase"])
        shake = _error_shake_offset(_time.monotonic() - float(state_holder["error_at"])) if st == "error" else 0.0
        cx = CANVAS_SIZE / 2.0 + shake
        cy = CANVAS_SIZE / 2.0
        size = 21.0

        # Concentric expanding rings when listening
        if st == "listening":
            for k in (0.0, 0.36, 0.72):
                p = (phase + k) % 1.0
                r = 22.0 + p * 22.0
                col = "#ff683a" if p < 0.45 else ("#a0462c" if p < 0.78 else "#5a2b20")
                canvas.create_oval(cx - r, cy - r, cx + r, cy + r, outline=col, width=2.8)
        elif st == "working":
            for i, col in ((2, "#8f3f2a"), (1, "#c95331")):
                trail = [c for pt in _teardrop_polygon(cx + i * 3.0, cy + i * 3.0, size * (1.0 - i * 0.07)) for c in pt]
                canvas.create_polygon(trail, fill=col, outline="")

        fill_map = {
            "paused": "#f5a623",
            "error": "#f43f5e",
        }
        fill_col = fill_map.get(st, "#ff683a")
        pts = [c for pt in _teardrop_polygon(cx, cy, size) for c in pt]
        canvas.create_polygon(pts, fill=fill_col, outline="#ffffff", width=3, smooth=True)

        # Shimmer stripe for thinking state
        if st == "thinking":
            off = -10.0 + phase * 26.0
            canvas.create_line(cx + off - 6, cy - 11, cx + off + 6, cy + 12, fill="#ffd7c7", width=5, capstyle="round")
            canvas.create_polygon(pts, fill="", outline="#ffffff", width=3, smooth=True)

        gcx, gcy = cx + 1.5, cy + 2.0
        if st == "paused":
            canvas.create_line(gcx - 4, gcy - 5, gcx - 4, gcy + 5, fill="#ffffff", width=3.2, capstyle="round")
            canvas.create_line(gcx + 4, gcy - 5, gcx + 4, gcy + 5, fill="#ffffff", width=3.2, capstyle="round")
        elif st == "error":
            canvas.create_line(gcx, gcy - 7, gcx, gcy + 1.5, fill="#ffffff", width=3.2, capstyle="round")
            canvas.create_oval(gcx - 2, gcy + 4.5, gcx + 2, gcy + 8.5, fill="#ffffff", outline="")
        elif st == "done":
            canvas.create_line(
                gcx - 6,
                gcy + 0.5,
                gcx - 1.5,
                gcy + 5.2,
                gcx + 7,
                gcy - 5.2,
                fill="#ffffff",
                width=3.2,
                capstyle="round",
            )
        state_holder["phase"] = (phase + 0.035) % 1.0
        root.after(45, draw_logo)

    drag = {"x": 0, "y": 0, "moved": False}

    def on_down(ev) -> None:
        drag["x"] = ev.x_root
        drag["y"] = ev.y_root
        drag["moved"] = False

    def on_move(ev) -> None:
        dx = ev.x_root - drag["x"]
        dy = ev.y_root - drag["y"]
        if abs(dx) > 4 or abs(dy) > 4:
            drag["moved"] = True
        if drag["moved"]:
            root.geometry(f"+{root.winfo_x() + dx}+{root.winfo_y() + dy}")
            drag["x"] = ev.x_root
            drag["y"] = ev.y_root

    def on_up(_ev) -> None:
        if not drag["moved"]:
            toggle_drawer()

    def on_right_click(ev) -> None:
        menu = tk.Menu(root, tearoff=0)
        lbl = "Settings (Update available)" if state_holder["update_available"] else "Settings"
        menu.add_command(label=lbl, command=lambda: open_panel("settings"))
        menu.add_command(label="Exit", command=do_exit)
        menu.tk_popup(ev.x_root, ev.y_root)

    canvas.bind("<ButtonPress-1>", on_down)
    canvas.bind("<B1-Motion>", on_move)
    canvas.bind("<ButtonRelease-1>", on_up)
    canvas.bind("<Button-3>", on_right_click)
    # Only allow quitting via clicking the hovering icon -> Exit button (block Alt+F4 / WM close).
    root.protocol("WM_DELETE_WINDOW", lambda: _log("ignored WM_DELETE_WINDOW (use Exit button)"))
    root.bind_all("<Alt-F4>", lambda _e: "break")

    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    root.geometry(f"+{max(0, sw - CANVAS_SIZE - 28)}+{max(0, sh - CANVAS_SIZE - 90)}")

    def _update_checker_loop() -> None:
        if stop_updates.wait(2.0):
            return
        while not stop_updates.is_set():
            try:
                cur_cfg = load_config(cfg_path if cfg_path.exists() else None)
                info = check_latest_release(_effective_repo(cur_cfg))
                if info.get("ok"):
                    on_update_status(bool(info.get("update_available")), str(info.get("latest_tag") or ""))
            except Exception as exc:
                _log(f"background update check failed: {exc}")
            if stop_updates.wait(UPDATE_CHECK_INTERVAL_SEC):
                return

    threading.Thread(target=_update_checker_loop, daemon=True, name="hermes-update-check").start()
    draw_logo()

    if not cfg.setup_complete:
        open_panel("setup")
    else:
        voice.start()

    try:
        root.mainloop()
    finally:
        stop_updates.set()
        voice.stop()
        _stop_managed_brain(brain_proc)
    return 0


def launch_desktop(*, port: int = 0, config_path: str | Path | None = None) -> int:
    """Launch the floating HERMES logo + brain + Setup/Settings UI + voice listener."""
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    if sys.platform == "win32":
        try:
            return _run_tk_desktop(port=port, config_path=cfg_path)
        except Exception as exc:
            _log(f"Windows floating overlay unavailable: {exc}")
            print(f"Floating overlay unavailable ({exc}); opening desktop UI.", flush=True)
    else:
        # On Ubuntu GNOME Wayland, native Wayland ignores set_keep_above(True);
        # XWayland (GDK_BACKEND=x11) honors Always on Top cleanly when DISPLAY exists.
        if sys.platform.startswith("linux") and os.environ.get("DISPLAY") and "GDK_BACKEND" not in os.environ:
            os.environ["GDK_BACKEND"] = "x11"
        try:
            return _run_gtk_desktop(port=port, config_path=cfg_path)
        except Exception as exc:
            _log(f"GTK floating overlay unavailable: {exc}")
            print(f"GTK floating overlay unavailable ({exc}); opening desktop UI.", flush=True)

    load_credentials()
    brain_proc = _start_managed_brain()
    voice = VoiceController(config_path=cfg_path)
    cfg = load_config(cfg_path if cfg_path.exists() else None)
    if cfg.setup_complete:
        voice.start()
    server, url, _tok = create_server(
        port=port, config_path=cfg_path, voice_controller=voice, on_setup_done=voice.start
    )
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        voice.stop()
        _stop_managed_brain(brain_proc)
        server.server_close()
    return 0
