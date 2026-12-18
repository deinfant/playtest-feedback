"""FFmpeg clip cutting, MP4 speech-start chapter marking, and deictic frame extraction."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger(__name__)


@dataclass
class WordTimestamp:
    word: str
    start: float  # seconds relative to speech start
    end: float
    probability: float = 1.0


@dataclass
class ExtractedFrame:
    filename: str
    path: Path
    clip_time_sec: float
    reason: str  # "speech_start" or "deictic:<word>" or "silent_mark"


def find_ffmpeg() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg not found on PATH.")
    if not ffprobe:
        ffprobe_candidate = Path(ffmpeg).with_name("ffprobe.exe")
        if ffprobe_candidate.exists():
            ffprobe = str(ffprobe_candidate)
        else:
            raise FileNotFoundError("ffprobe not found on PATH.")
    return ffmpeg, ffprobe


def probe_duration(video_path: Path) -> float:
    _, ffprobe = find_ffmpeg()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    return float(data["format"]["duration"])


def _build_ffmetadata(speech_start_sec: float, total_duration_sec: float) -> str:
    start_ms = max(0, int(round(speech_start_sec * 1000)))
    end_ms = max(start_ms + 100, int(round(total_duration_sec * 1000)))
    lines = [";FFMETADATA1"]
    if start_ms > 200:
        lines.extend(
            [
                "[CHAPTER]",
                "TIMEBASE=1/1000",
                "START=0",
                f"END={start_ms}",
                "title=Pre-roll",
            ]
        )
    lines.extend(
        [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            "title=Speech Start",
        ]
    )
    return "\n".join(lines) + "\n"


def _has_audio_stream(video_path: Path) -> bool:
    _, ffprobe = find_ffmpeg()
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode == 0 and bool(res.stdout.strip())


def cut_replay_clip(
    source_replay: Path,
    out_mp4: Path,
    keep_last_sec: float,
    speech_offset_from_end_sec: float,
    mic_wav: Optional[Path] = None,
) -> tuple[float, float]:
    """Trim source_replay to the last `keep_last_sec` seconds and save to `out_mp4`.

    Also embeds a 'Speech Start' chapter marker, and muxes `mic_wav` aligned to
    `speech_start_in_clip` when the source video has no audio track (e.g. FFmpeg ddagrab).
    Returns (clip_duration_sec, speech_start_in_clip_sec).
    """
    ffmpeg, _ = find_ffmpeg()
    total_dur = probe_duration(source_replay)
    trim_start = max(0.0, total_dur - keep_last_sec)
    clip_dur = max(0.1, total_dur - trim_start)
    speech_start_in_clip = max(0.0, min(clip_dur, clip_dur - speech_offset_from_end_sec))

    meta_path = out_mp4.with_suffix(".ffmeta")
    meta_path.write_text(_build_ffmetadata(speech_start_in_clip, clip_dur), encoding="utf-8")

    mux_mic = bool(mic_wav and mic_wav.exists() and not _has_audio_stream(source_replay))

    try:
        if mux_mic and mic_wav is not None:
            delay_ms = max(0, int(round(speech_start_in_clip * 1000)))
            cmd = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{trim_start:.3f}",
                "-i",
                str(source_replay),
                "-i",
                str(mic_wav),
                "-i",
                str(meta_path),
                "-filter_complex",
                f"[1:a]adelay={delay_ms}|{delay_ms},apad[aud]",
                "-map",
                "0:v:0",
                "-map",
                "[aud]",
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
                f"{trim_start:.3f}",
                "-i",
                str(source_replay),
                "-i",
                str(meta_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            # Fallback to quick re-encode if container/codec isn't MP4 stream-copy compatible
            log.warning("Stream-copy cut failed (%s); falling back to fast encode.", res.stderr.strip())
            cmd_reencode = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{trim_start:.3f}",
                "-i",
                str(source_replay),
                "-i",
                str(meta_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            subprocess.run(cmd_reencode, capture_output=True, text=True, check=True)
    finally:
        if meta_path.exists():
            meta_path.unlink(missing_ok=True)

    actual_dur = probe_duration(out_mp4)
    # Recompute exact speech start relative to actual resulting duration (stream copy aligns to keyframe)
    speech_start_actual = max(0.0, min(actual_dur, actual_dur - speech_offset_from_end_sec))
    return actual_dur, speech_start_actual


def extract_frame(video_path: Path, time_sec: float, out_image: Path) -> bool:
    ffmpeg, _ = find_ffmpeg()
    out_image.parent.mkdir(parents=True, exist_ok=True)
    t = max(0.0, time_sec)
    cmd = [
        ffmpeg,
        "-y",
        "-v",
        "error",
        "-ss",
        f"{t:.3f}",
        "-i",
        str(video_path),
        "-frames:v",
        "1",
        "-q:v",
        "2",
        str(out_image),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode == 0 and out_image.exists() and out_image.stat().st_size > 0


def _normalize_word(word: str) -> str:
    return re.sub(r"[^a-z0-9']+", "", word.lower())


def extract_item_frames(
    clip_path: Path,
    frames_dir: Path,
    clip_duration_sec: float,
    speech_start_sec: float,
    words: Iterable[WordTimestamp],
    deictic_words: Iterable[str],
    min_spacing_sec: float = 0.8,
    is_silent: bool = False,
) -> list[ExtractedFrame]:
    """Extract frame at speech start (or end for silent mark) plus frames at deictic words."""
    frames_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[ExtractedFrame] = []

    if is_silent:
        mark_t = max(0.0, clip_duration_sec - 0.3)
        out = frames_dir / "00_mark.jpg"
        if extract_frame(clip_path, mark_t, out):
            extracted.append(ExtractedFrame(out.name, out, mark_t, "silent_mark"))
        return extracted

    # 1. Always capture frame at start of speech
    start_t = max(0.0, min(clip_duration_sec - 0.05, speech_start_sec))
    start_img = frames_dir / "00_speech_start.jpg"
    if extract_frame(clip_path, start_t, start_img):
        extracted.append(ExtractedFrame(start_img.name, start_img, start_t, "speech_start"))

    # 2. Capture frame at each deictic word ("this", "here", "look", "that", etc.)
    target_set = {_normalize_word(w) for w in deictic_words if w}
    last_captured_t = -999.0
    idx = 1

    for wt in words:
        norm = _normalize_word(wt.word)
        if norm not in target_set:
            continue
        clip_t = max(0.0, min(clip_duration_sec - 0.05, speech_start_sec + wt.start))
        # Avoid duplicating speech_start frame if deictic word happens immediately at 0.0-0.5s
        if abs(clip_t - start_t) < 0.45:
            continue
        if clip_t - last_captured_t < min_spacing_sec:
            continue

        mm = int(clip_t // 60)
        ss = int(clip_t % 60)
        ms = int((clip_t - int(clip_t)) * 10)
        fname = f"{idx:02d}_{norm}_{mm:02d}m{ss:02d}s{ms}.jpg"
        out = frames_dir / fname
        if extract_frame(clip_path, clip_t, out):
            extracted.append(ExtractedFrame(fname, out, clip_t, f"deictic:{norm}"))
            last_captured_t = clip_t
            idx += 1

    return extracted
