"""Data model and crash-safe JSON persistence for a recorded playtest session."""

from __future__ import annotations

import json
import random
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

_ADJECTIVES = [
    "amber", "ash", "azure", "bold", "bright", "calm", "cedar", "cinder",
    "cobalt", "coral", "crisp", "dawn", "dusk", "ember", "frost", "gilded",
    "glint", "hazel", "iron", "ivory", "jade", "lunar", "mist", "moss",
    "neon", "nova", "obsidian", "ochre", "onyx", "opal", "pine", "prism",
    "quartz", "ruby", "sage", "silver", "slate", "solar", "spark", "steel",
    "storm", "swift", "teal", "velvet", "vivid", "wild",
]
_NOUNS = [
    "anvil", "arrow", "badger", "beacon", "blade", "brook", "canyon", "cliff",
    "comet", "crane", "crest", "crow", "drift", "eagle", "falcon", "fern",
    "flame", "flint", "forge", "fox", "gale", "grove", "hawk", "heron",
    "hound", "kestrel", "lance", "lantern", "lynx", "marsh", "mesa", "owl",
    "peak", "pike", "raven", "ridge", "river", "shard", "shield", "spire",
    "stag", "stone", "talon", "thorn", "tide", "trail", "vale", "viper", "wolf",
]


def generate_session_slug(existing_dir: Optional[Path] = None) -> str:
    """Generate a short, memorable, chronologically sortable unique name (e.g. 1218_amber-fox)."""
    prefix = datetime.now().strftime("%m%d")
    for _ in range(40):
        slug = f"{prefix}_{random.choice(_ADJECTIVES)}-{random.choice(_NOUNS)}"
        if existing_dir is None or not (existing_dir / slug).exists():
            return slug
    return f"{prefix}_{uuid.uuid4().hex[:6]}"


def sanitize_export_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", name.strip()).strip("-.")
    return cleaned or generate_session_slug()


@dataclass
class SessionMarker:
    id: str
    time_sec: float
    focus_time_sec: float
    clip_start_sec: float
    clip_end_sec: float
    speech_start_sec: float = 0.0
    speech_end_sec: float = 0.0
    source: str = "button"  # "voice" | "button" | "timeline" | "auto_event"
    text: str = ""
    tone: str = "auto"  # "auto" | "problem" | "praise" | "idea" | "note"
    keep: bool = True
    # Normalized [0..1, 0..1] polyline strokes so circles persist across marker switches & reloads
    strokes: list[list[list[float]]] = field(default_factory=list)
    words: list[dict[str, Any]] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    event_label: str = ""
    created_at: str = ""

    @classmethod
    def create(
        cls,
        time_sec: float,
        pre_roll_sec: float = 20.0,
        post_roll_sec: float = 5.0,
        speech_start_sec: Optional[float] = None,
        speech_end_sec: Optional[float] = None,
        source: str = "button",
        text: str = "",
        tone: str = "auto",
        keep: bool = True,
        words: Optional[list[dict[str, Any]]] = None,
        state: Optional[dict[str, Any]] = None,
        event_label: str = "",
    ) -> "SessionMarker":
        t = max(0.0, round(time_sec, 3))
        sp_start = t if speech_start_sec is None else max(0.0, round(speech_start_sec, 3))
        sp_end = t if speech_end_sec is None else max(sp_start, round(speech_end_sec, 3))
        return cls(
            id=uuid.uuid4().hex[:8],
            time_sec=t,
            focus_time_sec=t,
            clip_start_sec=max(0.0, round(sp_start - pre_roll_sec, 3)),
            clip_end_sec=round(sp_end + post_roll_sec, 3),
            speech_start_sec=sp_start,
            speech_end_sec=sp_end,
            source=source,
            text=text.strip(),
            tone=tone,
            keep=keep,
            strokes=[],
            words=list(words or []),
            state=dict(state or {}),
            event_label=event_label,
            created_at=datetime.now().isoformat(timespec="seconds"),
        )


@dataclass
class PlaytestSession:
    session_id: str
    session_dir: Path
    video_path: Path
    mic_wav_path: Path
    project_name: str
    project_root: Optional[Path]
    inbox_dir: Path
    matched_by: str
    window_title: str
    started_at: str
    duration_sec: float = 0.0
    video_mode: str = ""
    export_name: str = ""
    exported: bool = False
    markers: list[SessionMarker] = field(default_factory=list)

    @property
    def json_path(self) -> Path:
        return self.session_dir / "session.json"

    def save(self) -> Path:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "session_id": self.session_id,
            "video_path": str(self.video_path),
            "mic_wav_path": str(self.mic_wav_path),
            "project_name": self.project_name,
            "project_root": str(self.project_root) if self.project_root else None,
            "inbox_dir": str(self.inbox_dir),
            "matched_by": self.matched_by,
            "window_title": self.window_title,
            "started_at": self.started_at,
            "duration_sec": round(self.duration_sec, 3),
            "video_mode": self.video_mode,
            "export_name": self.export_name,
            "exported": self.exported,
            "markers": [asdict(m) for m in self.markers],
        }
        tmp = self.json_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.json_path)
        return self.json_path

    @classmethod
    def load(cls, session_dir: Path) -> "PlaytestSession":
        jpath = session_dir / "session.json" if session_dir.is_dir() else session_dir
        data = json.loads(jpath.read_text(encoding="utf-8"))
        sdir = jpath.parent
        markers: list[SessionMarker] = []
        for raw_m in data.get("markers", []):
            m_dict = dict(raw_m)
            m_dict.setdefault("speech_start_sec", m_dict.get("time_sec", 0.0))
            m_dict.setdefault("speech_end_sec", m_dict.get("time_sec", 0.0))
            markers.append(SessionMarker(**m_dict))
        return cls(
            session_id=data["session_id"],
            session_dir=sdir,
            video_path=Path(data["video_path"]),
            mic_wav_path=Path(data["mic_wav_path"]),
            project_name=data.get("project_name", "unmatched"),
            project_root=Path(data["project_root"]) if data.get("project_root") else None,
            inbox_dir=Path(data["inbox_dir"]),
            matched_by=data.get("matched_by", "fallback"),
            window_title=data.get("window_title", ""),
            started_at=data.get("started_at", ""),
            duration_sec=float(data.get("duration_sec", 0.0)),
            video_mode=data.get("video_mode", ""),
            export_name=data.get("export_name", ""),
            exported=bool(data.get("exported", False)),
            markers=markers,
        )

    def add_marker(self, marker: SessionMarker) -> SessionMarker:
        self.markers.append(marker)
        self.markers.sort(key=lambda m: m.time_sec)
        self.save()
        return marker

    def clamp_markers_to_duration(self) -> None:
        if self.duration_sec <= 0:
            return
        for m in self.markers:
            m.time_sec = min(self.duration_sec, max(0.0, m.time_sec))
            m.focus_time_sec = min(self.duration_sec, max(0.0, m.focus_time_sec))
            m.clip_start_sec = min(self.duration_sec, max(0.0, m.clip_start_sec))
            m.clip_end_sec = min(self.duration_sec, max(m.clip_start_sec + 0.5, m.clip_end_sec))
