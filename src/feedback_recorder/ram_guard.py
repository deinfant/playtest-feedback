"""RAM and Windows commit headroom watchdog (mirrors comfy-props/watchdog.py)."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .config import RamGuardConfig

log = logging.getLogger(__name__)


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


@dataclass
class MemorySnapshot:
    total_phys_gb: float
    avail_phys_gb: float
    avail_commit_gb: float
    memory_load_pct: int


def get_memory_snapshot() -> MemorySnapshot:
    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(status)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    gib = float(2**30)
    return MemorySnapshot(
        total_phys_gb=status.ullTotalPhys / gib,
        avail_phys_gb=status.ullAvailPhys / gib,
        avail_commit_gb=status.ullAvailPageFile / gib,
        memory_load_pct=int(status.dwMemoryLoad),
    )


class RamGuard:
    """Watches free physical RAM and commit headroom; triggers pause/resume callbacks."""

    def __init__(
        self,
        cfg: RamGuardConfig,
        on_low_ram: Callable[[MemorySnapshot], None],
        on_recovered: Callable[[MemorySnapshot], None],
    ) -> None:
        self.cfg = cfg
        self.on_low_ram = on_low_ram
        self.on_recovered = on_recovered
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.is_low_ram = False

    def start(self) -> None:
        if not self.cfg.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ram-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            snap = get_memory_snapshot()
            if not self.is_low_ram:
                if snap.avail_phys_gb < self.cfg.min_free_gb or snap.avail_commit_gb < self.cfg.min_commit_gb:
                    self.is_low_ram = True
                    log.warning(
                        "Low memory! Free RAM %.1f GB (min %.1f), commit headroom %.1f GB (min %.1f)",
                        snap.avail_phys_gb,
                        self.cfg.min_free_gb,
                        snap.avail_commit_gb,
                        self.cfg.min_commit_gb,
                    )
                    try:
                        self.on_low_ram(snap)
                    except Exception as exc:
                        log.error("on_low_ram callback failed: %s", exc)
            else:
                if (
                    snap.avail_phys_gb >= self.cfg.min_free_gb + self.cfg.resume_hysteresis_gb
                    and snap.avail_commit_gb >= self.cfg.min_commit_gb + 0.5
                ):
                    self.is_low_ram = False
                    log.info(
                        "Memory recovered: Free RAM %.1f GB, commit headroom %.1f GB",
                        snap.avail_phys_gb,
                        snap.avail_commit_gb,
                    )
                    try:
                        self.on_recovered(snap)
                    except Exception as exc:
                        log.error("on_recovered callback failed: %s", exc)

            self._stop.wait(self.cfg.check_interval_sec)
