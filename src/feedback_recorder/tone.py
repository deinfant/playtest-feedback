"""Lightweight tone classifier for playtest feedback transcripts.

Tags items as problem / praise / idea / question / note so positive moments
are preserved alongside bugs and suggestions.
"""

from __future__ import annotations

import re

PRAISE_PATTERNS = [
    r"\blove\b",
    r"\bfelt great\b",
    r"\bfeels? (really )?(good|great|nice|clean|smooth|awesome|satisfying|fun)\b",
    r"\bso good\b",
    r"\bawesome\b",
    r"\bamazing\b",
    r"\bclean\b",
    r"\bkeep this\b",
    r"\bkeep that\b",
    r"\bnailed it\b",
    r"\bsick\b",
    r"\bcool\b",
    r"\bperfect\b",
    r"\bfun\b",
    r"\bactually nice\b",
]

PROBLEM_PATTERNS = [
    r"\bbug\b",
    r"\bbroken\b",
    r"\bstuck\b",
    r"\bglitch",
    r"\bweird\b",
    r"\boff\b",
    r"\bwrong\b",
    r"\bclip(ping|ped|s)?\b",
    r"\bfloating\b",
    r"\bmissing\b",
    r"\bdidn'?t (work|trigger|spawn|play|show|hit|register)\b",
    r"\bdoesn'?t (work|trigger|spawn|play|show|hit|register)\b",
    r"\bcan'?t\b",
    r"\bwon'?t\b",
    r"\btoo (hard|easy|slow|fast|loud|quiet|dark|bright|long|short|close|far|cluttered)\b",
    r"\bnot enough\b",
    r"\bdied\b",
    r"\binstant(ly)? kill",
    r"\bsoftlock",
    r"\bcrash",
    r"\blag(ging|gy|s)?\b",
    r"\bannoying\b",
    r"\bconfusing\b",
    r"\bhard to (see|read|tell)\b",
    r"\bfix\b",
    r"\bshouldn'?t\b",
    r"\bhate\b",
    r"\bawkward\b",
    r"\bjanky\b",
]

IDEA_PATTERNS = [
    r"\bwhat if\b",
    r"\bmaybe we (could|should)\b",
    r"\bmaybe add\b",
    r"\bidea\b",
    r"\bwould be (cool|nice|fun|better)\b",
    r"\bcould we\b",
    r"\bwe should\b",
    r"\badd a\b",
    r"\btry making\b",
    r"\bmake it so\b",
    r"\bsuggestion\b",
]

QUESTION_PATTERNS = [
    r"\bwhy did\b",
    r"\bwhy is\b",
    r"\bhow did\b",
    r"\bwhat happened\b",
    r"\bwhat is that\b",
    r"\bis that supposed to\b",
    r"\?$",
]


def classify_tone(text: str) -> tuple[str, list[str]]:
    """Return (primary_tone, all_matched_tags)."""
    cleaned = text.strip().lower()
    if not cleaned:
        return "silent", ["silent"]

    scores = {
        "problem": sum(1 for p in PROBLEM_PATTERNS if re.search(p, cleaned)),
        "praise": sum(1 for p in PRAISE_PATTERNS if re.search(p, cleaned)),
        "idea": sum(1 for p in IDEA_PATTERNS if re.search(p, cleaned)),
        "question": sum(1 for p in QUESTION_PATTERNS if re.search(p, cleaned)),
    }

    tags = [k for k, v in scores.items() if v > 0]
    if not tags:
        return "note", ["note"]

    # Priority order on ties: problem > idea > praise > question
    priority = {"problem": 4, "idea": 3, "praise": 2, "question": 1}
    primary = max(tags, key=lambda t: (scores[t], priority[t]))
    return primary, tags
