"""App -> scraper VM dispatch client."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from app import scrape_contract, translate_contract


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
    timeout: float = 30.0
    extra_headers: dict[str, str] = field(default_factory=dict)

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _post(
        self, path: str, payload: dict, *, timeout: float | None = None, scrape_refused: bool = True
    ) -> dict:
        if not self.host or not self.port:
            raise VMError("ARMARIUM_VM_IP/ARMARIUM_PORT not configured")
        try:
            r = httpx.post(
                f"{self.base}{path}",
                json=payload,
                timeout=timeout or self.timeout,
                headers={"Authorization": f"Bearer {self.token}", **self.extra_headers},
            )
        except httpx.HTTPError as e:
            raise VMError(f"VM unreachable at {self.base}: {type(e).__name__}") from e
        if r.status_code == 401:
            raise VMError("VM rejected ARMARIUM_SUBMIT_TOKEN (401)", status=401)
        if r.status_code == 409 and scrape_refused:
            raise VMError(f"the site ended the visit: {r.text[:200]}", status=409)
        if r.status_code >= 400:
            raise VMError(
                f"{'the box refused the job' if not scrape_refused else 'VM ' + path} "
                f"({r.status_code}): {r.text[:200]}",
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
                timeout=min(5.0, self.timeout),
                headers={"Authorization": f"Bearer {self.token}"},
            )
        except httpx.HTTPError as e:
            raise VMError(f"VM not answering at {self.base}: {type(e).__name__}") from e
        if r.status_code >= 400:
            raise VMError(f"VM healthz -> {r.status_code}", status=r.status_code)
        return r.json() if r.content else {}

    def push_router(self, host: str, addrs: list[str], port: int = 443, *, note: str = "") -> dict:
        return self._post("/guest/router", {"host": host, "addrs": addrs, "port": port, "note": note})

    def model_probe(self, models_url: str) -> dict:
        """Ask the guest to call the model router with the key **it** holds, and report the answer."""
        return self._post(
            "/guest/model_probe",
            {"models_url": models_url},
            scrape_refused=False,
            timeout=scrape_contract.MODEL_PROBE_TIMEOUT_S + 10.0,
        )

    def push_adapter(self, site_id: str, source: str, digest: str, *, note: str = "") -> dict:
        """Install one adapter inside the guest."""
        return self._post(
            "/guest/adapter",
            {"site_id": site_id, "source": source, "digest": digest, "note": note},
            timeout=max(self.timeout, 60.0),
        )

    def fetch_pages(
        self, url: str, *, limit: int | None = None, budget_s: float | None = None, tier: str = "normal"
    ) -> dict:
        """Fetch the pages an adapter has to be written from."""
        body: dict = {"url": url, "tier": tier}
        if limit:
            body["limit"] = int(limit)
        budget = float(budget_s or 0)
        if budget:
            body["budget_s"] = budget
        return self._post("/dispatch/evidence", body, timeout=max(self.timeout, budget + 120.0, 600.0))

    def check_adapter(
        self, site_id: str, source: str, pages: list[dict], url: str = "", *, timeout_s: float = 180.0
    ) -> dict:
        """Ask the guest to run a drafted adapter over the pages it was drafted from."""
        return self._post(
            "/guest/adapter/check",
            {"site_id": site_id, "source": source, "pages": pages, "url": url, "timeout_s": timeout_s},
            timeout=timeout_s + 30.0,
            scrape_refused=False,
        )

    def dispatch_translate(self, payload: dict, *, timeout_s: float) -> dict:
        """Hand one job to the agent runner in the guest."""
        return self._post(
            translate_contract.DISPATCH_PATH,
            payload,
            timeout=max(self.timeout, timeout_s),
            scrape_refused=False,
        )

    def probe(self, url: str, adapter: str | None = None, *, session_id: str | None = None) -> dict:
        """Ask the VM to probe a novel URL (probe + a dry run of a few paragraphs)."""
        return self._post(
            "/dispatch/probe",
            {"url": url, "adapter": adapter, "session_id": session_id},
            timeout=max(self.timeout, 180.0),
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
        session_id: str | None = None,
        budget_s: int | None = None,
        politeness: str | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "novel_id": novel_id,
            "url": url,
            "politeness": politeness,
            "adapter": adapter,
            "mode": mode,
            "session_id": session_id,
        }
        if chapters:
            payload["chapters"] = chapters
        if budget_s:
            payload["budget_s"] = budget_s
        if limit:
            payload["limit"] = int(limit)
        if submit_to:
            payload["submit_to"] = submit_to
        return self._post(
            "/dispatch/scrape",
            payload,
            timeout=max(self.timeout, (float(budget_s) + 120.0) if budget_s else 0.0, 600.0),
        )

    def push_allowlist(self, domains: list[str], *, note: str = "") -> dict:
        return self._post("/guest/allowlist", {"domains": domains, "note": note})
