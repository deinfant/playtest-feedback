"""Main application coordinator: clickable corner HUD pill, tray, OBS, VAD/Whisper, Studio pause/resume, RAM guard."""

from __future__ import annotations

import logging
import os
import queue
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageGrab
from pynput import keyboard
import pystray

from .config import AppConfig, load_config
from .digest import generate_digest
from .ffmpeg_buffer import FfmpegRingBuffer
from .item_filer import FiledItem, append_annotation_to_note, file_feedback_item
from .obs_controller import ObsController, ReplaySaveResult
from .overlay_ui import NoteModalResult, StatusOverlay
from .ram_guard import MemorySnapshot, RamGuard
from .roblox_state import RobloxTelemetryServer, collect_project_state
from .voice_trigger import LocalTranscriber, Utterance, VoiceTriggerListener, write_wav
from .window_router import RoutedProject, route_project

log = logging.getLogger(__name__)


def _make_tray_icon_image(color: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=(24, 27, 32, 255), outline=(220, 225, 235, 255), width=3)
    draw.ellipse((16, 16, 48, 48), fill=color)
    return img


class FeedbackApp:
    def __init__(self, cfg: AppConfig, start_armed: bool = True, no_obs: bool = False) -> None:
        self.cfg = cfg
        self._start_armed = start_armed
        self._no_obs = no_obs
        self._is_ffmpeg_backend = cfg.recorder.backend.lower() != "obs"

        self.obs: FfmpegRingBuffer | ObsController = (
            FfmpegRingBuffer(cfg.recorder) if self._is_ffmpeg_backend else ObsController(cfg.obs)
        )
        self.overlay = StatusOverlay(
            cfg.ui,
            on_toggle_armed=self.toggle_armed,
            on_note_click=self.open_note_and_circle_box,
            on_mark_click=self.trigger_silent_mark,
            on_circle_last_click=self.open_annotate_last,
        )
        self.transcriber = LocalTranscriber(cfg.whisper)
        self.telemetry = RobloxTelemetryServer(cfg.roblox)
        self.ram_guard = RamGuard(cfg.ram_guard, self._on_low_ram, self._on_ram_recovered)
        self.listener = VoiceTriggerListener(cfg.audio, self._on_speech_start, self._on_utterance_ready)

        self._work_q: queue.Queue[tuple] = queue.Queue()
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="feedback-bg")
        self._worker_thread: Optional[threading.Thread] = None
        self._studio_poll_thread: Optional[threading.Thread] = None
        self._hotkeys: Optional[keyboard.GlobalHotKeys] = None
        self._tray: Optional[pystray.Icon] = None
        self._stop_event = threading.Event()

        self._armed = False
        self._modal_open = False
        self._low_ram_paused = False
        self._pending_project: Optional[RoutedProject] = None
        self._pending_state: dict = {}
        self._last_filed: Optional[FiledItem] = None
        self._session_items_by_inbox: dict[Path, list[Path]] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        log.info("Starting Playtest Feedback Recorder...")
        self.overlay.start()
        self.overlay.set_state("off")

        self.telemetry.start()
        self.ram_guard.start()

        self._worker_thread = threading.Thread(target=self._job_worker, name="item-worker", daemon=True)
        self._worker_thread.start()

        self._studio_poll_thread = threading.Thread(target=self._studio_status_loop, name="studio-link", daemon=True)
        self._studio_poll_thread.start()

        # Pre-warm faster-whisper in background so the first spoken item files instantaneously
        threading.Thread(target=self._prewarm_whisper, name="whisper-warmup", daemon=True).start()

        self.listener.start()
        self._start_hotkeys()

        if self._start_armed:
            self.set_armed(True)

        self._run_tray()

    def _studio_status_loop(self) -> None:
        last_val: Optional[bool] = None
        while not self._stop_event.is_set():
            connected = self.telemetry.is_studio_connected
            if connected != last_val:
                last_val = connected
                self.overlay.set_studio_connected(connected)
            self._stop_event.wait(1.0)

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
            mapping[self.cfg.hotkeys.toggle_armed] = self.toggle_armed
        if self.cfg.hotkeys.note_box:
            mapping[self.cfg.hotkeys.note_box] = self.open_note_and_circle_box
        if self.cfg.hotkeys.silent_mark:
            mapping[self.cfg.hotkeys.silent_mark] = self.trigger_silent_mark
        if self.cfg.hotkeys.annotate_last:
            mapping[self.cfg.hotkeys.annotate_last] = self.open_annotate_last
        if not mapping:
            return
        try:
            self._hotkeys = keyboard.GlobalHotKeys(mapping)
            self._hotkeys.start()
            log.info("Registered global hotkeys: %s", list(mapping.keys()))
        except Exception as exc:
            log.warning("Could not register global hotkeys: %s", exc)

    def _refresh_visual_state(self) -> None:
        if self._low_ram_paused:
            self.overlay.set_state("low_ram")
            color = "#ff6b00"
        elif self._armed:
            self.overlay.set_state("armed")
            color = "#2ecc71"
        else:
            self.overlay.set_state("off")
            color = "#6e7681"

        if self._tray is not None:
            try:
                self._tray.icon = _make_tray_icon_image(color)
                self._tray.update_menu()
            except Exception:
                pass

    def toggle_armed(self) -> None:
        self.set_armed(not self._armed)

    def set_armed(self, armed: bool) -> None:
        with self._lock:
            if armed == self._armed:
                return
            self._armed = armed

        if armed:
            if not self._no_obs:
                try:
                    self.obs.ensure_ready()
                except Exception as exc:
                    log.error("OBS not ready: %s", exc)
                    self.overlay.show_toast(f"OBS warning: {exc}", 5.0)
            self.listener.set_armed(not self._modal_open)
            self._refresh_visual_state()
            self.overlay.show_toast("Playtest mode ON — speak or click Note / Circle", 2.8)
            log.info("Playtest mode ARMED.")
        else:
            self.listener.set_armed(False)
            self._refresh_visual_state()
            self._flush_session_digests()
            self.overlay.show_toast("Playtest mode OFF — digest updated", 3.0)
            log.info("Playtest mode DISARMED.")

    def _flush_session_digests(self) -> None:
        with self._lock:
            snapshot = dict(self._session_items_by_inbox)
            self._session_items_by_inbox.clear()
        for inbox_dir, dirs in snapshot.items():
            if not dirs:
                continue
            try:
                out = generate_digest(inbox_dir, only_unread=False)
                if out:
                    log.info("Generated session digest: %s (%d new items)", out, len(dirs))
            except Exception as exc:
                log.error("Failed generating digest for %s: %s", inbox_dir, exc)

    def _on_low_ram(self, snap: MemorySnapshot) -> None:
        self._low_ram_paused = True
        self.listener.set_armed(False)
        if not self._no_obs:
            self.obs.pause_replay_buffer_for_ram()
        self._refresh_visual_state()
        self.overlay.show_toast(f"LOW RAM ({snap.avail_phys_gb:.1f} GB free) — buffer paused", 6.0)

    def _on_ram_recovered(self, snap: MemorySnapshot) -> None:
        self._low_ram_paused = False
        if self._armed:
            if not self._no_obs:
                self.obs.resume_replay_buffer_after_ram()
            self.listener.set_armed(not self._modal_open)
        self._refresh_visual_state()
        self.overlay.show_toast(f"RAM recovered ({snap.avail_phys_gb:.1f} GB free) — buffer resumed", 3.5)

    def _on_speech_start(self, started_at: float) -> None:
        proj = route_project(self.cfg)
        st = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
        with self._lock:
            self._pending_project = proj
            self._pending_state = st
        self.overlay.set_state("recording")

    def _on_utterance_ready(self, utt: Utterance) -> None:
        with self._lock:
            proj = self._pending_project or route_project(self.cfg)
            st = (
                dict(self._pending_state)
                if self._pending_state
                else collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
            )
            self._pending_project = None
            self._pending_state = {}
        self.overlay.set_state("processing")
        self._work_q.put(("voice", utt, proj, st))

    def trigger_silent_mark(self) -> None:
        if self._low_ram_paused:
            self.overlay.show_toast("Cannot mark: RAM guard active", 3.0)
            return
        proj = route_project(self.cfg)
        st = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
        self.overlay.set_state("processing")
        self._work_q.put(("silent", time.time(), proj, st))

    def _pause_for_modal(self) -> bool:
        self._modal_open = True
        self.listener.set_armed(False)
        paused_studio = False
        if self.cfg.roblox.auto_pause_on_note and self.telemetry.is_studio_connected:
            paused_studio = self.telemetry.request_pause(wait_ack_sec=0.8)
            log.info("Requested Studio pause for modal (acked=%s).", paused_studio)
        return paused_studio

    def _resume_after_modal(self, did_pause_studio: bool) -> bool:
        self._modal_open = False
        if self._armed and not self._low_ram_paused:
            self.listener.set_armed(True)
        resumed = True
        if did_pause_studio:
            resumed = self.telemetry.request_resume(wait_ack_sec=0.9)
            log.info("Requested Studio resume after modal (acked=%s).", resumed)
        return resumed

    def open_note_and_circle_box(self) -> None:
        """Click 'Note / Circle': pause Studio, grab live screenshot + 30s replay, let user draw & type."""
        if self._modal_open:
            return

        # 1. Capture active window, project, state, and screen BEFORE our modal appears
        proj = route_project(self.cfg)
        state = collect_project_state(proj, self.telemetry, stale_sec=self.cfg.roblox.telemetry_stale_sec)
        capture_time = time.time()

        tmp_dir = Path(tempfile.mkdtemp(prefix="fb_note_"))
        shot_path = tmp_dir / "capture.jpg"
        ann_path = tmp_dir / "annotated.png"
        try:
            ImageGrab.grab().convert("RGB").save(shot_path, quality=90)
        except Exception as exc:
            log.warning("Live screenshot capture failed: %s", exc)

        # 2. Pause Studio & mic while user types/circles
        did_pause = self._pause_for_modal()

        # 3. Trigger OBS replay save in background right away so the 30s pre-roll is preserved
        replay_future: Optional[Future[Optional[ReplaySaveResult]]] = None
        if not self._no_obs and not self._low_ram_paused:
            def _save_obs() -> Optional[ReplaySaveResult]:
                try:
                    self.obs.ensure_ready()
                    return self.obs.save_replay()
                except Exception as exc:
                    log.warning("OBS replay save skipped for note modal: %s", exc)
                    return None

            replay_future = self._pool.submit(_save_obs)

        def on_modal_done(res: NoteModalResult) -> None:
            resumed_ok = self._resume_after_modal(did_pause)
            try:
                if not res.saved or (not res.text.strip() and res.annotated_path is None):
                    if did_pause and not resumed_ok:
                        self.overlay.show_toast("Cancelled • click Studio Resume if still paused", 3.5)
                    return

                self.overlay.set_state("processing")
                replay_res: Optional[ReplaySaveResult] = None
                if replay_future is not None:
                    try:
                        replay_res = replay_future.result(timeout=6.0)
                    except Exception:
                        replay_res = None

                filed = file_feedback_item(
                    cfg=self.cfg,
                    project=proj,
                    raw_replay_path=replay_res.path if replay_res else None,
                    replay_saved_at=replay_res.saved_at if replay_res else capture_time,
                    speech_started_at=capture_time,
                    transcript=None,
                    state=state,
                    is_silent=(not bool(res.text.strip())),
                    typed_text=res.text,
                    tone_override=res.tone_override,
                    extra_capture_frame=shot_path if shot_path.exists() else None,
                    annotated_source_path=res.annotated_path,
                    cleanup_raw_replay=self._is_ffmpeg_backend,
                )
                self._record_filed(filed, proj.inbox_dir, show_circle_btn=False, resume_hint=(did_pause and not resumed_ok))
            finally:
                self._refresh_visual_state()
                for p in (shot_path, ann_path):
                    p.unlink(missing_ok=True)
                try:
                    tmp_dir.rmdir()
                except OSError:
                    pass

        self.overlay.open_note_modal(
            image_path=shot_path,
            out_annotated_path=ann_path,
            initial_text="",
            studio_paused=did_pause,
            title=f"Feedback — {proj.name}",
            on_done=on_modal_done,
        )

    def open_annotate_last(self) -> None:
        """Click 'Circle / Edit' on the toast or tray: pause Studio & edit/circle the last filed item."""
        if self._modal_open:
            return
        item = self._last_filed
        if item is None:
            self.overlay.show_toast("No feedback item filed yet — click Note / Circle", 2.8)
            return

        target_img: Optional[Path] = None
        if item.frames:
            target_img = item.frames[-1].path
        else:
            candidates = sorted((item.item_dir / "frames").glob("*.jpg"))
            if candidates:
                target_img = candidates[-1]
        if target_img is None or not target_img.exists():
            self.overlay.show_toast("No frame available on last item", 2.5)
            return

        did_pause = self._pause_for_modal()
        out_path = item.item_dir / "frames" / "annotated.png"

        def on_modal_done(res: NoteModalResult) -> None:
            resumed_ok = self._resume_after_modal(did_pause)
            if res.saved:
                append_annotation_to_note(
                    item.item_dir,
                    annotated_filename="annotated.png",
                    updated_text=res.text if res.text != item.transcript_text else None,
                    tone_override=res.tone_override if res.tone_override != "auto" else None,
                )
                if res.text:
                    item.transcript_text = res.text
                msg = "Updated item & circle"
                if did_pause and not resumed_ok:
                    msg += " • click Studio Resume if paused"
                self.overlay.show_toast(msg, 3.0)
            elif did_pause and not resumed_ok:
                self.overlay.show_toast("Click Studio Resume if still paused", 3.0)

        self.overlay.open_note_modal(
            image_path=target_img,
            out_annotated_path=out_path,
            initial_text=item.transcript_text,
            studio_paused=did_pause,
            title=f"Circle / Edit — {item.item_id}",
            on_done=on_modal_done,
        )

    def _job_worker(self) -> None:
        while not self._stop_event.is_set():
            try:
                job = self._work_q.get(timeout=0.3)
            except queue.Empty:
                continue

            try:
                kind = job[0]
                if kind == "voice":
                    self._handle_voice_job(job[1], job[2], job[3])
                elif kind == "silent":
                    self._handle_silent_job(job[1], job[2], job[3])
            except Exception as exc:
                log.exception("Failed processing feedback job: %s", exc)
                self.overlay.show_toast(f"Feedback error: {exc}", 5.0)
            finally:
                self._refresh_visual_state()

    def _handle_voice_job(self, utt: Utterance, project: RoutedProject, state: dict) -> None:
        elapsed_after_speech = time.time() - utt.ended_at
        wait_more = self.cfg.general.post_roll_sec - elapsed_after_speech
        if wait_more > 0.05:
            time.sleep(min(wait_more, 5.0))

        raw_replay_path: Optional[Path] = None
        replay_saved_at = time.time()
        if not self._no_obs:
            try:
                res = self.obs.save_replay()
                raw_replay_path = res.path
                replay_saved_at = res.saved_at
            except Exception as exc:
                log.error("OBS save_replay failed: %s", exc)

        transcript = self.transcriber.transcribe(
            utt.audio_f32,
            sample_rate=utt.sample_rate,
            start_word_enabled=self.cfg.audio.start_word_enabled,
            start_words=self.cfg.audio.start_words,
        )

        if not transcript.is_valid:
            log.info("Discarded trigger (%s): %r", transcript.discard_reason, transcript.text)
            if raw_replay_path and (self._is_ffmpeg_backend or self.cfg.general.delete_raw_replay_after_cut):
                raw_replay_path.unlink(missing_ok=True)
            return

        # Write temp mic WAV so FFmpeg-mode clips get synced voice audio
        tmp_mic_wav: Optional[Path] = None
        if self._is_ffmpeg_backend and raw_replay_path is not None:
            try:
                tmp_mic_wav = raw_replay_path.with_suffix(".mic.wav")
                write_wav(tmp_mic_wav, utt.audio_f32, sample_rate=utt.sample_rate)
            except Exception as exc:
                log.debug("Could not write temp mic WAV: %s", exc)
                tmp_mic_wav = None

        try:
            filed = file_feedback_item(
                cfg=self.cfg,
                project=project,
                raw_replay_path=raw_replay_path,
                replay_saved_at=replay_saved_at,
                speech_started_at=utt.started_at,
                transcript=transcript,
                state=state,
                is_silent=False,
                mic_wav=tmp_mic_wav,
                cleanup_raw_replay=self._is_ffmpeg_backend,
            )
        finally:
            if tmp_mic_wav is not None:
                tmp_mic_wav.unlink(missing_ok=True)
        self._record_filed(filed, project.inbox_dir, show_circle_btn=True)

    def _handle_silent_job(self, mark_time: float, project: RoutedProject, state: dict) -> None:
        raw_replay_path: Optional[Path] = None
        replay_saved_at = mark_time
        if not self._no_obs:
            try:
                self.obs.ensure_ready()
                res = self.obs.save_replay()
                raw_replay_path = res.path
                replay_saved_at = res.saved_at
            except Exception as exc:
                log.error("OBS save_replay (silent mark) failed: %s", exc)
                self.overlay.show_toast(f"OBS error: {exc}", 4.5)
                return

        filed = file_feedback_item(
            cfg=self.cfg,
            project=project,
            raw_replay_path=raw_replay_path,
            replay_saved_at=replay_saved_at,
            speech_started_at=mark_time,
            transcript=None,
            state=state,
            is_silent=True,
            cleanup_raw_replay=self._is_ffmpeg_backend,
        )
        self._record_filed(filed, project.inbox_dir, show_circle_btn=True)

    def _record_filed(
        self,
        filed: FiledItem,
        inbox_dir: Path,
        show_circle_btn: bool = True,
        resume_hint: bool = False,
    ) -> None:
        with self._lock:
            self._last_filed = filed
            self._session_items_by_inbox.setdefault(inbox_dir, []).append(filed.item_dir)
        snippet = (filed.transcript_text[:40] + "...") if len(filed.transcript_text) > 43 else filed.transcript_text
        label = f"[{filed.tone}] {snippet}" if snippet else "[silent mark]"
        msg = f"Filed {filed.project_name} {label}"
        if resume_hint:
            msg += " • click Studio Resume if paused"
        self.overlay.flash_filed(msg, show_circle_btn=show_circle_btn)

    def _toggle_start_word(self) -> None:
        self.cfg.audio.start_word_enabled = not self.cfg.audio.start_word_enabled
        mode = "ON (say 'note ...')" if self.cfg.audio.start_word_enabled else "OFF (any speech)"
        self.overlay.show_toast(f"Start-word mode: {mode}", 3.0)
        if self._tray:
            self._tray.update_menu()

    def _toggle_discord_mute(self) -> None:
        self.cfg.audio.ignore_during_discord_call = not self.cfg.audio.ignore_during_discord_call
        mode = "ON" if self.cfg.audio.ignore_during_discord_call else "OFF"
        self.overlay.show_toast(f"Ignore during Discord call: {mode}", 3.0)
        if self._tray:
            self._tray.update_menu()

    def _toggle_auto_pause(self) -> None:
        self.cfg.roblox.auto_pause_on_note = not self.cfg.roblox.auto_pause_on_note
        mode = "ON" if self.cfg.roblox.auto_pause_on_note else "OFF"
        self.overlay.show_toast(f"Auto-pause Studio on Note/Circle: {mode}", 3.0)
        if self._tray:
            self._tray.update_menu()

    def _open_current_inbox(self) -> None:
        target = self._last_filed.item_dir.parent if self._last_filed else route_project(self.cfg).inbox_dir
        target.mkdir(parents=True, exist_ok=True)
        os.startfile(str(target))  # type: ignore[attr-defined]

    def _open_config(self) -> None:
        if self.cfg.config_path.exists():
            os.startfile(str(self.cfg.config_path))  # type: ignore[attr-defined]

    def _run_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem(
                lambda _i: "Playtest Mode: ON (Click to Disarm)" if self._armed else "Playtest Mode: OFF (Click to Arm)",
                lambda _icon, _item: self.toggle_armed(),
                checked=lambda _item: self._armed,
                default=True,
            ),
            pystray.MenuItem("Write Note & Circle (Pause Studio)", lambda _icon, _item: self.open_note_and_circle_box()),
            pystray.MenuItem("Silent Mark Now", lambda _icon, _item: self.trigger_silent_mark()),
            pystray.MenuItem("Circle / Edit Last Item", lambda _icon, _item: self.open_annotate_last()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Auto-Pause Studio When Writing/Circling",
                lambda _icon, _item: self._toggle_auto_pause(),
                checked=lambda _item: self.cfg.roblox.auto_pause_on_note,
            ),
            pystray.MenuItem(
                "Start-Word Mode ('note ...')",
                lambda _icon, _item: self._toggle_start_word(),
                checked=lambda _item: self.cfg.audio.start_word_enabled,
            ),
            pystray.MenuItem(
                "Mute During Discord Calls",
                lambda _icon, _item: self._toggle_discord_mute(),
                checked=lambda _item: self.cfg.audio.ignore_during_discord_call,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open Current Inbox", lambda _icon, _item: self._open_current_inbox()),
            pystray.MenuItem("Edit config.toml", lambda _icon, _item: self._open_config()),
            pystray.MenuItem("Quit", lambda _icon, _item: self.shutdown()),
        )

        self._tray = pystray.Icon(
            "feedback_recorder",
            _make_tray_icon_image("#2ecc71" if self._armed else "#6e7681"),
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
        if self._armed:
            self._armed = False
            self._flush_session_digests()
        self.listener.stop()
        if self._hotkeys is not None:
            try:
                self._hotkeys.stop()
            except Exception:
                pass
        self.ram_guard.stop()
        self.telemetry.stop()
        if not self._no_obs:
            self.obs.shutdown()
        self.overlay.stop()
        self._pool.shutdown(wait=False)
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
        log.info("Shutdown complete (only processes started by this tool were stopped).")


def run_app(config_path: Optional[str] = None, start_armed: bool = True, no_obs: bool = False) -> None:
    cfg = load_config(config_path)
    app = FeedbackApp(cfg, start_armed=start_armed, no_obs=no_obs)
    app.start()
