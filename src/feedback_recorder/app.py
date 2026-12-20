"""Main application coordinator: session recorder, voice/button pins, Studio auto-events, and fast Timeline Review."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw
from pynput import keyboard
import pystray

from .config import AppConfig, load_config
from .overlay_ui import StatusOverlay
from .ram_guard import MemorySnapshot, RamGuard
from .roblox_state import RobloxTelemetryServer, collect_project_state
from .session_model import PlaytestSession, SessionMarker, generate_session_slug
from .session_recorder import ContinuousMicWriter, SessionRecorder
from .voice_trigger import LocalTranscriber, Utterance, VoiceTriggerListener
from .window_router import RoutedProject, route_project

log = logging.getLogger(__name__)


def _make_tray_icon_image(color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=(24, 27, 32, 255), outline=(220, 225, 235, 255), width=3)
    draw.ellipse((16, 16, 48, 48), fill=color)
    return img


def _fmt_timer(sec: float) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60:02d}:{sec % 60:02d}"


def sync_session_speech_spans(
    cfg: AppConfig,
    transcriber: LocalTranscriber,
    sess: PlaytestSession,
) -> int:
    """Run fast full-track Whisper on mic.wav to create unclipped footage-aligned speech spans.

    Preserves all manual button/timeline pins and Studio auto-events, and inherits the nearest
    captured Roblox state snapshot for each aligned speech span.
    """
    if not sess.mic_wav_path.exists() or sess.mic_wav_path.stat().st_size <= 128:
        return 0

    segments = transcriber.transcribe_full_session(sess.mic_wav_path)
    if not segments:
        return 0

    # Keep any live state snapshots so full-track spans inherit game state at that timestamp
    live_states: list[tuple[float, dict]] = [
        (m.time_sec, m.state) for m in sess.markers if m.state
    ]
    non_voice = [m for m in sess.markers if m.source != "voice"]

    def nearest_state(t: float) -> dict:
        if not live_states:
            return {}
        best_t, best_st = min(live_states, key=lambda pair: abs(pair[0] - t))
        return dict(best_st) if abs(best_t - t) <= 15.0 else {}

    new_voice: list[SessionMarker] = []
    for seg in segments:
        s_start = float(seg["start"])
        s_end = float(seg["end"])
        txt = str(seg["text"]).strip()
        if cfg.audio.start_word_enabled and cfg.audio.start_words:
            import re

            toks = re.findall(r"[a-z0-9']+", txt.lower())
            allowed = {w.lower() for w in cfg.audio.start_words}
            if not toks or toks[0] not in allowed:
                continue
            txt = re.sub(
                rf"^\s*{re.escape(toks[0])}(?:\s+(?:here|this|that|it))?[\s,.:-]*",
                "",
                txt,
                flags=re.I,
            ).strip()

        m = SessionMarker.create(
            time_sec=s_start,
            pre_roll_sec=min(cfg.general.pre_roll_sec, 10.0),
            post_roll_sec=min(cfg.general.post_roll_sec, 3.0),
            speech_start_sec=s_start,
            speech_end_sec=s_end,
            source="voice",
            text=txt,
            keep=True,
            words=seg.get("words", []),
            state=nearest_state(s_start),
        )
        new_voice.append(m)

    sess.markers = sorted(non_voice + new_voice, key=lambda x: x.time_sec)
    sess.clamp_markers_to_duration()
    sess.save()
    return len(new_voice)


class FeedbackApp:
    def __init__(self, cfg: AppConfig, start_armed: bool = True, no_obs: bool = False) -> None:
        self.cfg = cfg
        self._start_armed = start_armed
        self._no_video = no_obs

        self.recorder = SessionRecorder(cfg.recorder)
        self.overlay = StatusOverlay(
            cfg.ui,
            on_toggle_armed=self.toggle_session,
            on_toggle_mute=self.toggle_mic_mute,
            on_mark_click=self.drop_manual_pin,
            on_stop_review_click=self.stop_and_review,
        )
        self.transcriber = LocalTranscriber(cfg.whisper)
        self.telemetry = RobloxTelemetryServer(cfg.roblox)
        self.telemetry.store.on_studio_event = self._on_studio_event
        self.ram_guard = RamGuard(cfg.ram_guard, self._on_low_ram, self._on_ram_recovered)
        self.listener = VoiceTriggerListener(
            cfg.audio,
            self._on_speech_start,
            self._on_utterance_ready,
            on_raw_chunk=self._on_raw_mic_chunk,
        )

        self._work_q: queue.Queue[tuple] = queue.Queue()
        self._worker_thread: Optional[threading.Thread] = None
        self._status_thread: Optional[threading.Thread] = None
        self._hotkeys: Optional[keyboard.GlobalHotKeys] = None
        self._tray: Optional[pystray.Icon] = None
        self._tray_lock = threading.Lock()
        self._last_tray_state: Optional[tuple] = None
        self._mutex_handle = None
        self._stop_event = threading.Event()

        self._session: Optional[PlaytestSession] = None
        self._last_session: Optional[PlaytestSession] = None
        self._mic_writer: Optional[ContinuousMicWriter] = None
        self._session_started_epoch: float = 0.0
        self._mic_muted = False
        self._low_ram_paused = False
        self._pending_state: dict = {}
        self._pending_project: Optional[RoutedProject] = None
        self._lock = threading.Lock()

    @property
    def is_recording_session(self) -> bool:
        return self._session is not None

    def _sessions_root(self) -> Path:
        root = self.cfg.config_path.parent / "sessions"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _exports_root(self) -> Path:
        root = self.cfg.config_path.parent / "exports"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _acquire_single_instance_mutex(self) -> bool:
        """Prevent duplicate background instances from creating ghost/unresponsive tray icons."""
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.CreateMutexW(None, False, "Local\\PlaytestFeedbackRecorderSingleton")
            ERROR_ALREADY_EXISTS = 183
            if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
                if handle:
                    kernel32.CloseHandle(handle)
                return False
            self._mutex_handle = handle
            return True
        except Exception:
            return True

    def start(self) -> None:
        if not self._acquire_single_instance_mutex():
            log.warning("Playtest Feedback Recorder is already running; exiting duplicate instance.")
            return
        log.info("Starting Playtest Feedback Recorder (Session + Timeline Review mode)...")
        self.overlay.start()
        self.overlay.set_state("off")

        self.telemetry.start()
        self.ram_guard.start()

        self._worker_thread = threading.Thread(target=self._job_worker, name="pin-worker", daemon=True)
        self._worker_thread.start()

        self._status_thread = threading.Thread(target=self._status_tick_loop, name="hud-status-tick", daemon=True)
        self._status_thread.start()

        # Pre-warm faster-whisper in background so voice pins transcribe in ~150ms
        threading.Thread(target=self._prewarm_whisper, name="whisper-warmup", daemon=True).start()

        self.listener.start()
        self._start_hotkeys()

        if self._start_armed:
            self.start_session()

        self._run_tray()

    def _prewarm_whisper(self) -> None:
        try:
            self.transcriber.load()
        except Exception as exc:
            log.error("Failed to pre-load Whisper model: %s", exc)
            self.overlay.show_toast(f"Whisper load error: {exc}", 5.0)

    def _start_hotkeys(self) -> None:
        if not self.cfg.hotkeys.enabled:
            log.info("Global hotkeys disabled (using clickable corner pill & tray buttons).")
            return
        mapping = {}
        if self.cfg.hotkeys.toggle_armed:
            mapping[self.cfg.hotkeys.toggle_armed] = self.toggle_session
        if self.cfg.hotkeys.silent_mark:
            mapping[self.cfg.hotkeys.silent_mark] = self.drop_manual_pin
        if not mapping:
            return
        try:
            self._hotkeys = keyboard.GlobalHotKeys(mapping)
            self._hotkeys.start()
            log.info("Registered global hotkeys: %s", list(mapping.keys()))
        except Exception as exc:
            log.warning("Could not register global hotkeys: %s", exc)

    def _status_tick_loop(self) -> None:
        last_studio: Optional[bool] = None
        while not self._stop_event.is_set():
            connected = self.telemetry.is_studio_connected
            if connected != last_studio:
                last_studio = connected
                self.overlay.set_studio_connected(connected)

            sess = self._session
            if sess is not None:
                elapsed = max(0.0, time.time() - self._session_started_epoch)
                kept_pins = sum(1 for m in sess.markers if m.keep)
                self.overlay.set_session_status(True, _fmt_timer(elapsed), kept_pins)
                # Record active Studio window title once focused if launched from desktop
                if not sess.window_title:
                    cand = route_project(self.cfg)
                    if cand.window.title:
                        sess.window_title = cand.window.title
                        sess.project_name = cand.name
                        sess.save()
            else:
                self.overlay.set_session_status(False, "Ready", 0)

            self._stop_event.wait(0.8)

    def _refresh_visual_state(self) -> None:
        if self._low_ram_paused:
            self.overlay.set_state("low_ram")
            color = "#ff6b00"
        elif self._session is not None:
            self.overlay.set_state("armed")
            color = "#2ecc71"
        else:
            self.overlay.set_state("off")
            color = "#6e7681"

        if self._tray is not None:
            tray_state = (
                color,
                self._session is not None,
                self._mic_muted,
                self.cfg.audio.start_word_enabled,
                self.cfg.audio.ignore_during_discord_call,
            )
            with self._tray_lock:
                if tray_state != self._last_tray_state:
                    self._last_tray_state = tray_state
                    try:
                        self._tray.icon = _make_tray_icon_image(color)
                        self._tray.update_menu()
                    except Exception:
                        pass

    def toggle_session(self) -> None:
        if self._session is None:
            self.start_session()
        else:
            self.stop_and_review()

    def start_session(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            if self._low_ram_paused:
                self.overlay.show_toast("Cannot start: free RAM is too low", 4.0)
                return

            now_dt = datetime.now()
            session_id = now_dt.strftime("%Y-%m-%d_%H-%M-%S")
            session_dir = self._sessions_root() / session_id
            session_dir.mkdir(parents=True, exist_ok=True)
            video_path = session_dir / "session.mkv"
            mic_wav_path = session_dir / "mic.wav"

            proj = route_project(self.cfg)
            video_mode = "no-video"
            if not self._no_video:
                try:
                    video_mode = self.recorder.start(video_path)
                except Exception as exc:
                    log.error("Session recorder failed to start: %s", exc)
                    self.overlay.show_toast(f"Video capture error: {exc}", 5.0)
                    return

            mic_writer = ContinuousMicWriter(mic_wav_path, sample_rate=self.cfg.audio.sample_rate)
            mic_writer.open()
            self._mic_writer = mic_writer
            self._session_started_epoch = self.recorder.started_at or time.time()

            sess = PlaytestSession(
                session_id=session_id,
                session_dir=session_dir,
                video_path=video_path,
                mic_wav_path=mic_wav_path,
                project_name=proj.name,
                project_root=proj.root_path,
                inbox_dir=self._exports_root(),
                matched_by=proj.matched_by,
                window_title=proj.window.title,
                started_at=now_dt.isoformat(timespec="seconds"),
                video_mode=video_mode,
                export_name=generate_session_slug(self._exports_root()),
            )
            sess.save()
            self._session = sess

        self.listener.set_armed(True)
        self.overlay.set_session_status(True, "00:00", 0)
        self._refresh_visual_state()
        trigger_hint = "say 'note here' or click Mark" if self.cfg.audio.start_word_enabled else "speak or click Mark"
        self.overlay.show_toast(f"Recording session ({video_mode}) • {trigger_hint}", 3.2, show_circle_btn=False)
        log.info("Playtest session started: %s (project=%s, mode=%s)", session_id, proj.name, video_mode)

    def stop_and_review(self, open_review: bool = True) -> None:
        with self._lock:
            sess = self._session
            if sess is None:
                return
            self._session = None
            mic_writer = self._mic_writer
            self._mic_writer = None

        self.listener.set_armed(False)
        self.overlay.set_live_caption("", style="clear")
        if mic_writer is not None:
            mic_writer.close()

        dur = self.recorder.stop() if not self._no_video else max(0.0, time.time() - self._session_started_epoch)
        sess.duration_sec = max(dur, 0.5)
        sess.clamp_markers_to_duration()
        sess.save()
        self._last_session = sess

        self.overlay.set_session_status(False, "Ready", 0)
        self._refresh_visual_state()

        if open_review:
            # Fast (~1s GPU) full-session speech alignment so commentary matches exact footage with zero clipped words
            if sess.mic_wav_path.exists() and sess.mic_wav_path.stat().st_size > 4000:
                self.overlay.set_live_caption("… Aligning speech to footage timeline...", style="transcribing")
                try:
                    n_spans = sync_session_speech_spans(self.cfg, self.transcriber, sess)
                    log.info("Aligned %d speech spans onto timeline for %s.", n_spans, sess.session_id)
                except Exception as exc:
                    log.warning("Full-session speech alignment failed (%s); using live pins.", exc)
                finally:
                    self.overlay.set_live_caption("", style="clear")

            log.info(
                "Playtest session stopped: %s (%.1fs, %d pins)",
                sess.session_id,
                sess.duration_sec,
                len(sess.markers),
            )
            self._open_review_window(sess)
        else:
            log.info(
                "Playtest session stopped: %s (%.1fs, %d pins)",
                sess.session_id,
                sess.duration_sec,
                len(sess.markers),
            )

    def _open_review_window(self, sess: PlaytestSession) -> None:
        if not any(m.source == "voice" for m in sess.markers) and sess.mic_wav_path.exists():
            self.overlay.set_live_caption("… Aligning speech to footage timeline...", style="transcribing")
            try:
                sync_session_speech_spans(self.cfg, self.transcriber, sess)
            except Exception as exc:
                log.warning("Speech alignment failed: %s", exc)
            finally:
                self.overlay.set_live_caption("", style="clear")

        def on_exported(dirs: list[Path], _dig: Optional[Path]) -> None:
            name = dirs[0].name if dirs else sess.export_name
            self.overlay.flash_filed(f"Exported '{name}' (name copied!)", show_circle_btn=False)

        self.overlay.open_timeline_review_window(
            self.cfg,
            sess,
            on_exported=on_exported,
            transcriber=self.transcriber,
        )

    def open_last_session_review(self) -> None:
        sess = self._last_session
        if sess is None:
            # Find most recent unexported session on disk
            sroot = self._sessions_root()
            candidates = sorted(
                [p for p in sroot.iterdir() if p.is_dir() and (p / "session.json").exists()],
                reverse=True,
            )
            for cand in candidates:
                try:
                    loaded = PlaytestSession.load(cand)
                    if loaded.video_path.exists():
                        sess = loaded
                        break
                except Exception:
                    continue
        if sess is None or not sess.video_path.exists():
            self.overlay.show_toast("No unexported recorded session found", 3.0)
            return
        self._open_review_window(sess)

    def _on_raw_mic_chunk(self, chunk) -> None:
        mw = self._mic_writer
        if mw is not None:
            mw.write_chunk(chunk)

    def _session_time_for(self, epoch_t: float) -> float:
        return max(0.0, epoch_t - self._session_started_epoch)

    def _maybe_update_project(self, sess: PlaytestSession, proj: RoutedProject) -> None:
        if proj.name != "unmatched" and sess.project_name == "unmatched":
            sess.project_name = proj.name
            sess.project_root = proj.root_path
            sess.inbox_dir = proj.inbox_dir
            sess.matched_by = proj.matched_by
            sess.window_title = proj.window.title

    def drop_manual_pin(self) -> None:
        sess = self._session
        if sess is None:
            self.overlay.show_toast("Start Playtest first to drop pins", 2.5)
            return
        now = time.time()
        t_sec = self._session_time_for(now)
        proj = route_project(self.cfg)
        st = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
        with self._lock:
            self._maybe_update_project(sess, proj)
            marker = SessionMarker.create(
                time_sec=t_sec,
                pre_roll_sec=self.cfg.general.pre_roll_sec,
                post_roll_sec=self.cfg.general.post_roll_sec,
                source="button",
                text="",
                keep=True,
                state=st,
            )
            sess.add_marker(marker)
        self.overlay.flash_filed(f"Pinned {_fmt_timer(t_sec)}", show_circle_btn=False)
        log.info("Dropped manual pin at %.1fs", t_sec)

    def _on_studio_event(self, ev: dict) -> None:
        sess = self._session
        if sess is None:
            return
        kind = str(ev.get("kind") or "")
        if kind not in ("player_died", "stop_changed"):
            return
        t_sec = self._session_time_for(time.time())
        detail = str(ev.get("detail") or kind)
        with self._lock:
            # Avoid duplicate auto ticks within 2 seconds of the same kind
            if any(m.source == "auto_event" and m.event_label == kind and abs(m.time_sec - t_sec) < 2.0 for m in sess.markers):
                return
            proj = route_project(self.cfg)
            st = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
            marker = SessionMarker.create(
                time_sec=t_sec,
                pre_roll_sec=15.0,
                post_roll_sec=4.0,
                source="auto_event",
                text=detail,
                tone="problem" if kind == "player_died" else "note",
                keep=False,  # Subtle reference tick; user decides on the timeline whether to export
                state=st,
                event_label=kind,
            )
            sess.add_marker(marker)

    def _on_speech_start(self, started_at: float) -> None:
        if self._session is None:
            return
        proj = route_project(self.cfg)
        st = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
        with self._lock:
            self._pending_project = proj
            self._pending_state = st
        self.overlay.set_state("recording")
        self.overlay.set_live_caption("🎙 Listening...", style="listening")

    def _on_utterance_ready(self, utt: Utterance) -> None:
        sess = self._session
        if sess is None:
            self.overlay.set_live_caption("", style="clear")
            self._refresh_visual_state()
            return
        with self._lock:
            proj = self._pending_project or route_project(self.cfg)
            st = (
                dict(self._pending_state)
                if self._pending_state
                else collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
            )
            self._pending_project = None
            self._pending_state = {}
        self.overlay.set_live_caption("… Transcribing...", style="transcribing")
        self._work_q.put(("voice_pin", sess, utt, proj, st))

    def _job_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._work_q.get(timeout=0.3)
            except queue.Empty:
                continue

            try:
                if job[0] == "voice_pin":
                    self._handle_voice_pin(job[1], job[2], job[3], job[4])
            except Exception as exc:
                log.exception("Failed processing voice pin: %s", exc)
            finally:
                self._refresh_visual_state()

    def _handle_voice_pin(
        self,
        sess: PlaytestSession,
        utt: Utterance,
        proj: RoutedProject,
        state: dict,
    ) -> None:
        tr = self.transcriber.transcribe(
            utt.audio_f32,
            sample_rate=utt.sample_rate,
            start_word_enabled=self.cfg.audio.start_word_enabled,
            start_words=self.cfg.audio.start_words,
        )
        if not tr.is_valid:
            log.debug("Ignored non-trigger speech (%s): %r", tr.discard_reason, tr.text)
            if tr.discard_reason == "missing_start_word" and tr.text:
                snip = (tr.text[:38] + "...") if len(tr.text) > 41 else tr.text
                self.overlay.set_live_caption(f"× No start word: \"{snip}\"", style="ignored", duration_sec=2.5)
            else:
                self.overlay.set_live_caption("", style="clear")
            return

        t_sec = self._session_time_for(utt.started_at)
        t_end = max(t_sec, self._session_time_for(utt.ended_at))
        speech_dur = max(1.5, t_end - t_sec)
        words_json = [
            {"word": w.word, "start": round(w.start, 3), "end": round(w.end, 3), "probability": round(w.probability, 3)}
            for w in tr.words
        ]
        with self._lock:
            self._maybe_update_project(sess, proj)
            marker = SessionMarker.create(
                time_sec=t_sec,
                pre_roll_sec=min(self.cfg.general.pre_roll_sec, 10.0),
                post_roll_sec=min(self.cfg.general.post_roll_sec, 3.0),
                speech_start_sec=t_sec,
                speech_end_sec=t_end,
                source="voice",
                text=tr.text,
                keep=True,
                words=words_json,
                state=state,
            )
            sess.add_marker(marker)

        snippet = (tr.text[:48] + "...") if len(tr.text) > 51 else tr.text
        caption = f"✓ \"{snippet}\"" if snippet else f"✓ Pinned {_fmt_timer(t_sec)}"
        self.overlay.set_live_caption(caption, style="heard", duration_sec=4.5)
        log.info("Dropped voice pin at %.1fs-%.1fs: %r", t_sec, t_end, tr.text)

    def _on_low_ram(self, snap: MemorySnapshot) -> None:
        self._low_ram_paused = True
        if self._session is not None:
            self.stop_and_review(open_review=False)
        self._refresh_visual_state()
        self.overlay.show_toast(
            f"LOW RAM ({snap.avail_phys_gb:.1f} GB free) — session saved & stopped",
            6.0,
        )

    def _on_ram_recovered(self, snap: MemorySnapshot) -> None:
        self._low_ram_paused = False
        self._refresh_visual_state()
        self.overlay.show_toast(f"RAM recovered ({snap.avail_phys_gb:.1f} GB free)", 3.0)

    def toggle_mic_mute(self) -> None:
        self._mic_muted = not self._mic_muted
        self.listener.set_muted(self._mic_muted)
        self.overlay.set_mic_muted(self._mic_muted)
        if self._mic_muted:
            self.overlay.set_live_caption("", style="clear")
            self.overlay.show_toast("Mic MUTED (video still records)", 2.2)
        else:
            self.overlay.show_toast("Mic LIVE", 2.0)
        self._refresh_visual_state()

    def _toggle_start_word(self) -> None:
        self.cfg.audio.start_word_enabled = not self.cfg.audio.start_word_enabled
        mode = "ON (say 'note here' / 'note ...')" if self.cfg.audio.start_word_enabled else "OFF (any speech pins)"
        self.overlay.show_toast(f"Start-word trigger: {mode}", 3.0)
        if self._tray:
            self._tray.update_menu()

    def _toggle_discord_mute(self) -> None:
        self.cfg.audio.ignore_during_discord_call = not self.cfg.audio.ignore_during_discord_call
        mode = "ON" if self.cfg.audio.ignore_during_discord_call else "OFF"
        self.overlay.show_toast(f"Ignore during Discord call: {mode}", 3.0)
        if self._tray:
            self._tray.update_menu()

    def _open_current_inbox(self) -> None:
        target = self._exports_root()
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))  # type: ignore[attr-defined]

    def _open_config(self) -> None:
        if self.cfg.config_path.exists():
            os.startfile(str(self.cfg.config_path))  # type: ignore[attr-defined]

    def _run_tray(self) -> None:
        def _async(fn):
            return lambda _icon, _item: threading.Thread(target=fn, daemon=True).start()

        menu = pystray.Menu(
            pystray.MenuItem(
                lambda _i: "Stop Playtest & Open Timeline Review" if self._session else "Start Playtest Recording",
                _async(self.toggle_session),
                checked=lambda _item: self._session is not None,
                default=True,
            ),
            pystray.MenuItem("Drop Pin Now (Mark)", _async(self.drop_manual_pin)),
            pystray.MenuItem("Reopen Last Session Review", _async(self.open_last_session_review)),
            pystray.MenuItem("Bring Overlay Pill to Top", _async(self.overlay.bring_to_top)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Mute Microphone",
                _async(self.toggle_mic_mute),
                checked=lambda _item: self._mic_muted,
            ),
            pystray.MenuItem(
                "Require Start Word ('note here' / 'note ...')",
                _async(self._toggle_start_word),
                checked=lambda _item: self.cfg.audio.start_word_enabled,
            ),
            pystray.MenuItem(
                "Mute During Discord Calls",
                _async(self._toggle_discord_mute),
                checked=lambda _item: self.cfg.audio.ignore_during_discord_call,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Exports Folder", _async(self._open_current_inbox)),
            pystray.MenuItem("Edit config.toml", _async(self._open_config)),
            pystray.MenuItem("Quit", _async(self.shutdown)),
        )

        self._tray = pystray.Icon(
            "feedback_recorder",
            _make_tray_icon_image("#2ecc71" if self._session else "#6e7681"),
            "Playtest Feedback Recorder",
            menu,
        )
        try:
            self._tray.run()
        except KeyboardInterrupt:
            self.shutdown()

    def shutdown(self) -> None:
        if self._stop_event.is_set():
            return
        log.info("Shutting down Playtest Feedback Recorder...")
        self._stop_event.set()
        if self._session is not None:
            self.stop_and_review(open_review=False)
        self.listener.stop()
        if self._hotkeys is not None:
            try:
                self._hotkeys.stop()
            except Exception:
                pass
        self.ram_guard.stop()
        self.telemetry.stop()
        self.overlay.stop()
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        if self._mutex_handle is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
        log.info("Shutdown complete.")


def run_app(config_path: Optional[str] = None, start_armed: bool = True, no_obs: bool = False) -> None:
    cfg = load_config(config_path)
    app = FeedbackApp(cfg, start_armed=start_armed, no_obs=no_obs)
    app.start()
