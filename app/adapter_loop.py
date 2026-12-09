"""From "here is a URL" to an active adapter, with a model in the middle and code on both sides.

A site adapter used to be something a person wrote while looking at a site. That does not scale past
the two sites this system was built against, and it is also the part of the job a model is genuinely
good at: read a page, find the container, write the parser. What a model is *not* good at is knowing
when it has invented something, which is the exact failure mode of adapter writing — a selector that
looks plausible, a chapter number off by one, a download URL that reads like every other download URL
on the family of sites like this one.

So the shape is: a model drafts, and things that are not models decide.

    adapter_draft    gather evidence -> drafter runs -> *run the draft over the pages* ->
    adapter_review   a second, different role reads the draft against the pages -> activate

Three rules hold it together, and each of them exists because the naive version of this pipeline is
dangerous in a specific way:

*   **The pages are the ground truth and they are the app's, not the model's.** `collect_evidence`
    fetches them (paced, bounded, in the guest), stores the bytes, and hands the agent *text*. The
    acceptance run then replays the bytes. A drafting agent has no fetch tool and never sees the raw
    bytes it could have been tempted to write parsers against from memory; the check that follows has
    both, and does not need an opinion about whether the code is right.
*   **The draft is executed before it is believed, twice.** Once here, once in the guest
    (`app/scrape_contract.accept_adapter`, run on both sides). An app that generates code and then
    ships it because a language model said it looks fine is marking its own homework in a box that
    then goes and talks to a web server on the owner's IP.
*   **Nothing here is allowed to spin.** Drafts are bounded (`adapter_rounds`), silence is bounded
    (`agent_timeout_s`, `agent_redispatch`), the visit is bounded, and when the bound runs out the
    novel is *parked* with a sentence an operator can act on. An unbounded loop in this pipeline
    spends money on a model to produce a worse adapter each time.

What it does not do: scrape. Activation re-probes the operator's URL through the guest using the
adapter that has just been accepted, because a scraper that has never fetched the page a person
actually pasted has not been tested at all — and then queues an ordinary scrape job. From there the
novel is on the road every other novel is on.
"""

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

#: The reference adapters, shipped in the job directory as text. They live in `adapters/examples/`
#: rather than `test/mocks/` because the pipeline reads them at run time: an app that shipped an
#: adapter could not otherwise show a model what a good one looks like.
EXAMPLES = ("shape_a.py", "shape_b.py")
#: The contract, verbatim, beside them. A model that has to guess an interface invents one, and the
#: invented one is usually a `dict`.
CONTRACT_FILE = "contract/adapters_base.py"

#: the pipeline's own file kinds in the object store
EVIDENCE_KIND = "adapter_evidence"
DRAFT_KIND = "adapter_drafts"
CHECK_KIND = "adapter_checks"


class Pipeline(Exception):
    """The pipeline cannot continue and says why. Surfaced as a park reason, never a traceback."""


def site_id_for(url: str) -> str:
    """A deterministic site id from a URL's host: `shape-a.example` -> `shape_a_example`.

    Derived rather than chosen because two runs against the same host must produce the same id, and
    because a human naming a site is how the same site ends up with two adapters. The host is the
    identity the guest's allowlist and the adapter's own `hosts` both speak, so the id is a spelling
    of the thing that already decides routing.
    """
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
    """Why the box would not fetch it, in the words an operator can act on.

    The site allowlist is deliberately the operator's and not the pipeline's — an agent reading hostile
    text must not choose which hosts the box may reach — so a refusal is correct behaviour and the only
    thing left to get right is the sentence: name the host, name the door, say what to do next.
    """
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
    """The pages an adapter is to be written against, from the guest, once per novel.

    A round-two draft is shown the *same* evidence it failed on. Re-fetching would be both a second
    set of requests to a site that has already been asked (the politeness ledger is app-side, but the
    site's patience is not) and a moving target: a reviewer cannot say "your second attempt fixed the
    problem" about a different set of pages.
    """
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
        # A refusal is a different sentence from a failure, and the actionable one is the refusal: the
        # egress list belongs to the operator, and the pipeline asking for a page the box may not fetch
        # will keep asking for it every round unless the reason says who has to move.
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
    # The tier belongs in the sentence because it is the explanation when the count is small: one page
    # on the `safe` tier is the pacer refusing, not an empty site, and a drafter shown one page is being
    # asked to write an adapter for a book from a paragraph.
    db.event(
        "adapter",
        f"evidence gathered from {url} on the {tier} tier: {len(pages)} page(s)",
        novel_id=novel_id,
    )
    return {"url": url, "pages": pages}, path


def page_files(evidence: dict) -> dict[str, str]:
    """The evidence as an agent can be shown it: HTML as text, and a manifest that says what is what.

    The raw bytes stay in the store. What goes in the job directory is the same characters, decoded,
    plus `manifest.json` naming each page's URL, status and whether it sat outside the book's own
    directory. Nothing here is the base64 the replay runs on: an agent that could copy the bytes it
    was *shown* into a parser test would be a lot easier to fool than one that has to describe them.
    """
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
    """The drafting run's directory: the pages, the contract, two worked examples, and last attempt.

    `prior` is what went wrong the last time — the automated findings and the reviewer's — plus the
    source that produced them. It goes in whole. A drafter that cannot see the code it is being asked
    to improve writes a second opinion about the site instead of a second attempt at the file.
    """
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
    """The review run's directory: the draft, its own claims, what the machine saw, and the pages.

    `checks.json` is included so the reviewer is not asked to re-derive what was executed — it is
    asked what only a reader can see, which is whether the extracted text is the fiction. Samples are
    the extraction as the pipeline would store it, one file per chapter, so a finding can name one.
    """
    files: dict[str, str] = {
        "brief.md": _review_brief(url=url, site_id=site_id, checks=checks, round_=round_),
        # `round` belongs in the job's own identity, not just in the queue row. A job id is a hash of
        # the files it is made of, so a second round whose redraft came back byte-identical would be
        # "the same job" — and `record_agent_dispatch` replaces a job id it has already seen, which
        # quietly deletes the first review from `agent_runs`. The reviewer is also told which round it
        # is looking at, because "this is the second time anyone has asked" changes what worth saying.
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


#: How much evidence a draft has to be *graded* against. One page can be a chapter, a cookie wall, or
#: the single page a `safe`-tier pacer allowed inside the budget — and a battery run over it produces
#: blocking findings about a site nobody showed the drafter. Refusing to grade is not leniency: it is the
#: difference between telling an operator "this model cannot read a site" and "we got one page".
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
    """Run the draft over the pages it came from — here *and* in the guest — and merge what they say.

    Both sides run the same function on the same bytes, and the merge is deliberately a concatenation
    rather than a preference. They are expected to agree, and when they do not the difference is the
    most interesting thing in the pipeline: same code, same pages, two different answers means one of
    the two boxes is not the box anyone thinks it is.

    A guest that cannot be reached is reported, not hidden. The install step re-checks the source in
    the guest anyway, so this is a degraded run rather than an unsafe one — but "we graded this only
    with the app's own grader" has to be visible, because it is exactly the sentence you want in the
    log the day something is wrong with a shipped adapter.
    """
    pages = [p for p in (evidence.get("pages") or []) if p.get("raw_b64")]
    graded = len(pages) >= MIN_GRADED_PAGES
    # The tier the walk actually ran on, from the pacer's own report — the sentence a park carries has
    # to name the thing an operator would change, and the pacing state is keyed by host, not by us.
    # The tier the walk ran on, as the pass that ran it recorded it: the sentence a park carries has to
    # name the thing an operator would change, and guessing it from pacing state keyed by host is how it
    # came out as "named" on the first live run.
    tier = str(evidence.get("tier") or "") or "named"
    # `run_check` rather than `accept_adapter`: the same bounded runner the guest uses, because a
    # drafted adapter that loops forever has to be *answered* "it hung" by both sides rather than
    # hang one of them.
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
        # `graded` is not `ok`. A run over a one-page sample cannot conclude anything, and the pipeline
        # must not spend its rounds — each one a model call — redrafting against evidence that will not
        # improve, nor install an adapter whose clean review only means the reviewer saw nothing to see.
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
    # The samples go to the store whole: the reviewer is shown the extracted text, and a reviewer
    # handed only the byte count is being asked to judge a summary of the thing under review.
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
    """Queue a drafting run. `findings` is the reason a second round exists.

    `prior_draft` is the path of the previous round's stored draft. It rides in the payload rather
    than being looked up because the store is content-addressed and cannot be searched: a run finds
    its own history through the job that asked for it, which is also the only honest chain — the
    object referenced here is literally the one whose findings are attached.
    """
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
    """Queue the review of a draft that survived its checks.

    The paths rather than the content: a reviewer's job directory is assembled at dispatch time out of
    the same stored bytes the checks ran on, so the thing reviewed is the thing that was executed.
    """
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
    """Assemble the directory for one adapter run, fetching evidence first if this run needs any.

    Called by the worker, not by the answer handler, because this is the slow half: on the first round
    it walks the site. Everything else in here is pure assembly from bytes already in the store.
    """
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
    """Make the draft the adapter for this host, then prove it on the URL a person actually pasted.

    Installation is the ordinary door (`adapters_runtime.install`): object store, table row,
    materialised file, and the same `check_source` an operator's CLI goes through. Then the guest is
    told, and then — this is the part that is easy to skip — the novel is probed with it. Without that
    probe, "active" means "passed a test on pages we chose", and the operator's book is where the
    other meaning gets tested.
    """
    try:
        row = adapters_runtime.install(
            db,
            store,
            site_id=site_id,
            source=source,
            version=_version_of(source),
            # The row's host list is what `REGISTRY.for_host` consults on the app side, so a drafted
            # adapter installed with an empty one is invisible to the next URL for the same site: the
            # operator pastes a second book and the pipeline drafts a second adapter for a host it already
            # reads. Measured on the first live activation, where `hosts_json` came back `[]`.
            hosts=tuple(checks.get("hosts") or ([h for h in [host_of(url)] if h])),
            # The row's host list is
            # Both provenance fields are the row's own: `pi_session_id` is the only link back to the run
            # that wrote this file (what it was shown, what it cost, what the reviewer said), and
            # `install` records the row as agent-drafted *because* that id is present.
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
            # Installed here, missing there: the worker's next pass pushes it again, because the
            # guest's health reports digests and the sync compares them rather than hoping.
            db.event(
                "adapter",
                f"{site_id} installed but not in the guest yet: {e.detail[:160]} "
                "(the worker will push it again)",
                novel_id=novel_id,
            )
    return probe_and_queue(db, vm, novel_id=novel_id, url=url, site_id=site_id)


def probe_and_queue(db: DB, vm: VMClient | None, *, novel_id: int, url: str, site_id: str) -> dict:
    """Probe the operator's URL with the new adapter, store what it found, and queue the scrape.

    Shared with `POST /api/novels` deliberately: an adapter that was drafted for a URL and a probe of
    that same URL are the same two facts, and two implementations of them is two places to be wrong.
    """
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
    """Stop, say why, and leave it for a person.

    Parking is the correct ending for a model that cannot do the task, and the only unacceptable one
    is a loop. The caller's `reason` leads when it gives one, because "rounds exhausted" and "the site
    gave us one page" are different failures with different next moves, and a message that always names
    the rounds hides the second one — which is the one an operator can actually fix, by looking at the
    site or re-tuning the evidence tier. The findings follow: the next move is either to read the
    evidence or to write the adapter by hand, and both need to know what the machine could not see.
    """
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
