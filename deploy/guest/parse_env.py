#!/usr/bin/env python3
"""Print a shell assignment for every key in an env file — values quoted, never executed."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def read(path: str) -> dict[str, str] | None:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        print(f"parse_env: {e}", file=sys.stderr)
        return None
    out: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if m := LINE.match(line):
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out


def main(argv: list[str]) -> int:
    only = ""
    if argv and argv[0] == "--only":
        if len(argv) < 3:
            print("usage: parse_env.py --only NAME <file>", file=sys.stderr)
            return 2
        only, argv = argv[1].strip().upper(), argv[2:]
    if len(argv) != 1:
        print("usage: parse_env.py [--only NAME] <file>", file=sys.stderr)
        return 2
    values = read(argv[0])
    if values is None:
        return 1
    if not only:
        for key, value in values.items():
            print(f"{key}={shlex.quote(value)}")
        return 0
    value = values.get(only, "")
    if not value:
        return 1
    print(value)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
