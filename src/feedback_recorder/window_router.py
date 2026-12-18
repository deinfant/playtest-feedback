"""Active window inspection, project inbox routing, and optional Discord call detection."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import psutil

from .config import AppConfig, ProjectRule, ROOT_DIR


user32 = ctypes.windll.user32
LEARNED_MAP_PATH = ROOT_DIR / "learned_projects.json"


def normalize_window_pattern(window_title: str) -> str:
    """Extract a clean matchable place/app title (e.g. strips ' - Roblox Studio')."""
    t = window_title.strip()
    t = re.sub(r"\s*-\s*Roblox Studio.*$", "", t, flags=re.I).strip()
    return t


def load_learned_mappings() -> dict[str, dict[str, str]]:
    if not LEARNED_MAP_PATH.exists():
        return {}
    try:
        data = json.loads(LEARNED_MAP_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_learned_mapping(window_title: str, project_name: str, project_root: Optional[Path]) -> None:
    """Remember window_title -> project_name so future playtests auto-route with zero config editing."""
    pat = normalize_window_pattern(window_title)
    if not pat or len(pat) < 3 or project_name == "unmatched" or project_root is None:
        return
    data = load_learned_mappings()
    data[pat.lower()] = {
        "pattern": pat,
        "name": project_name,
        "path": str(project_root),
    }
    try:
        LEARNED_MAP_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception:
        pass


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    pid: int
    process_name: str


@dataclass
class RoutedProject:
    name: str
    root_path: Optional[Path]
    inbox_dir: Path
    state_script: str
    matched_by: str
    window: WindowInfo


def get_foreground_window_info() -> WindowInfo:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return WindowInfo(hwnd=0, title="", pid=0, process_name="")

    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value or ""

    pid_val = ctypes.wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
    pid = int(pid_val.value)

    proc_name = ""
    if pid:
        try:
            proc_name = psutil.Process(pid).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            proc_name = ""

    return WindowInfo(hwnd=int(hwnd), title=title, pid=pid, process_name=proc_name)


def list_visible_window_titles() -> list[tuple[str, str]]:
    """Return list of (title, process_name) for visible top-level windows."""
    results: list[tuple[str, str]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def enum_cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid_val = ctypes.wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pname = ""
        try:
            pname = psutil.Process(int(pid_val.value)).name()
        except Exception:
            pass
        results.append((title, pname))
        return True

    user32.EnumWindows(enum_cb, 0)
    return results


def is_discord_call_active() -> bool:
    """Best-effort detection of an active Discord voice call on Windows.

    Checks for Discord's overlay/call/voice window titles or active UDP voice sockets.
    """
    discord_pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if (proc.info.get("name") or "").lower() == "discord.exe":
                discord_pids.append(proc.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if not discord_pids:
        return False

    # Discord voice uses UDP connections on high ports (typically 50000-65535) when in a voice channel
    for pid in discord_pids:
        try:
            proc = psutil.Process(pid)
            for conn in proc.net_connections(kind="udp"):
                if conn.raddr and conn.raddr.port >= 49152:
                    return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, AttributeError):
            continue
    return False


def route_project(
    cfg: AppConfig,
    window: Optional[WindowInfo] = None,
    fallback_window_scan: bool = True,
) -> RoutedProject:
    """Resolve which project inbox an item belongs to based on the active window."""
    win = window or get_foreground_window_info()
    title_lower = win.title.lower()

    # 1. Explicit project rules from config.toml
    for rule in cfg.projects:
        for pat in rule.window_patterns:
            if pat and pat.lower() in title_lower:
                return _from_rule(cfg, rule, f"window:{pat}", win)

    # 1b. Auto-learned mappings saved when the user picked a project in Timeline Review
    learned = load_learned_mappings()
    for key_lower, entry in learned.items():
        if key_lower and key_lower in title_lower:
            p_path = Path(entry["path"])
            if p_path.exists():
                return RoutedProject(
                    name=entry["name"],
                    root_path=p_path,
                    inbox_dir=p_path / cfg.general.inbox_subpath,
                    state_script="",
                    matched_by=f"learned:{entry.get('pattern', key_lower)}",
                    window=win,
                )

    # 2. Auto-discover sibling folders under projects_root (e.g. ~/projects/<folder>)
    if title_lower and cfg.general.projects_root.exists():
        for folder in sorted(cfg.general.projects_root.iterdir()):
            if not folder.is_dir() or folder.name.startswith(".") or folder.name.lower() == "feedback":
                continue
            if len(folder.name) >= 3 and folder.name.lower() in title_lower:
                inbox = folder / cfg.general.inbox_subpath
                return RoutedProject(
                    name=folder.name,
                    root_path=folder,
                    inbox_dir=inbox,
                    state_script="",
                    matched_by=f"auto_folder:{folder.name}",
                    window=win,
                )

    # 3. If focused window wasn't a game (e.g. user clicked tray/alt-tabbed briefly), scan visible Studio windows
    if fallback_window_scan:
        for vis_title, vis_proc in list_visible_window_titles():
            if "robloxstudio" in vis_proc.lower() or "roblox studio" in vis_title.lower():
                vis_lower = vis_title.lower()
                for rule in cfg.projects:
                    for pat in rule.window_patterns:
                        if pat and pat.lower() in vis_lower:
                            return _from_rule(cfg, rule, f"open_studio:{pat}", win)
                for key_lower, entry in learned.items():
                    if key_lower and key_lower in vis_lower:
                        p_path = Path(entry["path"])
                        if p_path.exists():
                            return RoutedProject(
                                name=entry["name"],
                                root_path=p_path,
                                inbox_dir=p_path / cfg.general.inbox_subpath,
                                state_script="",
                                matched_by=f"open_studio_learned:{entry.get('pattern', key_lower)}",
                                window=win,
                            )

    # 4. Fallback inbox
    return RoutedProject(
        name="unmatched",
        root_path=None,
        inbox_dir=cfg.general.fallback_inbox,
        state_script="",
        matched_by="fallback",
        window=win,
    )


def _from_rule(cfg: AppConfig, rule: ProjectRule, matched_by: str, win: WindowInfo) -> RoutedProject:
    return RoutedProject(
        name=rule.name,
        root_path=rule.path,
        inbox_dir=rule.path / cfg.general.inbox_subpath,
        state_script=rule.state_script,
        matched_by=matched_by,
        window=win,
    )
