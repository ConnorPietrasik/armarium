"""App -> scraper VM dispatch client.

Plain HTTP on the VM's ingress interface: no Traefik route, no subdomain, reachable only
from the edge segment, and still authenticated with ARMARIUM_SUBMIT_TOKEN (reachability is
not a gate). This client is the app's only outbound call other than the model router — the
app container itself has no internet egress.
"""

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
        """The guest's own sentence, for a finding an operator has to read.

        `reason` is what the app logs; this is what goes into an adapter's park reason and the UI, where
        "the box refused the job (422)" is useless and `adapter xyz refused: imports 'socket'` is the
        whole answer. Same string today, named separately so the two uses do not get conflated later.
        """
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
            # The guest says the site refused us; that is data, not a crash.
            # Not "blocked": the guest already decided between a refusal and a site that never
            # answered, and its sentence is the part a person acts on. Overwriting it with one word
            # turns a timeout into a hunt for a block that is not there.
            raise VMError(f"the site ended the visit: {r.text[:200]}", status=409)
        if r.status_code >= 400:
            # The status in the sentence, always. "site blocked the scrape" as the meaning of *every*
            # 409 made an agent dispatch that the box refused for want of a router exception read as a
            # problem with the novel's website, and `/guest/translate` refuses 409 for its own reason.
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
        """Tell the guest which address the model router lives at, so the agents it runs can
        reach it. Literal addresses: this side resolves the name, the guest installs numbers."""
        return self._post("/guest/router", {"host": host, "addrs": addrs, "port": port, "note": note})

    def model_probe(self, models_url: str) -> dict:
        """Ask the guest to call the model router with the key **it** holds, and report the answer.

        `model_router` can only ever prove this process's credential, and the guest carries its own copy,
        baked into the image at build time. The doctor's `vm_agent_model_key` asks the question that
        actually matters for a chapter — will a `pi` run in that box be accepted by the router — and only
        that box can answer it. It is one `GET /models`: no completion, no tokens, and no site contacted
        (the box has no route to this address except the exception this app pushed).
        """
        return self._post(
            "/guest/model_probe",
            {"models_url": models_url},
            scrape_refused=False,
            # longer than the guest's own `MODEL_PROBE_TIMEOUT_S`: the box has to be allowed to answer
            # "it did not answer". If this side gave up first the operator would read a timeout here and
            # go looking for a network fault, when the guest had already measured one.
            timeout=scrape_contract.MODEL_PROBE_TIMEOUT_S + 10.0,
        )

    def push_adapter(self, site_id: str, source: str, digest: str, *, note: str = "") -> dict:
        """Install one adapter inside the guest.

        The guest re-runs the safety check before it executes anything and answers with the digest of
        what it loaded, so this returns evidence rather than a receipt. A refusal is a 422 and raises
        `VMError` with every reason attached, which is what the operator (and the reviewing agent) reads.
        """
        return self._post(
            "/guest/adapter",
            {"site_id": site_id, "source": source, "digest": digest, "note": note},
            timeout=max(self.timeout, 60.0),
        )

    def fetch_pages(
        self, url: str, *, limit: int | None = None, budget_s: float | None = None, tier: str = "normal"
    ) -> dict:
        """Fetch the pages an adapter has to be written from.

        Slow by design: the guest paces these exactly as it paces a scrape, so a request for eight
        pages on a site it has already met can legitimately take a quarter of an hour. The timeout
        follows the budget rather than the default, or the pipeline would report "VM unreachable"
        about a guest that was being polite.

        `tier` is named because the box's default is the cautious one and caution has a price here: on
        the `safe` tier the pacer wants two to six minutes before it will even start, so an eight-page
        evidence pass ends at one page and the drafter is asked to describe a site from a paragraph.
        `normal` (30-90 s apart) is what the pipeline asks for unless an operator has said otherwise.
        """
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
        """Ask the guest to run a drafted adapter over the pages it was drafted from.

        The app could run this itself and does as well; asking the box is the point, because the app
        wrote the code and must not be its only grader.
        """
        return self._post(
            "/guest/adapter/check",
            {"site_id": site_id, "source": source, "pages": pages, "url": url, "timeout_s": timeout_s},
            timeout=timeout_s + 30.0,
            scrape_refused=False,
        )

    def dispatch_translate(self, payload: dict, *, timeout_s: float) -> dict:
        """Hand one job to the agent runner in the guest.

        The answer is "the guest accepted the job", not "here is the translation": the result comes
        back over the submit listener, the same shape as a scrape. A guest that cannot reach the
        router or has no `pi` says so here with a 4xx/5xx, which is why the guest checks those
        before it forks anything.
        """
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
            # Named, not inherited: the box must scrape at this novel's tier rather than at whatever pace
            # its pacer last happened to learn.
            "politeness": politeness,
            "adapter": adapter,
            "mode": mode,
            "session_id": session_id,
        }
        if chapters:
            payload["chapters"] = chapters
        if budget_s:
            # The visit's share of the wall clock. The guest stops itself at this, so the two bounds
            # below are one promise: the app always waits longer than the guest said it would, and a
            # scrape is never reported as failed while it is still being polite.
            payload["budget_s"] = budget_s
        if limit:
            # Pages per visit. The guest already knows how to honour it (`scrape_contract.run_scrape`)
            # and it bounds pages *fetched*, not chapters stored — a bulk file is never truncated.
            payload["limit"] = int(limit)
        if submit_to:
            payload["submit_to"] = submit_to
        return self._post(
            "/dispatch/scrape",
            payload,
            timeout=max(self.timeout, (float(budget_s) + 120.0) if budget_s else 0.0, 600.0),
        )

    def push_allowlist(self, domains: list[str], *, note: str = "") -> dict:
        """Push the DB-owned domain allowlist to the guest proxy. The guest rewrites its
        proxy config and reloads it — never a VM restart, never a re-sync of anything.
        The mechanism that makes the proxy the only egress path is part of the image and
        is not reachable from here."""
        return self._post("/guest/allowlist", {"domains": domains, "note": note})
