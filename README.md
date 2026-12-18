# Playtest Feedback Recorder

Zero-effort local playtest feedback recorder for Roblox Studio (and any other project).

## How It Works

- **Built-in zero-OBS rolling video buffer** — uses FFmpeg's Windows GPU Desktop Duplication (`ddagrab` + `h264_nvenc`, auto-falling back to `libx264` on non-NVIDIA PCs) to keep a 60s rolling buffer in ~50 MB RAM with **zero OBS setup**, muxing your synced voice audio onto `clip.mp4`. *(Optional: switch `backend = "obs"` in `config.toml` if you prefer OBS's replay buffer.)*
- **Always-on corner pill** (no hotkeys to memorize or clash with Studio):
  - **`●` Status dot** — click to arm/disarm playtest mode (`grey` off, `green` armed, `red` listening, `amber` filing/low RAM, `cyan` filed)
  - **`S` badge** — lights up teal when Roblox Studio's `FeedbackBridge.lua` plugin is connected
  - **`Note / Circle`** — clicks **auto-pause Studio**, grab the current screen + 30s OBS replay, and open one unified box to **drag-circle on the frame + type a note**, then **auto-resume Studio** on Save/Cancel
  - **`Mark`** — one-click silent clip save
- **Hands-free voice** — while armed (`green`), just talk. Local Silero VAD + GPU `faster-whisper` transcribes your words, cuts `30s pre-roll + speech + 2s tail`, extracts frames at speech start + words like *"this"/"here"/"look"*, and drops a clickable 5-second **`Circle / Edit`** toast if you want to circle something too.
- **Universal Roblox Studio Plugin (`roblox/FeedbackBridge.lua`)** — installed once into `%LOCALAPPDATA%\Roblox\Plugins\`, works across **every** Roblox place automatically (no scripts added to your game!) for live `state.json` + auto-pause/resume.

## What Each Filed Item Contains

```text
<project>/feedback/inbox/2026-12-18_21-14-03/
  clip.mp4          30s pre-roll + speech + 2s tail (with "Speech Start" chapter marker)
  transcript.json   word-level timestamps aligned to clip.mp4 + tone tags
  frames/           00_speech_start.jpg + deictic frames + annotated.png (if circled)
  state.json        live Roblox Studio snapshot + last 30 logs + last 60s events
  note.md           quick skim summary for Claude
```

## Setup (Teammate or AI Agent)

Just clone this repo next to your project folders and run:

```powershell
python install.py
```

`install.py` automatically:
1. Creates `.venv` and installs dependencies (CUDA GPU wheels if NVIDIA GPU is present, otherwise CPU-only).
2. Creates your local `config.toml` from `config.example.toml` (gitignored so teammates don't overwrite each other).
3. Installs the universal Roblox Studio plugin to `%LOCALAPPDATA%\Roblox\Plugins\FeedbackBridge.lua`.
4. Installs the `/feedback` skill to `~/.claude/skills/feedback/SKILL.md`.
5. Runs `feedback.py check` to verify FFmpeg, Mic, GPU/CPU, RAM, and OBS.

**Prerequisites (just FFmpeg — no OBS needed!):**
- Install **FFmpeg** if not already on PATH (`winget install Gyan.FFmpeg`).
- Restart **Roblox Studio** once after `install.py` so `FeedbackBridge.lua` loads (toggleable in **Plugins -> Feedback Recorder**). Ensure **Allow HTTP Requests** is ON in Game Settings for telemetry/auto-pause.
- *(Optional)* If you prefer OBS's replay buffer (e.g. for full desktop game audio mixing), set `backend = "obs"` in `config.toml` and enable OBS Replay Buffer + WebSocket Server.

## Launch

- Double-click **`start_feedback.vbs`** (silent tray + corner pill) or **`start_feedback.bat`** (with console log).
- Closing from the tray icon stops **only** processes this tool started and writes `<project>/feedback/digest.md`.
- Review unread items in Claude with **`/feedback`**.
