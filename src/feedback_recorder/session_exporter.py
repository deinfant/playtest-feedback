"""Single-clip auto-cropped session exporter.

Merges overlapping or nearby POI windows (within `merge_gap_sec`), crops out all unmarked dead time,
stitches the kept spans + synced mic audio into ONE compact `session.mp4` with MP4 chapter markers,
remaps every POI to its exact timestamp in `session.mp4`, extracts numbered key frames + red circles,
and writes one clean folder: `<project>/feedback/inbox/<YYYY-MM-DD_HH-MM-SS>/`.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw

from .config import AppConfig, ROOT_DIR
from .digest import generate_digest
from .media_processor import extract_frame, find_ffmpeg, probe_duration
from .session_model import PlaytestSession, SessionMarker, generate_session_slug, sanitize_export_name
from .tone import classify_tone

log = logging.getLogger(__name__)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class KeptSegment:
    orig_start_sec: float
    orig_end_sec: float
    out_start_sec: float = 0.0
    out_duration_sec: float = 0.0
    skipped_before_sec: float = 0.0


def _fmt_sec(sec: float) -> str:
    sec = max(0.0, sec)
    m = int(sec // 60)
    s = sec % 60
    return f"{m:02d}:{s:04.1f}"


def compute_merged_poi_segments(
    markers: list[SessionMarker],
    total_duration_sec: float,
    merge_gap_sec: float = 8.0,
) -> list[KeptSegment]:
    """Merge overlapping or close POI clip windows into contiguous kept segments."""
    kept = [m for m in markers if m.keep]
    if not kept:
        return []

    raw_windows: list[tuple[float, float]] = []
    for m in kept:
        s = max(0.0, min(m.clip_start_sec, m.focus_time_sec))
        e = max(m.clip_end_sec, m.focus_time_sec + 0.5)
        if total_duration_sec > 0:
            s = min(s, total_duration_sec)
            e = min(e, total_duration_sec)
        # Snap gently to whole-second boundaries (matches our 1s GOP for zero A/V drift!)
        s_snap = float(int(s))
        e_snap = min(total_duration_sec if total_duration_sec > 0 else e + 1.0, float(int(e) + 1))
        if e_snap - s_snap < 1.0:
            e_snap = min(total_duration_sec if total_duration_sec > 0 else s_snap + 1.0, s_snap + 1.0)
        raw_windows.append((s_snap, e_snap))

    raw_windows.sort(key=lambda pair: pair[0])
    merged: list[list[float]] = []
    for s, e in raw_windows:
        if merged and s <= merged[-1][1] + merge_gap_sec:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    segments: list[KeptSegment] = []
    prev_end = 0.0
    for idx, (s, e) in enumerate(merged):
        skipped = s - prev_end if idx > 0 else s
        segments.append(KeptSegment(orig_start_sec=s, orig_end_sec=e, skipped_before_sec=max(0.0, skipped)))
        prev_end = e
    return segments


def _map_orig_to_out(orig_t: float, segments: list[KeptSegment]) -> float:
    """Map an original session timestamp to its exact timestamp inside the cropped session.mp4."""
    for seg in segments:
        if seg.orig_start_sec - 0.5 <= orig_t <= seg.orig_end_sec + 0.5:
            offset = max(0.0, min(seg.out_duration_sec, orig_t - seg.orig_start_sec))
            return round(seg.out_start_sec + offset, 3)
    # Fallback to closest segment
    best = min(segments, key=lambda sg: min(abs(orig_t - sg.orig_start_sec), abs(orig_t - sg.orig_end_sec)))
    offset = max(0.0, min(best.out_duration_sec, orig_t - best.orig_start_sec))
    return round(best.out_start_sec + offset, 3)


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


def _build_multi_chapter_ffmeta(pois: list[dict[str, Any]], total_dur_sec: float) -> str:
    lines = [";FFMETADATA1"]
    total_ms = max(500, int(round(total_dur_sec * 1000)))
    for idx, poi in enumerate(pois):
        start_ms = max(0, int(round(float(poi["clip_time_sec"]) * 1000)))
        if idx + 1 < len(pois):
            next_ms = max(start_ms + 100, int(round(float(pois[idx + 1]["clip_time_sec"]) * 1000)))
        else:
            next_ms = max(start_ms + 100, total_ms)
        title_text = (poi.get("text") or poi.get("event_label") or "Pin").replace("\n", " ")[:48]
        title = f"POI {idx + 1} [{poi['tone']}]: {title_text}"
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                f"START={start_ms}",
                f"END={next_ms}",
                f"title={title}",
            ]
        )
    return "\n".join(lines) + "\n"


def _build_cropped_session_mp4(
    session_video: Path,
    mic_wav: Optional[Path],
    segments: list[KeptSegment],
    out_mp4: Path,
) -> float:
    """Slice each kept segment with synced mic audio into .ts chunks and stitch into ONE MP4."""
    ffmpeg, _ = find_ffmpeg()
    has_mic = bool(mic_wav and mic_wav.exists() and mic_wav.stat().st_size > 128)
    tmp_dir = Path(tempfile.mkdtemp(prefix="fb_stitch_"))

    try:
        chunk_paths: list[Path] = []
        cursor_out = 0.0

        for idx, seg in enumerate(segments):
            dur = max(0.5, seg.orig_end_sec - seg.orig_start_sec)
            ts_path = tmp_dir / f"seg_{idx:03d}.ts"

            if has_mic and mic_wav is not None:
                cmd = [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{seg.orig_start_sec:.3f}",
                    "-t",
                    f"{dur:.3f}",
                    "-i",
                    str(session_video),
                    "-ss",
                    f"{seg.orig_start_sec:.3f}",
                    "-t",
                    f"{dur:.3f}",
                    "-i",
                    str(mic_wav),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-shortest",
                    "-f",
                    "mpegts",
                    str(ts_path),
                ]
            else:
                cmd = [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{seg.orig_start_sec:.3f}",
                    "-t",
                    f"{dur:.3f}",
                    "-i",
                    str(session_video),
                    "-map",
                    "0:v:0",
                    "-c:v",
                    "copy",
                    "-f",
                    "mpegts",
                    str(ts_path),
                ]

            res = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            if res.returncode != 0 or not ts_path.exists() or ts_path.stat().st_size == 0:
                # Fallback video-only slice if WAV ended earlier than video
                cmd_v = [
                    ffmpeg,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{seg.orig_start_sec:.3f}",
                    "-t",
                    f"{dur:.3f}",
                    "-i",
                    str(session_video),
                    "-map",
                    "0:v:0",
                    "-c:v",
                    "copy",
                    "-f",
                    "mpegts",
                    str(ts_path),
                ]
                subprocess.run(cmd_v, capture_output=True, text=True, check=True, creationflags=CREATE_NO_WINDOW)

            seg.out_start_sec = round(cursor_out, 3)
            actual_seg_dur = probe_duration(ts_path)
            seg.out_duration_sec = round(actual_seg_dur, 3)
            cursor_out += actual_seg_dur
            chunk_paths.append(ts_path)

        # Stitch all .ts segments into ONE faststart MP4
        concat_txt = tmp_dir / "concat.txt"
        concat_txt.write_text("\n".join(f"file '{p.name}'" for p in chunk_paths) + "\n", encoding="utf-8")

        subprocess.run(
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
            check=True,
            creationflags=CREATE_NO_WINDOW,
        )
        return probe_duration(out_mp4) if out_mp4.exists() else cursor_out
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _embed_chapters(mp4_path: Path, pois: list[dict[str, Any]], total_dur: float) -> None:
    if not mp4_path.exists() or not pois:
        return
    ffmpeg, _ = find_ffmpeg()
    meta_path = mp4_path.with_suffix(".ffmeta")
    tmp_out = mp4_path.with_suffix(".chap.mp4")
    meta_path.write_text(_build_multi_chapter_ffmeta(pois, total_dur), encoding="utf-8")
    try:
        res = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(mp4_path),
                "-i",
                str(meta_path),
                "-map",
                "0",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
        )
        if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
            tmp_out.replace(mp4_path)
    finally:
        meta_path.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)


def default_exports_dir(cfg: AppConfig) -> Path:
    return cfg.config_path.parent / "exports"


def export_session(
    cfg: AppConfig,
    session: PlaytestSession,
    keep_raw_video: bool = False,
    merge_gap_sec: float = 8.0,
    export_name: Optional[str] = None,
    exports_root: Optional[Path] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> tuple[list[Path], Optional[Path]]:
    """Export ALL kept POIs into ONE auto-cropped folder (`<exports_root>/<unique-name>/`).

    Returns ([export_dir], digest_path).
    """
    kept = sorted([m for m in session.markers if m.keep], key=lambda m: m.focus_time_sec)
    if not kept:
        return [], None

    target_root = exports_root or session.inbox_dir or default_exports_dir(cfg)
    target_root.mkdir(parents=True, exist_ok=True)

    raw_name = export_name or session.export_name or generate_session_slug(target_root)
    folder_name = sanitize_export_name(raw_name)
    export_dir = target_root / folder_name
    suffix = 2
    while export_dir.exists():
        export_dir = target_root / f"{folder_name}-{suffix}"
        suffix += 1
    export_dir.mkdir(parents=True, exist_ok=True)
    session.export_name = export_dir.name
    frames_dir = export_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    if on_progress:
        on_progress(1, len(kept) + 2)

    segments = compute_merged_poi_segments(kept, session.duration_sec, merge_gap_sec=merge_gap_sec)
    out_mp4 = export_dir / "session.mp4"
    cropped_dur = 0.0

    if session.video_path.exists() and segments:
        cropped_dur = _build_cropped_session_mp4(
            session_video=session.video_path,
            mic_wav=session.mic_wav_path if session.mic_wav_path.exists() else None,
            segments=segments,
            out_mp4=out_mp4,
        )
    else:
        cursor = 0.0
        for seg in segments:
            seg.out_start_sec = cursor
            seg.out_duration_sec = max(0.5, seg.orig_end_sec - seg.orig_start_sec)
            cursor += seg.out_duration_sec
        cropped_dur = cursor

    # Build remapped POI entries + extract numbered focus & annotated frames
    pois: list[dict[str, Any]] = []
    for idx, m in enumerate(kept, start=1):
        clip_t = _map_orig_to_out(m.focus_time_sec, segments)
        sp_start_clip = _map_orig_to_out(m.speech_start_sec, segments)
        sp_end_clip = _map_orig_to_out(m.speech_end_sec, segments)
        if sp_end_clip < sp_start_clip:
            sp_end_clip = sp_start_clip

        text = m.text.strip()
        if m.tone and m.tone != "auto":
            tone, tone_tags = m.tone, [m.tone]
        else:
            tone, tone_tags = classify_tone(text) if text else ("silent", ["silent"])

        mm = int(clip_t // 60)
        ss = int(clip_t % 60)
        frame_files: list[str] = []
        annotated_file: Optional[str] = None

        if session.video_path.exists():
            focus_name = f"{idx:02d}_{mm:02d}m{ss:02d}s_focus.jpg"
            focus_path = frames_dir / focus_name
            if extract_frame(session.video_path, m.focus_time_sec, focus_path):
                frame_files.append(f"frames/{focus_name}")
                if m.strokes:
                    ann_name = f"{idx:02d}_{mm:02d}m{ss:02d}s_annotated.png"
                    ann_path = _render_strokes(focus_path, m.strokes, frames_dir / ann_name)
                    if ann_path is not None:
                        annotated_file = f"frames/{ann_name}"

        pois.append(
            {
                "index": idx,
                "id": m.id,
                "source": m.source,
                "tone": tone,
                "tone_tags": tone_tags,
                "text": text,
                "clip_time_sec": clip_t,
                "clip_speech_start_sec": sp_start_clip,
                "clip_speech_end_sec": sp_end_clip,
                "orig_session_time_sec": round(m.focus_time_sec, 3),
                "frames": frame_files,
                "annotated_frame": annotated_file,
                "state": m.state or {},
            }
        )
        if on_progress:
            on_progress(idx + 1, len(kept) + 2)

    if out_mp4.exists():
        _embed_chapters(out_mp4, pois, cropped_dur)

    # Write markers.json (primary structured manifest)
    created_iso = datetime.now().isoformat(timespec="seconds")
    cropped_out_sec = max(0.0, session.duration_sec - cropped_dur)
    manifest = {
        "format": "single_clip_session_v1",
        "item_id": export_dir.name,
        "session_id": session.session_id,
        "created_at": created_iso,
        "project": session.project_name,
        "window_title": session.window_title,
        "video_file": "session.mp4" if out_mp4.exists() else None,
        "original_duration_sec": round(session.duration_sec, 2),
        "exported_duration_sec": round(cropped_dur, 2),
        "cropped_dead_time_sec": round(cropped_out_sec, 2),
        "kept_segments": [
            {
                "orig_start_sec": sg.orig_start_sec,
                "orig_end_sec": sg.orig_end_sec,
                "clip_start_sec": sg.out_start_sec,
                "clip_duration_sec": sg.out_duration_sec,
                "skipped_before_sec": round(sg.skipped_before_sec, 2),
            }
            for sg in segments
        ],
        "pois": pois,
    }
    (export_dir / "markers.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Write clean, scannable note.md with explicit cut boundaries so AI never loses continuity
    note_lines: list[str] = [
        f"# Playtest Feedback Session {export_dir.name}",
        "",
        f"- **Time:** {created_iso}",
        f"- **Project:** `{session.project_name}` (window: `{session.window_title}`)",
        f"- **Video:** `session.mp4` ({_fmt_sec(cropped_dur)} POI highlight reel; auto-cropped {_fmt_sec(cropped_out_sec)} of unmarked footage from {_fmt_sec(session.duration_sec)} original)"
        if out_mp4.exists()
        else "- **Video:** *(none)*",
        f"- **Points of Interest:** {len(pois)}",
        "- **Status:** `unread`",
        "",
        "## Points of Interest (in `session.mp4` order)",
        "",
    ]

    last_seg_idx = -1
    for poi in pois:
        # Check if a non-contiguous cut happened before this POI
        cur_seg_idx = next(
            (
                i
                for i, sg in enumerate(segments)
                if sg.out_start_sec - 0.5 <= poi["clip_time_sec"] <= sg.out_start_sec + sg.out_duration_sec + 0.5
            ),
            last_seg_idx,
        )
        if cur_seg_idx > last_seg_idx and last_seg_idx != -1 and cur_seg_idx >= 0:
            skip_s = segments[cur_seg_idx].skipped_before_sec
            if skip_s >= 1.0:
                note_lines.append(f"*— cut at `{_fmt_sec(segments[cur_seg_idx].out_start_sec)}` (skipped {_fmt_sec(skip_s)} of unmarked footage) —*")
                note_lines.append("")
        last_seg_idx = cur_seg_idx

        t_str = _fmt_sec(poi["clip_time_sec"])
        span_note = ""
        if poi["clip_speech_end_sec"] - poi["clip_speech_start_sec"] > 0.5:
            span_note = f" (speech `{_fmt_sec(poi['clip_speech_start_sec'])}–{_fmt_sec(poi['clip_speech_end_sec'])}`)"
        note_lines.append(f"### POI {poi['index']} — `{t_str}` `[{poi['tone']}]`{span_note}")
        quote = poi["text"] if poi["text"] else "*(pinpoint mark — inspect frame/clip)*"
        note_lines.append(f"> {quote}")
        note_lines.append("")

        if poi["annotated_frame"]:
            note_lines.append(f"- **Circle Annotation:** `{poi['annotated_frame']}`")
        for f in poi["frames"]:
            note_lines.append(f"- **Frame:** `{f}`")

        rb = poi["state"].get("roblox") if isinstance(poi["state"], dict) else None
        if isinstance(rb, dict) and rb:
            bits = [f"{k}: {rb[k]}" for k in ("JourneyStop", "Area", "Goal", "Health", "Position") if rb.get(k)]
            if bits:
                note_lines.append("- **Game State:** " + " | ".join(bits))
        note_lines.append("")

    (export_dir / "note.md").write_text("\n".join(note_lines), encoding="utf-8")

    if on_progress:
        on_progress(len(kept) + 2, len(kept) + 2)

    digest_path = generate_digest(target_root, only_unread=False)

    session.exported = True
    session.save()

    if not keep_raw_video:
        for p in (session.video_path, session.mic_wav_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError as exc:
                log.warning("Could not delete raw session file %s: %s", p, exc)

    log.info(
        "Exported single cropped session clip (%d POIs, %.1fs -> %.1fs) -> %s",
        len(pois),
        session.duration_sec,
        cropped_dur,
        export_dir,
    )
    return [export_dir], digest_path
