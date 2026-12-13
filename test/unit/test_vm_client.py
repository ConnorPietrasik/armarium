"""The app's side of the wire to the guest: what each kind of call is allowed to wait for."""

from __future__ import annotations

import httpx
import pytest

from app import vm_client
from app.vm_client import VMClient, VMError

POSTED: list[dict] = []


@pytest.fixture(autouse=True)
def capture(monkeypatch):
    """Record the timeout every call actually goes out with, and answer 200 to all of them."""

    def fake_post(url, *, json, timeout, headers):
        POSTED.append({"url": url, "timeout": timeout})
        return httpx.Response(200, json={"ok": True})

    def fake_get(url, *, timeout, headers):
        POSTED.append({"url": url, "timeout": timeout})
        return httpx.Response(200, json={"ok": True})

    POSTED.clear()
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)
    return POSTED


def client() -> VMClient:
    return VMClient("127.0.0.1", 8790, "token")


def timeouts(call: dict) -> httpx.Timeout:
    t = call["timeout"]
    assert isinstance(t, httpx.Timeout), t
    return t


def test_no_call_waits_hours_to_connect():
    """A guest whose packets are dropped rather than refused must fail in seconds. The connect is the
    number that decides that, and it is short whatever the call is prepared to wait for an answer."""
    c = client()
    c.healthz()
    c.push_allowlist(["x.example"])
    c.dispatch_scrape(novel_id=1, url="http://x/read/1/")
    c.dispatch_translate({"job_id": "j"})
    assert len(POSTED) == 4
    for call in POSTED:
        assert timeouts(call).connect <= 15.0, (call["url"], timeouts(call))


def test_work_calls_wait_hours_and_admin_calls_do_not():
    """A bulk download or an agent run legitimately takes hours and the guest bounds its own work.
    Writing an allowlist does not, and neither is the panel waiting on a page."""
    c = client()
    c.dispatch_scrape(novel_id=1, url="http://x/read/1/")
    assert timeouts(POSTED[-1]).read == vm_client.SAFETY_NET_S
    assert timeouts(POSTED[-1]).write == vm_client.SAFETY_NET_S, "the write rides with the read: the pushes are megabytes"

    c.push_allowlist(["x.example"])
    assert timeouts(POSTED[-1]).read == vm_client.ADMIN_S

    c.push_router("router.example", ["203.0.113.9"])
    assert timeouts(POSTED[-1]).read == vm_client.ADMIN_S


def test_a_probe_is_bounded_well_below_the_safety_net():
    """One chapter-list page. The panel is waiting on this, and so is the poll that follows it."""
    client().probe("http://x/read/1/")
    assert vm_client.PROBE_S < vm_client.SAFETY_NET_S / 10
    assert timeouts(POSTED[-1]).read == vm_client.PROBE_S


def test_a_call_the_guest_bounds_itself_is_given_that_bound_plus_slack():
    client().check_adapter("shape_a", "src", [], timeout_s=180.0)
    assert timeouts(POSTED[-1]).read == pytest.approx(480.0)


def test_a_guest_that_never_answers_is_a_visible_failure_not_a_hang():
    """The read timeout has to arrive as a `VMError` a handler can turn into an event."""

    def slow(url, **kw):
        raise httpx.ReadTimeout("too slow", request=httpx.Request("POST", url))

    with pytest.MonkeyPatch.context() as m:
        m.setattr(httpx, "post", slow)
        with pytest.raises(VMError) as got:
            client().dispatch_scrape(novel_id=1, url="http://x/read/1/")
    assert "stopped responding" in got.value.reason, got.value.reason


def test_a_guest_that_never_accepts_a_connection_is_not_called_slow():
    """A connect timeout means the guest was not reached; calling that "stopped responding"
    sends the operator to look at a guest that is fine."""

    def refuse(url, **kw):
        raise httpx.ConnectTimeout("nope", request=httpx.Request("POST", url))

    with pytest.MonkeyPatch.context() as m:
        m.setattr(httpx, "post", refuse)
        with pytest.raises(VMError) as got:
            client().dispatch_scrape(novel_id=1, url="http://x/read/1/")
    assert "not reachable" in got.value.reason, got.value.reason
    assert "stopped responding" not in got.value.reason, got.value.reason
