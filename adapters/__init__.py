"""The adapter contract and the run-time registry. No site knowledge lives in this package."""

from __future__ import annotations

from adapters.base import Adapter
from adapters.registry import REGISTRY, Registry

__all__ = ["Adapter", "REGISTRY", "Registry", "by_url", "for_host"]


def by_url(url: str) -> Adapter | None:
    return REGISTRY.by_url(url)


def for_host(host: str) -> Adapter | None:
    return REGISTRY.for_host(host)
