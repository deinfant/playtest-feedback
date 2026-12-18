---
name: feedback
description: Review unread playtest feedback items (clips, transcripts, deictic frames, circle annotations, and Roblox game state) from the current project's feedback/inbox folder, group repeats, propose actions vs open questions, and mark reviewed items as read.
---

# /feedback — Playtest Feedback Review Workflow

Use this skill whenever the user invokes `/feedback` or asks to review playtest feedback items.

## 1. Locate the project's inbox

1. Check `<current-project>/feedback/digest.md` first (if present) for a grouped overview of the latest playtest session.
2. Scan `<current-project>/feedback/inbox/` for timestamped item folders (`YYYY-MM-DD_HH-MM-SS/`).
3. An item is **unread** if it does **not** contain a `.read` marker file.
   - If the user asks to review all items (or a specific timestamp), include read ones too; otherwise focus on unread items.
   - Also check `<feedback-repo>/inbox/_unmatched/` if the current project's inbox has nothing new.

## 2. Inspect each unread item efficiently

For each unread item folder:
1. Read `note.md` first (fast skim: timestamp, tone, transcript, Roblox state summary, and frame list).
2. Read `state.json` if there are recent game events, logs, or position/stop details relevant to the complaint (e.g., "why did I die there?").
3. Inspect key images in `frames/`:
   - **Always** view `frames/annotated.png` if it exists (the owner circled something!).
   - View `frames/00_speech_start.jpg` and any deictic frames (`01_this_*.jpg`, `02_here_*.jpg`, `03_look_*.jpg`) when the transcript points at something visual.
4. **When words + frames aren't enough** (motion, timing, animation feel, combat hit-reg, audio):
   - Open or send `clip.mp4` to a video-capable model (e.g. Codex / GPT-6.3 Astra) along with the transcript and `speech_start_in_clip_sec` from `transcript.json` so it focuses right on the moment.

## 3. Present a crisp, grouped action plan (ask before building)

Group duplicate or related items (by stop/system and tone). Keep it concise and structured:

1. **Praise / What to Keep (`[praise]`):** briefly note what felt great so future edits don't break it.
2. **Clear Fixes (will do once confirmed):** table mapping:
   - **Item(s) & Location** (ID, stop/area)
   - **What you said** (short quote + what the frame/state showed)
   - **What I'll do** (concrete fix)
3. **Open Design Questions (need your call):** anything that changes rules of play, scope, or tradeoffs — state a **recommended option** first.
4. **Silent Marks (`[silent]`):** show the frame/timestamp and ask what felt off there.

## 4. Mark items as read

After presenting the review (or once the user confirms triage):
- Create an empty `.read` file inside each reviewed item directory (`<item_dir>/.read`).
- Update `- **Status:** \`unread\`` to `- **Status:** \`read\`` in `note.md`.
- Regenerate the digest if helpful:
  ```powershell
  <feedback-repo>\.venv\Scripts\python.exe <feedback-repo>\feedback.py digest --project <project-name>
  ```
