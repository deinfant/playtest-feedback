"""Session digest generator: groups feedback items by stop/area and tone into digest.md."""

from __future__ import annotations

import collections
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


def _load_item(item_dir: Path) -> Optional[dict[str, Any]]:
    t_path = item_dir / "transcript.json"
    if not t_path.exists():
        return None
    try:
        tr = json.loads(t_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    s_path = item_dir / "state.json"
    st: dict[str, Any] = {}
    if s_path.exists():
        try:
            st = json.loads(s_path.read_text(encoding="utf-8"))
        except Exception:
            st = {}

    is_read = (item_dir / ".read").exists()
    roblox = st.get("roblox") if isinstance(st, dict) else None
    group = "General"
    if isinstance(roblox, dict):
        stop = roblox.get("JourneyStop") or roblox.get("Stop") or roblox.get("Area")
        if stop:
            group = str(stop)
    elif isinstance(st.get("window"), dict) and st["window"].get("title"):
        group = str(st["window"]["title"])[:48]

    return {
        "id": item_dir.name,
        "dir": item_dir,
        "group": group,
        "tone": tr.get("tone", "note"),
        "text": tr.get("text", ""),
        "is_silent": bool(tr.get("is_silent", False)),
        "created_at": tr.get("created_at", item_dir.name),
        "clip_duration_sec": tr.get("clip_duration_sec", 0.0),
        "speech_start_in_clip_sec": tr.get("speech_start_in_clip_sec", 0.0),
        "frames": tr.get("frames", []),
        "has_annotation": (item_dir / "frames" / "annotated.png").exists(),
        "is_read": is_read,
        "roblox": roblox or {},
    }


def generate_digest(
    inbox_dir: Path,
    item_dirs: Optional[list[Path]] = None,
    only_unread: bool = False,
    title: Optional[str] = None,
) -> Optional[Path]:
    """Write digest.md inside `inbox_dir.parent` (and a timestamped copy in `inbox_dir`)."""
    if not inbox_dir.exists():
        return None

    if item_dirs is None:
        candidates = sorted([p for p in inbox_dir.iterdir() if p.is_dir() and (p / "transcript.json").exists()])
    else:
        candidates = sorted([p for p in item_dirs if p.exists() and (p / "transcript.json").exists()])

    items = []
    for d in candidates:
        loaded = _load_item(d)
        if not loaded:
            continue
        if only_unread and loaded["is_read"]:
            continue
        items.append(loaded)

    if not items:
        return None

    now = datetime.now()
    tone_counts = collections.Counter(it["tone"] for it in items)
    by_group: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for it in items:
        by_group[it["group"]].append(it)

    lines: list[str] = [
        f"# {title or 'Playtest Feedback Digest'}",
        "",
        f"- **Generated:** {now.isoformat(timespec='seconds')}",
        f"- **Items:** {len(items)} ("
        + ", ".join(f"{k}: {v}" for k, v in tone_counts.most_common())
        + ")",
        f"- **Inbox:** `{inbox_dir}`",
        "",
    ]

    for group_name, group_items in by_group.items():
        lines.append(f"## {group_name} ({len(group_items)})")
        lines.append("")
        for it in group_items:
            rel = f"inbox/{it['id']}"
            status = "read" if it["is_read"] else "unread"
            quote = it["text"] if it["text"] else "*(silent mark)*"
            ann = " • **annotated**" if it["has_annotation"] else ""
            lines.append(f"### `{it['id']}` — `[{it['tone']}]` ({status}){ann}")
            lines.append(f"> {quote}")
            lines.append("")
            meta_bits = [f"clip: `{rel}/clip.mp4` ({it['clip_duration_sec']:.1f}s, speech @ {it['speech_start_in_clip_sec']:.1f}s)"]
            if it["frames"]:
                meta_bits.append(f"frames: {len(it['frames'])}")
            if it["has_annotation"]:
                meta_bits.append(f"circle: `{rel}/frames/annotated.png`")
            rb = it["roblox"]
            if rb.get("Area"):
                meta_bits.append(f"Area: {rb['Area']}")
            if rb.get("Health") is not None:
                meta_bits.append(f"HP: {rb['Health']}")
            if rb.get("Position"):
                meta_bits.append(f"Pos: {rb['Position']}")
            lines.append("- " + " | ".join(meta_bits))
            lines.append("")

    content = "\n".join(lines)
    latest_digest = inbox_dir.parent / "digest.md"
    latest_digest.parent.mkdir(parents=True, exist_ok=True)
    latest_digest.write_text(content, encoding="utf-8")

    return latest_digest
