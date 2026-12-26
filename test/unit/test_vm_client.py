"""The app's side of the wire to the guest: what each kind of call is allowed to wait for."""

from __future__ import annotations

import httpx
import pytest

from app import guest_evidence, vm_client
from app.vm_client import VMClient, VMError

POSTED: list[dict] = []


@pytest.fixture(autouse=True)
def capture(monkeypatch):
    """Record the timeout every call actually goes out with, and answer 200 to all of them."""

    def fake_post(url, *, json, timeout, headers):
        POSTED.append({"url": url, "timeout": timeout, "body": json})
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
    c.dispatch_scrape(novel_id=1, url="http://x/read/1/")
    c.dispatch_translate({"job_id": "j"})
    assert len(POSTED) == 3
    for call in POSTED:
        assert timeouts(call).connect <= 15.0, (call["url"], timeouts(call))


def test_every_read_rides_the_net_unless_the_guest_bounds_the_work():
    """A bulk download or an agent run legitimately takes hours and the guest bounds its own work. So
    does nothing else get to cap a read: the quick calls used to, and a cap under the guest's own
    bound turns a job that finished into a job that failed."""
    c = client()
    c.dispatch_scrape(novel_id=1, url="http://x/read/1/")
    assert timeouts(POSTED[-1]).read == vm_client.SAFETY_NET_S
    assert timeouts(POSTED[-1]).write == vm_client.SAFETY_NET_S, "the write rides with the read: the pushes are megabytes"

    quick = (
        ("router push", lambda: c.push_router("router.example", ["203.0.113.9"])),
        ("adapter push", lambda: c.push_adapter("shape_a", "src", "digest")),
        ("probe", lambda: c.probe("http://x/read/1/")),
        ("evidence", lambda: c.fetch_pages("http://x/read/1/")),
    )
    for name, call in quick:
        call()
        assert timeouts(POSTED[-1]).read == vm_client.SAFETY_NET_S, f"{name} capped its read: {POSTED[-1]['url']}"


def test_no_call_waits_less_long_than_the_guest_works_for():
    """The rule the 60s adapter push broke: waiting less than the thing being waited for can only
    ever turn a completed job into a failed one."""
    c = client()
    c.push_adapter("shape_a", "src", "digest")
    assert timeouts(POSTED[-1]).read > guest_evidence.DEFAULT_CHECK_TIMEOUT_S
    c.check_adapter("shape_a", "src", [], timeout_s=180.0)
    assert timeouts(POSTED[-1]).read > 180.0, "and the bound-plus-slack calls still clear their own bound"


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


def test_a_top_up_names_the_pages_on_the_wire_and_a_walk_does_not():
    """`extra` is the whole difference between the two kinds of ask: urls instead of a walk. A guest
    that never saw the key would walk the directory again and answer nothing the draft needed.
    """
    c = client()
    c.fetch_pages("http://x/read/1/")
    assert "extra" not in POSTED[-1]["body"], POSTED[-1]["body"]
    c.fetch_pages("http://x/read/1/", extra=["http://x/read/1_2.html", "http://x/read/1_3.html"])
    assert POSTED[-1]["body"]["extra"] == ["http://x/read/1_2.html", "http://x/read/1_3.html"], POSTED[-1]["body"]


def test_a_cancel_is_a_signal_and_not_something_to_wait_hours_for():
    """The guest only signals the run and answers, so a box that takes this long is not answering —
    and the kill is polling it while it waits."""
    client().cancel(all_live=True)
    call = POSTED[-1]
    assert call["url"].endswith("/guest/cancel")
    assert call["body"] == {"job_id": "", "all": True, "force": False}
    assert timeouts(call).read == vm_client.CANCEL_S, timeouts(call)
    assert timeouts(call).connect <= 15.0
