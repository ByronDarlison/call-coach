#!/usr/bin/env python3
"""Print coaching-count numbers for one saved call.

Usage: python scripts/check_live_counts.py state.json

One line per count that has a number: the count name, then the number.
Transcript text is not printed. Every candidate is printed. The on-screen
strip still waits for live_counts in Call Coach's config.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: check_live_counts.py state.json", file=sys.stderr)
        return 2
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    from callcoach.score import count_lines

    path = Path(sys.argv[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Could not read state.json: {type(exc).__name__}", file=sys.stderr)
        return 2
    if not isinstance(data, dict):
        print("state.json is not an object", file=sys.stderr)
        return 2
    for name, number in count_lines(data):
        print(f"{name} {number}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
