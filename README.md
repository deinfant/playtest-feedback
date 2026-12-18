# Playtest Feedback Recorder

Zero-interruption local playtest feedback recorder for Roblox Studio (and any other project).

## How It Works (Stay in Flow While Playing, Refine on a Fast Timeline After)

1. **Start Playtest** (double-click `start_feedback.vbs`, or click **`▶ Playtest`** on the corner pill):
   - Continuously records your screen (`ddagrab` + `h264_nvenc` GPU capture, ~50 MB RAM flat, crash-safe `.mkv` with **1-second keyframes**, auto CPU fallback on non-NVIDIA PCs — **no OBS needed**) + mic audio.
   - Corner pill stays tiny and out of your way: **`● 04:12 | S | Mark | ■ Stop & Review`**.
2. **Drop pins without breaking flow:**
   - Say **"note here"** (or **"note the raft is stuck on this house"** / **"mark"**) — Silero VAD + GPU `faster-whisper` transcribes in ~150 ms, blinks cyan, and drops a pin with live Roblox Studio `state.json`.
   - Or click **`Mark`** on the corner pill for an instant silent pin.
   - Roblox Studio deaths & stop changes also appear as subtle auto-event ticks on the timeline (via `FeedbackBridge.lua`).
3. **Click `■ Stop & Review` → Fast Timeline Review:**
   - Opens an in-process **PyAV** timeline scrubber (instant frame seeking + prefetched marker frames).
   - Click any pin or scrub the timeline (`-5s / -1s / .1s / Play`), **drag directly on any frame to circle**, edit/expand your note, set clip In/Out, promote Studio death ticks, or add new pins anywhere.
   - Click **`Export X Items -> Inbox`** → parallel FFmpeg `-c copy` cuts each kept clip (`clip.mp4` with synced mic audio, `frames/`, `annotated.png`, `transcript.json`, `state.json`, `note.md`, and `digest.md`) into `<project>/feedback/inbox/` and deletes the raw session `.mkv` once done.

## What Each Exported Item Contains

```text
<project>/feedback/inbox/2026-12-18_23-14-03/
  clip.mp4          fast stream-copied clip with synced mic audio + marker chapter
  transcript.json   note/transcript, tone tags, session timestamps & words
  frames/           00_focus.jpg (exact frame you pinned/circled) + annotated.png + deictic frames
  state.json        live Roblox Studio snapshot + last 30 logs + last 60s events
  note.md           quick skim summary for Claude
```

## Setup (Teammate or AI Agent)

Clone this repo next to your project folders and run:

```powershell
python install.py
```

`install.py` automatically:
1. Creates `.venv` and installs dependencies (CUDA GPU wheels if an NVIDIA GPU is present, otherwise CPU-only).
2. Creates your local `config.toml` from `config.example.toml` (gitignored so teammates don't overwrite each other).
3. Installs the universal Roblox Studio plugin to `%LOCALAPPDATA%\Roblox\Plugins\FeedbackBridge.lua`.
4. Installs the `/feedback` skill to `~/.claude/skills/feedback/SKILL.md`.
5. Runs `feedback.py check` to verify FFmpeg, PyAV, Mic, GPU/CPU, and RAM.

**Prerequisites (just FFmpeg — no OBS required!):**
- Install **FFmpeg** if not already on PATH (`winget install Gyan.FFmpeg`).
- Restart **Roblox Studio** once after `install.py` so `FeedbackBridge.lua` loads (toggleable in **Plugins -> Feedback Recorder**). Ensure **Allow HTTP Requests** is ON in Game Settings for live telemetry.

## Launch & Review

- Double-click **`start_feedback.vbs`** (silent tray + corner pill) or **`start_feedback.bat`** (console log).
- Reopen an unexported session anytime: tray → **Reopen Last Session Review**, or `.\.venv\Scripts\python.exe feedback.py review`.
- Review unread items in Claude with **`/feedback`**.
