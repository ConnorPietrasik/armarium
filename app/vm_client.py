"""App -> scraper VM dispatch client."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from app import scrape_contract, translate_contract

# Two numbers, not one. The connect is short: a guest that is not answering should fail in seconds,
# not hold a queue loop for hours. The read is long, because a bulk download and an agent run
# legitimately take hours and the guest bounds its own work from the payload — cutting one off is a
# chapter that costs money twice; the write rides with the read, because the pushes are megabytes of
# JSON. `SAFETY_NET_S` is only what catches a guest that took the call and never answered; it is not
# a budget anyone should plan around.
#
# So nothing here caps a read on its own. A call whose guest-side bound is known asks for that bound
# plus slack (`check_adapter`, `model_probe`), because waiting longer than the thing being waited
# for can only ever turn a finished job into a failed one. Everything else rides the net: a quick
# call is not a reason for a short read.
CONNECT_S = 10.0
SAFETY_NET_S = 6 * 3600.0
# A cancel is a signal and an answer, not a run: a box that takes this long is not answering.
CANCEL_S = 30.0
# A liveness probe, not a job: nothing is in flight to protect.
HEALTHZ_S = 5.0


class VMError(RuntimeError):
    def __init__(self, reason: str, *, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason, self.status = reason, status

    @property
    def detail(self) -> str:
        """The guest's own sentence, for a finding an operator has to read."""
        return str(self)


@dataclass
class VMClient:
    host: str
    port: int
    token: str
    timeout: float = SAFETY_NET_S
    extra_headers: dict[str, str] = field(default_factory=dict)

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _post(self, path: str, payload: dict, *, read_s: float | None = None, scrape_refused: bool = True) -> dict:
        if not self.host or not self.port:
            raise VMError("ARMARIUM_VM_IP/ARMARIUM_GUEST_PORT not configured")
        started = time.monotonic()
        read = self.timeout if read_s is None else read_s
        try:
            r = httpx.post(
                f"{self.base}{path}",
                json=payload,
                timeout=httpx.Timeout(connect=CONNECT_S, read=read, write=read, pool=CONNECT_S),
                headers={"Authorization": f"Bearer {self.token}", **self.extra_headers},
            )
        except httpx.ConnectTimeout as e:
            raise VMError(f"the scraper VM is not reachable at {self.base}: no connection within {CONNECT_S:.0f}s") from e
        except httpx.TimeoutException as e:
            elapsed = time.monotonic() - started
            raise VMError(
                f"the scraper VM did not answer {path} within {elapsed:.0f}s; the guest was reachable but stopped responding"
            ) from e
        except httpx.HTTPError as e:
            raise VMError(f"VM unreachable at {self.base}: {type(e).__name__}") from e
        if r.status_code == 401:
            raise VMError("VM rejected ARMARIUM_SUBMIT_TOKEN (401)", status=401)
        if r.status_code == 409 and scrape_refused:
            raise VMError(f"the site ended the visit: {r.text}", status=409)
        if r.status_code >= 400:
            raise VMError(
                f"{'the box refused the job' if not scrape_refused else 'VM ' + path} ({r.status_code}): {r.text}",
                status=r.status_code,
            )
        try:
            return r.json()
        except ValueError as e:
            raise VMError(f"VM {path} returned non-JSON") from e

    def healthz(self) -> dict:
        try:
            r = httpx.get(
                f"{self.base}/guest/healthz",
                timeout=httpx.Timeout(HEALTHZ_S),
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:
            raise VMError(f"VM not answering at {self.base}: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise VMError(f"VM healthz -> {r.status_code}", status=r.status_code)
        return r.json() if r.content else {}

    def push_router(self, host: str, addrs: list[str], port: int = 443, *, note: str = "") -> dict:
        return self._post("/guest/router", {"host": host, "addrs": addrs, "port": port, "note": note})

    def remove_router(self, host: str, port: int = 443) -> dict:
        return self._post("/guest/router/remove", {"host": host, "port": port})

    def model_probe(self, models_url: str) -> dict:
        """Ask the guest to call the model router with the key **it** holds."""
        return self._post(
            "/guest/model_probe",
            {"models_url": models_url},
            scrape_refused=False,
            read_s=scrape_contract.MODEL_PROBE_TIMEOUT_S + 10.0,
        )

    def push_adapter(self, site_id: str, source: str, digest: str, *, note: str = "") -> dict:
        """Install one adapter inside the guest."""
        return self._post(
            "/guest/adapter",
            {"site_id": site_id, "source": source, "digest": digest, "note": note},
        )

    def fetch_pages(
        self,
        url: str,
        *,
        limit: int | None = None,
        budget_s: float | None = None,
        render: bool = False,
        extra: Sequence[str] = (),
    ) -> dict:
        """Fetch the pages an adapter has to be written from. `render` loads each one through the box's browser too.

        `extra` are urls instead of a walk: the pages a draft asked for and the evidence did not hold.
        """
        body: dict = {"url": url}
        if limit:
            body["limit"] = int(limit)
        budget = float(budget_s or 0)
        if budget:
            body["budget_s"] = budget
        if render:
            body["render"] = True
        if extra:
            body["extra"] = [str(u) for u in extra]
        return self._post("/dispatch/evidence", body)

    def check_adapter(self, site_id: str, source: str, pages: list[dict], url: str = "", *, timeout_s: float = 180.0) -> dict:
        """Ask the guest to run a drafted adapter over the pages it was drafted from.

        The guest bounds this itself and runs no model, so the app's wait is the same bound plus
        slack — not the safety net.
        """
        return self._post(
            "/guest/adapter/check",
            {"site_id": site_id, "source": source, "pages": pages, "url": url, "timeout_s": timeout_s},
            scrape_refused=False,
            read_s=timeout_s + 300.0,
        )

    def dispatch_translate(self, payload: dict) -> dict:
        """Hand one job to the agent runner in the guest. The guest bounds its own run from
        payload["timeout_s"]; the app's wait is the safety net."""
        return self._post(
            translate_contract.DISPATCH_PATH,
            payload,
            scrape_refused=False,
        )

    def cancel(self, job_id: str = "", *, all_live: bool = False, force: bool = False) -> dict:
        """Ask the guest to kill a run it is inside. `all_live` takes every run the box holds.

        The guest only signals the run and answers; the run's own thread reports what happened.
        """
        return self._post(
            "/guest/cancel",
            {"job_id": job_id, "all": bool(all_live), "force": bool(force)},
            scrape_refused=False,
            read_s=CANCEL_S,
        )

    def probe(self, url: str, adapter: str | None = None) -> dict:
        """Ask the VM to probe a novel URL: its title, its chapter list in order, and any bulk link."""
        return self._post(
            "/dispatch/probe",
            {"url": url, "adapter": adapter},
        )

    def dispatch_scrape(
        self,
        *,
        novel_id: int,
        url: str,
        adapter: str | None = None,
        mode: str = "bulk",
        chapters: list[int] | None = None,
        limit: int | None = None,
        submit_to: str | None = None,
        budget_s: int | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "novel_id": novel_id,
            "url": url,
            "adapter": adapter,
            "mode": mode,
        }
        if chapters:
            payload["chapters"] = chapters
        if budget_s:
            payload["budget_s"] = budget_s
        if limit:
            payload["limit"] = int(limit)
        if submit_to:
            payload["submit_to"] = submit_to
        return self._post("/dispatch/scrape", payload)
