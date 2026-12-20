# Playtest Feedback Recorder

Lightweight local playtest recorder + fast timeline reviewer for Roblox Studio (and any other Windows app). No OBS required.

## How It Works

1. **Launch idle** (double-click `start_feedback.vbs`, or `start_feedback.bat` for logs):
   - Boots into **`Ready`** mode (does **not** auto-record while you're still prepping; pass `--armed` to auto-start).
   - Corner pill stays always-on-top: **`● | S | Ready | ▶ Playtest`**
     - Click **`●`** (green/grey dot) anytime to **mute / unmute your mic** (shows a red slash when muted; keeps `mic.wav` time-aligned with silence).
     - **`S`** lights up teal when Roblox Studio's `FeedbackBridge.lua` plugin is connected.
2. **Record your playtest** (click **`▶ Playtest`**):
   - Streams continuous GPU screen capture (`ddagrab` + `h264_nvenc`, ~50 MB RAM flat, crash-safe `.mkv` with **1-second keyframes**, automatic CPU fallback on non-NVIDIA PCs) + `mic.wav`.
   - Talk naturally (optional — a live caption strip shows `🎙 Listening... → ✓ "<text>"`), click **`Mark`** for split-second pins, or stay muted and mark everything after.
   - Roblox Studio deaths & stop changes also appear as subtle auto-event ticks on the timeline.
3. **Click `■ Stop & Review` → Fast Timeline Review:**
   - **Smooth playback & scrubbing:** real-time sequential PyAV playback (**`Space`** or `▶ Play`), continuous exact-frame dragging, **`←`/`→`** or **`,`/`.`** (`<`/`>`) for **1-frame stepping**, and **`Shift+←`/`→`** for **1-second jumps**.
   - **Circle & dictate directly on frames:** drag on any frame to draw red circles (automatically creates a new pin if you're not on an existing pin — never moves/overwrites old pins), type notes (with `Ctrl+Backspace` word delete), or click **`🎤 Dictate`** (local GPU `faster-whisper` `medium.en`) to speak a note straight into the box.
   - **Draggable docking:** resize the horizontal/vertical split dividers to make the video as large as you want; circles auto-scale with the frame.
   - **One auto-cropped clip export:** edit or keep the auto-generated unique name (e.g. `1220_amber-fox`) and click **`Export 1 Clip`**. All unmarked dead time is auto-cropped out into one compact `session.mp4` inside `exports/<name>/`, the name is auto-copied to your clipboard, and the review window **stays open** so you can keep editing & re-exporting (raw `.mkv` cleanup happens only when you close the window).
4. **Point any AI session to it:**
   - In any project chat, just say **`/feedback 1220_amber-fox`** (or `/feedback latest`).

## Export Layout (`exports/<session-name>/`)

```text
exports/1220_amber-fox/
  session.mp4                 ONE auto-cropped POI highlight clip + synced mic audio + MP4 chapters
  note.md                     All POIs in order with exact timestamps, cut markers, game state & frames
  markers.json                Machine-readable POIs + cut map + Roblox state snapshots
  frames/
    01_00m10s_focus.jpg       Exact frame you pinned/scrubbed to
    01_00m10s_annotated.png   Your red circle annotation
```

## Setup (Teammate or AI Agent)

Clone this repo and run:

```powershell
python install.py
```

`install.py` automatically:
1. Creates `.venv` and installs dependencies (CUDA GPU wheels if an NVIDIA GPU is present, otherwise CPU-only).
2. Creates your local `config.toml` from `config.example.toml`.
3. Installs the universal Roblox Studio plugin to `%LOCALAPPDATA%\Roblox\Plugins\FeedbackBridge.lua`.
4. Installs the `/feedback` skill to `~/.claude/skills/feedback/SKILL.md` pointing straight at your local `exports/` folder.
5. Runs `feedback.py check` to verify FFmpeg, PyAV, Mic, GPU/CPU, and RAM.

**Prerequisites (just FFmpeg — no OBS required!):**
- Install **FFmpeg** if not already on PATH (`winget install Gyan.FFmpeg`).
- Restart **Roblox Studio** once after `install.py` so `FeedbackBridge.lua` loads (toggleable in **Plugins -> Feedback Recorder**; turn on **Allow HTTP Requests** in Game Settings for live telemetry).
