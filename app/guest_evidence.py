"""Gathering a site's pages, and running a drafted adapter over them — the guest's two jobs.

Nothing in an app process calls this any more: a draft is graded by dispatching it here, and the
`executes` flag exists so that a caller which arrives without permission gets a refusal instead of a
run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

from adapters.base import Blocked, Fetcher, FetchError
from app import scrape_contract
from app.pacing import Pacer

DEFAULT_CHECK_TIMEOUT_S = 180.0

_slots = threading.Semaphore(1)

_CHILD_ENV_NAMES: tuple[str, ...] = ("PATH", "LANG", "LC_ALL")

_CHILD_MARGIN_S = 15.0


class Refused(Exception):
    """The site answered while evidence was being gathered, and the answer was no."""

    def __init__(self, detail: str, *, status: int | None = None) -> None:
        super().__init__(detail)
        self.detail, self.status = detail, status


def gather(
    fetch: Fetcher,
    url: str,
    *,
    pacer: Pacer | None = None,
    limit: int | None = None,
    budget_s: float | None = None,
    render: bool = False,
    sleep: Callable[[float], None] = time.sleep,
    extra: Sequence[str] = (),
) -> dict:
    """The pages an adapter is to be written from, fetched politely and bounded.

    `extra` fetches those urls and nothing else: a draft that needed a page the first walk could not
    find — the second piece of a chapter a site splits in two, say — is answered by asking for exactly
    that, not by walking the directory again.
    """
    target = str(url or "").strip()
    if not target:
        raise ValueError("evidence request names no url")
    pages = int(limit or scrape_contract.EVIDENCE_PAGES)
    try:
        return scrape_contract.collect_evidence(
            fetch, target, limit=pages, pacer=pacer, budget_s=budget_s, render=render, sleep=sleep, extra=extra
        )
    except Blocked as e:
        raise Refused(str(e), status=e.status) from e
    except FetchError as e:
        raise Refused(f"the site could not be reached: {e}", status=e.status) from e


def _verdict_shell(site_id: str, evidence: int, finding: dict) -> dict:
    """A refusal in the exact shape the pipeline reads, for the cases that never got a verdict."""
    return {
        "ok": False,
        "loaded": False,
        "site_id": str(site_id or ""),
        "findings": [finding],
        "probe": None,
        "samples": [],
        "bulk": "",
        "evidence": evidence,
        "fetched": 0,
    }


def _hang_verdict(site_id: str, evidence: int, timeout_s: float) -> dict:
    return _verdict_shell(
        site_id,
        evidence,
        {
            "kind": "hang",
            "detail": (
                f"the adapter did not finish its check in {timeout_s:.0f}s: an adapter that "
                "loops or blocks forever is not a scraper, it is an outage"
            ),
            "blocking": True,
        },
    )


def _failed_verdict(site_id: str, evidence: int, detail: str) -> dict:
    return _verdict_shell(
        site_id,
        evidence,
        {
            "kind": "check",
            "detail": f"the check itself failed ({detail}) and could not reach a verdict — which is a refusal, not a pass",
            "blocking": True,
        },
    )


def _child_env() -> dict[str, str]:
    """The environment of a process about to run somebody else's code: see `_CHILD_ENV_NAMES`."""
    env = {k: os.environ[k] for k in _CHILD_ENV_NAMES if k in os.environ}
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_in_child(
    src: str,
    pages: list[dict],
    *,
    seed: str,
    site_id: str,
    timeout_s: float,
    rendering: bool | None = None,
    executes: bool,
) -> dict:
    """Run the check in a child process that was handed none of this program's secrets.

    `executes` travels inside the request we build, which is the only thing the child's stdin ever
    receives: the child runs a draft because this parent asked it to, never because it decided to.
    """
    child_timeout = max(5.0, float(timeout_s) - _CHILD_MARGIN_S)
    request = json.dumps(
        {
            "source": src,
            "pages": pages,
            "url": seed,
            "site_id": site_id,
            "timeout_s": child_timeout,
            "rendering": rendering,
            "executes": bool(executes),
        }
    )
    with tempfile.TemporaryDirectory(prefix="armarium-check-") as tmp:
        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "app.guest_evidence"],
                input=request.encode("utf-8"),
                capture_output=True,
                env=_child_env(),
                cwd=tmp,
                timeout=float(timeout_s) + _CHILD_MARGIN_S,
            )
        except subprocess.TimeoutExpired:
            return _hang_verdict(site_id, len(pages), timeout_s)
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return _failed_verdict(
            site_id,
            len(pages),
            f"the isolated check process exited {proc.returncode}: {(err[-1] if err else 'no output')}",
        )
    try:
        out = json.loads((proc.stdout or b"").decode("utf-8", "replace"))
    except ValueError as e:
        return _failed_verdict(site_id, len(pages), f"the isolated check printed no verdict ({e})")
    if not isinstance(out, dict):
        return _failed_verdict(site_id, len(pages), "the isolated check printed something that is not a verdict")
    return out


def run_check(
    source: str,
    pages: list[dict],
    *,
    url: str = "",
    site_id: str = "",
    timeout_s: float = DEFAULT_CHECK_TIMEOUT_S,
    isolated: bool = True,
    rendering: bool | None = None,
    executes: bool,
) -> dict:
    """Execute a drafted adapter over the pages it was written from, with a bound on the answer.

    Grading an adapter is executing it, so the caller has to say `executes` out loud: there is no
    default, and without it this refuses without spawning a child or a thread at all.
    """
    src = str(source or "")
    pages = list(pages or [])
    if not src.strip():
        raise ValueError("no adapter source to check")
    if not pages:
        raise ValueError("no pages to check the adapter against")
    seed = str(url or (pages[0].get("url") if pages else "") or "")
    if not executes:
        return scrape_contract.accept_adapter(src, pages, seed_url=seed, site_id=str(site_id or ""), rendering=rendering, executes=False)
    if isolated:
        with _slots:
            return _run_in_child(
                src,
                pages,
                seed=seed,
                site_id=str(site_id or ""),
                timeout_s=timeout_s,
                rendering=rendering,
                executes=executes,
            )
    with _slots:
        box: list[tuple[str, Any]] = []

        def _work() -> None:
            try:
                box.append(
                    (
                        "ok",
                        scrape_contract.accept_adapter(
                            src,
                            pages,
                            seed_url=seed,
                            site_id=str(site_id or ""),
                            rendering=rendering,
                            executes=executes,
                        ),
                    )
                )
            except BaseException as e:
                box.append(("err", e))

        worker = threading.Thread(target=_work, daemon=True, name="armarium-adapter-check")
        worker.start()
        worker.join(timeout_s)
        if not box:
            return _hang_verdict(site_id, len(pages), timeout_s)
        kind, value = box[0]
        if kind == "ok":
            return value
        return _failed_verdict(site_id, len(pages), f"{type(value).__name__}: {value}")


def main() -> int:
    """The child side of `isolated=True`: one JSON request on stdin, one JSON verdict on stdout."""
    raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else b""
    try:
        req = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as e:
        print(f"guest_evidence: request is not JSON: {e}", file=sys.stderr)  # noqa: T201
        return 2
    out = run_check(
        str(req.get("source") or ""),
        list(req.get("pages") or []),
        url=str(req.get("url") or ""),
        site_id=str(req.get("site_id") or ""),
        timeout_s=float(req.get("timeout_s") or DEFAULT_CHECK_TIMEOUT_S),
        isolated=False,
        rendering=req.get("rendering"),
        executes=bool(req.get("executes")),
    )
    sys.stdout.write(json.dumps(out, ensure_ascii=True, default=str))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


def summary(out: dict) -> dict[str, Any]:
    """The one-paragraph version of a check, for an event row or a log line."""
    blocking = [f for f in (out.get("findings") or []) if f.get("blocking")]
    return {
        "ok": bool(out.get("ok")),
        "site_id": out.get("site_id"),
        "blocking": len(blocking),
        "first": (str(blocking[0]["detail"]) if blocking else ""),
        "evidence": out.get("evidence"),
        "fetched": out.get("fetched"),
    }
