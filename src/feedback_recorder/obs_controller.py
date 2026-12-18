"""OBS Studio process manager and obs-websocket v5 replay buffer controller.

Important rule: only stop/close OBS or the replay buffer if THIS tool started it.
"""

from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import obsws_python as obs
import psutil

from .config import ObsConfig

log = logging.getLogger(__name__)


@dataclass
class ReplaySaveResult:
    path: Path
    saved_at: float


class ObsController:
    def __init__(self, cfg: ObsConfig) -> None:
        self.cfg = cfg
        self._client: Optional[obs.ReqClient] = None
        self._launched_proc: Optional[subprocess.Popen] = None
        self._started_replay_buffer: bool = False
        self._paused_by_ram_guard: bool = False

    @property
    def connected(self) -> bool:
        return self._client is not None

    def is_obs_running(self) -> bool:
        for proc in psutil.process_iter(["name"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if name in ("obs64.exe", "obs32.exe", "obs.exe"):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return False

    def launch_obs_if_needed(self) -> bool:
        """Start OBS minimized with replay buffer if it isn't already running."""
        if self.is_obs_running():
            log.info("OBS is already running; attaching without launching.")
            return False
        if not self.cfg.auto_launch:
            raise RuntimeError("OBS is not running and obs.auto_launch is false.")

        exe = Path(self.cfg.executable)
        if not exe.exists():
            raise FileNotFoundError(f"OBS executable not found at {exe}")

        args = [str(exe), "--minimize-to-tray", "--disable-shutdown-check"]
        if self.cfg.auto_start_replay_buffer:
            args.append("--startreplaybuffer")

        log.info("Launching OBS minimized: %s", args)
        # OBS expects its working directory to be its bin/64bit folder to find Qt/plugins
        self._launched_proc = subprocess.Popen(
            args,
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True

    def connect(self, timeout_sec: float = 20.0) -> None:
        """Connect to obs-websocket v5, retrying while OBS boots."""
        if self._client is not None:
            return
        deadline = time.time() + timeout_sec
        last_err: Exception | None = None
        while time.time() < deadline:
            try:
                self._client = obs.ReqClient(
                    host=self.cfg.host,
                    port=self.cfg.port,
                    password=self.cfg.password,
                    timeout=3,
                )
                version = self._client.get_version()
                log.info(
                    "Connected to OBS %s (obs-websocket %s) on %s:%s",
                    version.obs_version,
                    version.obs_web_socket_version,
                    self.cfg.host,
                    self.cfg.port,
                )
                return
            except Exception as exc:
                last_err = exc
                time.sleep(0.6)
        raise ConnectionError(
            f"Could not connect to obs-websocket at {self.cfg.host}:{self.cfg.port}: {last_err}"
        )

    def ensure_ready(self) -> None:
        """Ensure OBS is running, connected, and replay buffer is active."""
        self.launch_obs_if_needed()
        self.connect()
        if self.cfg.auto_start_replay_buffer:
            self.start_replay_buffer()

    def is_replay_buffer_active(self) -> bool:
        if not self._client:
            return False
        try:
            resp = self._client.get_replay_buffer_status()
            return bool(resp.output_active)
        except Exception:
            return False

    def start_replay_buffer(self) -> None:
        if not self._client:
            self.connect()
        assert self._client is not None
        if self.is_replay_buffer_active():
            return
        try:
            self._client.start_replay_buffer()
            self._started_replay_buffer = True
            self._paused_by_ram_guard = False
            log.info("Started OBS replay buffer.")
        except Exception as exc:
            raise RuntimeError(
                "Failed to start OBS replay buffer. In OBS: Settings -> Output -> "
                "enable 'Replay Buffer' (recommended: 60s, NVENC encoder). "
                f"OBS error: {exc}"
            ) from exc

    def pause_replay_buffer_for_ram(self) -> bool:
        if not self._client or not self.is_replay_buffer_active():
            return False
        try:
            self._client.stop_replay_buffer()
            self._paused_by_ram_guard = True
            log.warning("Paused OBS replay buffer due to low RAM.")
            return True
        except Exception as exc:
            log.error("Failed to pause replay buffer: %s", exc)
            return False

    def resume_replay_buffer_after_ram(self) -> bool:
        if not self._paused_by_ram_guard or not self._client:
            return False
        try:
            self._client.start_replay_buffer()
            self._paused_by_ram_guard = False
            log.info("Resumed OBS replay buffer after RAM recovered.")
            return True
        except Exception as exc:
            log.error("Failed to resume replay buffer: %s", exc)
            return False

    def _get_last_replay_path(self) -> str:
        if not self._client:
            return ""
        try:
            resp = self._client.get_last_replay_buffer_replay()
            return str(getattr(resp, "saved_replay_path", "") or "")
        except Exception:
            return ""

    def save_replay(self) -> ReplaySaveResult:
        """Trigger SaveReplayBuffer and wait until OBS finishes writing the file."""
        if not self._client:
            self.connect()
        assert self._client is not None

        if not self.is_replay_buffer_active():
            raise RuntimeError("OBS replay buffer is not active.")

        prev_path = self._get_last_replay_path()
        prev_mtime = 0.0
        if prev_path and Path(prev_path).exists():
            prev_mtime = Path(prev_path).stat().st_mtime

        trigger_time = time.time()
        self._client.save_replay_buffer()

        deadline = trigger_time + self.cfg.save_timeout_sec
        saved_path: Optional[Path] = None

        while time.time() < deadline:
            time.sleep(0.15)
            candidate_str = self._get_last_replay_path()
            if not candidate_str:
                continue
            candidate = Path(candidate_str)
            if not candidate.exists():
                continue
            try:
                st = candidate.stat()
            except OSError:
                continue
            is_new = (candidate_str != prev_path) or (st.st_mtime > prev_mtime + 0.05)
            if is_new and st.st_size > 0:
                saved_path = candidate
                break

        if saved_path is None:
            raise TimeoutError(
                f"OBS did not report a saved replay file within {self.cfg.save_timeout_sec}s."
            )

        # Wait briefly until file size stops growing (OBS finishes muxing container trailer)
        last_size = -1
        stable_checks = 0
        settle_deadline = time.time() + 3.0
        while time.time() < settle_deadline:
            try:
                sz = saved_path.stat().st_size
            except OSError:
                sz = -1
            if sz > 0 and sz == last_size:
                stable_checks += 1
                if stable_checks >= 2:
                    break
            else:
                stable_checks = 0
                last_size = sz
            time.sleep(0.12)

        log.info("OBS saved replay: %s (%.1f MB)", saved_path, saved_path.stat().st_size / (1024 * 1024))
        return ReplaySaveResult(path=saved_path, saved_at=trigger_time)

    def get_record_directory(self) -> Optional[Path]:
        if not self._client:
            return None
        try:
            resp = self._client.get_record_directory()
            d = getattr(resp, "record_directory", "")
            return Path(d) if d else None
        except Exception:
            return None

    def shutdown(self) -> None:
        """Stop ONLY the replay buffer / OBS process that this tool started."""
        if self._client is not None:
            if self._started_replay_buffer and self.is_replay_buffer_active():
                try:
                    self._client.stop_replay_buffer()
                    log.info("Stopped OBS replay buffer (started by this tool).")
                except Exception as exc:
                    log.debug("Could not stop replay buffer on shutdown: %s", exc)
            try:
                self._client.disconnect()
            except Exception:
                pass
            self._client = None

        if self._launched_proc is not None:
            if self._launched_proc.poll() is None:
                log.info("Terminating OBS process (PID %s) started by this tool.", self._launched_proc.pid)
                self._launched_proc.terminate()
                try:
                    self._launched_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._launched_proc.kill()
            self._launched_proc = None
