#!/usr/bin/env python3
"""Print a shell assignment for every key in an env file — values quoted, never executed.

The project's rule is that .env is parsed literally: the app does it, systemd does it, and
a build script running as root must not be the one place that `source`s it and so runs
whatever a stray `$(...)` in the file says. This prints `KEY='value'` lines for `eval`.
"""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def main(path: str) -> int:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        print(f"parse_env: {e}", file=sys.stderr)
        return 1
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if m := LINE.match(line):
            value = m.group(2).strip().strip('"').strip("'")
            print(f"{m.group(1)}={shlex.quote(value)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
