#!/usr/bin/env python3
"""The `pi` binary stand-in: the CLI harness around the run shape in `pi.py`.

Copied next to `pi.py` and installed as an executable, so a test can hand its path to the guest's
real runner. It has to be runnable from a copied directory: the runner spawns it with an allowlisted
environment and no PYTHONPATH, so nothing here may import from the repo.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from pi import events_for

DEFAULT_EVENTS = events_for(tokens_in=4200, tokens_out=610, reasoning=90)


def main() -> int:
    argv = sys.argv[1:]
    work = pathlib.Path.cwd()
    scripted = json.loads(os.environ.get("FAKE_PI_BEHAVIOUR") or "{}")
    seen: dict = {
        "argv": argv,
        "cwd": str(work),
        "home": os.environ.get("HOME") or "",
        "key_in_env": os.environ.get("ARMARIUM_LLM_API_KEY") or "",
        "env": sorted(os.environ),
        "tree": sorted(p.relative_to(work).as_posix() for p in work.rglob("*")),
        "brief": "",
        "models": "",
    }
    if "--system-prompt" in argv:
        brief = pathlib.Path(argv[argv.index("--system-prompt") + 1])
        seen["brief"] = brief.read_text(encoding="utf-8") if brief.is_file() else f"<missing {brief}>"
    if "--agent-dir" in argv:
        models = pathlib.Path(argv[argv.index("--agent-dir") + 1]) / "models.json"
        seen["models"] = models.read_text(encoding="utf-8") if models.is_file() else "<no models.json>"

    for name, text in (scripted.get("files") or {}).items():
        target = work / str(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(text), encoding="utf-8")
    if scripted.get("side_effect"):
        pathlib.Path(scripted["side_effect"]).write_text("the agent wrote outside its directory", encoding="utf-8")

    # A run that takes a while, so a test can have one live and cancel it.
    nap = float(scripted.get("sleep_s") or 0)
    if nap > 0:
        time.sleep(nap)

    for event in scripted.get("events") or DEFAULT_EVENTS:
        print(json.dumps(event))
    if scripted.get("stderr"):
        sys.stderr.write(str(scripted["stderr"]))
    sys.stdout.flush()
    record = os.environ.get("FAKE_PI_RECORD")
    if record:
        pathlib.Path(record).write_text(json.dumps(seen, ensure_ascii=False), encoding="utf-8")
    return int(scripted.get("rc") or 0)


if __name__ == "__main__":
    raise SystemExit(main())
