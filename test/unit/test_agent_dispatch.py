"""Router push / wait / prune against a fake guest, without a VM or a network."""

from __future__ import annotations

from app import agent_dispatch, scrape_contract
from app.db import DB


class FakeVM:
    def __init__(self, exceptions):
        self.exceptions = exceptions  # pushed set, as healthz reports it
        self.installed = exceptions  # ruleset set, as healthz reports it
        self.removed = []
        self.pushed = []

    def push_router(self, host, addrs, port=443, *, note=""):
        self.pushed.append((host, list(addrs), port))
        return {"changed": True}

    def remove_router(self, host, port=443):
        self.removed.append((host, port))
        self.exceptions = [e for e in self.exceptions if (e["host"].lower(), e["port"]) != (host.lower(), port)]
        self.installed = [e for e in self.installed if (e["host"].lower(), e["port"]) != (host.lower(), port)]
        return {"removed": True, "changed": True}

    def healthz(self):
        return {
            "router": {"pushed": bool(self.exceptions), "exceptions": list(self.exceptions)},
            "firewall": {
                "active": True,
                "egress": {
                    "router_exceptions": [
                        {
                            "host": e["host"],
                            "addrs": list(e["addrs"]),
                            "port": e["port"],
                            "sha256": scrape_contract.router_sha256(e["host"], e["addrs"], e["port"]),
                        }
                        for e in self.installed
                    ],
                    "router_sha256": (scrape_contract.router_sha256_set(self.installed) if self.installed else ""),
                },
            },
        }


def _entry(host, addrs, port):
    return {"host": host, "addrs": list(addrs), "port": port}


def _resolver(host, port):
    return [(None, None, None, None, ("203.0.113.7", port))]


def _db_with_providers(tmp_path, providers):
    db = DB.open(tmp_path / "dispatch.sqlite3")
    db.set_setting("provider", {"providers": providers, "roles": {}, "agent_concurrency": 2})
    return db


def test_wait_for_router_accepts_one_exception_in_a_set(tmp_path):
    """The set digest differs from the single digest; the per-exception list is the proof."""
    want_entry = _entry("router.example", ["203.0.113.7"], 443)
    vm = FakeVM([want_entry, _entry("other.example", ["198.51.100.4"], 8443)])
    got = agent_dispatch.wait_for_router(
        vm,
        scrape_contract.router_sha256("router.example", ["203.0.113.7"], 443),
        host="router.example",
        addrs=["203.0.113.7"],
        port=443,
        limit_s=0.1,
        poll_s=0.01,
    )
    assert got == scrape_contract.router_sha256("router.example", ["203.0.113.7"], 443)


def test_exception_installed_tolerates_a_malformed_port():
    info = {
        "firewall": {
            "egress": {
                "router_exceptions": [{"host": "router.example", "addrs": ["203.0.113.7"], "port": "not-a-port"}],
                "router_sha256": "",
            }
        }
    }
    assert agent_dispatch._exception_installed(info, "router.example", ["203.0.113.7"], 443) is False


def test_push_router_prunes_exceptions_no_provider_uses(tmp_path):
    db = _db_with_providers(
        tmp_path,
        {
            "default": {"base_url": "https://router.example/v1", "model": "m"},
            "fast": {"base_url": "https://fast.example/v1", "model": "f"},
        },
    )
    vm = FakeVM(
        [
            _entry("router.example", ["203.0.113.7"], 443),
            _entry("fast.example", ["198.51.100.4"], 443),
            _entry("old.example", ["192.0.2.9"], 443),
        ]
    )
    agent_dispatch.push_router(db, vm, {"base_url": "https://router.example/v1", "model": "m"}, resolver=_resolver)
    assert vm.removed == [("old.example", 443)], vm.removed
    db.close()


def test_push_router_keeps_every_configured_exception(tmp_path):
    db = _db_with_providers(
        tmp_path,
        {
            "default": {"base_url": "https://router.example/v1", "model": "m"},
            "fast": {"base_url": "https://fast.example/v1", "model": "f"},
        },
    )
    vm = FakeVM([_entry("router.example", ["203.0.113.7"], 443), _entry("fast.example", ["198.51.100.4"], 443)])
    agent_dispatch.push_router(db, vm, {"base_url": "https://router.example/v1", "model": "m"}, resolver=_resolver)
    assert vm.removed == [], vm.removed
    db.close()
