"""Built-in zero-OBS rolling video buffer using FFmpeg ddagrab (GPU Desktop Duplication) + NVENC/x264.

Writes rolling 4-second MPEG-TS chunks into a temp ring directory (~50 MB RAM total, no OBS needed).
Implements the same interface as ObsController so app.py can switch backends seamlessly.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from .config import RecorderConfig
from .media_processor import find_ffmpeg
from .obs_controller import ReplaySaveResult

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class FfmpegRingBuffer:
    """Rolling disk-backed replay buffer powered directly by FFmpeg."""

    def __init__(self, cfg: RecorderConfig) -> None:
        self.cfg = cfg
        self._proc: Optional[subprocess.Popen] = None
        self._ring_dir: Optional[Path] = None
        self._lock = threading.Lock()
        self._paused_by_ram_guard = False
        self._active_mode = ""

    @property
    def active_mode(self) -> str:
        return self._active_mode

    def is_replay_buffer_active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _build_candidates(self, ffmpeg: str, seg_pattern: str) -> list[tuple[str, list[str]]]:
        fps = max(10, int(self.cfg.fps))
        gop = fps * 2  # 2-second keyframe interval for crisp segment cuts
        seg_sec = max(2, int(self.cfg.segment_sec))
        wrap = max(4, int((self.cfg.buffer_sec // seg_sec) + 2))
        mon = max(0, int(self.cfg.monitor_index))
        cq = max(16, min(35, int(self.cfg.quality_cq)))

        common_out = [
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-f",
            "segment",
            "-segment_time",
            str(seg_sec),
            "-segment_wrap",
            str(wrap),
            "-segment_format",
            "mpegts",
            "-reset_timestamps",
            "1",
            seg_pattern,
        ]

        candidates: list[tuple[str, list[str]]] = []

        # 1. Zero-copy D3D11 Desktop Duplication -> NVIDIA NVENC (ultra-low CPU/RAM)
        if self.cfg.encoder in ("auto", "nvenc"):
            candidates.append(
                (
                    "ddagrab+h264_nvenc",
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"ddagrab=framerate={fps}:draw_mouse=1:output_idx={mon}",
                        "-c:v",
                        "h264_nvenc",
                        "-preset",
                        "p1",
                        "-tune",
                        "ll",
                        "-rc",
                        "vbr",
                        "-cq",
                        str(cq),
                        *common_out,
                    ],
                )
            )

        # 2. Desktop Duplication -> CPU x264 ultrafast (for non-NVIDIA teammates)
        if self.cfg.encoder in ("auto", "cpu", "x264"):
            candidates.append(
                (
                    "ddagrab+libx264",
                    [
                        ffmpeg,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"ddagrab=framerate={fps}:draw_mouse=1:output_idx={mon}",
                        "-vf",
                        "hwdownload,format=bgra,format=yuv420p",
                        "-c:v",
                        "libx264",
                        "-preset",
                        "ultrafast",
                        "-tune",
                        "zerolatency",
                        "-crf",
                        str(cq),
                        *common_out,
                    ],
                )
            )

        # 3. Universal GDI fallback (works even if DXGI duplication is unavailable)
        candidates.append(
            (
                "gdigrab+libx264",
                [
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "gdigrab",
                    "-framerate",
                    str(fps),
                    "-draw_mouse",
                    "1",
                    "-i",
                    "desktop",
                    "-vf",
                    "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-crf",
                    str(cq),
                    *common_out,
                ],
            )
        )
        return candidates

    def ensure_ready(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._start_locked()

    def _start_locked(self) -> None:
        ffmpeg, _ = find_ffmpeg()
        if self._ring_dir is None or not self._ring_dir.exists():
            self._ring_dir = Path(tempfile.mkdtemp(prefix=f"feedback_ring_{os.getpid()}_"))
        else:
            for old in self._ring_dir.glob("seg_*.ts"):
                old.unlink(missing_ok=True)

        seg_pattern = str(self._ring_dir / "seg_%03d.ts")
        last_err = ""

        for mode_name, cmd in self._build_candidates(ffmpeg, seg_pattern):
            log.info("Starting FFmpeg rolling buffer (%s)...", mode_name)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=CREATE_NO_WINDOW,
            )
            # Wait briefly to verify capture started cleanly (doesn't immediately exit with error)
            failed = False
            for _ in range(12):
                time.sleep(0.15)
                if proc.poll() is not None:
                    err_out = ""
                    if proc.stderr:
                        try:
                            err_out = proc.stderr.read().decode("utf-8", errors="replace").strip()
                        except Exception:
                            pass
                    last_err = f"{mode_name}: {err_out}"
                    log.warning("FFmpeg backend %s failed to start: %s", mode_name, err_out)
                    failed = True
                    break
                # Once any segment file appears with bytes, capture is confirmed healthy!
                if any(p.stat().st_size > 0 for p in self._ring_dir.glob("seg_*.ts") if p.exists()):
                    break

            if not failed and proc.poll() is None:
                self._proc = proc
                self._active_mode = mode_name
                self._paused_by_ram_guard = False
                log.info("FFmpeg rolling buffer running (%s) in %s", mode_name, self._ring_dir)
                return

        raise RuntimeError(f"Could not start FFmpeg screen capture buffer. Last error: {last_err}")

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=2.5)
            except Exception:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for pipe in (proc.stdin, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def pause_replay_buffer_for_ram(self) -> bool:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return False
            self._stop_proc_locked()
            self._paused_by_ram_guard = True
            log.warning("Paused FFmpeg rolling buffer due to low RAM.")
            return True

    def resume_replay_buffer_after_ram(self) -> bool:
        with self._lock:
            if not self._paused_by_ram_guard:
                return False
            try:
                self._start_locked()
                log.info("Resumed FFmpeg rolling buffer after RAM recovered.")
                return True
            except Exception as exc:
                log.error("Failed to resume FFmpeg rolling buffer: %s", exc)
                return False

    def save_replay(self) -> ReplaySaveResult:
        """Snapshot the rolling .ts ring segments into a single MP4 ready for trimming."""
        saved_at = time.time()
        ffmpeg, _ = find_ffmpeg()

        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._ring_dir is None:
                raise RuntimeError("FFmpeg rolling buffer is not running.")
            ring_dir = self._ring_dir

            # Gather non-empty segments within the rolling window, ordered oldest -> newest
            max_age = float(self.cfg.buffer_sec) + float(self.cfg.segment_sec) * 3.0
            segs: list[tuple[float, Path]] = []
            for p in ring_dir.glob("seg_*.ts"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                if st.st_size > 1024 and (saved_at - st.st_mtime) <= max_age:
                    segs.append((st.st_mtime, p))

            if not segs:
                raise RuntimeError("No buffered video segments available yet (wait a few seconds after arming).")

            segs.sort(key=lambda pair: pair[0])

            # Copy segments into an isolated snapshot dir so FFmpeg's live ring never races with concat
            snap_dir = ring_dir / f"snap_{int(saved_at * 1000)}"
            snap_dir.mkdir(parents=True, exist_ok=True)
            copied: list[Path] = []
            for idx, (_mtime, src) in enumerate(segs):
                dst = snap_dir / f"part_{idx:03d}.ts"
                try:
                    shutil.copy2(src, dst)
                    if dst.stat().st_size > 1024:
                        copied.append(dst)
                except OSError:
                    continue

        if not copied:
            shutil.rmtree(snap_dir, ignore_errors=True)
            raise RuntimeError("Failed to snapshot rolling video segments.")

        concat_txt = snap_dir / "list.txt"
        concat_lines = [f"file '{p.name}'" for p in copied]
        concat_txt.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        out_mp4 = ring_dir / f"replay_{int(saved_at * 1000)}.mp4"
        try:
            res = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(concat_txt),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(out_mp4),
                ],
                capture_output=True,
                text=True,
                creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size == 0:
                raise RuntimeError(f"FFmpeg concat failed: {res.stderr.strip()}")
        finally:
            shutil.rmtree(snap_dir, ignore_errors=True)

        log.info("Saved FFmpeg ring replay: %s (%.1f MB, %d segs)", out_mp4, out_mp4.stat().st_size / (1024 * 1024), len(copied))
        return ReplaySaveResult(path=out_mp4, saved_at=saved_at)

    def shutdown(self) -> None:
        with self._lock:
            self._stop_proc_locked()
            if self._ring_dir is not None and self._ring_dir.exists():
                shutil.rmtree(self._ring_dir, ignore_errors=True)
                self._ring_dir = None
        log.info("Stopped FFmpeg rolling buffer and cleaned temp ring.")
