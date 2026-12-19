"""Always-on-top hovering HERMES logo with sideways Settings/Exit drawer.

Runs on Linux with GTK 3 (and native WebKit2 when available for Setup/Settings).
No extra pip dependencies are required — uses system python3-gi, gir1.2-gtk-3.0,
and optionally gir1.2-webkit2-4.1.

Behavior:
- Always hovers on top as the compact HERMES symbol logo (no text wordmark).
- Shows live voice/task state via animated coral pulse rings (matching the
  reference design in assets/hermes-app-states-dark.png).
- Drag anywhere on screen to reposition.
- Click the logo to slide open a very small sideways drawer with ONLY two
  buttons: Settings and Exit.
- On first launch (before ``setup_complete = true``), automatically opens the
  first-run Setup Wizard asking for AI provider, API key (auto-saved to
  ``~/.config/hermes/.env`` with ``0600`` perms), and Tier (default Tier 2).
"""

from __future__ import annotations

import math
import threading
import webbrowser
from pathlib import Path

from ..config import CONFIG_PATHS, load_config, load_credentials
from . import SYMBOL_PATH, _open_window, create_server
from .voice import VoiceController

ICON_SIZE = 54
CANVAS_SIZE = 86  # room for animated concentric pulse rings around the logo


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

    state_holder = {"voice": "idle", "phase": 0.0}
    win_holder: dict[str, Gtk.Window | None] = {"panel": None}

    def on_voice_state(st: str) -> None:
        state_holder["voice"] = st

    voice = VoiceController(on_state=on_voice_state, config_path=cfg_path)

    def start_voice_after_setup() -> None:
        voice.start()

    server, base_url, token = create_server(
        port=port,
        config_path=cfg_path,
        voice_controller=voice,
        on_setup_done=start_voice_after_setup,
    )
    server_url_root = base_url.split("/#token=", 1)[0]

    srv_thread = threading.Thread(target=server.serve_forever, daemon=True, name="hermes-ui-http")
    srv_thread.start()

    # Load crisp symbol-only logo pixbuf
    logo_buf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(SYMBOL_PATH), ICON_SIZE - 8, ICON_SIZE - 8, True)

    def open_panel(view: str) -> None:
        target_url = f"{server_url_root}/?view={view}#token={token}"
        if not has_webkit or WebKit2 is None:
            _open_window(target_url)
            return
        existing = win_holder["panel"]
        if existing is not None:
            try:
                existing.present()
                return
            except Exception:
                win_holder["panel"] = None
        panel = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        panel.set_title("HERMES Setup" if view == "setup" else "HERMES Settings")
        panel.set_default_size(530, 680 if view == "setup" else 700)
        panel.set_position(Gtk.WindowPosition.CENTER)
        panel.set_icon_from_file(str(SYMBOL_PATH))
        wv = WebKit2.WebView()
        wv.load_uri(target_url)
        panel.add(wv)

        def _on_destroy(_w):
            win_holder["panel"] = None

        panel.connect("destroy", _on_destroy)
        panel.show_all()
        win_holder["panel"] = panel

    # ==================== FLOATING HOVERING LOGO + SIDEWAYS DRAWER ====================
    css = Gtk.CssProvider()
    css.load_from_data(
        b"""
        window.hermes-float { background-color: transparent; }
        box.hermes-drawer {
            background-color: rgba(24, 26, 32, 0.94);
            border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 999px;
            padding: 4px 7px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
        }
        button.hermes-drawer-btn {
            background: transparent;
            border: 0;
            border-radius: 999px;
            color: #f3f4f6;
            padding: 5px 10px;
            font-size: 12px;
            font-weight: 600;
            min-height: 24px;
            min-width: 24px;
        }
        button.hermes-drawer-btn:hover { background-color: rgba(255, 255, 255, 0.14); }
        button.hermes-exit-btn:hover { background-color: rgba(239, 68, 68, 0.85); color: #ffffff; }
        """
    )
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    win.get_style_context().add_class("hermes-float")
    win.set_title("HERMES")
    win.set_decorated(False)
    win.set_resizable(False)
    win.set_keep_above(True)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_app_paintable(True)
    win.stick()
    win.set_icon_from_file(str(SYMBOL_PATH))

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

    hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    hbox.set_valign(Gtk.Align.CENTER)
    win.add(hbox)

    # Compact sideways drawer: ONLY Settings and Exit buttons
    revealer = Gtk.Revealer()
    revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
    revealer.set_transition_duration(180)
    revealer.set_reveal_child(False)
    revealer.set_valign(Gtk.Align.CENTER)

    drawer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
    drawer.get_style_context().add_class("hermes-drawer")
    drawer.set_valign(Gtk.Align.CENTER)

    btn_settings = Gtk.Button(label="⚙")
    btn_settings.set_tooltip_text("Settings")
    btn_settings.get_style_context().add_class("hermes-drawer-btn")
    btn_settings.connect("clicked", lambda _b: (revealer.set_reveal_child(False), open_panel("settings")))

    btn_exit = Gtk.Button(label="✕")
    btn_exit.set_tooltip_text("Exit HERMES")
    btn_exit.get_style_context().add_class("hermes-drawer-btn")
    btn_exit.get_style_context().add_class("hermes-exit-btn")

    def do_exit(_b=None) -> None:
        voice.stop()
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        Gtk.main_quit()

    btn_exit.connect("clicked", do_exit)
    drawer.pack_start(btn_settings, False, False, 0)
    drawer.pack_start(btn_exit, False, False, 0)
    revealer.add(drawer)

    # Hovering symbol logo with animated concentric pulse rings
    event_box = Gtk.EventBox()
    event_box.set_visible_window(False)
    area = Gtk.DrawingArea()
    area.set_size_request(CANVAS_SIZE, CANVAS_SIZE)
    event_box.add(area)

    def draw_logo(_widget, cr):
        cx = CANVAS_SIZE / 2.0
        cy = CANVAS_SIZE / 2.0
        st = state_holder["voice"]
        phase = state_holder["phase"]

        # Animated concentric rings matching assets/hermes-app-states-dark.png
        if st == "listening":
            for k in (0.0, 0.5):
                p = (phase + k) % 1.0
                r = (ICON_SIZE / 2.0) + 2.0 + p * 14.0
                alpha = (1.0 - p) * 0.58
                cr.set_source_rgba(1.0, 0.36, 0.16, alpha)
                cr.set_line_width(2.6)
                cr.arc(cx, cy, r, 0, 2 * math.pi)
                cr.stroke()
        elif st in ("thinking", "working"):
            cr.set_source_rgba(1.0, 0.45, 0.22, 0.55)
            cr.set_line_width(3.0)
            a0 = phase * 2 * math.pi
            cr.arc(cx, cy, ICON_SIZE / 2.0 + 5.0, a0, a0 + math.pi * 1.15)
            cr.stroke()
        elif st == "done":
            cr.set_source_rgba(0.13, 0.77, 0.37, 0.65)
            cr.set_line_width(3.0)
            cr.arc(cx, cy, ICON_SIZE / 2.0 + 4.0, 0, 2 * math.pi)
            cr.stroke()
        elif st == "error":
            cr.set_source_rgba(0.94, 0.27, 0.27, 0.65)
            cr.set_line_width(3.0)
            cr.arc(cx, cy, ICON_SIZE / 2.0 + 4.0, 0, 2 * math.pi)
            cr.stroke()
        else:
            cr.set_source_rgba(1.0, 0.42, 0.22, 0.24)
            cr.set_line_width(2.0)
            cr.arc(cx, cy, ICON_SIZE / 2.0 + 3.0, 0, 2 * math.pi)
            cr.stroke()

        # Draw crisp rounded white pill behind symbol logo
        rad = ICON_SIZE / 2.0
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.98)
        cr.arc(cx, cy, rad, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(0.06, 0.09, 0.16, 0.12)
        cr.set_line_width(1.2)
        cr.arc(cx, cy, rad, 0, 2 * math.pi)
        cr.stroke()

        # Draw symbol-only HERMES logo centered
        lw = logo_buf.get_width()
        lh = logo_buf.get_height()
        Gdk.cairo_set_source_pixbuf(cr, logo_buf, cx - lw / 2.0, cy - lh / 2.0)
        cr.paint()
        return False

    area.connect("draw", draw_logo)

    # Drawer slides sideways to the left of the logo (since logo sits on right edge)
    hbox.pack_start(revealer, False, False, 0)
    hbox.pack_start(event_box, False, False, 0)

    # Drag vs click handling
    drag = {"active": False, "moved": False, "start_x": 0.0, "start_y": 0.0, "win_x": 0, "win_y": 0}

    def on_press(_w, ev):
        if ev.button != 1:
            return False
        drag["active"] = True
        drag["moved"] = False
        drag["start_x"] = ev.x_root
        drag["start_y"] = ev.y_root
        wx, wy = win.get_position()
        drag["win_x"] = wx
        drag["win_y"] = wy
        return True

    def on_motion(_w, ev):
        if not drag["active"]:
            return False
        dx = ev.x_root - drag["start_x"]
        dy = ev.y_root - drag["start_y"]
        if abs(dx) > 5 or abs(dy) > 5:
            drag["moved"] = True
        if drag["moved"]:
            win.move(int(drag["win_x"] + dx), int(drag["win_y"] + dy))
        return True

    def on_release(_w, ev):
        if ev.button != 1:
            return False
        was_moved = drag["moved"]
        drag["active"] = False
        drag["moved"] = False
        if not was_moved:
            revealer.set_reveal_child(not revealer.get_reveal_child())
        return True

    event_box.add_events(
        Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK
    )
    event_box.connect("button-press-event", on_press)
    event_box.connect("motion-notify-event", on_motion)
    event_box.connect("button-release-event", on_release)

    def tick() -> bool:
        state_holder["phase"] = (state_holder["phase"] + 0.035) % 1.0
        area.queue_draw()
        return True

    GLib.timeout_add(45, tick)

    # Position near the bottom-right corner
    display = Gdk.Display.get_default()
    mon = display.get_primary_monitor() or display.get_monitor(0)
    if mon is not None:
        geo = mon.get_geometry()
        win.move(geo.x + geo.width - CANVAS_SIZE - 26, geo.y + geo.height - CANVAS_SIZE - 80)

    win.connect("destroy", do_exit)
    win.show_all()

    if not cfg.setup_complete:
        open_panel("setup")
    else:
        voice.start()

    try:
        Gtk.main()
    finally:
        voice.stop()
    return 0


def launch_desktop(*, port: int = 0, config_path: str | Path | None = None) -> int:
    """Launch the floating HERMES logo + Setup/Settings UI + voice listener."""
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    try:
        return _run_gtk_desktop(port=port, config_path=cfg_path)
    except Exception as exc:
        # Fallback if GTK3 isn't available (e.g. Windows or headless environment)
        print(f"GTK floating overlay unavailable ({exc}); opening desktop UI.", flush=True)
        load_credentials()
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
            server.server_close()
        return 0
