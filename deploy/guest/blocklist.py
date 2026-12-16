#!/usr/bin/python3
"""Grow the box's list of refused hosts from what the box has actually met.

The proxy journals every host it carries, and that journal is the only record there is of what these
sites load. This reads it and ranks the hosts by the one thing that tells an ad network from a book:
how many *different* sites it turned up alongside. A host that appears next to every site is
infrastructure; a host that appears next to one site is that site.

It proposes and it does not decide. A host that was ever the page being read is never a candidate —
that is the site, and the rule is what keeps the tool from proposing to break the library it is
reading. What it cannot tell you is whether a candidate serves text; that is the part a person does.

    ./deploy/guest/blocklist.py --guest            # from the running box's journal
    ./deploy/guest/blocklist.py --journal f.log    # from a file
    ./deploy/guest/blocklist.py --guest --apply    # and merge the proposals into the list

The list is installed into the guest image, so an applied change lands on the next `build.sh`, not
on a restart.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.env import parse_env_file  # noqa: E402

LIST = REPO / "deploy/guest/guest/blocklist.json"
KEY = REPO / "deploy/guest/guest_key"


def _vm_ip() -> str:
    """The box's address, from the environment or the repo's own .env, the way every deploy script reads it."""
    env_file = os.environ.get("ARMARIUM_ENV_FILE") or str(REPO / ".env")
    ip = (os.environ.get("ARMARIUM_VM_IP") or parse_env_file(env_file).get("ARMARIUM_VM_IP") or "").strip()
    return ip or "192.168.122.91"


#: the box is reached as root with the deploy key, the way every other deploy script reaches it
GUEST = "root@" + _vm_ip().removeprefix("root@")

#: a burst is the requests one page made: silence longer than this starts the next one
GAP_S = 10.0
#: a refusal and the 403 its own send_error logs land in the same instant; within this window of a
#: refusal line, the same host's request line is that 403 and not a carried request
DEDUPE_S = 5.0
#: how many different sites a host has to have shown up beside before it is worth proposing
MIN_SITES = 3

#: journald names the unit by what is running it — `python[429]` here — so the match is on the
#: timestamp and the proxy's own prefix, and not on a unit name that changes with the launcher
LINE = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\dT\S+)\s+\S+\s+\S+\[\d+\]:\s+armarium-proxy:\s+(?P<msg>.*)$")
CONNECTED = re.compile(r'^"(?:CONNECT|GET|POST|HEAD)\s+(?:https?://)?(?P<host>[^/\s:]+)(?::\d+)?\s+HTTP')
REFUSED = re.compile(r"^refused (?P<host>\S+) ")


def read_journal(text: str) -> list[tuple[float, str, bool]]:
    """(when, host, refused?) for every request the proxy carried, in order."""
    from datetime import datetime

    out: list[tuple[float, str, bool]] = []
    for line in text.splitlines():
        m = LINE.match(line.strip())
        if not m:
            continue
        msg = m.group("msg")
        refused = REFUSED.match(msg)
        asked = CONNECTED.match(msg)
        try:
            when = datetime.fromisoformat(m.group("ts")).timestamp()
        except ValueError:
            continue
        if refused:
            out.append((when, refused.group("host").lower().strip("."), True))
        elif asked:
            out.append((when, asked.group("host").lower().strip("."), False))
    # a refusal appears twice in the journal — the refusal line and the request line send_error logs
    # for the 403 — and the request never left the box, so only the refusal counts. The window keeps
    # the dedupe to that pair: a host carried earlier and refused later still keeps its history.
    refused_at: dict[str, list[float]] = defaultdict(list)
    for when, host, was_refused in out:
        if was_refused:
            refused_at[host].append(when)
    return [row for row in out if row[2] or not any(abs(row[0] - r) <= DEDUPE_S for r in refused_at[row[1]])]


def bursts(asked: list[tuple[float, str, bool]], *, gap_s: float = GAP_S) -> list[list[tuple[float, str]]]:
    """The requests one page made, grouped by silence.

    The first host of a burst is the page itself: that is what a browser does, it asks for the thing
    you pointed it at before it asks for anything that came with it. Parallel connections make that
    loose rather than exact, which is why the rule built on it below only ever withholds a proposal.
    """
    out: list[list[tuple[float, str]]] = []
    current: list[tuple[float, str]] = []
    for _when, host, _refused in asked:
        if current and _when - current[-1][0] > gap_s:
            out.append(current)
            current = []
        current.append((_when, host))
    if current:
        out.append(current)
    return out


def census(asked: list[tuple[float, str, bool]], *, gap_s: float = GAP_S) -> dict[str, dict]:
    """What the journal knows about each host: how often, beside which pages, and whether refused."""
    rows: dict[str, dict] = defaultdict(lambda: {"requests": 0, "pages": 0, "beside": set(), "primaries": 0, "own": 0, "refused": 0})
    for _when, host, refused in asked:
        rows[host]["requests"] += 1
        if refused:
            rows[host]["refused"] += 1
    for burst in bursts([a for a in asked if not a[2]], gap_s=gap_s):
        hosts = {h for _w, h in burst}
        page = burst[0][1]
        rows[page]["primaries"] += 1
        for host in hosts:
            row = rows[host]
            row["pages"] += 1
            if host != page:
                row["beside"].add(page)
            # a host under the page's own name is the page's: cdn.example.com arrived with example.com
            if any(host != other and host.endswith("." + other) for other in hosts):
                row["own"] += 1
    return rows


def proposals(rows: dict[str, dict], listed: set[str], *, min_sites: int = MIN_SITES) -> list[dict]:
    """The hosts worth a look, best candidates first.

    Ranked by how many different pages a host turned up on, because that is the shape of an ad
    network. Not here: a host that was ever a page in its own right, one that belongs to a page by
    name, one already on the list, and one the box has already refused.
    """
    out = []
    for host, row in rows.items():
        if host in listed or row["primaries"] or row["refused"] or row["own"] or len(row["beside"]) < min_sites:
            continue
        out.append(
            {
                "host": host,
                "requests": row["requests"],
                "pages": row["pages"],
                "sites": len(row["beside"]),
                "beside": sorted(row["beside"])[:6],
            }
        )
    return sorted(out, key=lambda r: (-r["sites"], -r["requests"]))


def journal_from_guest(guest: str = GUEST, key: Path = KEY) -> str:
    proc = subprocess.run(
        [
            "ssh",
            "-i",
            str(key),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=10",
            guest,
            "journalctl -u armarium-proxy -o short-iso --no-pager",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise SystemExit(f"the box's journal would not be read: {proc.stderr.strip()[:200]}")
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument(
        "--guest", nargs="?", const=GUEST, default=None, metavar="HOST", help=f"read the running box's journal over ssh ({GUEST})"
    )
    src.add_argument("--journal", type=Path, help="read a journal you have already pulled")
    ap.add_argument("--gap", type=float, default=GAP_S, help=f"seconds of silence that end a burst (default {GAP_S:g})")
    ap.add_argument("--min-sites", type=int, default=MIN_SITES, help=f"different sites before a host is proposed (default {MIN_SITES})")
    ap.add_argument("--list", type=Path, default=LIST, help="the list to merge into")
    ap.add_argument("--apply", action="store_true", help="write the proposals into the list")
    args = ap.parse_args(argv)

    text = journal_from_guest(args.guest) if args.guest else args.journal.read_text(encoding="utf-8")
    asked = read_journal(text)
    if not asked:
        print("nothing in that journal yet: no request the proxy carried, so nothing to learn")
        return 0
    try:
        data = json.loads(args.list.read_text(encoding="utf-8"))
        listed = {str(h).lower() for h in data["hosts"]}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"the list at {args.list} could not be read: {e}") from None
    rows = census(asked, gap_s=args.gap)
    found = proposals(rows, listed, min_sites=args.min_sites)

    print(
        f"{len(asked)} request(s) over {len(bursts([a for a in asked if not a[2]], gap_s=args.gap))} burst(s), {len(rows)} host(s), {len(listed)} already refused"
    )
    print(f"{'host':<34}{'asks':>6}{'pages':>7}  beside")
    for host, row in sorted(rows.items(), key=lambda kv: (-len(kv[1]["beside"]), -kv[1]["requests"]))[:20]:
        mark = " (refused)" if row["refused"] else (" (a page)" if row["primaries"] else (" (its own)" if row["own"] else ""))
        print(f"{host:<34}{row['requests']:>6}{row['pages']:>7}  {', '.join(sorted(row['beside'])[:3])}{mark}")

    if not found:
        print("\nnothing to propose")
        return 0
    print(f"\n{len(found)} host(s) that turned up on {args.min_sites}+ pages and are not on the list:")
    for row in found:
        print(
            f"  {row['host']:<34}{row['requests']:>6} asks over {row['pages']} page(s) from {row['sites']} site(s), e.g. {', '.join(row['beside'][:3])}"
        )
    if not args.apply:
        print("\n--apply writes these into the list; check them first, and know that the list lands in the image")
        return 0

    before = set(data["hosts"])
    data["hosts"] = sorted(before | {r["host"] for r in found})
    args.list.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n{len(data['hosts']) - len(before)} added to {args.list}: rebuild the guest image for them to take effect")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
