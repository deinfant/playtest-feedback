"""Ultra-fast post-session Timeline Review & Circle UI with draggable docking and PyAV instant scrub."""

from __future__ import annotations

import collections
import logging
import os
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Callable, Optional

import av
import numpy as np
import sounddevice as sd
from PIL import Image, ImageTk

from .config import AppConfig
from .session_exporter import compute_merged_poi_segments, default_exports_dir, export_session
from .session_model import PlaytestSession, SessionMarker, generate_session_slug, sanitize_export_name
from .voice_trigger import LocalTranscriber, resolve_input_device

log = logging.getLogger(__name__)


def _fmt_mmss(sec: float) -> str:
    sec = max(0.0, sec)
    m = int(sec // 60)
    s = sec % 60
    return f"{m:02d}:{s:04.1f}"


def _delete_prev_word_entry(event: tk.Event) -> str:
    w: tk.Entry = event.widget  # type: ignore[assignment]
    if w.select_present():
        w.delete("sel.first", "sel.last")
        return "break"
    idx = w.index("insert")
    if idx <= 0:
        return "break"
    text = w.get()[:idx]
    i = len(text)
    while i > 0 and text[i - 1].isspace():
        i -= 1
    if i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
        while i > 0 and (text[i - 1].isalnum() or text[i - 1] == "_"):
            i -= 1
    elif i > 0:
        while i > 0 and not text[i - 1].isspace() and not (text[i - 1].isalnum() or text[i - 1] == "_"):
            i -= 1
    w.delete(i, idx)
    return "break"


def _delete_prev_word_text(event: tk.Event, on_after: Optional[Callable[[], None]] = None) -> str:
    w: tk.Text = event.widget  # type: ignore[assignment]
    try:
        sel_first = w.index("sel.first")
        sel_last = w.index("sel.last")
        w.delete(sel_first, sel_last)
    except tk.TclError:
        cur = w.index("insert")
        line_start = f"{cur.split('.')[0]}.0"
        before = w.get(line_start, cur)
        if not before:
            # At start of line: delete previous newline if not on line 1
            if cur != "1.0":
                w.delete("insert - 1 char", "insert")
        else:
            i = len(before)
            while i > 0 and before[i - 1].isspace():
                i -= 1
            if i > 0 and (before[i - 1].isalnum() or before[i - 1] == "_"):
                while i > 0 and (before[i - 1].isalnum() or before[i - 1] == "_"):
                    i -= 1
            elif i > 0:
                while i > 0 and not before[i - 1].isspace() and not (before[i - 1].isalnum() or before[i - 1] == "_"):
                    i -= 1
            delete_count = len(before) - i
            if delete_count > 0:
                w.delete(f"insert - {delete_count} chars", "insert")
    if on_after:
        on_after()
    return "break"


class FastFrameReader:
    """In-process PyAV video reader with background keyframe filmstrip index + non-blocking exact decoder.

    - Keyframe index (skip_frame='NONKEY') builds in ~0.2-0.5s in background -> <1ms 60fps dragging!
    - Exact decoder runs on a dedicated background thread with latest-target-wins coalescing so
      dragging the timeline NEVER blocks the Tk UI thread.
    """

    def __init__(self, video_path: Path, max_w: int = 1600, max_h: int = 900, cache_size: int = 300) -> None:
        self.video_path = video_path
        self.max_w = max_w
        self.max_h = max_h
        self._cache_size = cache_size
        self._cache: collections.OrderedDict[int, Image.Image] = collections.OrderedDict()
        self._keyframes: dict[int, Image.Image] = {}
        self._kf_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop_bg = threading.Event()
        self._container = None
        self._stream = None
        self._time_base = 1.0
        self._last_pts_sec = -999.0
        self._frame_iter = None
        self.duration_sec = 0.0
        self.fps = 30.0
        self.video_size = (1280, 720)

        self._req_cond = threading.Condition()
        self._pending_t: Optional[float] = None
        self._latest_ready: Optional[tuple[float, Image.Image, bool]] = None  # (t, img, is_playback)
        self._play_active = False
        self._play_start_sec = 0.0
        self._play_gen = 0
        self._worker_thread: Optional[threading.Thread] = None
        self._kf_thread: Optional[threading.Thread] = None

        if video_path.exists() and video_path.stat().st_size > 0:
            self._open()
            self._start_background_workers()

    def _open(self) -> None:
        container = av.open(str(self.video_path))
        stream = container.streams.video[0]
        cctx = getattr(stream, "cctx", None) or stream.codec_context
        cctx.thread_type = "AUTO"
        self._container = container
        self._stream = stream
        self._time_base = float(stream.time_base)
        if container.duration is not None:
            self.duration_sec = float(container.duration) / float(av.time_base)
        elif stream.duration is not None:
            self.duration_sec = float(stream.duration) * self._time_base
        rate = getattr(stream, "average_rate", None) or getattr(stream, "guessed_rate", None)
        if rate is not None:
            try:
                f = float(rate)
                if 5.0 <= f <= 240.0:
                    self.fps = f
            except Exception:
                pass
        w = int(cctx.width or self.max_w)
        h = int(cctx.height or self.max_h)
        scale = min(1.0, self.max_w / float(w), self.max_h / float(h))
        self.video_size = (max(1, int(w * scale)), max(1, int(h * scale)))

    def _start_background_workers(self) -> None:
        self._worker_thread = threading.Thread(target=self._decode_worker_loop, name="pyav-scrub-worker", daemon=True)
        self._worker_thread.start()
        self._kf_thread = threading.Thread(target=self._build_keyframe_index, name="pyav-keyframe-index", daemon=True)
        self._kf_thread.start()

    def _build_keyframe_index(self) -> None:
        """Decode ONLY I-frames (skip_frame='NONKEY') into RAM for instant 0.1ms timeline scrubbing."""
        try:
            c = av.open(str(self.video_path))
            st = c.streams.video[0]
            cctx = getattr(st, "cctx", None) or st.codec_context
            cctx.thread_type = "AUTO"
            cctx.skip_frame = "NONKEY"
            tb = float(st.time_base)
            # Keep keyframes compact (max 1280x720) so RAM stays light & scaling is instant
            kw = min(self.video_size[0], 1280)
            kh = max(1, int(round(kw * self.video_size[1] / float(self.video_size[0]))))
            stride_sec = max(1.0, self.duration_sec / 240.0) if self.duration_sec > 240.0 else 1.0
            next_keep = 0.0
            for frame in c.decode(st):
                if self._stop_bg.is_set():
                    break
                f_sec = float(frame.pts) * tb if frame.pts is not None else 0.0
                if f_sec + 0.15 < next_keep:
                    continue
                next_keep = f_sec + stride_sec
                img = frame.to_image()
                if img.size != (kw, kh):
                    img = img.resize((kw, kh), Image.Resampling.BILINEAR)
                sec_key = int(round(f_sec))
                with self._kf_lock:
                    self._keyframes[sec_key] = img
            c.close()
        except Exception as exc:
            log.debug("Keyframe index build ended: %s", exc)

    def _bucket(self, time_sec: float) -> int:
        # Match actual video FPS (at least 30 Hz) so single-frame steps never collide in cache
        hz = max(30, int(round(self.fps)))
        return int(round(time_sec * hz))

    def get_exact_cached(self, time_sec: float) -> Optional[Image.Image]:
        """0.1ms lookup of an exact decoded frame (frame-accurate bucket resolution)."""
        bucket = self._bucket(time_sec)
        with self._lock:
            cached = self._cache.get(bucket)
            if cached is not None:
                self._cache.move_to_end(bucket)
                return cached
        return None

    def get_instant_preview(self, time_sec: float) -> Optional[Image.Image]:
        """0.1ms non-blocking lookup: exact cached frame first, else nearest pre-decoded keyframe."""
        exact = self.get_exact_cached(time_sec)
        if exact is not None:
            return exact
        with self._kf_lock:
            if not self._keyframes:
                return None
            target = int(round(time_sec))
            if target in self._keyframes:
                return self._keyframes[target]
            nearest_key = min(self._keyframes.keys(), key=lambda k: abs(k - target))
            return self._keyframes[nearest_key]

    def request_async(self, time_sec: float) -> None:
        """Queue an exact frame decode on the background thread (latest-target-wins, never blocks UI)."""
        with self._req_cond:
            self._pending_t = time_sec
            self._req_cond.notify()

    def start_playback(self, start_sec: float) -> None:
        """Start real-time sequential PyAV playback from `start_sec` (no keyframe flashing!)."""
        with self._req_cond:
            self._play_gen += 1
            self._play_active = True
            self._play_start_sec = max(0.0, start_sec)
            self._pending_t = None
            self._latest_ready = None
            self._req_cond.notify()

    def stop_playback(self) -> None:
        with self._req_cond:
            self._play_gen += 1
            self._play_active = False
            self._req_cond.notify()

    def pop_ready_frame(self) -> Optional[tuple[float, Image.Image, bool]]:
        """Non-blocking poll from Tk UI loop to grab the latest decoded frame."""
        with self._req_cond:
            res = self._latest_ready
            self._latest_ready = None
            return res

    def _run_playback_loop(self, start_sec: float, my_gen: int) -> None:
        """Seek once, then decode sequentially synced to wall-clock time (~30 fps)."""
        if self._container is None or self._stream is None:
            return
        target_frame_interval = 1.0 / 30.0
        with self._lock:
            try:
                target_pts = int(max(0.0, start_sec) / self._time_base)
                self._container.seek(max(0, target_pts), backward=True, any_frame=False, stream=self._stream)
                frame_iter = self._container.decode(self._stream)
                self._frame_iter = frame_iter
            except Exception as exc:
                log.debug("Playback seek failed: %s", exc)
                self._frame_iter = None
                return

            wall_origin: Optional[float] = None
            media_origin: Optional[float] = None
            last_push_wall = 0.0

            for frame in frame_iter:
                if self._stop_bg.is_set():
                    break
                with self._req_cond:
                    if not self._play_active or self._play_gen != my_gen:
                        break
                f_sec = float(frame.pts) * self._time_base if frame.pts is not None else start_sec
                if f_sec < start_sec - 0.05:
                    continue
                self._last_pts_sec = f_sec

                now = time.perf_counter()
                if wall_origin is None or media_origin is None:
                    wall_origin = now
                    media_origin = f_sec

                # Pace to real time; drop visual conversion if running slightly behind
                target_wall = wall_origin + (f_sec - media_origin)
                sleep_s = target_wall - now
                if sleep_s > 0.004:
                    time.sleep(min(sleep_s, 0.1))
                    now = time.perf_counter()
                elif sleep_s < -0.15:
                    # Decode fell behind: skip converting this frame to catch back up cleanly
                    continue

                if (now - last_push_wall) < (target_frame_interval * 0.8):
                    continue
                last_push_wall = now

                img = self._to_preview(frame)
                with self._req_cond:
                    if self._play_active and self._play_gen == my_gen:
                        self._latest_ready = (f_sec, img, True)

        # Playback reached EOF naturally
        with self._req_cond:
            if self._play_gen == my_gen:
                self._play_active = False

    def _decode_worker_loop(self) -> None:
        while not self._stop_bg.is_set():
            with self._req_cond:
                while self._pending_t is None and not self._play_active and not self._stop_bg.is_set():
                    self._req_cond.wait(timeout=0.2)
                if self._stop_bg.is_set():
                    break
                if self._play_active:
                    start_s = self._play_start_sec
                    my_gen = self._play_gen
                    is_play = True
                    t = None
                else:
                    t = self._pending_t
                    self._pending_t = None
                    is_play = False
                    start_s = 0.0
                    my_gen = 0
            if is_play:
                self._run_playback_loop(start_s, my_gen)
                continue
            if t is None:
                continue
            img = self.get_frame(t, use_cache=True)
            if img is not None and not self._stop_bg.is_set():
                with self._req_cond:
                    if not self._play_active:
                        self._latest_ready = (t, img, False)

    def _to_preview(self, frame: av.VideoFrame) -> Image.Image:
        img = frame.to_image()
        if img.size != self.video_size:
            img = img.resize(self.video_size, Image.Resampling.BILINEAR)
        return img

    def get_frame(self, time_sec: float, use_cache: bool = True) -> Optional[Image.Image]:
        if self._container is None or self._stream is None:
            return None
        t = max(0.0, min(self.duration_sec if self.duration_sec > 0 else time_sec, time_sec))
        bucket = self._bucket(t)

        with self._lock:
            if use_cache and bucket in self._cache:
                self._cache.move_to_end(bucket)
                return self._cache[bucket]

            try:
                need_seek = (self._frame_iter is None) or (t < self._last_pts_sec) or ((t - self._last_pts_sec) > 1.2)
                if need_seek:
                    target_pts = int(t / self._time_base)
                    self._container.seek(max(0, target_pts), backward=True, any_frame=False, stream=self._stream)
                    self._frame_iter = self._container.decode(self._stream)

                best_frame = None
                for frame in self._frame_iter:
                    f_sec = float(frame.pts) * self._time_base if frame.pts is not None else t
                    self._last_pts_sec = f_sec
                    best_frame = frame
                    if f_sec >= t - 0.03:
                        break

                if best_frame is None:
                    return None
                img = self._to_preview(best_frame)
                if use_cache:
                    self._cache[bucket] = img
                    if len(self._cache) > self._cache_size:
                        self._cache.popitem(last=False)
                return img
            except Exception as exc:
                log.debug("Frame decode at %.2fs failed: %s", t, exc)
                self._frame_iter = None
                return None

    def prefetch_times(self, times: list[float]) -> None:
        for t in times:
            if self._stop_bg.is_set() or self._container is None:
                break
            self.get_frame(t, use_cache=True)

    def close(self) -> None:
        self._stop_bg.set()
        with self._req_cond:
            self._play_active = False
            self._play_gen += 1
            self._pending_t = None
            self._req_cond.notify_all()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=1.5)
            self._worker_thread = None
        if self._kf_thread is not None:
            self._kf_thread.join(timeout=1.5)
            self._kf_thread = None
        with self._lock:
            if self._container is not None:
                try:
                    self._container.close()
                except Exception:
                    pass
                self._container = None
                self._stream = None
                self._frame_iter = None
            self._cache.clear()
        with self._kf_lock:
            self._keyframes.clear()


def open_timeline_review(
    parent: Optional[tk.Tk],
    cfg: AppConfig,
    session: PlaytestSession,
    on_exported: Optional[Callable[[list[Path], Optional[Path]], None]] = None,
    on_closed: Optional[Callable[[], None]] = None,
    transcriber: Optional[LocalTranscriber] = None,
) -> tk.Toplevel | tk.Tk:
    """Open the resizable, zero-deadspace Timeline Review window."""
    standalone = parent is None
    win: tk.Tk | tk.Toplevel = tk.Tk() if standalone else tk.Toplevel(parent)

    exports_root = default_exports_dir(cfg)
    if not session.export_name:
        session.export_name = generate_session_slug(exports_root)
        session.save()

    win.title(f"Timeline Review — {session.export_name}")
    win.configure(bg="#11141a")

    screen_w = win.winfo_screenwidth()
    screen_h = win.winfo_screenheight()
    win.geometry(f"{int(screen_w * 0.94)}x{int(screen_h * 0.90)}+{int(screen_w * 0.03)}+{int(screen_h * 0.04)}")
    try:
        win.state("zoomed")
    except Exception:
        pass

    reader = FastFrameReader(session.video_path, max_w=1600, max_h=900)
    if reader.duration_sec > 0 and session.duration_sec <= 0:
        session.duration_sec = reader.duration_sec
    elif reader.duration_sec > 0:
        session.duration_sec = max(session.duration_sec, reader.duration_sec)
    session.clamp_markers_to_duration()
    total_dur = max(1.0, session.duration_sec)

    if session.markers:
        threading.Thread(
            target=reader.prefetch_times,
            args=([m.focus_time_sec for m in session.markers],),
            daemon=True,
        ).start()

    state = {
        "current_t": session.markers[0].focus_time_sec if session.markers else 0.0,
        "selected_idx": 0 if session.markers else -1,
        "playing": False,
        "play_after_id": None,
        "drag_refine_after_id": None,
        "photo_ref": None,
        "raw_img": None,
        "last_render_key": None,
        # Active fitted video rect inside video_canvas: (offset_x, offset_y, draw_w, draw_h)
        "disp_rect": (0, 0, 640, 360),
        "drawing": False,
        "cur_stroke": [],
        "stroke_canvas_ids": [],
        "cur_line_id": None,
        "cur_line_pts": [],
        "draw_target_marker": None,
        "draw_created_new": False,
        "syncing_ui": False,
        "exporting": False,
    }
    closed_flag = {"closed": False}

    # --- Compact Top Bar (Session Name + Copy + Quick Status) ---
    topbar = tk.Frame(win, bg="#181c24", padx=10, pady=5)
    topbar.pack(fill="x")

    tk.Label(
        topbar,
        text="Session Name:",
        fg="#94a3b8",
        bg="#181c24",
        font=("Segoe UI", 9, "bold"),
    ).pack(side="left")

    name_var = tk.StringVar(value=session.export_name)
    name_entry = tk.Entry(
        topbar,
        textvariable=name_var,
        bg="#101319",
        fg="#00e5ff",
        insertbackground="#ffffff",
        font=("Consolas", 10, "bold"),
        relief="flat",
        width=24,
        highlightbackground="#2c3648",
        highlightthickness=1,
    )
    name_entry.pack(side="left", padx=(6, 4), ipady=2)
    name_entry.bind("<Control-BackSpace>", _delete_prev_word_entry)

    def copy_session_name() -> None:
        val = sanitize_export_name(name_var.get())
        win.clipboard_clear()
        win.clipboard_append(val)
        status_lbl.config(text=f"Copied '{val}' — tell Claude: /feedback {val}")

    tk.Button(
        topbar,
        text="Copy Name",
        command=copy_session_name,
        bg="#222834",
        fg="#e2e8f0",
        activebackground="#323b4d",
        relief="flat",
        font=("Segoe UI", 8, "bold"),
        padx=8,
        pady=3,
        cursor="hand2",
    ).pack(side="left", padx=(0, 10))

    tk.Label(
        topbar,
        text=f"Duration: {_fmt_mmss(total_dur)}",
        fg="#cbd5e1",
        bg="#181c24",
        font=("Consolas", 9),
    ).pack(side="left")

    status_lbl = tk.Label(
        topbar,
        text="Drag the divider to resize panes • Drag on video to circle • Cyan = speech",
        fg="#94a3b8",
        bg="#181c24",
        font=("Segoe UI", 8),
    )
    status_lbl.pack(side="right")

    # --- Main Draggable Horizontal Split Pane (Zero deadspace!) ---
    main_pane = tk.PanedWindow(
        win,
        orient="horizontal",
        bg="#2b3344",
        sashwidth=6,
        sashpad=1,
        sashrelief="flat",
        opaqueresize=True,
        bd=0,
    )
    main_pane.pack(fill="both", expand=True)

    left = tk.Frame(main_pane, bg="#11141a", padx=4, pady=4)
    right_wrap = tk.Frame(main_pane, bg="#161a22")
    main_pane.add(left, minsize=460, stretch="always")
    main_pane.add(right_wrap, minsize=250, width=330, stretch="never")

    # --- Left Pane: Full-bleed Resizable Video Canvas + Synced Caption + Timeline + Transport ---
    video_canvas = tk.Canvas(left, bg="#080a0e", highlightthickness=1, highlightbackground="#252d3b", cursor="crosshair")
    video_canvas.pack(fill="both", expand=True, pady=(0, 4))
    img_item = video_canvas.create_image(0, 0, anchor="nw")

    caption_bar = tk.Label(
        left,
        text="💬 (scrub over any cyan bar to read matching speech)",
        fg="#cbd5e1",
        bg="#161b24",
        font=("Segoe UI", 9),
        anchor="w",
        padx=8,
        pady=4,
        justify="left",
    )
    caption_bar.pack(fill="x", pady=(0, 4))

    tl_h = 52
    tl_canvas = tk.Canvas(left, height=tl_h, bg="#181c24", highlightbackground="#2c3444", highlightthickness=1, cursor="hand2")
    tl_canvas.pack(fill="x", pady=(0, 4))

    tbar = tk.Frame(left, bg="#11141a")
    tbar.pack(fill="x")

    btn_kw = dict(
        bg="#222834",
        fg="#e8edf4",
        activebackground="#323b4d",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        font=("Segoe UI", 8, "bold"),
        padx=7,
        pady=4,
        cursor="hand2",
    )

    time_lbl = tk.Label(tbar, text="00:00.0 / 00:00.0", fg="#00e5ff", bg="#11141a", font=("Consolas", 9, "bold"))
    time_lbl.pack(side="left", padx=(0, 6))

    # --- Right Pane: Draggable Vertical Split (Pins List TOP | Editor & Export BOTTOM) ---
    right_pane = tk.PanedWindow(
        right_wrap,
        orient="vertical",
        bg="#2b3344",
        sashwidth=5,
        sashpad=1,
        sashrelief="flat",
        opaqueresize=True,
        bd=0,
    )
    right_pane.pack(fill="both", expand=True)

    pins_panel = tk.Frame(right_pane, bg="#161a22", padx=8, pady=6)
    editor_panel = tk.Frame(right_pane, bg="#161a22", padx=8, pady=6)
    right_pane.add(pins_panel, minsize=120, stretch="always")
    right_pane.add(editor_panel, minsize=250, stretch="never")

    def get_selected() -> Optional[SessionMarker]:
        idx = state["selected_idx"]
        if 0 <= idx < len(session.markers):
            return session.markers[idx]
        return None

    def compute_disp_rect(img_w: int, img_h: int) -> tuple[int, int, int, int]:
        cw = max(64, video_canvas.winfo_width())
        ch = max(64, video_canvas.winfo_height())
        scale = min(cw / float(img_w), ch / float(img_h))
        dw = max(1, int(round(img_w * scale)))
        dh = max(1, int(round(img_h * scale)))
        ox = (cw - dw) // 2
        oy = (ch - dh) // 2
        return ox, oy, dw, dh

    def redraw_strokes() -> None:
        for lid in state["stroke_canvas_ids"]:
            video_canvas.delete(lid)
        state["stroke_canvas_ids"].clear()
        m = get_selected()
        if m is not None and m.strokes and abs(state["current_t"] - m.focus_time_sec) <= 0.35:
            ox, oy, dw, dh = state["disp_rect"]
            for st in m.strokes:
                if len(st) < 2:
                    continue
                flat: list[float] = []
                for px, py in st:
                    flat.append(ox + px * dw)
                    flat.append(oy + py * dh)
                lid = video_canvas.create_line(
                    *flat,
                    fill="#ff3344",
                    width=4,
                    capstyle=tk.ROUND,
                    joinstyle=tk.ROUND,
                    smooth=True,
                )
                state["stroke_canvas_ids"].append(lid)
        # Keep any in-progress stroke visible on top even if a frame finishes decoding mid-drag
        if state["cur_line_id"] is not None:
            video_canvas.tag_raise(state["cur_line_id"])

    def _apply_preview_image(img: Optional[Image.Image], force: bool = False) -> None:
        if img is None:
            return
        state["raw_img"] = img
        ox, oy, dw, dh = compute_disp_rect(img.width, img.height)
        render_key = (id(img), dw, dh)
        if not force and render_key == state["last_render_key"]:
            return
        state["last_render_key"] = render_key
        state["disp_rect"] = (ox, oy, dw, dh)
        disp = img if (img.width == dw and img.height == dh) else img.resize((dw, dh), Image.Resampling.BILINEAR)
        photo = ImageTk.PhotoImage(disp)
        video_canvas.coords(img_item, ox, oy)
        video_canvas.itemconfig(img_item, image=photo)
        state["photo_ref"] = photo
        redraw_strokes()

    resize_after_id = {"id": None}

    def on_video_canvas_resize(ev) -> None:
        caption_bar.config(wraplength=max(240, ev.width - 16))
        if state["raw_img"] is None:
            return
        if resize_after_id["id"] is not None:
            try:
                win.after_cancel(resize_after_id["id"])
            except Exception:
                pass
        resize_after_id["id"] = win.after(20, lambda: _apply_preview_image(state["raw_img"], force=True))

    video_canvas.bind("<Configure>", on_video_canvas_resize)

    def redraw_timeline() -> None:
        tl_canvas.delete("all")
        w = max(100, tl_canvas.winfo_width())
        pad = 12
        usable = max(1, w - pad * 2)

        def t_to_x(t: float) -> float:
            return pad + (max(0.0, min(total_dur, t)) / total_dur) * usable

        # Base track (dark = dead time auto-cropped out)
        tl_canvas.create_rectangle(pad, 20, w - pad, 34, fill="#1e2430", outline="")

        # Highlight ALL merged POI segments remaining in the exported single session.mp4
        for seg in compute_merged_poi_segments(session.markers, total_dur):
            sx0 = t_to_x(seg.orig_start_sec)
            sx1 = max(sx0 + 3, t_to_x(seg.orig_end_sec))
            tl_canvas.create_rectangle(sx0, 15, sx1, 39, fill="#19332a", outline="#245c44", width=1)

        sel = get_selected()
        if sel is not None:
            x0 = t_to_x(sel.clip_start_sec)
            x1 = t_to_x(sel.clip_end_sec)
            tl_canvas.create_rectangle(x0, 12, max(x0 + 3, x1), 42, fill="", outline="#2ecc71", width=2)

        # Speech spans (cyan commentary bars)
        for idx, m in enumerate(session.markers):
            is_sel = idx == state["selected_idx"]
            if m.source == "voice" and (m.speech_end_sec - m.speech_start_sec) > 0.25:
                sx0 = t_to_x(m.speech_start_sec)
                sx1 = max(sx0 + 4, t_to_x(m.speech_end_sec))
                fill = "#00e5ff" if (is_sel and m.keep) else ("#0b8ca3" if m.keep else "#324854")
                tl_canvas.create_rectangle(sx0, 22, sx1, 32, fill=fill, outline="#ffffff" if is_sel else "", width=1)

        # Pinpoint ticks (manual green pins, amber Studio events, selected voice focus)
        for idx, m in enumerate(session.markers):
            mx = t_to_x(m.focus_time_sec)
            is_sel = idx == state["selected_idx"]
            if m.source == "auto_event" and not m.keep:
                color = "#a17c22"
            elif m.source == "voice":
                color = "#00e5ff" if m.keep else "#3d5563"
            else:
                color = "#2ecc71" if m.keep else "#3d5563"
            r = 6 if is_sel else 4
            if m.source != "voice" or is_sel:
                tl_canvas.create_line(mx, 8, mx, 45, fill=color, width=2 if is_sel else 1)
                tl_canvas.create_oval(
                    mx - r, 27 - r, mx + r, 27 + r, fill=color, outline="#ffffff" if is_sel else "#11141a", width=1
                )

        # Current playhead
        cx = t_to_x(state["current_t"])
        tl_canvas.create_line(cx, 3, cx, tl_h - 3, fill="#ffffff", width=2)
        tl_canvas.create_polygon(cx - 5, 3, cx + 5, 3, cx, 10, fill="#ffffff")

    def update_live_caption_for_time(t: float) -> None:
        matched: Optional[SessionMarker] = None
        for m in session.markers:
            if m.source == "voice" and m.text:
                s0 = min(m.speech_start_sec, m.time_sec)
                s1 = max(m.speech_end_sec, m.time_sec + 1.5)
                if (s0 - 0.4) <= t <= (s1 + 0.4):
                    matched = m
                    break
        if matched is not None:
            caption_bar.config(
                text=f"💬 [{_fmt_mmss(matched.speech_start_sec)}–{_fmt_mmss(matched.speech_end_sec)}]  \"{matched.text}\"",
                fg="#e0faff",
                bg="#132a35",
            )
        else:
            sel = get_selected()
            if sel is not None and sel.source != "voice" and abs(t - sel.focus_time_sec) <= 1.0 and sel.text:
                caption_bar.config(text=f"⚑ [{_fmt_mmss(sel.focus_time_sec)}]  {sel.text}", fg="#d1fae5", bg="#132b22")
            else:
                caption_bar.config(text="💬 (silent moment — scrub over any cyan bar to read matching speech)", fg="#64748b", bg="#161b24")

    def _cancel_drag_refine() -> None:
        if state["drag_refine_after_id"] is not None:
            try:
                win.after_cancel(state["drag_refine_after_id"])
            except Exception:
                pass
            state["drag_refine_after_id"] = None

    def render_frame_now(t: float) -> None:
        _cancel_drag_refine()
        t = max(0.0, min(total_dur, t))
        state["current_t"] = t
        time_lbl.config(text=f"{_fmt_mmss(t)} / {_fmt_mmss(total_dur)}")
        update_live_caption_for_time(t)
        redraw_strokes()
        redraw_timeline()
        instant = reader.get_instant_preview(t)
        if instant is not None:
            _apply_preview_image(instant)
        reader.request_async(t)

    def seek_to(t: float, dragging: bool = False) -> None:
        _cancel_drag_refine()
        t = max(0.0, min(total_dur, t))
        prev_t = state["current_t"]
        state["current_t"] = t
        time_lbl.config(text=f"{_fmt_mmss(t)} / {_fmt_mmss(total_dur)}")
        update_live_caption_for_time(t)
        redraw_timeline()

        # 1. Exact cached frame -> instant < 0.2ms update
        exact = reader.get_exact_cached(t)
        if exact is not None:
            _apply_preview_image(exact)
            redraw_strokes()
            return

        # 2. If jumping far (> 2.5s), show nearest keyframe immediately while exact decodes.
        #    For normal scrubbing, NEVER flash back to a coarse 1s keyframe — decode exact frames continuously!
        if abs(t - prev_t) > 2.5 or state["raw_img"] is None:
            instant = reader.get_instant_preview(t)
            if instant is not None:
                _apply_preview_image(instant)
        redraw_strokes()
        reader.request_async(t)

    def poll_async_frames() -> None:
        if closed_flag["closed"]:
            return
        ready = reader.pop_ready_frame()
        if ready is not None:
            decoded_t, img, is_play = ready
            if is_play and state["playing"]:
                state["current_t"] = max(0.0, min(total_dur, decoded_t))
                time_lbl.config(text=f"{_fmt_mmss(state['current_t'])} / {_fmt_mmss(total_dur)}")
                update_live_caption_for_time(state["current_t"])
                _apply_preview_image(img)
                redraw_timeline()
            elif not is_play and not state["playing"] and abs(decoded_t - state["current_t"]) <= 2.0:
                _apply_preview_image(img)
        elif state["playing"] and not reader._play_active:
            # Sequential playback finished at end of video
            stop_playback()
        win.after(16, poll_async_frames)

    def stop_playback() -> None:
        _cancel_drag_refine()
        if state["playing"] or reader._play_active:
            reader.stop_playback()
        state["playing"] = False
        play_btn.config(text="▶ Play")
        if state["play_after_id"] is not None:
            try:
                win.after_cancel(state["play_after_id"])
            except Exception:
                pass
            state["play_after_id"] = None

    def toggle_playback(_ev=None) -> None:
        if state["playing"]:
            stop_playback()
            return
        _cancel_drag_refine()
        start_t = state["current_t"]
        if start_t >= total_dur - 0.15:
            start_t = 0.0
            state["current_t"] = 0.0
        state["playing"] = True
        play_btn.config(text="❚❚ Pause")
        reader.start_playback(start_t)

    def step_by(delta: float) -> None:
        stop_playback()
        seek_to(state["current_t"] + delta)

    def on_tl_interact(ev, dragging: bool = False) -> None:
        video_canvas.focus_set()
        stop_playback()
        w = max(100, tl_canvas.winfo_width())
        pad = 12
        usable = max(1, w - pad * 2)
        frac = max(0.0, min(1.0, (ev.x - pad) / float(usable)))
        t = frac * total_dur
        if not dragging:
            for idx, m in enumerate(session.markers):
                mx = pad + (m.focus_time_sec / total_dur) * usable
                if abs(ev.x - mx) <= 9:
                    select_marker(idx)
                    return
            for idx, m in enumerate(session.markers):
                if m.source == "voice" and m.speech_start_sec <= t <= m.speech_end_sec:
                    state["selected_idx"] = idx
                    marker_lb.selection_clear(0, "end")
                    marker_lb.selection_set(idx)
                    marker_lb.see(idx)
                    sync_editor()
                    seek_to(t, dragging=False)
                    return
        seek_to(t, dragging=dragging)

    def on_tl_release(_ev) -> None:
        _cancel_drag_refine()
        if not state["playing"]:
            reader.request_async(state["current_t"])

    tl_canvas.bind("<Button-1>", lambda e: on_tl_interact(e, dragging=False))
    tl_canvas.bind("<B1-Motion>", lambda e: on_tl_interact(e, dragging=True))
    tl_canvas.bind("<ButtonRelease-1>", on_tl_release)
    tl_canvas.bind("<Configure>", lambda _e: redraw_timeline())

    tk.Button(tbar, text="◀◀ -5s", command=lambda: step_by(-5.0), **btn_kw).pack(side="left", padx=2)
    tk.Button(tbar, text="◀ -1s", command=lambda: step_by(-1.0), **btn_kw).pack(side="left", padx=2)
    tk.Button(tbar, text="◀ .1s", command=lambda: step_by(-0.1), **btn_kw).pack(side="left", padx=2)
    play_btn = tk.Button(tbar, text="▶ Play", command=toggle_playback, **btn_kw)
    play_btn.pack(side="left", padx=4)
    tk.Button(tbar, text=".1s ▶", command=lambda: step_by(0.1), **btn_kw).pack(side="left", padx=2)
    tk.Button(tbar, text="+1s ▶", command=lambda: step_by(1.0), **btn_kw).pack(side="left", padx=2)
    tk.Button(tbar, text="+5s ▶▶", command=lambda: step_by(5.0), **btn_kw).pack(side="left", padx=2)

    def add_pin_here() -> None:
        stop_playback()
        t = state["current_t"]
        m = SessionMarker.create(
            time_sec=t,
            pre_roll_sec=min(cfg.general.pre_roll_sec, 10.0),
            post_roll_sec=min(cfg.general.post_roll_sec, 4.0),
            source="timeline",
            text="",
            keep=True,
        )
        session.add_marker(m)
        session.clamp_markers_to_duration()
        refresh_marker_list()
        new_idx = next((i for i, item in enumerate(session.markers) if item.id == m.id), len(session.markers) - 1)
        select_marker(new_idx)
        note_box.focus_set()

    def set_clip_in() -> None:
        m = get_selected()
        if m is None:
            return
        m.clip_start_sec = round(min(state["current_t"], m.clip_end_sec - 0.5), 2)
        session.save()
        update_clip_label()
        refresh_marker_list(keep_selection=True)
        redraw_timeline()

    def set_clip_out() -> None:
        m = get_selected()
        if m is None:
            return
        m.clip_end_sec = round(max(state["current_t"], m.clip_start_sec + 0.5), 2)
        session.save()
        update_clip_label()
        refresh_marker_list(keep_selection=True)
        redraw_timeline()

    tk.Button(
        tbar,
        text="+ Pin Here",
        command=add_pin_here,
        bg="#00b8d9",
        fg="#0a0e12",
        activebackground="#33d1ee",
        relief="flat",
        font=("Segoe UI", 8, "bold"),
        padx=10,
        pady=4,
        cursor="hand2",
    ).pack(side="right", padx=(4, 0))
    tk.Button(tbar, text="Set Out", command=set_clip_out, **btn_kw).pack(side="right", padx=2)
    tk.Button(tbar, text="Set In", command=set_clip_in, **btn_kw).pack(side="right", padx=2)

    # --- Drawing Circles Directly on the Resizable Video Canvas ---
    def canvas_to_norm(x: float, y: float) -> tuple[float, float]:
        ox, oy, dw, dh = state["disp_rect"]
        nx = max(0.0, min(1.0, (x - ox) / float(max(1, dw))))
        ny = max(0.0, min(1.0, (y - oy) / float(max(1, dh))))
        return nx, ny

    def _select_marker_quiet(idx: int) -> None:
        """Select a marker in the list/editor WITHOUT re-seeking or stealing focus from drawing."""
        if not (0 <= idx < len(session.markers)):
            return
        state["selected_idx"] = idx
        marker_lb.selection_clear(0, "end")
        marker_lb.selection_set(idx)
        marker_lb.see(idx)
        sync_editor()
        redraw_timeline()

    def _find_or_create_marker_for_draw() -> tuple[SessionMarker, bool]:
        """Return (marker, created_new) for the current frame. NEVER moves an existing pin!"""
        cur_t = state["current_t"]
        # 1. Currently selected pin already sits on this frame? Reuse it.
        sel = get_selected()
        if sel is not None and abs(cur_t - sel.focus_time_sec) <= 0.35:
            if not sel.keep:
                sel.keep = True
                keep_var.set(True)
            return sel, False

        # 2. Any other pin already sits on this frame? Select it silently and reuse it.
        for idx, mk in enumerate(session.markers):
            if abs(cur_t - mk.focus_time_sec) <= 0.35:
                if not mk.keep:
                    mk.keep = True
                _select_marker_quiet(idx)
                return mk, False

        # 3. Not on any pin -> create a brand-new pin right here (leave old pins untouched!).
        new_m = SessionMarker.create(
            time_sec=cur_t,
            pre_roll_sec=min(cfg.general.pre_roll_sec, 10.0),
            post_roll_sec=min(cfg.general.post_roll_sec, 4.0),
            source="timeline",
            text="",
            keep=True,
        )
        session.add_marker(new_m)
        session.clamp_markers_to_duration()
        new_idx = next((i for i, item in enumerate(session.markers) if item.id == new_m.id), len(session.markers) - 1)
        refresh_marker_list(keep_selection=False)
        _select_marker_quiet(new_idx)
        return new_m, True

    def on_draw_down(ev) -> None:
        video_canvas.focus_set()
        stop_playback()
        nx, ny = canvas_to_norm(ev.x, ev.y)
        ox, oy, dw, dh = state["disp_rect"]
        px, py = ox + nx * dw, oy + ny * dh
        state["drawing"] = True
        state["cur_stroke"] = [[nx, ny]]
        state["cur_line_pts"] = [px, py]
        state["draw_target_marker"] = None
        state["draw_created_new"] = False
        if state["cur_line_id"] is not None:
            video_canvas.delete(state["cur_line_id"])
            state["cur_line_id"] = None

    def on_draw_drag(ev) -> None:
        if not state["drawing"] or not state["cur_stroke"]:
            return
        nx, ny = canvas_to_norm(ev.x, ev.y)
        ox, oy, dw, dh = state["disp_rect"]
        px, py = ox + nx * dw, oy + ny * dh
        # Skip tiny sub-2px jitter for smooth, lightweight strokes
        last_px, last_py = state["cur_line_pts"][-2], state["cur_line_pts"][-1]
        if (px - last_px) ** 2 + (py - last_py) ** 2 < 4.0:
            return
        state["cur_stroke"].append([nx, ny])
        state["cur_line_pts"].extend([px, py])
        if state["cur_line_id"] is None:
            state["cur_line_id"] = video_canvas.create_line(
                *state["cur_line_pts"],
                fill="#ff3344",
                width=4,
                capstyle=tk.ROUND,
                joinstyle=tk.ROUND,
                smooth=True,
            )
        else:
            video_canvas.coords(state["cur_line_id"], *state["cur_line_pts"])

    def on_draw_up(_ev) -> None:
        if not state["drawing"]:
            return
        state["drawing"] = False
        stroke = list(state["cur_stroke"])
        line_id = state["cur_line_id"]
        state["cur_stroke"] = []
        state["cur_line_pts"] = []
        state["cur_line_id"] = None

        if len(stroke) < 2:
            if line_id is not None:
                video_canvas.delete(line_id)
            return

        # Only create/attach the marker once a real stroke is drawn (so accidental clicks don't spam pins)
        target_m, _created = _find_or_create_marker_for_draw()
        target_m.strokes.append(stroke)
        if not target_m.keep:
            target_m.keep = True
        session.save()
        if line_id is not None:
            video_canvas.delete(line_id)
        redraw_strokes()
        refresh_marker_list(keep_selection=True)
        redraw_timeline()

    def undo_stroke(_ev=None) -> None:
        m = get_selected()
        if m is None or not m.strokes:
            return
        m.strokes.pop()
        redraw_strokes()
        session.save()
        refresh_marker_list(keep_selection=True)

    def clear_strokes() -> None:
        m = get_selected()
        if m is None:
            return
        m.strokes.clear()
        redraw_strokes()
        session.save()
        refresh_marker_list(keep_selection=True)

    video_canvas.bind("<ButtonPress-1>", on_draw_down)
    video_canvas.bind("<B1-Motion>", on_draw_drag)
    video_canvas.bind("<ButtonRelease-1>", on_draw_up)
    video_canvas.bind("<Button-3>", undo_stroke)

    # --- Right Top Panel: Pinned Moments List ---
    tk.Label(pins_panel, text="Points of Interest", fg="#f0f4f8", bg="#161a22", font=("Segoe UI", 9, "bold")).pack(anchor="w")

    list_frame = tk.Frame(pins_panel, bg="#161a22")
    list_frame.pack(fill="both", expand=True, pady=(3, 0))

    marker_lb = tk.Listbox(
        list_frame,
        bg="#1e232e",
        fg="#e5ebf3",
        selectbackground="#294c66",
        selectforeground="#ffffff",
        font=("Segoe UI", 9),
        relief="flat",
        highlightthickness=0,
        activestyle="none",
        exportselection=False,
    )
    sb = tk.Scrollbar(list_frame, orient="vertical", command=marker_lb.yview)
    marker_lb.configure(yscrollcommand=sb.set)
    marker_lb.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    # --- Right Bottom Panel: Editor + Export ---
    clip_lbl = tk.Label(editor_panel, text="Clip: --", fg="#94a3b8", bg="#161a22", font=("Segoe UI", 8))
    clip_lbl.pack(anchor="w", pady=(0, 3))

    state_info_lbl = tk.Label(
        editor_panel, text="", fg="#7dd3fc", bg="#161a22", font=("Segoe UI", 8), justify="left", wraplength=300
    )
    state_info_lbl.pack(anchor="w", pady=(0, 4))

    note_hdr = tk.Frame(editor_panel, bg="#161a22")
    note_hdr.pack(fill="x")
    tk.Label(note_hdr, text="Feedback Note", fg="#cbd5e1", bg="#161a22", font=("Segoe UI", 9, "bold")).pack(side="left")

    dictate_state: dict = {
        "recording": False,
        "busy": False,
        "stream": None,
        "chunks": [],
        "transcriber": transcriber,
        "target_marker_id": None,
    }

    dictate_btn = tk.Button(
        note_hdr,
        text="🎤 Dictate",
        bg="#222834",
        fg="#e2e8f0",
        activebackground="#323b4d",
        activeforeground="#ffffff",
        relief="flat",
        bd=0,
        font=("Segoe UI", 8, "bold"),
        padx=8,
        pady=2,
        cursor="hand2",
    )
    dictate_btn.pack(side="right")

    note_box = tk.Text(
        editor_panel,
        height=4,
        bg="#1e232e",
        fg="#f8fafc",
        insertbackground="#ffffff",
        font=("Segoe UI", 9),
        relief="flat",
        padx=7,
        pady=5,
        wrap="word",
    )
    note_box.pack(fill="both", expand=True, pady=(3, 6))

    tone_row = tk.Frame(editor_panel, bg="#161a22")
    tone_row.pack(fill="x", pady=(0, 5))
    tone_var = tk.StringVar(value="auto")

    def on_tone_change() -> None:
        m = get_selected()
        if m is None or state["syncing_ui"]:
            return
        m.tone = tone_var.get()
        session.save()

    for val, lbl in [("auto", "Auto"), ("problem", "Problem"), ("praise", "Praise"), ("idea", "Idea")]:
        tk.Radiobutton(
            tone_row,
            text=lbl,
            variable=tone_var,
            value=val,
            command=on_tone_change,
            indicatoron=False,
            bg="#232936",
            fg="#dbe3ee",
            selectcolor="#3a4a63",
            activebackground="#2e3748",
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=7,
            pady=3,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        ).pack(side="left", padx=2)

    pin_act = tk.Frame(editor_panel, bg="#161a22")
    pin_act.pack(fill="x", pady=(0, 6))
    keep_var = tk.BooleanVar(value=True)

    def on_keep_toggle() -> None:
        m = get_selected()
        if m is None or state["syncing_ui"]:
            return
        m.keep = bool(keep_var.get())
        session.save()
        refresh_marker_list(keep_selection=True)
        redraw_timeline()

    tk.Checkbutton(
        pin_act,
        text="Include",
        variable=keep_var,
        command=on_keep_toggle,
        bg="#161a22",
        fg="#e2e8f0",
        selectcolor="#1e232e",
        activebackground="#161a22",
        activeforeground="#ffffff",
        font=("Segoe UI", 8),
    ).pack(side="left")

    def delete_selected() -> None:
        idx = state["selected_idx"]
        if not (0 <= idx < len(session.markers)):
            return
        session.markers.pop(idx)
        session.save()
        refresh_marker_list()
        if session.markers:
            select_marker(min(idx, len(session.markers) - 1))
        else:
            state["selected_idx"] = -1
            sync_editor()
            redraw_strokes()
            redraw_timeline()

    tk.Button(pin_act, text="Delete", command=delete_selected, bg="#3b1f26", fg="#fca5a5", relief="flat", font=("Segoe UI", 8, "bold"), padx=7, pady=3, cursor="hand2").pack(side="right")
    tk.Button(pin_act, text="Clear Circle", command=clear_strokes, bg="#232936", fg="#cbd5e1", relief="flat", font=("Segoe UI", 8), padx=7, pady=3, cursor="hand2").pack(side="right", padx=(0, 4))

    def on_note_key(_ev=None) -> None:
        m = get_selected()
        if m is None or state["syncing_ui"]:
            return
        m.text = note_box.get("1.0", "end").strip()
        if m.text and not m.keep and m.source == "auto_event":
            m.keep = True
            keep_var.set(True)
        session.save()
        refresh_marker_list(keep_selection=True)

    note_box.bind("<KeyRelease>", on_note_key)
    note_box.bind("<Control-BackSpace>", lambda e: _delete_prev_word_text(e, on_after=on_note_key))

    def _stop_dictate_stream() -> list[np.ndarray]:
        stream = dictate_state["stream"]
        dictate_state["stream"] = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        chunks = list(dictate_state["chunks"])
        dictate_state["chunks"].clear()
        dictate_state["recording"] = False
        return chunks

    def toggle_dictate() -> None:
        if dictate_state["busy"]:
            return
        if not dictate_state["recording"]:
            stop_playback()
            # Same rule as drawing/marking: reuse a pin at this frame (<= 0.35s), otherwise create a new pin here
            m, created_new = _find_or_create_marker_for_draw()
            dictate_state["target_marker_id"] = m.id
            dictate_state["chunks"].clear()
            try:
                dev_idx, dev_name = resolve_input_device(cfg.audio.device_name)

                def _cb(indata, _frames, _time_info, _status) -> None:
                    if dictate_state["recording"]:
                        dictate_state["chunks"].append(indata[:, 0].copy())

                stream = sd.InputStream(
                    device=dev_idx,
                    samplerate=cfg.audio.sample_rate,
                    channels=1,
                    dtype="float32",
                    blocksize=1024,
                    callback=_cb,
                )
                dictate_state["recording"] = True
                dictate_state["stream"] = stream
                stream.start()
                dictate_btn.config(text="■ Stop Mic", bg="#b91c1c", activebackground="#dc2626", fg="#ffffff")
                pin_note = f"New pin @ {_fmt_mmss(m.focus_time_sec)} • " if created_new else ""
                status_lbl.config(text=f"{pin_note}Listening on {dev_name}… click 'Stop Mic' to transcribe")
            except Exception as exc:
                dictate_state["recording"] = False
                status_lbl.config(text=f"Mic error: {exc}")
            return

        # Stop recording and transcribe asynchronously on GPU
        chunks = _stop_dictate_stream()
        target_id = dictate_state["target_marker_id"]
        if not chunks:
            dictate_btn.config(text="🎤 Dictate", bg="#222834", activebackground="#323b4d", fg="#e2e8f0")
            status_lbl.config(text="No audio captured.")
            return

        audio_f32 = np.concatenate(chunks, axis=0)
        if len(audio_f32) < int(cfg.audio.sample_rate * 0.25):
            dictate_btn.config(text="🎤 Dictate", bg="#222834", activebackground="#323b4d", fg="#e2e8f0")
            status_lbl.config(text="Too short — click Dictate and speak a note.")
            return

        dictate_state["busy"] = True
        dictate_btn.config(text="… Transcribing", state="disabled", bg="#92400e", fg="#fef3c7")
        status_lbl.config(text=f"Transcribing with {cfg.whisper.model}…")

        def _worker() -> None:
            try:
                tr = dictate_state["transcriber"]
                if tr is None:
                    tr = LocalTranscriber(cfg.whisper)
                    dictate_state["transcriber"] = tr
                res = tr.transcribe(audio_f32, sample_rate=cfg.audio.sample_rate, start_word_enabled=False)
                text_out = (res.text or "").strip() if res.is_valid else ""
                err_msg = "" if text_out else f"Ignored ({res.discard_reason or 'no speech detected'})"
            except Exception as exc:
                log.exception("Dictation transcription failed: %s", exc)
                text_out = ""
                err_msg = f"Transcription error: {exc}"

            def _apply() -> None:
                dictate_state["busy"] = False
                if closed_flag["closed"]:
                    return
                dictate_btn.config(text="🎤 Dictate", state="normal", bg="#222834", activebackground="#323b4d", fg="#e2e8f0")
                if not text_out:
                    status_lbl.config(text=err_msg)
                    return

                target_m = next((mk for mk in session.markers if mk.id == target_id), None) or get_selected()
                if target_m is None:
                    return
                existing = target_m.text.strip()
                new_text = f"{existing} {text_out}".strip() if existing else text_out
                target_m.text = new_text
                if not target_m.keep:
                    target_m.keep = True
                session.save()
                # Sync UI if the target marker is still selected
                cur_m = get_selected()
                if cur_m is not None and cur_m.id == target_m.id:
                    state["syncing_ui"] = True
                    try:
                        note_box.delete("1.0", "end")
                        note_box.insert("1.0", new_text)
                        note_box.see("end")
                        keep_var.set(True)
                    finally:
                        state["syncing_ui"] = False
                refresh_marker_list(keep_selection=True)
                redraw_timeline()
                status_lbl.config(text=f"Dictated ({cfg.whisper.model}): \"{text_out[:52]}{'…' if len(text_out) > 52 else ''}\"")

            win.after(0, _apply)

        threading.Thread(target=_worker, name="note-dictate", daemon=True).start()

    dictate_btn.config(command=toggle_dictate)

    open_folder_var = tk.BooleanVar(value=True)
    tk.Checkbutton(
        editor_panel,
        text="Open exported folder & copy name",
        variable=open_folder_var,
        bg="#161a22",
        fg="#cbd5e1",
        selectcolor="#1e232e",
        activebackground="#161a22",
        activeforeground="#ffffff",
        font=("Segoe UI", 8),
    ).pack(anchor="w")

    keep_raw_var = tk.BooleanVar(value=False)
    tk.Checkbutton(
        editor_panel,
        text="Keep raw full-session video after export",
        variable=keep_raw_var,
        bg="#161a22",
        fg="#94a3b8",
        selectcolor="#1e232e",
        activebackground="#161a22",
        activeforeground="#ffffff",
        font=("Segoe UI", 8),
    ).pack(anchor="w", pady=(0, 6))

    export_btn = tk.Button(
        editor_panel,
        text="Export 1 Clip -> exports/",
        bg="#2ecc71",
        fg="#08100c",
        activebackground="#44e085",
        relief="flat",
        font=("Segoe UI", 9, "bold"),
        pady=7,
        cursor="hand2",
    )
    export_btn.pack(fill="x")

    def update_clip_label() -> None:
        m = get_selected()
        if m is None:
            clip_lbl.config(text="Clip: (no pin — click '+ Pin Here' or drag on video)")
            return
        dur = max(0.0, m.clip_end_sec - m.clip_start_sec)
        clip_lbl.config(
            text=f"Window: {_fmt_mmss(m.clip_start_sec)} -> {_fmt_mmss(m.clip_end_sec)} ({dur:.1f}s) | Frame: {_fmt_mmss(m.focus_time_sec)}"
        )

    def refresh_marker_list(keep_selection: bool = False) -> None:
        prev_idx = state["selected_idx"]
        marker_lb.delete(0, "end")
        kept_n = 0
        for m in session.markers:
            if m.keep:
                kept_n += 1
            chk = "✓" if m.keep else "·"
            circ = " ⭕" if m.strokes else ""
            if m.source == "auto_event":
                tag = f"[{m.event_label or 'event'}]"
            elif m.source == "voice":
                tag = "[voice]"
            else:
                tag = "[pin]"
            snippet = m.text[:26] if m.text else "(click to describe)"
            marker_lb.insert("end", f"{chk} {_fmt_mmss(m.focus_time_sec)} {tag}{circ} {snippet}")
        if keep_selection and 0 <= prev_idx < len(session.markers):
            marker_lb.selection_set(prev_idx)
        segs = compute_merged_poi_segments(session.markers, total_dur)
        est_dur = sum(max(0.0, sg.orig_end_sec - sg.orig_start_sec) for sg in segs)
        export_btn.config(
            text=f"Export 1 Clip ({kept_n} POIs, ~{int(round(est_dur))}s)",
            state="normal" if (kept_n > 0 and not state["exporting"]) else "disabled",
        )

    def sync_editor() -> None:
        state["syncing_ui"] = True
        try:
            m = get_selected()
            note_box.delete("1.0", "end")
            if m is None:
                tone_var.set("auto")
                keep_var.set(False)
                state_info_lbl.config(text="")
            else:
                if m.text:
                    note_box.insert("1.0", m.text)
                tone_var.set(m.tone or "auto")
                keep_var.set(bool(m.keep))
                rb = (m.state or {}).get("roblox") if isinstance(m.state, dict) else None
                if isinstance(rb, dict) and rb:
                    bits = [f"{k}: {rb[k]}" for k in ("JourneyStop", "Area", "Health", "Position") if rb.get(k)]
                    state_info_lbl.config(text=" | ".join(bits))
                else:
                    state_info_lbl.config(text="")
            update_clip_label()
        finally:
            state["syncing_ui"] = False

    def select_marker(idx: int) -> None:
        if not (0 <= idx < len(session.markers)):
            return
        stop_playback()
        state["selected_idx"] = idx
        marker_lb.selection_clear(0, "end")
        marker_lb.selection_set(idx)
        marker_lb.see(idx)
        sync_editor()
        seek_to(session.markers[idx].focus_time_sec)

    def on_lb_select(_ev) -> None:
        sel = marker_lb.curselection()
        if sel:
            select_marker(int(sel[0]))
            video_canvas.focus_set()

    marker_lb.bind("<<ListboxSelect>>", on_lb_select)

    def do_export() -> None:
        if state["exporting"]:
            return
        state["exporting"] = True
        stop_playback()
        chosen_name = sanitize_export_name(name_var.get())
        session.export_name = chosen_name
        export_btn.config(state="disabled", text="Exporting...")
        status_lbl.config(text=f"Cropping & stitching '{chosen_name}'...")

        def worker():
            try:
                def prog(done: int, total: int):
                    win.after(0, lambda: export_btn.config(text=f"Exporting {done}/{total}..."))

                # Always keep raw files while window is open so user can keep editing & re-exporting!
                # Raw cleanup happens safely in close_window() if exported and keep_raw_var is unchecked.
                dirs, dig = export_session(
                    cfg,
                    session,
                    keep_raw_video=True,
                    export_name=chosen_name,
                    exports_root=exports_root,
                    on_progress=prog,
                )

                def finish_ok():
                    state["exporting"] = False
                    if closed_flag["closed"]:
                        return
                    out_target = dirs[0] if dirs else exports_root
                    final_name = out_target.name if dirs else chosen_name
                    name_var.set(final_name)
                    try:
                        win.clipboard_clear()
                        win.clipboard_append(final_name)
                    except Exception:
                        pass
                    refresh_marker_list(keep_selection=True)
                    export_btn.config(state="normal")
                    status_lbl.config(
                        text=f"Exported '{final_name}' (copied!) — you can keep editing & re-export"
                    )
                    if open_folder_var.get() and out_target.exists():
                        try:
                            os.startfile(str(out_target))  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    if on_exported:
                        try:
                            on_exported(dirs, dig)
                        except Exception:
                            pass

                win.after(0, finish_ok)
            except Exception as exc:
                log.exception("Session export failed: %s", exc)

                def finish_err():
                    state["exporting"] = False
                    export_btn.config(state="normal", text="Retry Export")
                    status_lbl.config(text=f"Export error: {exc}")

                win.after(0, finish_err)

        threading.Thread(target=worker, name="session-export", daemon=True).start()

    export_btn.config(command=do_export)

    def close_window() -> None:
        if closed_flag["closed"]:
            return
        closed_flag["closed"] = True
        _stop_dictate_stream()
        stop_playback()
        session.export_name = sanitize_export_name(name_var.get())
        session.save()
        reader.close()
        # Deferred raw video cleanup: delete only after the user finishes reviewing & closes the window
        if session.exported and not bool(keep_raw_var.get()):
            for raw_p in (session.video_path, session.mic_wav_path):
                try:
                    if raw_p.exists():
                        raw_p.unlink()
                except OSError as exc:
                    log.warning("Could not delete raw session file %s: %s", raw_p, exc)
        try:
            win.destroy()
        except Exception:
            pass
        if on_closed:
            try:
                on_closed()
            except Exception:
                pass

    def step_frame(delta_frames: int) -> None:
        stop_playback()
        frame_dur = 1.0 / max(1.0, reader.fps)
        seek_to(state["current_t"] + (delta_frames * frame_dur), dragging=False)

    def _bind_nav_key(seq: str, fn: Callable[[], None]) -> None:
        win.bind(seq, lambda e: None if e.widget in (note_box, name_entry) else (fn(), "break")[1])

    win.protocol("WM_DELETE_WINDOW", close_window)
    win.bind("<Control-z>", undo_stroke)
    win.bind("<space>", lambda e: None if e.widget in (note_box, name_entry) else toggle_playback())
    _bind_nav_key("<Left>", lambda: step_frame(-1))
    _bind_nav_key("<Right>", lambda: step_frame(1))
    _bind_nav_key("<comma>", lambda: step_frame(-1))
    _bind_nav_key("<period>", lambda: step_frame(1))
    _bind_nav_key("<less>", lambda: step_frame(-1))
    _bind_nav_key("<greater>", lambda: step_frame(1))
    _bind_nav_key("<Shift-Left>", lambda: step_by(-1.0))
    _bind_nav_key("<Shift-Right>", lambda: step_by(1.0))

    refresh_marker_list()
    win.after(16, poll_async_frames)
    if session.markers:
        select_marker(0)
    else:
        sync_editor()
        render_frame_now(0.0)

    win.focus_force()
    video_canvas.focus_set()
    if standalone:
        win.mainloop()
    return win
