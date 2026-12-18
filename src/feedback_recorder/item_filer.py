"""Assembles a complete feedback item folder in <project>/feedback/inbox/<timestamp>/."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .config import AppConfig
from .media_processor import ExtractedFrame, cut_replay_clip, extract_item_frames
from .tone import classify_tone
from .voice_trigger import TranscriptResult
from .window_router import RoutedProject

log = logging.getLogger(__name__)


@dataclass
class FiledItem:
    item_id: str
    item_dir: Path
    project_name: str
    clip_path: Optional[Path]
    transcript_text: str
    tone: str
    tone_tags: list[str]
    frames: list[ExtractedFrame]
    state: dict[str, Any]
    created_at: str
    is_silent: bool = False


def _fmt_sec(sec: float) -> str:
    m = int(max(0.0, sec) // 60)
    s = max(0.0, sec) % 60
    return f"{m:02d}:{s:04.1f}"


def write_note_md(
    item_dir: Path,
    item_id: str,
    project: RoutedProject,
    created_iso: str,
    transcript_text: str,
    tone: str,
    tone_tags: list[str],
    clip_duration_sec: float,
    speech_start_sec: float,
    frames: list[ExtractedFrame],
    state: dict[str, Any],
    is_silent: bool,
    annotated_frame: Optional[str] = None,
) -> Path:
    lines: list[str] = [
        f"# Feedback {item_id}",
        "",
        f"- **Time:** {created_iso}",
        f"- **Project:** `{project.name}` (matched via `{project.matched_by}`)",
        f"- **Tone:** `{tone}`" + (f" ({', '.join(tone_tags)})" if len(tone_tags) > 1 else ""),
        f"- **Clip:** `clip.mp4` ({clip_duration_sec:.1f}s total; speech starts at `{_fmt_sec(speech_start_sec)}`)"
        if clip_duration_sec > 0
        else "- **Clip:** *(none)*",
        f"- **Status:** `unread`",
        "",
        "## Transcript",
        "",
        f"> {transcript_text}" if transcript_text else "> *(silent mark — no voice recorded)*",
        "",
    ]

    # Summarize Roblox state right inside note.md so Claude can skim without opening state.json
    roblox = state.get("roblox") if isinstance(state, dict) else None
    if isinstance(roblox, dict) and roblox:
        lines.append("## Game State Snapshot")
        lines.append("")
        for key in ("JourneyStop", "JourneyYears", "Area", "Goal", "Class", "Health", "Position"):
            if key in roblox and roblox[key] not in (None, ""):
                lines.append(f"- **{key}:** {roblox[key]}")
        events = roblox.get("recent_events") or []
        if events:
            lines.append(f"- **Recent Events (last 60s):** {len(events)} recorded (see `state.json`)")
        logs = roblox.get("logs") or []
        if logs:
            lines.append(f"- **Log Lines:** {len(logs)} captured (see `state.json`)")
        lines.append("")

    lines.append("## Frames")
    lines.append("")
    if frames:
        for fr in frames:
            lines.append(f"- `frames/{fr.filename}` — `{_fmt_sec(fr.clip_time_sec)}` ({fr.reason})")
    else:
        lines.append("- *(none)*")
    if annotated_frame:
        lines.append(f"- `frames/{annotated_frame}` — **owner circle annotation**")
    lines.append("")

    note_path = item_dir / "note.md"
    note_path.write_text("\n".join(lines), encoding="utf-8")
    return note_path


def append_annotation_to_note(
    item_dir: Path,
    annotated_filename: str = "annotated.png",
    updated_text: Optional[str] = None,
    tone_override: Optional[str] = None,
) -> None:
    """Update an existing item after the user circles or edits its note."""
    t_path = item_dir / "transcript.json"
    if t_path.exists() and (updated_text is not None or tone_override):
        try:
            tr = json.loads(t_path.read_text(encoding="utf-8"))
            if updated_text is not None and updated_text.strip():
                tr["text"] = updated_text.strip()
                tr["is_silent"] = False
            if tone_override and tone_override != "auto":
                tr["tone"] = tone_override
                tags = list(tr.get("tone_tags") or [])
                if tone_override not in tags:
                    tags.insert(0, tone_override)
                tr["tone_tags"] = tags
            t_path.write_text(json.dumps(tr, indent=2), encoding="utf-8")
        except Exception as exc:
            log.warning("Could not update transcript.json in %s: %s", item_dir, exc)

    note_path = item_dir / "note.md"
    if not note_path.exists():
        return
    txt = note_path.read_text(encoding="utf-8")
    if updated_text is not None and updated_text.strip():
        marker_hdr = "## Transcript\n\n"
        if marker_hdr in txt:
            before, after = txt.split(marker_hdr, 1)
            lines = after.splitlines()
            # Replace the leading blockquote line(s)
            idx = 0
            while idx < len(lines) and (lines[idx].startswith(">") or lines[idx].strip() == ""):
                idx += 1
            quoted = "\n".join(f"> {ln}" for ln in updated_text.strip().splitlines())
            txt = before + marker_hdr + quoted + "\n\n" + "\n".join(lines[idx:])
    if annotated_filename and (item_dir / "frames" / annotated_filename).exists():
        marker = f"`frames/{annotated_filename}`"
        if marker not in txt:
            txt = txt.rstrip() + f"\n- `frames/{annotated_filename}` — **owner circle annotation**\n"
    note_path.write_text(txt, encoding="utf-8")


def file_feedback_item(
    cfg: AppConfig,
    project: RoutedProject,
    raw_replay_path: Optional[Path],
    replay_saved_at: float,
    speech_started_at: float,
    transcript: Optional[TranscriptResult],
    state: dict[str, Any],
    is_silent: bool = False,
    typed_text: str = "",
    tone_override: str = "auto",
    extra_capture_frame: Optional[Path] = None,
    annotated_source_path: Optional[Path] = None,
    mic_wav: Optional[Path] = None,
    cleanup_raw_replay: bool = False,
) -> FiledItem:
    """Create timestamped item folder containing clip.mp4, transcript.json, frames/, state.json, note.md."""
    import shutil

    now_dt = datetime.now()
    item_id = now_dt.strftime("%Y-%m-%d_%H-%M-%S")
    created_iso = now_dt.isoformat(timespec="seconds")

    inbox_dir = project.inbox_dir
    inbox_dir.mkdir(parents=True, exist_ok=True)
    item_dir = inbox_dir / item_id
    # Guard against two items filed inside the exact same second
    suffix = 1
    while item_dir.exists():
        item_dir = inbox_dir / f"{item_id}_{suffix}"
        suffix += 1
    item_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = item_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    if typed_text.strip():
        text = typed_text.strip()
        is_silent = False
    else:
        text = "" if is_silent or transcript is None else transcript.text.strip()
    words = [] if transcript is None else transcript.words

    if tone_override and tone_override != "auto":
        tone, tone_tags = tone_override, [tone_override]
    else:
        tone, tone_tags = classify_tone(text) if not is_silent else ("silent", ["silent"])

    clip_path: Optional[Path] = None
    clip_duration_sec = 0.0
    speech_start_in_clip = 0.0
    extracted_frames: list[ExtractedFrame] = []

    if raw_replay_path and raw_replay_path.exists():
        clip_path = item_dir / "clip.mp4"
        speech_offset_from_end = max(0.0, replay_saved_at - speech_started_at)
        if is_silent or (typed_text.strip() and transcript is None):
            keep_sec = cfg.general.pre_roll_sec
            speech_offset_from_end = 0.0
        else:
            keep_sec = cfg.general.pre_roll_sec + speech_offset_from_end

        clip_duration_sec, speech_start_in_clip = cut_replay_clip(
            source_replay=raw_replay_path,
            out_mp4=clip_path,
            keep_last_sec=keep_sec,
            speech_offset_from_end_sec=speech_offset_from_end,
            mic_wav=mic_wav,
        )

        extracted_frames = extract_item_frames(
            clip_path=clip_path,
            frames_dir=frames_dir,
            clip_duration_sec=clip_duration_sec,
            speech_start_sec=speech_start_in_clip,
            words=words,
            deictic_words=cfg.frames.deictic_words,
            min_spacing_sec=cfg.frames.min_spacing_sec,
            is_silent=(is_silent or transcript is None),
        )

        if cleanup_raw_replay or cfg.general.delete_raw_replay_after_cut:
            try:
                raw_replay_path.unlink(missing_ok=True)
            except OSError:
                pass

    # Save live screen capture frame if provided (e.g. from clicking "Note / Circle")
    if extra_capture_frame and extra_capture_frame.exists():
        cap_dest = frames_dir / "00_capture.jpg"
        shutil.copy2(extra_capture_frame, cap_dest)
        extracted_frames.insert(0, ExtractedFrame(cap_dest.name, cap_dest, clip_duration_sec, "manual_capture"))

    annotated_name: Optional[str] = None
    if annotated_source_path and annotated_source_path.exists():
        ann_dest = frames_dir / "annotated.png"
        if annotated_source_path.resolve() != ann_dest.resolve():
            shutil.copy2(annotated_source_path, ann_dest)
        annotated_name = "annotated.png"

    # transcript.json
    transcript_payload = {
        "item_id": item_dir.name,
        "created_at": created_iso,
        "project": project.name,
        "is_silent": is_silent,
        "source": "typed" if typed_text.strip() and transcript is None else ("silent" if is_silent else "voice"),
        "text": text,
        "tone": tone,
        "tone_tags": tone_tags,
        "clip_duration_sec": round(clip_duration_sec, 3),
        "speech_start_in_clip_sec": round(speech_start_in_clip, 3),
        "language": transcript.language if transcript else "",
        "words": [
            {
                "word": w.word,
                "speech_start_sec": round(w.start, 3),
                "speech_end_sec": round(w.end, 3),
                "clip_time_sec": round(max(0.0, speech_start_in_clip + w.start), 3),
                "probability": round(w.probability, 3),
            }
            for w in words
        ],
        "frames": [
            {
                "file": f"frames/{f.filename}",
                "clip_time_sec": round(f.clip_time_sec, 3),
                "reason": f.reason,
            }
            for f in extracted_frames
        ],
        "annotated_frame": f"frames/{annotated_name}" if annotated_name else None,
    }
    (item_dir / "transcript.json").write_text(json.dumps(transcript_payload, indent=2), encoding="utf-8")

    # state.json (empty object for non-Roblox projects with no custom state)
    (item_dir / "state.json").write_text(json.dumps(state or {}, indent=2), encoding="utf-8")

    # note.md
    write_note_md(
        item_dir=item_dir,
        item_id=item_dir.name,
        project=project,
        created_iso=created_iso,
        transcript_text=text,
        tone=tone,
        tone_tags=tone_tags,
        clip_duration_sec=clip_duration_sec,
        speech_start_sec=speech_start_in_clip,
        frames=extracted_frames,
        state=state,
        is_silent=is_silent,
        annotated_frame=annotated_name,
    )

    log.info("Filed feedback item -> %s [%s] %r", item_dir, tone, text[:80])
    return FiledItem(
        item_id=item_dir.name,
        item_dir=item_dir,
        project_name=project.name,
        clip_path=clip_path,
        transcript_text=text,
        tone=tone,
        tone_tags=tone_tags,
        frames=extracted_frames,
        state=state,
        created_at=created_iso,
        is_silent=is_silent,
    )
