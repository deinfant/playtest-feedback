"""One-command setup script for Playtest Feedback Recorder (human or AI agent friendly).

Usage:
    python install.py                  # Full setup (venv, deps, Studio plugin, Claude skill, config, check)
    python install.py --plugin-only    # Only install/update the Roblox Studio plugin & Claude skill
    python install.py --cpu            # Force CPU-only install (skip NVIDIA CUDA wheel downloads)
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def has_nvidia_gpu() -> bool:
    smi = shutil.which("nvidia-smi")
    if not smi:
        return False
    try:
        res = subprocess.run([smi, "-L"], capture_output=True, text=True, timeout=5)
        return res.returncode == 0 and "GPU" in res.stdout
    except Exception:
        return False


def install_studio_plugin() -> Path | None:
    src = ROOT / "roblox" / "FeedbackBridge.lua"
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        print("[Studio Plugin] Skipped (LOCALAPPDATA not set — non-Windows OS).")
        return None
    plugins_dir = Path(local_app) / "Roblox" / "Plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    dest = plugins_dir / "FeedbackBridge.lua"
    shutil.copy2(src, dest)
    print(f"[Studio Plugin] Installed -> {dest}")
    return dest


def install_claude_skill() -> Path:
    src = ROOT / "skill" / "SKILL.md"
    dest_dir = Path.home() / ".claude" / "skills" / "feedback"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "SKILL.md"
    exports_path = (ROOT / "exports").as_posix()
    txt = src.read_text(encoding="utf-8").replace("<EXPORTS_DIR>", exports_path)
    dest.write_text(txt, encoding="utf-8")
    print(f"[Claude Skill]  Installed -> {dest} (exports={exports_path})")
    return dest


def ensure_config() -> Path:
    cfg = ROOT / "config.toml"
    example = ROOT / "config.example.toml"
    if cfg.exists():
        print(f"[Config]        Kept existing {cfg}")
        return cfg
    txt = example.read_text(encoding="utf-8")
    # Default projects_root to the parent of this repo if cloned alongside other projects
    parent_posix = ROOT.parent.as_posix()
    txt = txt.replace('projects_root = "~/robloxProjects"', f'projects_root = "{parent_posix}"')
    txt = txt.replace(
        'fallback_inbox = "~/robloxProjects/feedback/inbox/_unmatched"',
        f'fallback_inbox = "{(ROOT / "inbox" / "_unmatched").as_posix()}"',
    )
    cfg.write_text(txt, encoding="utf-8")
    print(f"[Config]        Created {cfg} from config.example.toml")
    return cfg


def setup_venv(force_cpu: bool = False) -> Path:
    venv_dir = ROOT / ".venv"
    venv_py = venv_dir / "Scripts" / "python.exe"
    uv = shutil.which("uv")

    if not venv_py.exists():
        print("[Venv]          Creating .venv...")
        if uv:
            subprocess.run([uv, "venv", str(venv_dir), "--python", "3.12"], check=True)
        else:
            subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

    use_gpu = (not force_cpu) and has_nvidia_gpu()
    req_lines = [
        ln.strip()
        for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    if not use_gpu:
        req_lines = [ln for ln in req_lines if not ln.startswith("nvidia-")]
        print("[Deps]          No NVIDIA GPU detected (or --cpu set) -> installing CPU-only Whisper deps.")
    else:
        print("[Deps]          NVIDIA GPU detected -> installing CUDA-accelerated Whisper deps.")

    if uv:
        cmd = [uv, "pip", "install", "--python", str(venv_py), *req_lines]
    else:
        cmd = [str(venv_py), "-m", "pip", "install", *req_lines]
    subprocess.run(cmd, check=True)
    return venv_py


def main() -> int:
    ap = argparse.ArgumentParser(description="Install Playtest Feedback Recorder")
    ap.add_argument("--plugin-only", action="store_true", help="Only install Studio plugin & Claude skill")
    ap.add_argument("--cpu", action="store_true", help="Skip NVIDIA CUDA wheels")
    args = ap.parse_args()

    print("=== Installing Playtest Feedback Recorder ===")
    ensure_config()
    install_studio_plugin()
    install_claude_skill()

    venv_py = ROOT / ".venv" / "Scripts" / "python.exe"
    if not args.plugin_only:
        venv_py = setup_venv(force_cpu=args.cpu)

    if venv_py.exists():
        print("\nRunning environment check...\n")
        subprocess.run([str(venv_py), str(ROOT / "feedback.py"), "check"])

    print("\nDone! Next steps:")
    print("  1. Make sure FFmpeg is installed (`winget install Gyan.FFmpeg` if `check` reported missing).")
    print("  2. Restart Roblox Studio (if open) so FeedbackBridge.lua loads in Plugins.")
    print("  3. Double-click start_feedback.vbs (or start_feedback.bat) — zero OBS setup needed!")
    print("     (Optional: set backend = \"obs\" in config.toml if you prefer OBS's replay buffer.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
