"""Always-on-top hovering HERMES logo with sideways Settings/Exit drawer.

Runs on Linux with GTK 3 (and native WebKit2 when available for Setup/Settings).
No extra pip dependencies are required — uses system python3-gi, gir1.2-gtk-3.0,
and optionally gir1.2-webkit2-4.1.

Behavior:
- Always hovers on top as the compact black-on-white HERMES symbol pill
  (no text wordmark) with animated coral pulse rings reflecting voice state.
- Drag anywhere on screen to reposition (native `begin_move_drag` on Wayland/X11).
- Click the logo to open a compact sideways drawer with ONLY two buttons:
  Settings (with a red/coral dot badge when an update is available) and Exit.
- Right-click the logo for a fallback menu (Settings / Exit).
- Briefly shows a subtle floating toast above the logo when voice hears a
  command, completes it, or hits an error.
- Checks GitHub Releases in the background on startup and hourly.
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
from . import SYMBOL_PATH, _effective_repo, _open_window, check_latest_release, create_server
from .voice import VoiceController, _is_wayland, _log

ICON_SIZE = 54
CANVAS_SIZE = 86  # room for animated concentric pulse rings around the logo
UPDATE_CHECK_INTERVAL_SEC = 3600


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
    _log(f"desktop start wayland={wayland} webkit={has_webkit} tier={cfg.tier} setup_complete={cfg.setup_complete}")

    state_holder: dict[str, object] = {
        "voice": "idle",
        "phase": 0.0,
        "drawer_open": False,
        "update_available": False,
        "update_tag": "",
        "toast_timer": 0,
        "last_toast": "",
    }
    win_holder: dict[str, object] = {"panel": None, "webview": None, "view": None}
    stop_updates = threading.Event()

    voice_ref: dict[str, VoiceController | None] = {"v": None}
    widgets: dict[str, object] = {}

    def sync_window_size() -> None:
        win_obj = widgets.get("win")
        if win_obj is not None:
            try:
                win_obj.queue_resize()
                win_obj.resize(1, 1)
            except Exception:
                pass

    def show_toast(message: str, *, is_error: bool = False, duration_ms: int = 3400) -> None:
        lbl = widgets.get("toast_label")
        if lbl is None:
            return
        text = (message or "").strip()
        if not text:
            return
        if len(text) > 72:
            text = text[:69] + "…"
        old_timer = int(state_holder.get("toast_timer") or 0)
        if old_timer:
            try:
                GLib.source_remove(old_timer)
            except Exception:
                pass
            state_holder["toast_timer"] = 0
        ctx = lbl.get_style_context()
        if is_error:
            ctx.add_class("hermes-toast-err")
        else:
            ctx.remove_class("hermes-toast-err")
        lbl.set_text(text)
        lbl.set_visible(True)
        sync_window_size()

        def _hide_toast() -> bool:
            state_holder["toast_timer"] = 0
            lbl.set_visible(False)
            sync_window_size()
            return False

        state_holder["toast_timer"] = GLib.timeout_add(duration_ms, _hide_toast)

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
        state_holder["voice"] = st
        vc = voice_ref["v"]
        if vc is None:
            return
        info = vc.status()
        note = str(info.get("last_note") or "").strip()
        if st in ("error", "done", "working") and note and note != state_holder["last_toast"]:
            state_holder["last_toast"] = note
            err_flag = st == "error"
            GLib.idle_add(lambda m=note, e=err_flag: (show_toast(m, is_error=e), False)[1])

    voice = VoiceController(on_state=on_voice_state, config_path=cfg_path)
    voice_ref["v"] = voice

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

    upd_thread = threading.Thread(target=_update_checker_loop, daemon=True, name="hermes-update-check")
    upd_thread.start()

    # Load crisp black-on-white symbol-only logo pixbuf for the hovering widget
    logo_buf = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(SYMBOL_PATH), ICON_SIZE - 8, ICON_SIZE - 8, True)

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
        panel.set_default_size(540, 690 if view == "setup" else 720)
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

    # ==================== FLOATING HOVERING LOGO + SIDEWAYS DRAWER ====================
    css = Gtk.CssProvider()
    css.load_from_data(
        b"""
        window.hermes-float { background-color: transparent; }
        box.hermes-drawer {
            background-color: rgba(24, 26, 32, 0.96);
            border: 1px solid rgba(255, 255, 255, 0.16);
            border-radius: 999px;
            padding: 4px 6px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
        }
        button.hermes-drawer-btn {
            background: transparent;
            background-image: none;
            border: 0;
            border-radius: 999px;
            color: #f3f4f6;
            padding: 5px 10px;
            font-size: 13px;
            font-weight: 600;
            min-height: 26px;
            min-width: 28px;
        }
        button.hermes-drawer-btn:hover { background-color: rgba(255, 255, 255, 0.16); }
        button.hermes-exit-btn:hover { background-color: rgba(239, 68, 68, 0.88); color: #ffffff; }
        label.hermes-toast {
            background-color: rgba(20, 22, 28, 0.92);
            color: #f9fafb;
            border: 1px solid rgba(255, 255, 255, 0.14);
            border-radius: 10px;
            padding: 4px 9px;
            font-size: 11px;
            font-weight: 500;
        }
        label.hermes-toast-err {
            background-color: rgba(127, 29, 29, 0.94);
            border-color: rgba(248, 113, 113, 0.5);
            color: #fef2f2;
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

    # Compact sideways drawer: ONLY Settings (with update dot badge) and Exit buttons
    drawer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
    drawer.get_style_context().add_class("hermes-drawer")
    drawer.set_valign(Gtk.Align.CENTER)
    drawer.set_no_show_all(True)
    drawer.set_visible(False)

    def set_drawer_open(want_open: bool) -> None:
        cur = bool(state_holder["drawer_open"])
        if cur == want_open:
            return
        state_holder["drawer_open"] = want_open
        wx, wy = win.get_position()
        if want_open:
            # Must clear no_show_all before show_all(), otherwise GTK3 skips children
            # and leaves both buttons hidden (0x0 drawer).
            drawer.set_no_show_all(False)
            drawer.show_all()
            drawer.set_visible(True)
            badge = widgets.get("update_badge")
            if badge is not None:
                badge.set_visible(bool(state_holder["update_available"]))
            sync_window_size()
            if not wayland:
                nat_w = drawer.get_preferred_width()[1] + 6
                win.move(max(0, wx - nat_w), wy)
        else:
            nat_w = drawer.get_preferred_width()[1] + 6
            drawer.set_visible(False)
            sync_window_size()
            if not wayland:
                win.move(wx + nat_w, wy)
        _log(f"drawer open={want_open} pref_w={drawer.get_preferred_width()[1]}")

    settings_overlay = Gtk.Overlay()
    btn_settings = Gtk.Button(label="⚙")
    btn_settings.set_tooltip_text("Settings")
    btn_settings.get_style_context().add_class("hermes-drawer-btn")
    btn_settings.connect("clicked", lambda _b: (set_drawer_open(False), open_panel("settings")))
    settings_overlay.add(btn_settings)

    update_badge = Gtk.DrawingArea()
    update_badge.set_size_request(10, 10)
    update_badge.set_halign(Gtk.Align.END)
    update_badge.set_valign(Gtk.Align.START)
    update_badge.set_margin_top(2)
    update_badge.set_margin_end(2)
    update_badge.set_no_show_all(True)
    update_badge.set_visible(False)

    def draw_badge(_w, cr):
        if not state_holder["update_available"]:
            return False
        cr.set_source_rgba(0.98, 0.28, 0.22, 1.0)
        cr.arc(5, 5, 4.0, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.92)
        cr.set_line_width(1.1)
        cr.arc(5, 5, 4.0, 0, 2 * math.pi)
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
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        Gtk.main_quit()

    btn_exit.connect("clicked", do_exit)
    drawer.pack_start(settings_overlay, False, False, 0)
    drawer.pack_start(btn_exit, False, False, 0)

    # Hovering black-on-white symbol logo with animated concentric pulse rings
    area = Gtk.DrawingArea()
    area.set_size_request(CANVAS_SIZE, CANVAS_SIZE)
    area.set_events(
        Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK
    )

    def draw_logo(_widget, cr):
        cx = CANVAS_SIZE / 2.0
        cy = CANVAS_SIZE / 2.0
        st = str(state_holder["voice"])
        phase = float(state_holder["phase"])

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
        cr.set_source_rgba(0.06, 0.09, 0.16, 0.14)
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

    # Drawer sits directly to the left of the hovering logo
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

    # Drag vs click handling (uses begin_move_drag for native Wayland & X11 support)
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

    # Initial placement near bottom-right corner (compositor may override on Wayland)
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
        stop_updates.set()
        voice.stop()
    return 0


def launch_desktop(*, port: int = 0, config_path: str | Path | None = None) -> int:
    """Launch the floating HERMES logo + Setup/Settings UI + voice listener."""
    cfg_path = Path(config_path).expanduser() if config_path else CONFIG_PATHS[0]
    try:
        return _run_gtk_desktop(port=port, config_path=cfg_path)
    except Exception as exc:
        _log(f"GTK floating overlay unavailable: {exc}")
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
