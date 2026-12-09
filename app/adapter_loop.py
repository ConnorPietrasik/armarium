"""From "here is a URL" to an active adapter, with a model in the middle and code on both sides."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from adapters.registry import sha256 as adapter_sha256
from app import adapters_runtime, guest_evidence, repo, scrape_contract
from app.db import DB
from app.pacing import TIERS
from app.store import Store
from app.translate_contract import Job
from app.vm_client import VMClient, VMError

EXAMPLES = ("shape_a.py", "shape_b.py")
CONTRACT_FILE = "contract/adapters_base.py"

EVIDENCE_KIND = "adapter_evidence"
DRAFT_KIND = "adapter_drafts"
CHECK_KIND = "adapter_checks"


class Pipeline(Exception):
    """The pipeline cannot continue and says why. Surfaced as a park reason, never a traceback."""


def site_id_for(url: str) -> str:
    """A deterministic site id from a URL's host: `shape-a.example` -> `shape_a_example`."""
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        raise Pipeline(f"{url!r} names no host")
    slug = re.sub(r"[^a-z0-9]+", "_", host).strip("_")
    if not slug or slug[0].isdigit():
        slug = f"site_{slug}"
    return slug[:48]


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").strip().lower()


# --- evidence --------------------------------------------------------------


def _refused(url: str, detail: str) -> Pipeline:
    """Why the box would not fetch it, in the words an operator can act on."""
    host = (urlparse(url or "").hostname or "").lower()
    text = str(detail or "")
    if "allowlist" in text.lower():
        text = (
            f"the guest is not allowed to visit {host or 'this host'} — the site allowlist is the "
            "operator's, not the pipeline's: add the domain in Operations, then queue the draft again"
        )
    return Pipeline(f"evidence: {text[:300]}")


def gather(
    db: DB,
    store: Store,
    vm: VMClient,
    *,
    url: str,
    novel_id: int,
    evidence_path: str = "",
) -> tuple[dict, str]:
    """The pages an adapter is to be written against, from the guest, once per novel."""
    if evidence_path:
        try:
            return json.loads(store.text_of(evidence_path)), evidence_path
        except (OSError, ValueError) as e:
            raise Pipeline(f"stored evidence at {evidence_path} is unreadable: {e}") from e
    if vm is None:
        raise Pipeline("no scraper VM configured, so there is no way to look at the site")
    settings = dict(db.setting("provider") or {})
    limit = int(settings.get("adapter_evidence_pages") or scrape_contract.EVIDENCE_PAGES)
    budget = float(settings.get("adapter_evidence_budget_s") or 0) or None
    tier = str(settings.get("adapter_evidence_tier") or "normal").strip().lower()
    if tier not in TIERS:
        tier = "normal"
    try:
        out = vm.fetch_pages(url, limit=limit, budget_s=budget, tier=tier)
    except VMError as e:
        raise _refused(url, e.detail) from e
    pages = [p for p in (out.get("pages") or []) if isinstance(p, dict)]
    if not any(p.get("text") for p in pages):
        why = str(out.get("stopped") or out.get("error") or "no page carried any text")
        joined = " ".join(
            [why]
            + [str(p.get("error") or "") for p in pages]
            + [str(f.get("detail") or "") for f in (out.get("failures") or [])]
        )
        if "allowlist" in joined.lower():
            raise _refused(url, why)
        raise Pipeline(f"the guest reached the site and brought back nothing readable: {why}")
    _, path = store.put_text(
        EVIDENCE_KIND,
        novel_id,
        json.dumps({"url": url, "pages": pages, "pacing": out.get("pacing"), "tier": tier}),
    )
    db.event(
        "adapter",
        f"evidence gathered from {url} on the {tier} tier: {len(pages)} page(s)",
        novel_id=novel_id,
    )
    return {"url": url, "pages": pages}, path


def page_files(evidence: dict) -> dict[str, str]:
    """The evidence as an agent can be shown it: HTML as text, and a manifest that says what is what."""
    files: dict[str, str] = {}
    manifest: list[dict[str, Any]] = []
    for i, page in enumerate(evidence.get("pages") or [], start=1):
        name = f"pages/{i:02d}-{_slug(str(page.get('name') or page.get('url') or 'page'))}.html"
        text = str(page.get("text") or "")
        if not text:
            manifest.append(
                {
                    "file": name,
                    "url": page.get("url"),
                    "status": page.get("status"),
                    "outside": bool(page.get("outside")),
                    "error": str(page.get("error") or ""),
                }
            )
            continue
        files[name] = text
        manifest.append(
            {
                "file": name,
                "url": page.get("url"),
                "status": page.get("status"),
                "outside": bool(page.get("outside")),
                "chars": len(text),
                "truncated": bool(page.get("truncated")),
            }
        )
    files["pages/manifest.json"] = json.dumps(
        {
            "seed_url": evidence.get("url") or "",
            "pages": manifest,
            "note": (
                "`outside: true` means the page is on the same host but not under the seed's own path "
                "— usually the whole-novel download page. A page with no `file` is one the site did "
                "not give: the status and error are the fact, and it is a fact worth reading."
            ),
        },
        indent=1,
        ensure_ascii=False,
    )
    return files


def _slug(text: str) -> str:
    out = re.sub(r"[^A-Za-z0-9._-]+", "-", text.split("//")[-1]).strip("-.")
    return (out or "page")[:48]


def _examples() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1] / "adapters" / "examples"
    files = {f"examples/{name}": (root / name).read_text(encoding="utf-8") for name in EXAMPLES}
    files[CONTRACT_FILE] = (root.parent / "base.py").read_text(encoding="utf-8")
    return files


# --- job assembly ----------------------------------------------------------


def draft_job(
    *,
    novel_id: int,
    url: str,
    site_id: str,
    round_: int,
    evidence: dict,
    prior: dict | None = None,
) -> Job:
    """The drafting run's directory: the pages, the contract, two worked examples, and last attempt."""
    files: dict[str, str] = {
        "brief.md": _draft_brief(url=url, site_id=site_id, round_=round_, evidence=evidence, prior=prior),
        "job.json": json.dumps(
            {
                "task": "adapter",
                "url": url,
                "site_id": site_id,
                "round": round_,
                "pages": len([p for p in evidence.get("pages") or [] if p.get("text")]),
            },
            indent=1,
        ),
        **_examples(),
        **page_files(evidence),
    }
    if prior:
        if prior.get("source"):
            files["previous/adapter.py"] = str(prior["source"])
        if prior.get("report"):
            files["previous/report.md"] = str(prior["report"])
        files["findings.md"] = _findings_md(prior.get("findings") or [])
    return Job(role="adapter_drafter", novel_id=novel_id, chapter_id=0, revision_id=0, files=files)


def review_job(
    *,
    novel_id: int,
    url: str,
    site_id: str,
    evidence: dict,
    source: str,
    report: str,
    checks: dict,
    round_: int = 1,
) -> Job:
    """The review run's directory: the draft, its own claims, what the machine saw, and the pages."""
    files: dict[str, str] = {
        "brief.md": _review_brief(url=url, site_id=site_id, checks=checks, round_=round_),
        "job.json": json.dumps(
            {"task": "adapter_review", "url": url, "site_id": site_id, "round": round_}, indent=1
        ),
        "adapter.py": source,
        "report.md": report,
        "checks.json": json.dumps(checks, indent=1, ensure_ascii=False),
        **page_files(evidence),
    }
    for sample in checks.get("samples") or []:
        number = sample.get("number") or "?"
        files[f"samples/{str(number).zfill(4)}-{_slug(str(sample.get('title') or 'chapter'))}.md"] = str(
            sample.get("text") or ""
        )
    return Job(role="adapter_reviewer", novel_id=novel_id, chapter_id=0, revision_id=0, files=files)


def _draft_brief(*, url: str, site_id: str, round_: int, evidence: dict, prior: dict | None) -> str:
    shown = [p for p in evidence.get("pages") or [] if p.get("text")]
    lines = [
        f"# adapter drafting: round {round_} for `{site_id}`",
        "",
        f"The operator asked for this book: {url}",
        "",
        f"No adapter on this system claims that host, so you are writing one. `pages/` holds "
        f"{len(shown)} page(s) the guest fetched for you — the only part of the site you will ever "
        "see. Your instructions in `agent-config/roles/adapter_drafter.md` say what to write and "
        "what you may import; read them before you open a page.",
        "",
        "`pages/manifest.json` first: it tells you which page was pasted, which are under the same "
        "path, and which are off it (that is where a whole-novel download tends to be).",
    ]
    if round_ > 1:
        lines += [
            "",
            "This is a second attempt. `previous/adapter.py` is the code, `findings.md` is what was "
            "wrong with it. Answer the findings; do not re-litigate the site.",
        ]
    if prior and prior.get("error"):
        lines += ["", f"The last attempt also failed to run: {prior['error']}"]
    return "\n".join(lines) + "\n"


def _review_brief(*, url: str, site_id: str, checks: dict, round_: int = 1) -> str:
    blocking = [f for f in checks.get("findings") or [] if f.get("blocking")]
    return (
        "\n".join(
            [
                f"# adapter review for `{site_id}`" + (f" — round {round_}" if round_ > 1 else ""),
                "",
                f"The draft in `adapter.py` was written against the pages in `pages/`, which came from "
                f"{url}.",
                "",
                f"The automated run said: {'ok' if checks.get('ok') else 'not ok'}; "
                f"{len(blocking)} blocking finding(s); probe found "
                f"{checks.get('probe', {}).get('chapters', '?')} chapter reference(s); "
                f"{len(checks.get('samples') or [])} chapter(s) extracted.",
                "",
                "Your instructions are in `agent-config/roles/adapter_reviewer.md`. The machine already "
                "executed the code; it did not read it. Write `findings.md`.",
            ]
        )
        + "\n"
    )


def _findings_md(findings: list[dict]) -> str:
    lines = ["# findings on the previous attempt", ""]
    for f in findings:
        mark = "blocking" if f.get("blocking") else "advisory"
        lines.append(f"- [{mark}] {f.get('kind')}: {f.get('detail')}")
    if len(lines) == 2:
        lines.append("- (none)")
    return "\n".join(lines) + "\n"


# --- the check -------------------------------------------------------------


MIN_GRADED_PAGES = 2


def check(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    site_id: str,
    source: str,
    evidence: dict,
    novel_id: int,
) -> dict:
    """Run the draft over the pages it came from — here *and* in the guest — and merge what they say."""
    pages = [p for p in (evidence.get("pages") or []) if p.get("raw_b64")]
    graded = len(pages) >= MIN_GRADED_PAGES
    tier = str(evidence.get("tier") or "") or "named"
    here = guest_evidence.run_check(
        source,
        pages,
        url=str(evidence.get("url") or ""),
        site_id=site_id,
    )
    findings = [dict(f) for f in here.get("findings") or []]
    there: dict[str, Any] | None = None
    if vm is not None:
        try:
            there = vm.check_adapter(site_id, source, pages, str(evidence.get("url") or ""))
        except VMError as e:
            findings.append(
                {
                    "kind": "check",
                    "detail": f"the guest did not run its own check of this draft: {e.detail[:200]}",
                    "blocking": False,
                }
            )
        else:
            for f in there.get("findings") or []:
                findings.append({**dict(f), "detail": f"[guest] {f.get('detail')}"})
    ok = bool(here.get("ok")) and (there is None or bool(there.get("ok")))
    if not graded:
        findings.insert(
            0,
            {
                "kind": "coverage",
                "detail": (
                    f"the evidence pass brought {len(pages)} page(s) (tier {tier}); this draft was not "
                    "graded — a battery run over one page reports the page's shape, not the model's work"
                ),
                "blocking": False,
            },
        )
    out = {
        "ok": ok,
        "graded": graded,
        "evidence_pages": len(pages),
        "evidence_tier": tier,
        "loaded": bool(here.get("loaded")),
        "site_id": site_id,
        "digest": adapter_sha256(source),
        "findings": findings,
        "blocking": [f for f in findings if f.get("blocking")],
        "probe": here.get("probe"),
        "samples": [
            {k: v for k, v in s.items() if k != "text"} | {"chars": len(str(s.get("text") or ""))}
            for s in here.get("samples") or []
        ],
        "bulk": here.get("bulk"),
        "evidence": here.get("evidence"),
        "fetched": here.get("fetched"),
        "app_said": here.get("ok"),
        "guest_said": there.get("ok") if there else None,
    }
    _, path = store.put_text(CHECK_KIND, novel_id, json.dumps(out | {"samples": here.get("samples")}))
    out["path"] = path
    db.event(
        "adapter",
        f"check of {site_id}: "
        + ("not graded" if not graded else ("ok" if ok else f"{len(out['blocking'])} blocking"))
        + ("" if there is not None else " (app only: guest unreachable)"),
        novel_id=novel_id,
    )
    return out


# --- queue ---------------------------------------------------------------


def enqueue_draft(
    db: DB,
    *,
    novel_id: int,
    url: str,
    site_id: str,
    round_: int = 1,
    evidence_path: str = "",
    findings: list[dict] | None = None,
    prior_draft: str = "",
) -> int | None:
    """Queue a drafting run. `findings` is the reason a second round exists."""
    payload = {
        "url": url,
        "site_id": site_id,
        "round": round_,
        "evidence": evidence_path,
        "findings": findings or [],
        "prior_draft": prior_draft,
    }
    return jobs_enqueue(db, "adapter_draft", novel_id=novel_id, payload=payload)


def enqueue_review(
    db: DB,
    *,
    novel_id: int,
    url: str,
    site_id: str,
    draft_path: str,
    check_path: str,
    round_: int,
) -> int | None:
    """Queue the review of a draft that survived its checks."""
    return jobs_enqueue(
        db,
        "adapter_review",
        novel_id=novel_id,
        payload={"url": url, "site_id": site_id, "draft": draft_path, "check": check_path, "round": round_},
    )


def build_adapter_job(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    role: str,
    queue_job_id: int,
    novel_id: int,
    url: str,
    site_id: str,
    payload: dict,
) -> Job:
    """Assemble the directory for one adapter run, fetching evidence first if this run needs any."""
    round_ = int(payload.get("round") or 1)
    if role == "adapter_reviewer":
        draft = _read_json(store, str(payload.get("draft") or ""))
        checks = _read_json(store, str(payload.get("check") or ""))
        evidence = _read_json(store, str(draft.get("evidence") or ""))
        if not draft.get("source") or not checks:
            raise Pipeline("the review job points at a draft or a check that is not in the store")
        return review_job(
            novel_id=novel_id,
            url=url,
            site_id=site_id,
            evidence=evidence,
            source=str(draft["source"]),
            report=str(draft.get("report") or ""),
            checks=checks,
            round_=round_,
        )
    evidence, path = gather(
        db, store, vm, url=url, novel_id=novel_id, evidence_path=str(payload.get("evidence") or "")
    )
    if path != str(payload.get("evidence") or ""):
        from app import jobs

        payload["evidence"] = path
        jobs.set_payload(db, queue_job_id, payload)
    prior = None
    if round_ > 1:
        before = _read_json(store, str(payload.get("prior_draft") or ""))
        prior = {
            "source": str(before.get("source") or ""),
            "report": str(before.get("report") or ""),
            "findings": list(payload.get("findings") or []),
            "error": str(payload.get("error") or ""),
        }
        if not prior["source"]:
            raise Pipeline(
                f"round {round_} was queued without the draft it is supposed to correct "
                f"({payload.get('prior_draft') or 'no path given'})"
            )
    return draft_job(
        novel_id=novel_id, url=url, site_id=site_id, round_=round_, evidence=evidence, prior=prior
    )


def _read_json(store: Store, path: str) -> dict:
    if not path:
        return {}
    try:
        return json.loads(store.text_of(path))
    except (OSError, ValueError) as e:
        raise Pipeline(f"{path} is not readable: {e}") from e


def jobs_enqueue(db: DB, type_: str, **kw: Any) -> int | None:
    """`jobs.enqueue` with the one thing it will not do for itself: these jobs are not per-chapter."""
    from app import jobs

    return jobs.enqueue(db, type_, **kw)


# --- activation ----------------------------------------------------------


def activate(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    novel_id: int,
    url: str,
    site_id: str,
    source: str,
    checks: dict,
    drafted_by: str = "",
    drafted_model: str = "",
) -> dict:
    """Make the draft the adapter for this host, then prove it on the URL a person actually pasted."""
    try:
        row = adapters_runtime.install(
            db,
            store,
            site_id=site_id,
            source=source,
            version=_version_of(source),
            hosts=tuple(checks.get("hosts") or ([h for h in [host_of(url)] if h])),
            model=drafted_model or None,
            pi_session_id=drafted_by or None,
        )
    except Exception as e:
        reason = f"the accepted draft was refused at install: {e}"
        repo.set_novel_state(db, novel_id, "failed", error=reason[:400])
        db.event("adapter", reason, novel_id=novel_id)
        return {"ok": False, "reason": reason}

    db.event(
        "adapter",
        f"{site_id}@{row['version']} activated for novel {novel_id}: "
        f"hosts {', '.join(row.get('hosts') or checks.get('hosts') or ()) or 'declared'}, "
        f"digest {str(row['digest'])[:12]}",
        novel_id=novel_id,
    )
    adapters_runtime.materialize(db, store)
    if vm is not None:
        try:
            vm.push_adapter(site_id, source, adapter_sha256(source), note=f"novel {novel_id}")
        except VMError as e:
            db.event(
                "adapter",
                f"{site_id} installed but not in the guest yet: {e.detail[:160]} "
                "(the worker will push it again)",
                novel_id=novel_id,
            )
    return probe_and_queue(db, vm, novel_id=novel_id, url=url, site_id=site_id)


def probe_and_queue(db: DB, vm: VMClient | None, *, novel_id: int, url: str, site_id: str) -> dict:
    """Probe the operator's URL with the new adapter, store what it found, and queue the scrape."""
    repo.set_novel_adapter(db, novel_id, site_id)
    if vm is None:
        jobs_enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "adapter": site_id})
        repo.set_novel_state(
            db,
            novel_id,
            "queued",
            clear_error=True,
            progress="adapter installed, no VM to probe",
        )
        db.event("adapter", f"{site_id} active; novel queued without a probe", novel_id=novel_id)
        return {"ok": True, "probed": False, "site_id": site_id}
    try:
        probe = vm.probe(url, site_id)
    except VMError as e:
        reason = f"the adapter was accepted but could not probe the URL it was written for: {e.detail[:200]}"
        repo.set_novel_state(db, novel_id, "failed", error=reason[:400])
        db.event("adapter", reason, novel_id=novel_id)
        return {"ok": False, "reason": reason}
    repo.set_novel_meta(
        db,
        novel_id,
        title=probe.get("title"),
        author=probe.get("author"),
        synopsis=probe.get("synopsis"),
        status=probe.get("status"),
        complete=repo.is_completed(probe.get("status"), probe.get("complete")),
    )
    chapters = list(probe.get("chapters") or [])
    for c in chapters:
        repo.upsert_chapter(
            db,
            novel_id,
            number=c.get("number"),
            title=c.get("title"),
            url=c.get("url"),
            kind=c.get("kind") or "chapter",
        )
    jobs_enqueue(db, "scrape", novel_id=novel_id, payload={"url": url, "mode": "bulk", "adapter": site_id})
    repo.set_novel_state(db, novel_id, "queued", progress=f"adapter {site_id} drafted and probed")
    db.event(
        "adapter",
        f"{site_id} is active: {len(chapters)} chapter reference(s) on {url}, scrape queued",
        novel_id=novel_id,
    )
    return {"ok": True, "probed": True, "site_id": site_id, "chapters": len(chapters)}


def _version_of(source: str) -> str:
    m = re.search(r'adapter_version\s*=\s*["\']([^"\']+)["\']', source)
    return m.group(1) if m else "drafted-1"


# --- parking -------------------------------------------------------------


def park(db: DB, novel_id: int, *, rounds: int, findings: list[dict], site_id: str, reason: str = "") -> None:
    """Stop, say why, and leave it for a person."""
    lead = str(reason or "").strip().rstrip(".") or f"stopped after {rounds} round(s)"
    detail = "; ".join(f"{f.get('kind')}: {f.get('detail')}" for f in findings[:3])
    text = f"adapter drafting for `{site_id}` {lead} ({rounds} round(s))."
    if detail:
        text = text[:-1] + f": {detail[:300]}."
    text += (
        " The evidence, each draft and each check are stored; the novel needs an adapter written by "
        "hand or a second look at what was fetched."
    )
    repo.set_novel_state(db, novel_id, "failed", error=text[:400])
    db.event("adapter", text, novel_id=novel_id)


def rounds_allowed(db: DB) -> int:
    settings = dict(db.setting("provider") or {})
    return max(1, int(settings.get("adapter_rounds") or 3))


def note(db: DB, novel_id: int, text: str) -> None:
    """One line for the operator's timeline. Cheap, and the only trace a parked round leaves."""
    db.event("adapter", text, novel_id=novel_id)


def now_s() -> float:
    return time.time()
