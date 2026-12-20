"""What libvirt's own firewall does with a connection opened *to* the guest's segment.

libvirt installs a table for the NAT network it manages and refuses every new connection to that
segment which did not leave by OUTPUT. The app dispatches from inside a container, so its packets take
that path and die there while the host's own connects succeed — which is why two callers need this
answer and not two guesses at it:

* deploy/dispatch-route.sh opens the flow, and re-opens it whenever libvirt rewrites the table;
* app/doctor_host.py's `vm_dispatch` names the cause when a container cannot reach the guest.

Usage: libvirt_route.py <bridge> <guest-ip> <port>
Prints "<state>\\t<chain>", where state is one of

    missing      a chain refuses a new connection to this segment and nothing accepts this flow
    open         something already accepts it
    none         the table refuses nothing on this bridge (libvirt's firewall backend off, or another layout)
    absent       the table itself is not there (libvirt is not managing a firewall table here)
    unreadable   the table cannot be read (nft needs root)

The chain is libvirt's to name and it has changed before, so it is read out of the table rather than
assumed to be `guest_input`. Rules are walked in the order a packet meets them — a base `forward`
chain, then the chains it jumps to — and only a rule that matches *this* flow decides: the guest's
address (exact or by subnet), the dispatch port, `ct state new`, and the bridge as the outgoing
interface. An accept for another port, or for established traffic only, or sitting behind a reject,
does not open the flow; anything uncertain reads as not open, because inserting a rule is harmless
and clearing a shut flow is not.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys

TABLE = ["nft", "list", "table", "ip", "libvirt_network"]


def _contains(spec: str, address: str) -> bool:
    try:
        net = ipaddress.ip_network(spec, strict=False)
        return ipaddress.ip_address(address) in net
    except ValueError:
        return False


def _segment(line: str, keyword: str) -> str:
    """The text after *keyword*, up to the counter or verdict that ends the match expression."""
    tail = line.split(keyword, 1)[1]
    for stop in (" counter", " accept", " drop", " reject", " jump", " goto"):
        tail = tail.split(stop, 1)[0]
    return tail


def _port_in(line: str, port: int) -> bool:
    ports = re.findall(r"\d+(?:-\d+)?", _segment(line, "tcp dport"))
    for spec in ports:
        if "-" in spec:
            low, high = (int(part) for part in spec.split("-", 1))
            if low <= port <= high:
                return True
        elif int(spec) == port:
            return True
    return False


def _matches(line: str, bridge: str, vm_ip: str, port: int) -> bool:
    """Whether *line*'s matches all hold for a new TCP connection to vm_ip:port out of *bridge*."""
    for kind in ("oif", "oifname"):
        if (found := re.search(rf'\b{kind} "([^"]+)"', line)) and found.group(1) != bridge:
            return False
    # A rule gated on the ingress interface or the source cannot be known to match this flow (the
    # source is whatever docker masquerades it to), so it does not open the flow.
    if re.search(r'\b(?:iif|iifname) "', line) or re.search(r"\bip saddr\b", line):
        return False
    if (negated := re.search(r"\bip daddr !=\s*(\S+)", line)) and _contains(negated.group(1), vm_ip):
        return False
    if (positive := re.search(r"\bip daddr\s+(?!!=)(\S+)", line)) and not _contains(positive.group(1), vm_ip):
        return False
    if re.search(r"\bct state\b", line):
        states = set(re.findall(r"\b(new|established|related|invalid|untracked)\b", _segment(line, "ct state")))
        if "new" not in states:
            return False
    if re.search(r"\btcp dport\b", line):
        return _port_in(line, port)
    # No tcp dport: an accept for anything but TCP does not open a TCP flow either.
    return not (re.search(r"\bmeta l4proto\s+udp\b", line) or re.search(r"\budp dport\b", line))


def _parse(text: str) -> tuple[list[str], dict[str, dict]]:
    order: list[str] = []
    chains: dict[str, dict] = {}
    current = ""
    for line in text.splitlines():
        if named := re.match(r"\s*chain (\S+) \{", line):
            current = named.group(1)
            if current not in chains:
                chains[current] = {"hook": "", "rules": []}
                order.append(current)
        elif current and line.strip() == "}":
            current = ""
        elif current:
            if hook := re.search(r"\bhook\s+(\S+)", line):
                chains[current]["hook"] = hook.group(1)
            elif line.strip():
                chains[current]["rules"].append(line.strip())
    return order, chains


def _walk(name: str, chains: dict[str, dict], seen: set[str], bridge: str, vm_ip: str, port: int) -> tuple[str, str] | None:
    """The first terminal verdict for this flow in *name* and the chains it jumps to, or None."""
    if name in seen or name not in chains:
        return None
    seen = seen | {name}
    for rule in chains[name]["rules"]:
        if jumped := re.search(r"(?:^|\s)(jump|goto)\s+(\S+)\s*$", rule):
            found = _walk(jumped.group(2), chains, seen, bridge, vm_ip, port)
            if found:
                return found
            if jumped.group(1) == "goto":
                return None
            continue
        if (verdict := re.search(r"(?:^|\s)(accept|drop|reject)\s*$", rule)) and _matches(rule, bridge, vm_ip, port):
            return verdict.group(1), name
    return None


def route(bridge: str, vm_ip: str, port: str) -> tuple[str, str]:
    try:
        proc = subprocess.run(TABLE, capture_output=True, text=True, timeout=30, check=False)
    except OSError, subprocess.TimeoutExpired:
        return "unreadable", ""
    if proc.returncode != 0:
        error = (proc.stderr or "").lower()
        if "no such file" in error or "no such table" in error or "does not exist" in error:
            return "absent", ""
        return "unreadable", ""
    try:
        wanted = int(port)
    except ValueError:
        return "unreadable", ""
    order, chains = _parse(proc.stdout)
    entries = [name for name in order if chains[name]["hook"] == "forward"] or order
    for name in entries:
        if found := _walk(name, chains, set(), bridge, vm_ip, wanted):
            return ("open" if found[0] == "accept" else "missing"), found[1]
    return "none", ""


def main(argv: list[str]) -> int:
    if len(argv) != 3 or not argv[2].isdigit():
        print("usage: libvirt_route.py <bridge> <guest-ip> <port>", file=sys.stderr)
        return 2
    try:
        ipaddress.ip_address(argv[1])
    except ValueError:
        print("usage: libvirt_route.py <bridge> <guest-ip> <port>", file=sys.stderr)
        return 2
    state, chain = route(*argv)
    print(f"{state}\t{chain}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
