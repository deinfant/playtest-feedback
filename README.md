# Playtest Feedback Recorder

Zero-interruption local playtest feedback recorder for Roblox Studio (and any other project).

## How It Works

1. **Start Playtest** (double-click `start_feedback.vbs`, or click **`▶ Playtest`** on the corner pill):
   - Streams continuous GPU screen capture (`ddagrab` + `h264_nvenc`, ~50 MB RAM flat, crash-safe `.mkv` with **1-second keyframes**, auto CPU fallback on non-NVIDIA PCs — **no OBS needed**) + `mic.wav`.
   - Corner pill stays tiny: **`● 04:12 (3) | S | Mark | ■ Stop & Review`**.
2. **Talk naturally (or click `Mark` for exact pinpoint moments):**
   - No start word required — a live status strip right under the pill shows **`🎙 Listening...` → `✓ "<what it heard>"`** so you always know it registered.
   - Click **`Mark`** anytime for a split-second manual pinpoint.
   - Roblox Studio deaths & stop changes also appear as subtle auto-event ticks on the timeline (via `FeedbackBridge.lua`).
3. **Click `■ Stop & Review` → Fast Resizable Timeline Review:**
   - Runs a ~1s GPU Whisper pass over `mic.wav` to place **cyan speech commentary spans** directly onto the timeline synced to the footage (alongside your **green manual pins**).
   - **Zero-lag 60fps dragging:** pre-decodes all 1-second keyframes in the background (`skip_frame="NONKEY"`) for `< 1 ms` scrubbing while dragging, refining to the exact frame asynchronously on release.
   - **Draggable split panes (zero dead space):** drag the horizontal/vertical dividers to make the video as huge as you want; circles auto-scale with the frame.
   - **Unique Session Name + One Cropped Clip Export:** edit or keep the auto-generated unique name (e.g. `1218_amber-fox`) and click **`Export 1 Clip`**. All unmarked dead time is **auto-cropped out**, exporting ONE compact `session.mp4` into `exports/<session-name>/` and **auto-copying the session name to your clipboard**!
4. **Point any AI session to it:**
   - In any project chat, just say **`/feedback 1218_amber-fox`** (or `/feedback latest`) — works across every project without configuring place-to-folder mappings!

## Export Layout (`exports/<session-name>/`)

```text
exports/1218_amber-fox/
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
