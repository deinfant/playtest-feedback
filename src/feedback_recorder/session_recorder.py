"""Continuous crash-safe full-session video + mic recorder with 1-second keyframes for instant scrubbing."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import Optional

import numpy as np

from .config import RecorderConfig
from .media_processor import find_ffmpeg, probe_duration

log = logging.getLogger(__name__)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class ContinuousMicWriter:
    """Appends 16 kHz float32 mic frames straight to a WAV file with near-zero CPU."""

    def __init__(self, wav_path: Path, sample_rate: int = 16000) -> None:
        self.wav_path = wav_path
        self.sample_rate = sample_rate
        self._lock = threading.Lock()
        self._wf: Optional[wave.Wave_write] = None
        self._closed = False

    def open(self) -> None:
        self.wav_path.parent.mkdir(parents=True, exist_ok=True)
        wf = wave.open(str(self.wav_path), "wb")
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(self.sample_rate)
        self._wf = wf
        self._closed = False

    def write_chunk(self, chunk_f32: np.ndarray) -> None:
        if self._closed:
            return
        pcm16 = (np.clip(chunk_f32, -1.0, 1.0) * 32767.0).astype(np.int16)
        with self._lock:
            if self._wf is not None and not self._closed:
                try:
                    self._wf.writeframes(pcm16.tobytes())
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._wf is not None:
                try:
                    self._wf.close()
                except Exception:
                    pass
                self._wf = None


class SessionRecorder:
    """Records the entire playtest session to crash-safe MKV with 1-second keyframes.

    Uses zero-copy Windows Desktop Duplication (ddagrab) -> h264_nvenc (~40-50 MB RAM flat),
    falling back automatically to ddagrab+libx264 and gdigrab+libx264 on non-NVIDIA PCs.
    """

    def __init__(self, cfg: RecorderConfig) -> None:
        self.cfg = cfg
        self._proc: Optional[subprocess.Popen] = None
        self._video_path: Optional[Path] = None
        self._started_at: float = 0.0
        self._active_mode: str = ""
        self._lock = threading.Lock()

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def active_mode(self) -> str:
        return self._active_mode

    @property
    def started_at(self) -> float:
        return self._started_at

    def elapsed_sec(self) -> float:
        if self._started_at <= 0:
            return 0.0
        return max(0.0, time.time() - self._started_at)

    def _build_candidates(self, ffmpeg: str, out_mkv: Path) -> list[tuple[str, list[str]]]:
        fps = max(15, int(self.cfg.fps))
        # 1-second keyframe interval = ~15-40ms PyAV scrub seeks & sub-second -c copy clip exports!
        gop = fps
        mon = max(0, int(self.cfg.monitor_index))
        cq = max(16, min(35, int(self.cfg.quality_cq)))

        common_out = [
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-f",
            "matroska",
            str(out_mkv),
        ]

        candidates: list[tuple[str, list[str]]] = []

        if self.cfg.encoder in ("auto", "nvenc"):
            candidates.append(
                (
                    "ddagrab+h264_nvenc",
                    [
                        ffmpeg,
                        "-y",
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

        if self.cfg.encoder in ("auto", "cpu", "x264"):
            candidates.append(
                (
                    "ddagrab+libx264",
                    [
                        ffmpeg,
                        "-y",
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

        candidates.append(
            (
                "gdigrab+libx264",
                [
                    ffmpeg,
                    "-y",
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

    def start(self, out_mkv: Path) -> str:
        """Start recording to `out_mkv`. Returns the active capture mode string."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._active_mode

            ffmpeg, _ = find_ffmpeg()
            out_mkv.parent.mkdir(parents=True, exist_ok=True)
            last_err = ""

            for mode_name, cmd in self._build_candidates(ffmpeg, out_mkv):
                log.info("Starting session recorder (%s) -> %s", mode_name, out_mkv)
                t0 = time.time()
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=CREATE_NO_WINDOW,
                )
                failed = False
                for _ in range(12):
                    time.sleep(0.12)
                    if proc.poll() is not None:
                        err_out = ""
                        if proc.stderr:
                            try:
                                err_out = proc.stderr.read().decode("utf-8", errors="replace").strip()
                            except Exception:
                                pass
                        last_err = f"{mode_name}: {err_out}"
                        log.warning("Session recorder backend %s failed: %s", mode_name, err_out)
                        for pipe in (proc.stdin, proc.stderr):
                            if pipe:
                                try:
                                    pipe.close()
                                except Exception:
                                    pass
                        failed = True
                        break
                    if out_mkv.exists() and out_mkv.stat().st_size > 2048:
                        break

                if not failed and proc.poll() is None:
                    self._proc = proc
                    self._video_path = out_mkv
                    self._started_at = t0
                    self._active_mode = mode_name
                    log.info("Session recording active (%s).", mode_name)
                    return mode_name

            raise RuntimeError(f"Could not start FFmpeg session recording. Last error: {last_err}")

    def stop(self) -> float:
        """Cleanly finalize MKV and return total recorded duration in seconds."""
        with self._lock:
            proc = self._proc
            vpath = self._video_path
            elapsed = self.elapsed_sec()
            self._proc = None
            self._started_at = 0.0

        if proc is not None:
            if proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write(b"q\n")
                        proc.stdin.flush()
                    proc.wait(timeout=4.0)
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

        if vpath and vpath.exists() and vpath.stat().st_size > 0:
            try:
                dur = probe_duration(vpath)
                if dur > 0:
                    return dur
            except Exception:
                pass
        return elapsed
