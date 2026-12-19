"""Configuration loader and OBS obs-websocket auto-discovery."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.toml"


@dataclass
class ProjectRule:
    name: str
    path: Path
    window_patterns: list[str] = field(default_factory=list)
    state_script: str = ""


@dataclass
class GeneralConfig:
    pre_roll_sec: float = 20.0
    post_roll_sec: float = 5.0
    inbox_subpath: str = "feedback/inbox"
    fallback_inbox: Path = field(default_factory=lambda: ROOT_DIR / "inbox" / "_unmatched")
    projects_root: Path = field(default_factory=lambda: ROOT_DIR.parent)
    delete_raw_replay_after_cut: bool = False
    retention_days: int = 0


@dataclass
class RecorderConfig:
    # "ffmpeg" (built-in ddagrab rolling ring, zero OBS setup!) or "obs" (OBS replay buffer)
    backend: str = "ffmpeg"
    fps: int = 30
    buffer_sec: int = 60
    segment_sec: int = 4
    monitor_index: int = 0
    # "auto" (NVENC on NVIDIA, CPU libx264 fallback), "nvenc", or "cpu"
    encoder: str = "auto"
    quality_cq: int = 24


@dataclass
class ObsConfig:
    executable: str = "C:/Program Files/obs-studio/bin/64bit/obs64.exe"
    host: str = "127.0.0.1"
    port: int = 0
    password: str = ""
    auto_launch: bool = True
    auto_start_replay_buffer: bool = True
    save_timeout_sec: float = 8.0


@dataclass
class AudioConfig:
    device_name: str = ""
    sample_rate: int = 16000
    vad_threshold: float = 0.55
    min_speech_ms: int = 350
    min_rms: float = 0.008
    silence_end_ms: int = 1500
    max_speech_sec: float = 45.0
    start_word_enabled: bool = False
    start_words: list[str] = field(default_factory=lambda: ["note", "notes", "mark", "bug", "pin"])
    ignore_during_discord_call: bool = False


@dataclass
class WhisperConfig:
    model: str = "medium.en"
    device: str = "cuda"
    compute_type: str = "float16"
    language: str = "en"
    max_no_speech_prob: float = 0.78


@dataclass
class FramesConfig:
    deictic_words: list[str] = field(
        default_factory=lambda: ["this", "here", "look", "that", "there", "these", "those", "right"]
    )
    min_spacing_sec: float = 0.8


@dataclass
class HotkeysConfig:
    enabled: bool = False
    toggle_armed: str = "<ctrl>+<alt>+p"
    note_box: str = ""
    silent_mark: str = ""
    annotate_last: str = ""


@dataclass
class UiConfig:
    show_status_dot: bool = True
    show_pill_buttons: bool = True
    dot_corner: str = "top_right"
    dot_size: int = 16
    dot_margin: int = 16
    show_filed_toast: bool = True
    toast_duration_sec: float = 5.0


@dataclass
class RamGuardConfig:
    enabled: bool = True
    min_free_gb: float = 4.0
    min_commit_gb: float = 1.5
    resume_hysteresis_gb: float = 1.0
    check_interval_sec: float = 3.0


@dataclass
class RobloxConfig:
    telemetry_enabled: bool = True
    telemetry_port: int = 34880
    telemetry_stale_sec: float = 10.0
    auto_pause_on_note: bool = True


@dataclass
class AppConfig:
    general: GeneralConfig = field(default_factory=GeneralConfig)
    recorder: RecorderConfig = field(default_factory=RecorderConfig)
    obs: ObsConfig = field(default_factory=ObsConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    whisper: WhisperConfig = field(default_factory=WhisperConfig)
    frames: FramesConfig = field(default_factory=FramesConfig)
    hotkeys: HotkeysConfig = field(default_factory=HotkeysConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    ram_guard: RamGuardConfig = field(default_factory=RamGuardConfig)
    roblox: RobloxConfig = field(default_factory=RobloxConfig)
    projects: list[ProjectRule] = field(default_factory=list)
    config_path: Path = DEFAULT_CONFIG_PATH


def discover_obs_websocket_settings() -> dict[str, Any]:
    """Read OBS's own obs-websocket config.json from %APPDATA% if available."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return {}
    cfg_path = Path(appdata) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
    try:
        if not cfg_path.exists():
            return {}
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _merge_dataclass(dc_cls, data: dict[str, Any] | None):
    if not data:
        return dc_cls()
    kwargs = {}
    for field_name in dc_cls.__dataclass_fields__:
        if field_name in data:
            val = data[field_name]
            if dc_cls.__dataclass_fields__[field_name].type in ("Path", Path):
                val = Path(val)
            kwargs[field_name] = val
    return dc_cls(**kwargs)


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

    general = _merge_dataclass(GeneralConfig, raw.get("general"))
    if not isinstance(general.fallback_inbox, Path):
        general.fallback_inbox = Path(general.fallback_inbox)
    if not isinstance(general.projects_root, Path):
        general.projects_root = Path(general.projects_root)
    general.fallback_inbox = general.fallback_inbox.expanduser()
    general.projects_root = general.projects_root.expanduser()

    recorder = _merge_dataclass(RecorderConfig, raw.get("recorder"))
    obs = _merge_dataclass(ObsConfig, raw.get("obs"))
    # Auto-discover obs-websocket port & password when left at default
    discovered = discover_obs_websocket_settings()
    if obs.port == 0:
        obs.port = int(discovered.get("server_port", 4455))
    if not obs.password:
        auth_req = discovered.get("auth_required", True)
        if auth_req:
            obs.password = str(discovered.get("server_password", ""))

    audio = _merge_dataclass(AudioConfig, raw.get("audio"))
    whisper = _merge_dataclass(WhisperConfig, raw.get("whisper"))
    frames = _merge_dataclass(FramesConfig, raw.get("frames"))
    hotkeys = _merge_dataclass(HotkeysConfig, raw.get("hotkeys"))
    ui = _merge_dataclass(UiConfig, raw.get("ui"))
    ram_guard = _merge_dataclass(RamGuardConfig, raw.get("ram_guard"))
    roblox = _merge_dataclass(RobloxConfig, raw.get("roblox"))

    projects: list[ProjectRule] = []
    for entry in raw.get("projects", []):
        projects.append(
            ProjectRule(
                name=entry["name"],
                path=Path(entry["path"]).expanduser(),
                window_patterns=list(entry.get("window_patterns", [])),
                state_script=str(entry.get("state_script", "")),
            )
        )

    return AppConfig(
        general=general,
        recorder=recorder,
        obs=obs,
        audio=audio,
        whisper=whisper,
        frames=frames,
        hotkeys=hotkeys,
        ui=ui,
        ram_guard=ram_guard,
        roblox=roblox,
        projects=projects,
        config_path=cfg_path,
    )
