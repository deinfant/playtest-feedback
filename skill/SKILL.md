---
name: feedback
description: Review playtest feedback sessions by unique name (e.g. `/feedback amber-fox` or `/feedback latest`) from the central exports directory, inspect circled frames, notes, game state, and auto-cropped session.mp4, propose actions vs open questions, and mark reviewed sessions as read.
---

# /feedback — Playtest Feedback Review Workflow

Use this skill whenever the user invokes `/feedback`, gives a session name (e.g. `1218_amber-fox` or `amber-fox`), or asks to review playtest feedback.

## 1. Locate the exported session

All exported playtest sessions live in the central feedback exports directory:
- `<EXPORTS_DIR>` (default: `<feedback-repo>/exports/`)

How to find the target session:
1. **If the user gave a session name or partial slug** (e.g. `amber-fox`, `boss-indicators`):
   - Match any folder inside `<EXPORTS_DIR>` whose name contains that text (case-insensitive).
2. **If no name was given** (e.g. `/feedback` or `/feedback latest`):
   - Check `<EXPORTS_DIR>/digest.md` (if present), or pick the newest unread session folder in `<EXPORTS_DIR>` (folders without a `.read` file).

## 2. Inspect the session folder

Each folder (`<EXPORTS_DIR>/<session-name>/`) contains ONE auto-cropped highlight clip (`session.mp4`, all unmarked dead air removed, MP4 chapters at each POI), plus `note.md`, `markers.json`, and numbered `frames/`:

1. Read `note.md` first — lists every Point of Interest in chronological order with its exact timestamp in `session.mp4`, cut jump notes, tone, transcript/note, Roblox game state summary, and frame files.
2. Read `markers.json` if you need detailed Roblox logs, 60s events, or exact cut boundaries.
3. Inspect key images in `frames/`:
   - **Always** view every `*_annotated.png` (the owner circled the exact issue!).
   - View `*_focus.jpg` for visual POIs.
4. **When frames + words aren't enough** (animation timing, hit-reg, combat feel, motion):
   - Send `session.mp4` (already cropped to ONLY POI footage!) with the POI timestamps from `note.md` to a video-capable model (e.g. Codex / GPT-6.3 Astra).

## 3. Present a crisp, grouped action plan (ask before building)

Group related POIs cleanly:
1. **Praise / What to Keep (`[praise]`):** briefly note what felt great.
2. **Clear Fixes (will do once confirmed):** table of **POI & Timestamp** | **What you said + frame/state** | **What I'll do**.
3. **Open Design Questions:** anything changing rules/scope — put a **recommended option** first.
4. **Bare Pins (`[silent]`):** show the frame/timestamp and ask what felt off there.

## 4. Mark as read

After reviewing (or once the user confirms triage):
- Create an empty `.read` file inside `<EXPORTS_DIR>/<session-name>/.read`.
- Update `- **Status:** \`unread\`` → `- **Status:** \`read\`` in `note.md`.
