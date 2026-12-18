---
name: feedback
description: Review unread playtest feedback sessions (auto-cropped single session.mp4 with POIs, notes, circled frames, and Roblox game state) from the current project's feedback/inbox folder, group repeats, propose actions vs open questions, and mark reviewed items as read.
---

# /feedback — Playtest Feedback Review Workflow

Use this skill whenever the user invokes `/feedback` or asks to review playtest feedback.

## 1. Locate unread sessions

1. Check `<current-project>/feedback/digest.md` first (if present) for a grouped overview of all POIs.
2. Scan `<current-project>/feedback/inbox/` for timestamped session folders (`YYYY-MM-DD_HH-MM-SS/`).
3. A folder is **unread** if it does **not** contain a `.read` marker file.
   - Also check `<feedback-repo>/inbox/_unmatched/` if the current project's inbox has nothing new.

## 2. Inspect each unread session folder

Each session folder contains ONE auto-cropped highlight clip (`session.mp4`, with all dead time removed and MP4 chapters at each POI), plus `note.md`, `markers.json`, and numbered `frames/`:

1. Read `note.md` first — gives every POI in chronological order with its exact timestamp inside `session.mp4`, cut jump notes, tone, transcript/note, Roblox game state summary, and frame filenames.
2. Read `markers.json` if you need detailed Roblox logs, recent 60s events, or exact segment cut boundaries.
3. Inspect key images in `frames/`:
   - **Always** view any `*_annotated.png` (the owner drew a red circle pointing right at the issue!).
   - View `*_focus.jpg` for visual POIs.
4. **When frames + words aren't enough** (animation timing, combat feel, hit-reg, motion):
   - Send `session.mp4` (already auto-cropped to ONLY POI footage!) along with the POI timestamps from `note.md` to a video-capable model (e.g. Codex / GPT-6.3 Astra).

## 3. Present a crisp, grouped action plan (ask before building)

Group duplicate or related POIs (by stop/system and tone). Keep it concise:

1. **Praise / What to Keep (`[praise]`):** briefly note what felt great so future edits preserve it.
2. **Clear Fixes (will do once confirmed):** table mapping:
   - **POI & Timestamp** (e.g. `POI 1 @ 00:10.0`, stop/area)
   - **What you said** (short quote + what the circled frame/state showed)
   - **What I'll do** (concrete fix)
3. **Open Design Questions (need your call):** anything that changes rules of play, scope, or tradeoffs — put a **recommended option** first.
4. **Bare Pins (`[silent]`):** show the frame/timestamp and ask what felt off there.

## 4. Mark reviewed sessions as read

After presenting the review (or once the user confirms triage):
- Create an empty `.read` file inside each reviewed session folder (`<session_dir>/.read`).
- Update `- **Status:** \`unread\`` to `- **Status:** \`read\`` in `note.md`.
- Regenerate the digest if helpful:
  ```powershell
  <feedback-repo>\.venv\Scripts\python.exe <feedback-repo>\feedback.py digest --project <project-name>
  ```
