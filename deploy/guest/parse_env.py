#!/usr/bin/env python3
"""Print a shell assignment for every key in an env file — values quoted, never executed.

The project's rule is that .env is parsed literally: the app does it, systemd does it, and
a build script running as root must not be the one place that `source`s it and so runs
whatever a stray `$(...)` in the file says. This prints `KEY='value'` lines for `eval`.

`--only NAME FILE` prints one value and nothing else, so a script can read a single secret
out of somebody else's env file (the panel's, for the model key) without dumping every other
secret in that file onto the terminal. Exits 1 when the name is absent or empty, so a caller
can test for it without parsing output.
"""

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
            # Last one wins, which is what systemd's EnvironmentFile and app/env.py both do: two
            # definitions of one key is a bug, but a script that disagreed with the loader about which
            # half of it wins would be a worse one.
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
