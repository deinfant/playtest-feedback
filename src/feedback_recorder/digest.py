"""Session digest generator: summarizes single-clip POI sessions (markers.json) & legacy items into digest.md."""

from __future__ import annotations

import collections
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


def _fmt_sec(sec: float) -> str:
    sec = max(0.0, sec)
    m = int(sec // 60)
    s = sec % 60
    return f"{m:02d}:{s:04.1f}"


def _load_entries(item_dir: Path) -> list[dict[str, Any]]:
    """Load POI entries from either a single-clip session (markers.json) or legacy item (transcript.json)."""
    is_read = (item_dir / ".read").exists()

    # 1. Single-clip session format (markers.json)
    m_path = item_dir / "markers.json"
    if m_path.exists():
        try:
            manifest = json.loads(m_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        entries: list[dict[str, Any]] = []
        win_title = str(manifest.get("window_title") or "")[:48]
        vid = manifest.get("video_file") or "session.mp4"
        exp_dur = float(manifest.get("exported_duration_sec", 0.0))
        for poi in manifest.get("pois", []):
            st = poi.get("state") or {}
            rb = st.get("roblox") if isinstance(st, dict) else None
            group = "General"
            if isinstance(rb, dict):
                stop = rb.get("JourneyStop") or rb.get("Stop") or rb.get("Area")
                if stop:
                    group = str(stop)
            elif win_title:
                group = win_title
            entries.append(
                {
                    "id": f"{item_dir.name}#POI-{poi.get('index', 1)}",
                    "folder": item_dir.name,
                    "group": group,
                    "tone": poi.get("tone", "note"),
                    "text": poi.get("text", ""),
                    "clip_file": vid,
                    "clip_duration_sec": exp_dur,
                    "poi_time_sec": float(poi.get("clip_time_sec", 0.0)),
                    "frames": poi.get("frames", []),
                    "annotated_frame": poi.get("annotated_frame"),
                    "is_read": is_read,
                    "roblox": rb or {},
                }
            )
        return entries

    # 2. Legacy single-item format (transcript.json)
    t_path = item_dir / "transcript.json"
    if not t_path.exists():
        return []
    try:
        tr = json.loads(t_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    s_path = item_dir / "state.json"
    st: dict[str, Any] = {}
    if s_path.exists():
        try:
            st = json.loads(s_path.read_text(encoding="utf-8"))
        except Exception:
            st = {}

    rb = st.get("roblox") if isinstance(st, dict) else None
    group = "General"
    if isinstance(rb, dict):
        stop = rb.get("JourneyStop") or rb.get("Stop") or rb.get("Area")
        if stop:
            group = str(stop)
    elif isinstance(st.get("window"), dict) and st["window"].get("title"):
        group = str(st["window"]["title"])[:48]

    ann_file = "frames/annotated.png" if (item_dir / "frames" / "annotated.png").exists() else None
    return [
        {
            "id": item_dir.name,
            "folder": item_dir.name,
            "group": group,
            "tone": tr.get("tone", "note"),
            "text": tr.get("text", ""),
            "clip_file": "clip.mp4",
            "clip_duration_sec": float(tr.get("clip_duration_sec", 0.0)),
            "poi_time_sec": float(tr.get("speech_start_in_clip_sec", 0.0)),
            "frames": [f["file"] for f in tr.get("frames", []) if isinstance(f, dict) and "file" in f],
            "annotated_frame": ann_file,
            "is_read": is_read,
            "roblox": rb or {},
        }
    ]


def generate_digest(
    inbox_dir: Path,
    item_dirs: Optional[list[Path]] = None,
    only_unread: bool = False,
    title: Optional[str] = None,
) -> Optional[Path]:
    """Write digest.md inside `inbox_dir.parent` summarizing all sessions & POIs."""
    if not inbox_dir.exists():
        return None

    if item_dirs is None:
        candidates = sorted(
            [
                p
                for p in inbox_dir.iterdir()
                if p.is_dir() and ((p / "markers.json").exists() or (p / "transcript.json").exists())
            ]
        )
    else:
        candidates = sorted(
            [p for p in item_dirs if p.exists() and ((p / "markers.json").exists() or (p / "transcript.json").exists())]
        )

    items: list[dict[str, Any]] = []
    for d in candidates:
        for entry in _load_entries(d):
            if only_unread and entry["is_read"]:
                continue
            items.append(entry)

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
        f"- **Points of Interest:** {len(items)} ("
        + ", ".join(f"{k}: {v}" for k, v in tone_counts.most_common())
        + ")",
        f"- **Inbox:** `{inbox_dir}`",
        "",
    ]

    for group_name, group_items in by_group.items():
        lines.append(f"## {group_name} ({len(group_items)})")
        lines.append("")
        for it in group_items:
            rel = f"inbox/{it['folder']}"
            status = "read" if it["is_read"] else "unread"
            quote = it["text"] if it["text"] else "*(pinpoint mark)*"
            ann = " • **circled**" if it["annotated_frame"] else ""
            lines.append(f"### `{it['id']}` — `[{it['tone']}]` ({status}){ann}")
            lines.append(f"> {quote}")
            lines.append("")
            meta_bits = [
                f"video: `{rel}/{it['clip_file']}` @ `{_fmt_sec(it['poi_time_sec'])}` (total {it['clip_duration_sec']:.1f}s)"
            ]
            if it["annotated_frame"]:
                meta_bits.append(f"circle: `{rel}/{it['annotated_frame']}`")
            elif it["frames"]:
                meta_bits.append(f"frame: `{rel}/{it['frames'][0]}`")
            rb = it["roblox"]
            if rb.get("Area"):
                meta_bits.append(f"Area: {rb['Area']}")
            if rb.get("Health") is not None:
                meta_bits.append(f"HP: {rb['Health']}")
            if rb.get("Position"):
                meta_bits.append(f"Pos: {rb['Position']}")
            lines.append("- " + " | ".join(meta_bits))
            lines.append("")

    latest_digest = inbox_dir.parent / "digest.md"
    latest_digest.parent.mkdir(parents=True, exist_ok=True)
    latest_digest.write_text("\n".join(lines), encoding="utf-8")
    return latest_digest
