"""The adapter contract and the run-time registry. No site knowledge lives in this package.

Two modules ship here:

*   `base.py` - the contract every adapter satisfies (`Adapter`, `Politeness`, `Blocked`, the result
    dataclasses) plus the helpers that make satisfying it possible (`host_of`, `cross_check`). This is
    the part that is allowed to be general, so it is the part that is written by hand.
*   `registry.py` - the loader, and the place an adapter is refused before it is executed.

An adapter for a real site is built for that site when a novel from that site is added, reviewed by a
second agent, stored as an object, and pointed at by a row in the `adapters` table. It is not committed,
for two independent reasons: a committed adapter is a claim about a site that goes stale on somebody
else's schedule, and the fixtures a committed adapter needs are somebody's novel.

Importing this package grants an adapter nothing: adapters receive a `Fetcher` and return data, and the
one place in the system with a route to the internet is the scraper VM that runs them behind its proxy.
"""

from __future__ import annotations

from adapters.base import Adapter
from adapters.registry import REGISTRY, Registry

__all__ = ["Adapter", "REGISTRY", "Registry", "by_url", "for_host"]


def by_url(url: str) -> Adapter | None:
    return REGISTRY.by_url(url)


def for_host(host: str) -> Adapter | None:
    return REGISTRY.for_host(host)
