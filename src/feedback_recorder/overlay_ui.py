"""Clickable corner HUD pill and live caption / toast strip."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import queue
import threading
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional

from .config import AppConfig, UiConfig
from .session_model import PlaytestSession
from .timeline_review import open_timeline_review

log = logging.getLogger(__name__)

# Win32 styles for always-on-top, non-activating HUD pill (clickable, does not appear in Alt+Tab)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOPMOST = 0x00000008
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
# Proper pointer-sized HWND(-1) for 64-bit Windows (raw Python -1 gets truncated without argtypes!)
HWND_TOPMOST = ctypes.wintypes.HWND(-1)

_user32 = ctypes.windll.user32
_user32.GetParent.argtypes = [ctypes.wintypes.HWND]
_user32.GetParent.restype = ctypes.wintypes.HWND
_user32.GetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
_user32.GetWindowLongW.restype = ctypes.c_long
_user32.SetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int, ctypes.c_long]
_user32.SetWindowLongW.restype = ctypes.c_long
_user32.SetWindowPos.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
_user32.SetWindowPos.restype = ctypes.wintypes.BOOL

STATE_COLORS = {
    "off": "#6e7681",
    "armed": "#2ecc71",
    "recording": "#ff3b4e",
    "processing": "#f59e0b",
    "low_ram": "#ff6b00",
    "filed": "#00e5ff",
}


def _get_toplevel_hwnd(window: tk.Tk | tk.Toplevel) -> int:
    wid = int(window.winfo_id())
    parent = _user32.GetParent(wid)
    return int(parent) if parent else wid


def _raise_topmost(window: tk.Tk | tk.Toplevel) -> None:
    """Re-assert HWND_TOPMOST without stealing focus (safe to call periodically)."""
    try:
        hwnd = _get_toplevel_hwnd(window)
        _user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
    except Exception as exc:
        log.debug("Could not raise topmost: %s", exc)


def _style_hud_window(window: tk.Tk | tk.Toplevel) -> None:
    """Keep HUD pill always-on-top, hidden from Alt+Tab, and non-activating on hover."""
    try:
        window.update_idletasks()
        hwnd = _get_toplevel_hwnd(window)
        style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        _raise_topmost(window)
    except Exception as exc:
        log.debug("Could not apply HUD window style: %s", exc)


class StatusOverlay:
    """Dedicated Tkinter UI thread hosting the corner pill and live caption/toast strip."""

    def __init__(
        self,
        cfg: UiConfig,
        on_toggle_armed: Optional[Callable[[], None]] = None,
        on_toggle_mute: Optional[Callable[[], None]] = None,
        on_note_click: Optional[Callable[[], None]] = None,
        on_mark_click: Optional[Callable[[], None]] = None,
        on_circle_last_click: Optional[Callable[[], None]] = None,
        on_stop_review_click: Optional[Callable[[], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.on_toggle_armed = on_toggle_armed
        self.on_toggle_mute = on_toggle_mute
        self.on_note_click = on_note_click
        self.on_mark_click = on_mark_click
        self.on_circle_last_click = on_circle_last_click
        self.on_stop_review_click = on_stop_review_click

        self._cmd_q: queue.Queue[tuple] = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._state = "off"
        self._mic_muted = False
        self._studio_connected = False
        self._session_active = False
        self._session_timer_text = "Ready"
        self._pulse_phase = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._ui_main, name="status-overlay-ui", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        self._cmd_q.put(("quit",))
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def set_state(self, state: str) -> None:
        self._cmd_q.put(("state", state))

    def set_mic_muted(self, muted: bool) -> None:
        self._cmd_q.put(("mic_muted", muted))

    def set_studio_connected(self, connected: bool) -> None:
        self._cmd_q.put(("studio", connected))

    def bring_to_top(self) -> None:
        self._cmd_q.put(("bring_to_top",))

    def set_session_status(self, active: bool, timer_text: str = "Ready", pin_count: int = 0) -> None:
        self._cmd_q.put(("session_status", active, timer_text, pin_count))

    def open_timeline_review_window(
        self,
        app_cfg: AppConfig,
        session: PlaytestSession,
        on_exported: Optional[Callable[[list[Path], Optional[Path]], None]] = None,
        on_closed: Optional[Callable[[], None]] = None,
        transcriber=None,
    ) -> None:
        self._cmd_q.put(("timeline_review", app_cfg, session, on_exported, on_closed, transcriber))

    def flash_filed(self, toast_text: str = "", show_circle_btn: bool = True) -> None:
        self._cmd_q.put(("flash", toast_text, show_circle_btn))

    def show_toast(self, text: str, duration_sec: Optional[float] = None, show_circle_btn: bool = False) -> None:
        self._cmd_q.put(("toast", text, duration_sec or self.cfg.toast_duration_sec, show_circle_btn))

    def set_live_caption(self, text: str, style: str = "heard", duration_sec: Optional[float] = None) -> None:
        """Show obvious live speech registration feedback right under the corner pill.

        style: "listening" (stays until changed), "transcribing", "heard", "ignored", or "clear".
        """
        self._cmd_q.put(("live_caption", text, style, duration_sec))

    def _fire_async(self, fn: Optional[Callable[[], None]]) -> None:
        if fn is None:
            return
        threading.Thread(target=fn, daemon=True).start()

    def _ui_main(self) -> None:
        root = tk.Tk()
        root.withdraw()

        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        margin = int(self.cfg.dot_margin)

        pill_win: Optional[tk.Toplevel] = None
        dot_canvas: Optional[tk.Canvas] = None
        dot_oval = None
        dot_slash = None
        studio_badge: Optional[tk.Label] = None
        timer_lbl: Optional[tk.Label] = None
        mark_btn: Optional[tk.Button] = None
        action_btn: Optional[tk.Button] = None

        toast_win: Optional[tk.Toplevel] = None
        toast_label: Optional[tk.Label] = None
        toast_circle_btn: Optional[tk.Button] = None
        toast_hide_after_id = None
        flash_restore_after_id = None

        def corner_xy(w: int, h: int, extra_y: int = 0) -> tuple[int, int]:
            c = self.cfg.dot_corner
            if c == "top_left":
                return margin, margin + extra_y
            if c == "bottom_left":
                return margin, screen_h - margin - h - extra_y
            if c == "bottom_right":
                return screen_w - margin - w, screen_h - margin - h - extra_y
            return screen_w - margin - w, margin + extra_y

        # --- 1. Compact Clickable Corner HUD Pill (no hotkeys to remember!) ---
        pill_h = 30
        if self.cfg.show_status_dot:
            pill_win = tk.Toplevel(root)
            pill_win.overrideredirect(True)
            pill_win.attributes("-topmost", True)
            pill_win.attributes("-alpha", 0.90)
            pill_win.configure(bg="#14171c", highlightbackground="#2c333f", highlightthickness=1)

            row = tk.Frame(pill_win, bg="#14171c", padx=6, pady=3)
            row.pack()

            # Mic status dot (click to mute / unmute microphone)
            dot_size = max(14, int(self.cfg.dot_size))
            dot_canvas = tk.Canvas(
                row,
                width=dot_size + 4,
                height=dot_size + 4,
                bg="#14171c",
                highlightthickness=0,
                cursor="hand2",
            )
            dot_canvas.pack(side="left", padx=(0, 4))
            dot_oval = dot_canvas.create_oval(
                2,
                2,
                dot_size + 2,
                dot_size + 2,
                fill=STATE_COLORS["off"],
                outline="#0a0c0f",
                width=1,
            )
            dot_slash = dot_canvas.create_line(
                3,
                dot_size + 1,
                dot_size + 1,
                3,
                fill="#ff4757",
                width=2,
                capstyle=tk.ROUND,
                state="hidden",
            )
            dot_canvas.bind(
                "<Button-1>",
                lambda _e: self._fire_async(self.on_toggle_mute or self.on_toggle_armed),
            )

            # Studio link indicator dot/label
            studio_badge = tk.Label(
                row,
                text="S",
                fg="#5a6370",
                bg="#1f242d",
                font=("Segoe UI", 8, "bold"),
                padx=4,
                pady=1,
            )
            studio_badge.pack(side="left", padx=(0, 5))

            timer_lbl = tk.Label(
                row,
                text="Ready",
                fg="#cbd5e1",
                bg="#14171c",
                font=("Consolas", 8, "bold"),
                padx=2,
            )
            timer_lbl.pack(side="left", padx=(0, 5))

            if self.cfg.show_pill_buttons:
                btn_style = dict(
                    bg="#222834",
                    fg="#eef2f6",
                    activebackground="#323b4c",
                    activeforeground="#ffffff",
                    relief="flat",
                    bd=0,
                    font=("Segoe UI", 8, "bold"),
                    padx=8,
                    pady=2,
                    cursor="hand2",
                    takefocus=0,
                )
                mark_btn = tk.Button(
                    row,
                    text="Mark",
                    command=lambda: self._fire_async(self.on_mark_click),
                    **btn_style,
                )

                action_btn = tk.Button(
                    row,
                    text="▶ Playtest",
                    command=lambda: self._fire_async(self.on_toggle_armed),
                    bg="#1f6f4a",
                    fg="#ffffff",
                    activebackground="#2ecc71",
                    activeforeground="#0b0e11",
                    relief="flat",
                    bd=0,
                    font=("Segoe UI", 8, "bold"),
                    padx=8,
                    pady=2,
                    cursor="hand2",
                    takefocus=0,
                )
                action_btn.pack(side="left")

            pill_win.update_idletasks()
            pw = pill_win.winfo_reqwidth()
            pill_h = pill_win.winfo_reqheight()
            px, py = corner_xy(pw, pill_h)
            pill_win.geometry(f"{pw}x{pill_h}+{px}+{py}")
            _style_hud_window(pill_win)

        def reposition_pill() -> None:
            nonlocal pill_h
            if pill_win is None:
                return
            pill_win.update_idletasks()
            pw = pill_win.winfo_reqwidth()
            pill_h = pill_win.winfo_reqheight()
            px, py = corner_xy(pw, pill_h)
            pill_win.geometry(f"{pw}x{pill_h}+{px}+{py}")
            _raise_topmost(pill_win)

        # --- 2. Clickable 5-second Filed Toast (appears below the pill) ---
        if self.cfg.show_filed_toast:
            toast_win = tk.Toplevel(root)
            toast_win.overrideredirect(True)
            toast_win.attributes("-topmost", True)
            toast_win.attributes("-alpha", 0.92)
            toast_win.configure(bg="#181c24", highlightbackground="#364152", highlightthickness=1)

            trow = tk.Frame(toast_win, bg="#181c24", padx=8, pady=5)
            trow.pack()
            toast_label = tk.Label(
                trow,
                text="",
                fg="#f0f4f8",
                bg="#181c24",
                font=("Segoe UI", 9),
            )
            toast_label.pack(side="left")

            def on_toast_circle():
                if toast_win:
                    toast_win.withdraw()
                self._fire_async(self.on_circle_last_click)

            toast_circle_btn = tk.Button(
                trow,
                text="Circle / Edit",
                command=on_toast_circle,
                bg="#00b8d9",
                fg="#0b0e11",
                activebackground="#33d1ee",
                relief="flat",
                bd=0,
                font=("Segoe UI", 8, "bold"),
                padx=8,
                pady=2,
                cursor="hand2",
                takefocus=0,
            )
            toast_win.withdraw()

        def apply_dot_color(color: str, outline: str = "#0a0c0f") -> None:
            if dot_canvas and dot_oval is not None:
                if self._mic_muted and color != STATE_COLORS["filed"]:
                    dot_canvas.itemconfig(dot_oval, fill="#3f4652", outline="#ff4757")
                    if dot_slash is not None:
                        dot_canvas.itemconfig(dot_slash, state="normal")
                else:
                    dot_canvas.itemconfig(dot_oval, fill=color, outline=outline)
                    if dot_slash is not None:
                        dot_canvas.itemconfig(dot_slash, state="hidden")

        def show_toast_now(
            text: str,
            duration_sec: Optional[float],
            show_circle_btn: bool,
            border_color: str = "#364152",
            text_color: str = "#f0f4f8",
        ) -> None:
            nonlocal toast_hide_after_id
            if not toast_win or not toast_label:
                return
            if toast_hide_after_id is not None:
                try:
                    root.after_cancel(toast_hide_after_id)
                except Exception:
                    pass
                toast_hide_after_id = None
            if not text:
                toast_win.withdraw()
                return
            toast_win.configure(highlightbackground=border_color)
            toast_label.config(text=text, fg=text_color)
            if toast_circle_btn is not None:
                if show_circle_btn:
                    toast_circle_btn.pack(side="left", padx=(8, 0))
                else:
                    toast_circle_btn.pack_forget()
            toast_win.update_idletasks()
            tw = toast_win.winfo_reqwidth()
            th = toast_win.winfo_reqheight()
            tx, ty = corner_xy(tw, th, extra_y=pill_h + 6)
            toast_win.geometry(f"{tw}x{th}+{tx}+{ty}")
            toast_win.deiconify()
            _style_hud_window(toast_win)
            if duration_sec is not None and duration_sec > 0:
                toast_hide_after_id = root.after(int(duration_sec * 1000), toast_win.withdraw)

        topmost_tick = 0

        def poll_commands() -> None:
            nonlocal flash_restore_after_id, topmost_tick
            try:
                while True:
                    cmd = self._cmd_q.get_nowait()
                    kind = cmd[0]
                    if kind == "quit":
                        root.quit()
                        return
                    elif kind == "bring_to_top":
                        if pill_win is not None:
                            pill_win.deiconify()
                            _style_hud_window(pill_win)
                    elif kind == "state":
                        self._state = cmd[1]
                        apply_dot_color(STATE_COLORS.get(self._state, STATE_COLORS["off"]))
                    elif kind == "mic_muted":
                        self._mic_muted = bool(cmd[1])
                        apply_dot_color(STATE_COLORS.get(self._state, STATE_COLORS["off"]))
                    elif kind == "studio":
                        self._studio_connected = bool(cmd[1])
                        if studio_badge is not None:
                            studio_badge.config(
                                fg="#00e5ff" if self._studio_connected else "#5a6370",
                                bg="#122e36" if self._studio_connected else "#1f242d",
                            )
                    elif kind == "session_status":
                        active, t_txt, pin_n = bool(cmd[1]), str(cmd[2]), int(cmd[3])
                        was_active = self._session_active
                        self._session_active = active
                        if timer_lbl is not None:
                            timer_lbl.config(
                                text=f"{t_txt}" + (f" ({pin_n})" if active and pin_n > 0 else ""),
                                fg="#f8fafc" if active else "#94a3b8",
                            )
                        if active != was_active and mark_btn is not None and action_btn is not None:
                            if active:
                                mark_btn.pack(side="left", padx=(0, 4), before=action_btn)
                                action_btn.config(
                                    text="■ Stop & Review",
                                    command=lambda: self._fire_async(self.on_stop_review_click or self.on_toggle_armed),
                                    bg="#8b2635",
                                    activebackground="#c0394b",
                                    activeforeground="#ffffff",
                                )
                            else:
                                mark_btn.pack_forget()
                                action_btn.config(
                                    text="▶ Playtest",
                                    command=lambda: self._fire_async(self.on_toggle_armed),
                                    bg="#1f6f4a",
                                    activebackground="#2ecc71",
                                    activeforeground="#0b0e11",
                                )
                            reposition_pill()
                        elif timer_lbl is not None:
                            reposition_pill()
                    elif kind == "timeline_review":
                        open_timeline_review(
                            parent=root,
                            cfg=cmd[1],
                            session=cmd[2],
                            on_exported=cmd[3],
                            on_closed=cmd[4],
                            transcriber=cmd[5],
                        )
                    elif kind == "flash":
                        apply_dot_color(STATE_COLORS["filed"], "#ffffff")
                        if flash_restore_after_id is not None:
                            try:
                                root.after_cancel(flash_restore_after_id)
                            except Exception:
                                pass

                        def restore():
                            apply_dot_color(STATE_COLORS.get(self._state, STATE_COLORS["armed"]))

                        flash_restore_after_id = root.after(850, restore)
                        if cmd[1]:
                            show_toast_now(cmd[1], self.cfg.toast_duration_sec, bool(cmd[2]))
                    elif kind == "toast":
                        show_toast_now(cmd[1], float(cmd[2]), bool(cmd[3]))
                    elif kind == "live_caption":
                        txt, sty, dur = cmd[1], cmd[2], cmd[3]
                        if sty == "clear" or not txt:
                            show_toast_now("", None, False)
                        elif sty == "listening":
                            show_toast_now(txt, None, False, border_color="#ff3b4e", text_color="#ff8a95")
                        elif sty == "transcribing":
                            show_toast_now(txt, None, False, border_color="#f59e0b", text_color="#fcd34d")
                        elif sty == "ignored":
                            show_toast_now(txt, dur or 2.5, False, border_color="#475569", text_color="#94a3b8")
                        else:
                            show_toast_now(txt, dur or 4.5, False, border_color="#00e5ff", text_color="#e0faff")
            except queue.Empty:
                pass

            if self._state == "recording":
                self._pulse_phase = not self._pulse_phase
                apply_dot_color(
                    "#ff3b4e" if self._pulse_phase else "#b81d2d",
                    "#ff99a2" if self._pulse_phase else "#0a0c0f",
                )
            elif self._state == "low_ram":
                self._pulse_phase = not self._pulse_phase
                apply_dot_color("#ff6b00" if self._pulse_phase else "#ffd166", "#0a0c0f")

            # Periodically re-assert HWND_TOPMOST (~every 1.6s) without stealing focus so fullscreen/borderless
            # apps like Roblox Studio or Windows taskbar updates never bury the corner pill
            topmost_tick += 1
            if topmost_tick >= 9:
                topmost_tick = 0
                if pill_win is not None:
                    _raise_topmost(pill_win)
                if toast_win is not None and toast_win.state() == "normal":
                    _raise_topmost(toast_win)

            root.after(180, poll_commands)

        self._ready.set()
        root.after(100, poll_commands)
        root.mainloop()
        try:
            root.destroy()
        except Exception:
            pass
