"""Parallel fast exporter: turns kept timeline markers into standard <project>/feedback/inbox/ items."""

from __future__ import annotations

import json
import logging
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw

from .config import AppConfig
from .digest import generate_digest
from .item_filer import write_note_md
from .media_processor import ExtractedFrame, WordTimestamp, _build_ffmetadata, extract_frame, find_ffmpeg, probe_duration
from .session_model import PlaytestSession, SessionMarker
from .tone import classify_tone
from .window_router import RoutedProject, WindowInfo

log = logging.getLogger(__name__)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _cut_session_slice(
    session_video: Path,
    mic_wav: Optional[Path],
    out_mp4: Path,
    start_sec: float,
    end_sec: float,
    marker_time_sec: float,
) -> tuple[float, float]:
    """Stream-copy slice [start_sec .. end_sec] from session.mkv + optional synced mic.wav (~50-120ms!)."""
    ffmpeg, _ = find_ffmpeg()
    start_sec = max(0.0, start_sec)
    duration = max(0.5, end_sec - start_sec)
    marker_offset = max(0.0, min(duration, marker_time_sec - start_sec))

    meta_path = out_mp4.with_suffix(".ffmeta")
    meta_path.write_text(_build_ffmetadata(marker_offset, duration), encoding="utf-8")

    has_mic = bool(mic_wav and mic_wav.exists() and mic_wav.stat().st_size > 128)
    try:
        if has_mic and mic_wav is not None:
            cmd = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(session_video),
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(mic_wav),
                "-i",
                str(meta_path),
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-map_metadata",
                "2",
                "-map_chapters",
                "2",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-shortest",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
        else:
            cmd = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(session_video),
                "-i",
                str(meta_path),
                "-map",
                "0:v:0",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c:v",
                "copy",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
        res = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
        if res.returncode != 0:
            # Clean fallback without audio if WAV slice was shorter than video
            cmd_fallback = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{start_sec:.3f}",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(session_video),
                "-c:v",
                "copy",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            subprocess.run(cmd_fallback, capture_output=True, text=True, check=True, creationflags=CREATE_NO_WINDOW)
    finally:
        meta_path.unlink(missing_ok=True)

    actual_dur = probe_duration(out_mp4) if out_mp4.exists() else duration
    return actual_dur, min(actual_dur, marker_offset)


def _render_strokes(base_frame: Path, strokes: list[list[list[float]]], out_png: Path) -> Optional[Path]:
    if not strokes or not base_frame.exists():
        return None
    img = Image.open(base_frame).convert("RGBA")
    w, h = img.size
    draw = ImageDraw.Draw(img)
    line_w = max(4, int(round(min(w, h) * 0.006)))
    for st in strokes:
        if len(st) < 2:
            continue
        pts = [(pt[0] * w, pt[1] * h) for pt in st]
        draw.line(pts, fill=(255, 45, 65, 255), width=line_w, joint="curve")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out_png, quality=92)
    return out_png


def _export_single_marker(
    cfg: AppConfig,
    session: PlaytestSession,
    marker: SessionMarker,
    item_dir: Path,
) -> Path:
    item_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = item_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    clip_path = item_dir / "clip.mp4"
    clip_dur = 0.0
    marker_offset = 0.0
    frames: list[ExtractedFrame] = []
    annotated_name: Optional[str] = None

    if session.video_path.exists():
        clip_dur, marker_offset = _cut_session_slice(
            session_video=session.video_path,
            mic_wav=session.mic_wav_path if session.mic_wav_path.exists() else None,
            out_mp4=clip_path,
            start_sec=marker.clip_start_sec,
            end_sec=marker.clip_end_sec,
            marker_time_sec=marker.focus_time_sec,
        )

        # Always extract the exact frame the user scrubbed to / pinned
        focus_img = frames_dir / "00_focus.jpg"
        if extract_frame(session.video_path, marker.focus_time_sec, focus_img):
            frames.append(
                ExtractedFrame(
                    filename=focus_img.name,
                    path=focus_img,
                    clip_time_sec=max(0.0, marker.focus_time_sec - marker.clip_start_sec),
                    reason="pinned_frame",
                )
            )
            if marker.strokes:
                ann = _render_strokes(focus_img, marker.strokes, frames_dir / "annotated.png")
                if ann is not None:
                    annotated_name = ann.name

        # Also extract deictic word frames if voice words exist
        if marker.words:
            target_set = {w.lower() for w in cfg.frames.deictic_words}
            last_t = marker.focus_time_sec
            idx = 1
            for wdict in marker.words:
                word = str(wdict.get("word", "")).strip().lower().strip(".,!?\"'")
                if word not in target_set:
                    continue
                abs_t = marker.time_sec + float(wdict.get("start", 0.0))
                if abs(abs_t - last_t) < cfg.frames.min_spacing_sec:
                    continue
                rel_t = max(0.0, abs_t - marker.clip_start_sec)
                fname = f"{idx:02d}_{word}_{int(rel_t // 60):02d}m{int(rel_t % 60):02d}s.jpg"
                out_f = frames_dir / fname
                if extract_frame(session.video_path, abs_t, out_f):
                    frames.append(ExtractedFrame(fname, out_f, rel_t, f"deictic:{word}"))
                    last_t = abs_t
                    idx += 1

    text = marker.text.strip()
    is_silent = not bool(text)
    if marker.tone and marker.tone != "auto":
        tone, tone_tags = marker.tone, [marker.tone]
    else:
        tone, tone_tags = classify_tone(text) if text else ("silent", ["silent"])

    created_iso = marker.created_at or datetime.now().isoformat(timespec="seconds")

    transcript_payload = {
        "item_id": item_dir.name,
        "session_id": session.session_id,
        "created_at": created_iso,
        "project": session.project_name,
        "source": marker.source,
        "is_silent": is_silent,
        "text": text,
        "tone": tone,
        "tone_tags": tone_tags,
        "session_time_sec": round(marker.time_sec, 3),
        "focus_time_sec": round(marker.focus_time_sec, 3),
        "clip_duration_sec": round(clip_dur, 3),
        "speech_start_in_clip_sec": round(marker_offset, 3),
        "words": marker.words,
        "frames": [
            {"file": f"frames/{f.filename}", "clip_time_sec": round(f.clip_time_sec, 3), "reason": f.reason}
            for f in frames
        ],
        "annotated_frame": f"frames/{annotated_name}" if annotated_name else None,
    }
    (item_dir / "transcript.json").write_text(json.dumps(transcript_payload, indent=2), encoding="utf-8")
    (item_dir / "state.json").write_text(json.dumps(marker.state or {}, indent=2), encoding="utf-8")

    proj = RoutedProject(
        name=session.project_name,
        root_path=session.project_root,
        inbox_dir=session.inbox_dir,
        state_script="",
        matched_by=session.matched_by,
        window=WindowInfo(0, session.window_title, 0, ""),
    )
    write_note_md(
        item_dir=item_dir,
        item_id=item_dir.name,
        project=proj,
        created_iso=created_iso,
        transcript_text=text,
        tone=tone,
        tone_tags=tone_tags,
        clip_duration_sec=clip_dur,
        speech_start_sec=marker_offset,
        frames=frames,
        state=marker.state or {},
        is_silent=is_silent,
        annotated_frame=annotated_name,
    )
    return item_dir


def export_session(
    cfg: AppConfig,
    session: PlaytestSession,
    keep_raw_video: bool = False,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> tuple[list[Path], Optional[Path]]:
    """Export all kept markers in parallel into `session.inbox_dir` and update `digest.md`."""
    kept = [m for m in session.markers if m.keep]
    if not kept:
        return [], None

    session.inbox_dir.mkdir(parents=True, exist_ok=True)
    base_ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    # Pre-assign deterministic unique folder names so parallel threads never race
    jobs: list[tuple[SessionMarker, Path]] = []
    for idx, marker in enumerate(kept, start=1):
        suffix = f"_{idx:02d}" if len(kept) > 1 else ""
        item_dir = session.inbox_dir / f"{base_ts}{suffix}"
        n = 1
        while item_dir.exists() or any(d == item_dir for _, d in jobs):
            item_dir = session.inbox_dir / f"{base_ts}_{idx:02d}_{n}"
            n += 1
        jobs.append((marker, item_dir))

    exported_dirs: list[Path] = []
    total = len(jobs)
    done_count = 0

    with ThreadPoolExecutor(max_workers=min(4, total)) as pool:
        futs = {pool.submit(_export_single_marker, cfg, session, m, d): d for m, d in jobs}
        for fut in as_completed(futs):
            exported_dirs.append(fut.result())
            done_count += 1
            if on_progress:
                try:
                    on_progress(done_count, total)
                except Exception:
                    pass

    exported_dirs.sort()
    digest_path = generate_digest(session.inbox_dir, only_unread=False)

    session.exported = True
    session.save()

    if not keep_raw_video:
        for p in (session.video_path, session.mic_wav_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError as exc:
                log.warning("Could not delete raw session file %s: %s", p, exc)

    log.info("Exported %d items -> %s (digest=%s)", len(exported_dirs), session.inbox_dir, digest_path)
    return exported_dirs, digest_path
