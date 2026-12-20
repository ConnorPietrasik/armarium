"""The gateway address of the guest's segment: the first usable host of ARMARIUM_OPS_SUBNET.

One implementation, because two places need it and a second one is how a ruleset ends up resolving to
an address that is nobody's: deploy/guest/build.sh renders it into the image's guest.env, and the
guest's firewall script falls back to it when a hand-edited env has lost that line. build.sh runs this
file from the checkout; the image gets it with the rest of deploy/ (build.sh rsyncs deploy/ to
/opt/armarium/deploy/), so the guest runs the same file.

Usage: gateway.py <cidr>   ->  prints the address, or says why it has none and exits 1.
"""

from __future__ import annotations

import ipaddress
import sys


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: gateway.py <cidr>", file=sys.stderr)
        return 2
    try:
        net = ipaddress.ip_network(argv[0])
    except ValueError as e:
        print(f"{argv[0]!r} is not a network: {e}", file=sys.stderr)
        return 1
    # hosts() drops the segment's own number and its broadcast. A /31 or a /32 has no address to drop,
    # so the first host of one *is* the segment number (Python 3.14 yields it; older ones yield
    # nothing) — and a bare address parses as a /32. Neither names an address a gateway answers on, so
    # the caller is told which knob to set rather than handed a rule that resolves to nothing.
    first = next(iter(net.hosts()), None)
    if first is None or first == net.network_address:
        print(f"{argv[0]!r} names no gateway address: a /31 or /32 segment has none to give", file=sys.stderr)
        return 1
    print(first)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
