"""CLI entry point for the Playtest Feedback Recorder.

Usage:
    python feedback.py                   # Start idle corner pill (click '▶ Playtest' when ready)
    python feedback.py run --armed       # Auto-start recording immediately on launch
    python feedback.py review [dir]      # Reopen Timeline Review for latest (or specified) session
    python feedback.py check             # Diagnose FFmpeg, PyAV, GPU, VAD, mic, RAM, and config
    python feedback.py digest            # Generate digest.md for exports/
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from feedback_recorder.app import run_app, sync_session_speech_spans  # noqa: E402
from feedback_recorder.config import load_config  # noqa: E402
from feedback_recorder.digest import generate_digest  # noqa: E402
from feedback_recorder.media_processor import find_ffmpeg  # noqa: E402
from feedback_recorder.ram_guard import get_memory_snapshot  # noqa: E402
from feedback_recorder.session_model import PlaytestSession  # noqa: E402
from feedback_recorder.timeline_review import open_timeline_review  # noqa: E402
from feedback_recorder.voice_trigger import LocalTranscriber, register_cuda_dll_dirs, resolve_input_device  # noqa: E402
from feedback_recorder.window_router import route_project  # noqa: E402


def cmd_check(cfg_path: str | None) -> int:
    cfg = load_config(cfg_path)
    ok = True
    print("=== Playtest Feedback Recorder — Environment Check ===")

    # 1. RAM
    mem = get_memory_snapshot()
    print(
        f"[RAM]     Free: {mem.avail_phys_gb:.1f} / {mem.total_phys_gb:.1f} GB "
        f"(commit headroom {mem.avail_commit_gb:.1f} GB, load {mem.memory_load_pct}%)"
    )

    # 2. FFmpeg & PyAV (for instant timeline scrubbing)
    try:
        ff, fp = find_ffmpeg()
        print(f"[FFmpeg]  OK -> {ff}")
    except Exception as exc:
        print(f"[FFmpeg]  FAIL -> {exc}")
        ok = False
    try:
        import av

        print(f"[PyAV]    OK -> v{av.__version__} (in-process fast timeline scrubbing)")
    except Exception as exc:
        print(f"[PyAV]    FAIL -> {exc}")
        ok = False

    # 3. GPU / CUDA / faster-whisper
    register_cuda_dll_dirs()
    try:
        import ctranslate2

        n_cuda = ctranslate2.get_cuda_device_count()
        print(f"[CUDA]    OK -> {n_cuda} CUDA device(s) visible to CTranslate2 (model={cfg.whisper.model})")
    except Exception as exc:
        print(f"[CUDA]    WARN -> {exc} (will fall back to CPU)")

    # 4. Silero VAD ONNX
    try:
        from feedback_recorder.voice_trigger import StreamingSileroVAD

        vad = StreamingSileroVAD()
        import numpy as np

        p = vad.prob(np.zeros(512, dtype=np.float32))
        print(f"[VAD]     OK -> Silero ONNX loaded (silence prob={p:.4f})")
    except Exception as exc:
        print(f"[VAD]     FAIL -> {exc}")
        ok = False

    # 5. Microphone
    try:
        idx, name = resolve_input_device(cfg.audio.device_name)
        print(f"[Mic]     OK -> [{idx}] {name}")
    except Exception as exc:
        print(f"[Mic]     FAIL -> {exc}")
        ok = False

    # 6. Video backend
    print(
        f"[Video]   Backend: ffmpeg continuous session MKV (1s keyframes @ "
        f"{cfg.recorder.fps}fps, encoder={cfg.recorder.encoder}, no OBS required!)"
    )

    # 7. Active window routing
    routed = route_project(cfg)
    print(f"[Router]  Active window: {routed.window.title!r} ({routed.window.process_name})")
    print(f"[Router]  Routed to: {routed.name} -> {routed.inbox_dir} (via {routed.matched_by})")
    print(f"[Roblox]  Telemetry endpoint: http://localhost:{cfg.roblox.telemetry_port}/telemetry")
    return 0 if ok else 1


def cmd_digest(cfg_path: str | None, project_name: str | None, only_unread: bool) -> int:
    cfg = load_config(cfg_path)
    inbox: Path = cfg.config_path.parent / "exports"
    if project_name:
        for rule in cfg.projects:
            if rule.name.lower() == project_name.lower():
                inbox = rule.path / cfg.general.inbox_subpath
                break
        else:
            cand = cfg.general.projects_root / project_name / cfg.general.inbox_subpath
            if cand.exists():
                inbox = cand

    out = generate_digest(inbox, only_unread=only_unread)
    if out:
        print(f"Wrote digest -> {out}")
        return 0
    print(f"No items found in {inbox}")
    return 1


def cmd_review(cfg_path: str | None, session_dir_str: str | None) -> int:
    cfg = load_config(cfg_path)
    if session_dir_str:
        sdir = Path(session_dir_str)
    else:
        sroot = cfg.config_path.parent / "sessions"
        candidates = (
            sorted([p for p in sroot.iterdir() if p.is_dir() and (p / "session.json").exists()], reverse=True)
            if sroot.exists()
            else []
        )
        sdir = next((c for c in candidates if (c / "session.mkv").exists()), None)
        if sdir is None:
            print(f"No recorded session with session.mkv found in {sroot}")
            return 1
    session = PlaytestSession.load(sdir)
    if not any(m.source == "voice" for m in session.markers) and session.mic_wav_path.exists():
        print("Syncing speech from mic.wav onto timeline...")
        tr = LocalTranscriber(cfg.whisper)
        n = sync_session_speech_spans(cfg, tr, session)
        print(f"Aligned {n} speech spans.")
    print(f"Opening Timeline Review for {session.session_id} ({len(session.markers)} pins)...")
    open_timeline_review(parent=None, cfg=cfg, session=session)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Playtest Feedback Recorder")
    parser.add_argument("--config", default=None, help="Path to config.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose debug logging")
    sub = parser.add_subparsers(dest="cmd")

    p_run = sub.add_parser("run", help="Run the tray app + corner pill (starts idle; click Playtest to record)")
    p_run.add_argument("--armed", action="store_true", help="Auto-start recording immediately on launch")
    p_run.add_argument("--disarmed", action="store_true", help="Start idle (default, kept for compatibility)")
    p_run.add_argument("--no-obs", action="store_true", help="Run without OBS (audio/transcript/state only)")

    sub.add_parser("check", help="Check FFmpeg, PyAV, CUDA, VAD, mic, RAM, and config")

    p_dig = sub.add_parser("digest", help="Generate digest.md for exports/ or a project inbox")
    p_dig.add_argument("--project", default=None, help="Optional project name (defaults to exports/)")
    p_dig.add_argument("--unread", action="store_true", help="Include only unread items")

    p_rev = sub.add_parser("review", help="Open fast Timeline Review for a recorded playtest session")
    p_rev.add_argument("session_dir", nargs="?", default=None, help="Path to session folder (defaults to latest)")

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    cmd = args.cmd or "run"
    if cmd == "check":
        return cmd_check(args.config)
    if cmd == "review":
        return cmd_review(args.config, args.session_dir)
    if cmd == "digest":
        return cmd_digest(args.config, args.project, args.unread)

    start_armed = bool(getattr(args, "armed", False)) and not getattr(args, "disarmed", False)
    no_obs = getattr(args, "no_obs", False)
    run_app(config_path=args.config, start_armed=start_armed, no_obs=no_obs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
