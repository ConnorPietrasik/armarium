"""From "here is a URL" to an active adapter, with a model in the middle and the code run in the guest."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from adapters.base import host_of
from adapters.registry import sha256 as adapter_sha256
from app import adapters_runtime, metadata, repo, scrape_contract
from app.db import DB
from app.store import Store
from app.translate_contract import Job
from app.vm_client import VMClient, VMError

EXAMPLES = ("shape_a.py", "shape_b.py", "shape_c.py")
CONTRACT_FILE = "contract/adapters_base.py"
# The contract names the types an adapter returns; these are the functions it may call. Sent with it
# because a drafter that guesses a name here spends the round on an ImportError instead of the site.
TEXT_MODULES = ("encoding.py", "html_extract.py", "normalize.py", "numerals.py", "split.py")

EVIDENCE_KIND = "adapter_evidence"
DRAFT_KIND = "adapter_drafts"
CHECK_KIND = "adapter_checks"


class Pipeline(Exception):
    """The pipeline cannot continue and says why. Surfaced as a park reason, never a traceback."""


# --- evidence --------------------------------------------------------------


def _no_evidence(url: str, detail: str) -> Pipeline:
    """Why the evidence pass could not fetch it, in the words an operator can act on."""
    host = host_of(url)
    return Pipeline(f"could not gather evidence from {host or url}: {detail or ''}")


def gather(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    url: str,
    novel_id: int,
    evidence_path: str = "",
    render: bool = True,
    extra: Sequence[str] = (),
) -> tuple[dict, str]:
    """The pages an adapter is to be written against, from the guest, once per novel.

    Every page is loaded twice: the bytes the site answered with, and the page its own JavaScript
    left on the screen. That second copy is the only ground truth there is about a site that serves
    a permutation to a machine and a book to a reader — without it, nothing in the pipeline can tell
    an extract that reads like prose from one that is a shuffled copy of the chapter. It costs a
    request a page.

    `extra` is the other kind of walk: those urls and nothing else, merged into the evidence at
    `evidence_path` rather than replacing it. It is how a site that splits one chapter over several
    pages gets read at all — the directory links the first piece and no second piece, so the pages a
    stitching draft needs can only come from the draft saying so.
    """
    held: dict = {}
    if evidence_path:
        try:
            got = json.loads(store.text_of(evidence_path))
        except (OSError, ValueError) as e:
            raise Pipeline(f"stored evidence at {evidence_path} is unreadable: {e}") from e
        if not isinstance(got, dict):
            # A top-up merges into what is stored at this path; a file that is not an evidence
            # document would be replaced in silence, and the walk's pages gone without a word.
            raise Pipeline(f"stored evidence at {evidence_path} is not an evidence document")
        held = got
    if evidence_path and not extra:
        return held, evidence_path
    if vm is None:
        raise Pipeline("no scraper VM configured, so there is no way to look at the site")
    settings = dict(db.setting("provider") or {})
    limit = int(settings.get("adapter_evidence_pages") or scrape_contract.EVIDENCE_PAGES)
    budget = float(settings.get("adapter_evidence_budget_s") or 0) or None
    try:
        out = vm.fetch_pages(url, limit=limit, budget_s=budget, render=render, extra=extra)
    except VMError as e:
        raise _no_evidence(url, e.detail) from e
    pages = [p for p in (out.get("pages") or []) if isinstance(p, dict)]
    if not any(p.get("text") for p in pages):
        why = str(out.get("stopped") or out.get("error") or "no page carried any text")
        if not extra:
            raise Pipeline(f"the guest reached the site and brought back nothing readable: {why}")
    failures = out.get("failures") or []
    meta = dict(out.get("meta") or {})
    if held:
        pages = _merge(held.get("pages") or [], pages)
        failures = _merge(held.get("failures") or [], failures)
        # A url that came back as a page is not a failure any more.
        served = {str(p.get("url")) for p in pages}
        failures = [f for f in failures if str(f.get("url")) not in served]
        # The document's meta describes the walk the pages came from: a top-up's own counts and stop
        # reason are about a second, smaller operation, and must not stand in for the first's.
        meta = dict(held.get("meta") or {})
        meta["asked_for"] = list(dict.fromkeys([*(_asked_for(held)), *(_asked_for(out))]))
    doc = {
        "url": url,
        "pages": pages,
        "failures": failures,
        "meta": meta,
        "pacing": out.get("pacing"),
        # A top-up asks for pages only, so it must not undo the DOMs the first walk already paid for.
        "rendered": bool(render) or any(p.get("rendered_b64") for p in pages),
    }
    _, path = store.put_text(
        EVIDENCE_KIND,
        novel_id,
        json.dumps(doc),
    )
    shown = sum(1 for p in pages if p.get("rendered_b64"))
    db.event(
        "adapter",
        (f"asked the site for {len(extra)} page(s) a draft needed: " if extra else "")
        + f"evidence gathered from {url}: {len(pages)} page(s)"
        + (f", {shown} of them through the browser" if render else ""),
        novel_id=novel_id,
    )
    return doc, path


def _asked_for(doc: dict) -> list:
    return [str(u) for u in ((doc.get("meta") or {}).get("asked_for") or [])]


def _merge(held: Sequence[dict], more: Sequence[dict]) -> list[dict]:
    """Pages already in hand stay, and a page asked for again replaces its earlier copy."""
    by_url = {str(p.get("url")): p for p in held if isinstance(p, dict)}
    for page in more:
        if isinstance(page, dict):
            by_url[str(page.get("url"))] = page
    return list(by_url.values())


def walked_dom(evidence: dict) -> bool:
    """Did this walk leave a DOM behind? One answer, read the same way by the pool below and by the
    top-up that decides whether a page it goes and fetches has to be rendered too.
    """
    return any(p.get("rendered_b64") for p in evidence.get("pages") or [] if isinstance(p, dict))


def evidence_urls(evidence: dict, *, browser: bool = False) -> set[str]:
    """Urls the evidence can serve a chapter from — the pool `ReplayFetcher` builds for that tier.

    A browser tier replays from the DOM, so bytes alone are not holding a page for it. Only once the
    walk has rendered something: a walk that rendered nothing is a box with no browser, and asking
    that box a second time is a loop and not a fallback.
    """
    pages = [p for p in evidence.get("pages") or [] if isinstance(p, dict)]
    rendered = walked_dom(evidence)
    out = set()
    for page in pages:
        held = page.get("rendered_b64") if browser and rendered else page.get("raw_b64")
        if held:
            out.add(str(page.get("url")))
    return out


def page_files(evidence: dict) -> dict[str, str]:
    """The evidence as an agent can be shown it: HTML as text, and a manifest that says what is what."""
    files: dict[str, str] = {}
    pages = [*(evidence.get("pages") or []), *(evidence.get("failures") or [])]
    manifest: list[dict[str, Any]] = []
    for i, page in enumerate(pages, start=1):
        name = f"pages/{i:02d}-{_slug(str(page.get('name') or page.get('url') or 'page'))}.html"
        text = str(page.get("text") or "")
        if not text:
            absent: dict[str, Any] = {
                "url": page.get("url"),
                "status": page.get("status"),
                "outside": bool(page.get("outside")),
                "error": str(page.get("error") or ""),
            }
            if page.get("asked_for"):
                absent["asked_for"] = True
            manifest.append(absent)
            continue
        files[name] = text
        entry: dict[str, Any] = {
            "file": name,
            "url": page.get("url"),
            "status": page.get("status"),
            "outside": bool(page.get("outside")),
            "chars": len(text),
        }
        if page.get("asked_for"):
            entry["asked_for"] = True
        if page.get("rendered_b64"):
            dom = base64.b64decode(str(page["rendered_b64"])).decode("utf-8", "replace")
            shown = f"pages/{i:02d}-{_slug(str(page.get('name') or page.get('url') or 'page'))}.rendered.html"
            files[shown] = dom
            entry["rendered"] = shown
            entry["rendered_chars"] = len(dom)
            if page.get("bytes_empty"):
                entry["bytes_empty"] = True
            else:
                entry["same_as_bytes"] = _in_order(text, dom)
        elif page.get("render_error"):
            entry["render_error"] = str(page["render_error"])
        manifest.append(entry)
    files["pages/manifest.json"] = json.dumps(
        {
            "seed_url": evidence.get("url") or "",
            "pages": manifest,
            "note": (
                "`outside: true` means the page is on the same host but not under the seed's own path "
                "— usually the whole-novel download page. A page with no `file` is one the site did "
                "not give: the status and error are the fact, and it is a fact worth reading. "
                "`rendered` is the same url loaded through a browser: when `same_as_bytes` is false "
                "the two disagree, and one of them is not the page a reader sees. `bytes_empty` means "
                "the bytes carried no words, so the rendered copy is the page. `asked_for: true` means "
                "a page an earlier attempt asked for and the first walk could not find — usually the "
                "second piece of a chapter this site splits over several pages, and the reason such a "
                "chapter can be pieced back together at all."
            ),
        },
        indent=1,
        ensure_ascii=False,
    )
    return files


_SCRIPTISH = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_TAGISH = re.compile(r"<[^>]+>")


def _in_order(raw: str, dom: str) -> bool:
    """Are the bytes' own sentences still in the order the browser left them?

    A site that reorders or injects with JavaScript answers the same url a second time, and this is
    the one-line fact that says so without asking a model to diff two files. Anything the browser
    added between them is fine; anything moved is not. Both sides are compared as bare text, so a
    wrapper the browser adds inside a sentence is not a move.
    """
    plain = re.sub(r"\s+", "", _TAGISH.sub(" ", _SCRIPTISH.sub(" ", dom)))
    chunks = [c for c in (re.sub(r"\s+", "", x) for x in _TAGISH.split(_SCRIPTISH.sub(" ", raw))) if len(c) >= 6]
    if not chunks:
        return True
    pos = -1
    for chunk in chunks:
        pos = plain.find(chunk, pos + 1)
        if pos < 0:
            return False
    return True


def _slug(text: str) -> str:
    out = re.sub(r"[^A-Za-z0-9._-]+", "-", text.split("//")[-1]).strip("-.")
    return (out or "page")[:48]


def _examples() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    files = {f"examples/{name}": (root / "adapters" / "examples" / name).read_text(encoding="utf-8") for name in EXAMPLES}
    files[CONTRACT_FILE] = (root / "adapters" / "base.py").read_text(encoding="utf-8")
    for name in TEXT_MODULES:
        files[f"contract/text/{name}"] = (root / "app" / "text" / name).read_text(encoding="utf-8")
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
    """The drafting run's directory: the pages, the contract, the worked examples, and last attempt."""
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
        "job.json": json.dumps({"task": "adapter_review", "url": url, "site_id": site_id, "round": round_}, indent=1),
        "adapter.py": source,
        "report.md": report,
        "checks.json": json.dumps(checks, indent=1, ensure_ascii=False),
        **page_files(evidence),
    }
    for sample in checks.get("samples") or []:
        number = sample.get("number") or "?"
        files[f"samples/{str(number).zfill(4)}-{_slug(str(sample.get('title') or 'chapter'))}.md"] = str(sample.get("text") or "")
    return Job(role="adapter_reviewer", novel_id=novel_id, chapter_id=0, revision_id=0, files=files)


def _draft_brief(*, url: str, site_id: str, round_: int, evidence: dict, prior: dict | None) -> str:
    shown = [p for p in evidence.get("pages") or [] if p.get("text")]
    rendered = [p for p in shown if p.get("rendered_b64")]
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
    if rendered:
        disagreeing = [p for p in rendered if not p.get("bytes_empty") and not _in_order(str(p.get("text") or ""), _dom_of(p))]
        lines += [
            "",
            f"{len(rendered)} of these pages were also loaded through a browser, and the manifest names "
            "that copy beside the bytes. Where `same_as_bytes` is false the two disagree — the site "
            "reorders, injects or hides something in JavaScript — and one of them is not what a reader "
            "sees. Decide which one is the book, write the adapter for that one, and say in "
            "`report.md` which page proves it. If the rendered copy is the book, that is what "
            "`needs_browser = True` is for.",
        ]
        if disagreeing:
            lines += [
                "",
                f"On {len(disagreeing)} page(s) the bytes and the browser do not agree; those are the ones to settle first.",
            ]
    if round_ > 1:
        lines += [
            "",
            "This is a second attempt. `previous/adapter.py` is the code, `findings.md` is what was "
            "wrong with it. Answer the findings; do not re-litigate the site.",
        ]
        if prior and prior.get("rewalk"):
            lines += [
                "",
                "The site was walked again for this round, so `pages/` is this round's fetch: match a "
                "finding's page references by url in the manifest, not by file name.",
            ]
    if prior and prior.get("error"):
        lines += ["", f"The last attempt also failed to run: {prior['error']}"]
    return "\n".join(lines) + "\n"


def _dom_of(page: dict) -> str:
    return base64.b64decode(str(page.get("rendered_b64") or "")).decode("utf-8", "replace")


def _review_brief(*, url: str, site_id: str, checks: dict, round_: int = 1) -> str:
    blocking = [f for f in checks.get("findings") or [] if f.get("blocking")]
    # `probe` is absent exactly when probe() raised, and "0 chapter reference(s)" there reads as "the
    # site has no chapters" — the opposite of the finding beside it.
    chapters = (checks.get("probe") or {}).get("chapters")
    probe = f"{len(chapters or [])} chapter reference(s)" if chapters is not None else "no probe summary: probe() raised"
    return (
        "\n".join(
            [
                f"# adapter review for `{site_id}`" + (f" — round {round_}" if round_ > 1 else ""),
                "",
                f"The draft in `adapter.py` was written against the pages in `pages/`, which came from {url}.",
                "",
                f"The automated run said: {'ok' if checks.get('ok') else 'not ok'}; "
                f"{len(blocking)} blocking finding(s); probe found "
                f"{probe}; "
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

# A guest that is merely unreachable is not a verdict on the draft, so a transport failure is asked
# about a few times before it is allowed to park a novel. A refusal is not retried: the guest answered.
CHECK_ATTEMPTS = 3
CHECK_RETRY_S = 5.0


def check(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    site_id: str,
    source: str,
    evidence: dict,
    novel_id: int,
    sleep: object = time.sleep,
) -> dict:
    """Send the draft to the guest and report what it says.

    The check *is* the execution, and the guest is the only place adapters execute, so there is no
    local copy of this any more: running the draft here would be running model-written code from a
    hostile site inside the process that holds the edge key. A draft this box cannot ask about is a
    refusal, not a pass.
    """
    pages = [p for p in (evidence.get("pages") or []) if p.get("raw_b64") or p.get("rendered_b64")]
    graded = len(pages) >= MIN_GRADED_PAGES
    url = str(evidence.get("url") or "")
    there: dict[str, Any] | None = None
    findings: list[dict] = []
    #: why nothing ran, in the operator's words, or "" when something did
    never_ran = ""
    #: nothing ran it *and nobody can say why* — the guest was not there to answer, which is the one
    #: case where a redraft would be answering an infrastructure failure the drafter cannot act on
    unavailable = False
    if vm is None:
        never_ran = "no scraper VM is configured"
        unavailable = True
        findings.append(
            {
                "kind": "check",
                "detail": (
                    f"nothing ran this draft: {never_ran}. Adapters execute in the guest and nowhere else,"
                    " and an unexecuted draft is not evidence that it works"
                ),
                "blocking": True,
            }
        )
    elif not pages:
        never_ran = "the evidence pass brought no page to send"
        findings.append(
            {
                "kind": "coverage",
                "detail": f"nothing was sent to the guest: {never_ran}",
                "blocking": True,
            }
        )
    else:
        for attempt in range(1, CHECK_ATTEMPTS + 1):
            try:
                there = vm.check_adapter(site_id, source, pages, url)
            except VMError as e:
                if e.status == scrape_contract.GUEST_REFUSED_S:
                    # It took the request and said no, which is an answer and not an outage: no retry, and
                    # not `unavailable` either, because the guest is up and speaking.
                    never_ran = "the guest refused to run it"
                    findings.append(
                        {
                            "kind": "check",
                            "detail": f"the guest refused to run this check: {e.detail}",
                            "blocking": True,
                        }
                    )
                    break
                if attempt < CHECK_ATTEMPTS:
                    sleep(CHECK_RETRY_S)
                    continue
                never_ran = f"the guest did not answer: {e.detail}"
                unavailable = True
                findings.append(
                    {
                        "kind": "check",
                        "detail": f"nothing ran this draft: {never_ran}, after {CHECK_ATTEMPTS} attempt(s)",
                        "blocking": True,
                    }
                )
                break
            for f in there.get("findings") or []:
                findings.append({**dict(f), "detail": f"[guest] {f.get('detail')}"})
            break
    said = there or {}
    ok = bool(said.get("ok"))
    if not graded:
        findings.insert(
            0,
            {
                "kind": "coverage",
                "detail": (
                    f"the evidence pass brought {len(pages)} page(s); this draft was not "
                    "graded — a battery run over one page reports the page's shape, not the model's work"
                ),
                "blocking": False,
            },
        )
    out = {
        "ok": ok,
        "graded": graded,
        "unavailable": unavailable,
        "evidence_pages": len(pages),
        "loaded": bool(said.get("loaded")),
        "site_id": site_id,
        "hosts": [str(h) for h in said.get("hosts") or ()],
        "digest": adapter_sha256(source),
        "findings": findings,
        "blocking": [f for f in findings if f.get("blocking")],
        "probe": said.get("probe"),
        "samples": [
            {k: v for k, v in s.items() if k != "text"} | {"chars": len(str(s.get("text") or ""))} for s in said.get("samples") or []
        ],
        "bulk": said.get("bulk"),
        "evidence": said.get("evidence"),
        "fetched": said.get("fetched"),
        "tier": said.get("tier"),
        "rendered": said.get("rendered"),
        # The pages this verdict wanted and the evidence did not hold: `grade` goes and fetches them
        # and asks the same draft again, which is the only way a site that splits a chapter over
        # several pages can be graded at all.
        "needed": [str(u) for u in (said.get("needed") or ())],
        "guest_said": there.get("ok") if there is not None else None,
    }
    _, path = store.put_text(CHECK_KIND, novel_id, json.dumps(out | {"samples": said.get("samples")}))
    out["path"] = path
    db.event(
        "adapter",
        f"check of {site_id}: "
        + ("not graded" if not graded else ("ok" if ok else f"{len(out['blocking'])} blocking"))
        + (f" (never ran: {never_ran})" if never_ran else ""),
        novel_id=novel_id,
    )
    return out


# How far the pipeline will go to give a draft the pages it asked for. A page that declares "(1/4)"
# names all of its pieces at once, so one pass is usually enough; five is for a site that only shows
# the next page on the page it served, and it is a bound because a draft with a wrong idea about a
# URL would otherwise keep asking the site for a page that is not there. `TOPUP_PAGES` is the same
# bound counted in requests.
TOPUP_PASSES = 5
#: The default for the `adapter_topup_pages` setting, which is the operator's to move: how much of a
#: site one draft is allowed to be sent back for.
TOPUP_PAGES = 24


def topup_pages(db: DB) -> int:
    """How many pages one draft's top-up may ask the site for. 0 fetches none."""
    value = (db.setting("provider") or {}).get("adapter_topup_pages")
    return TOPUP_PAGES if value is None else max(0, int(value))


def grade(
    db: DB,
    store: Store,
    vm: VMClient | None,
    *,
    site_id: str,
    source: str,
    url: str,
    novel_id: int,
    evidence: dict,
    evidence_path: str = "",
    sleep: object = time.sleep,
) -> tuple[dict, str, dict]:
    """Check a draft, going and fetching any page it needed first, and report the last verdict.

    A site that splits one chapter over several pages links its first piece from the directory and
    nothing else, so no walk can bring back the second piece — and a draft that stitches cannot be
    graded without it. The draft names what it needed; the guest fetches exactly that, politely, and
    the same draft is checked again against the fuller evidence. What the draft said is not a reason
    to believe the page exists: if the site does not answer it, the next check says so.

    The evidence that came back is handed out beside the verdict and its path: a top-up can add pages
    and DOMs, so a caller deciding what the *next* round has to pay for has to ask about the evidence
    this verdict was reached on and not the one it walked in with.
    """
    checks = check(db, store, vm, site_id=site_id, source=source, evidence=evidence, novel_id=novel_id, sleep=sleep)
    path = str(evidence_path or "")
    seed_host = host_of(url)
    asked: set[str] = set()
    #: what the site itself left unanswered. The only thing a downgrade is allowed to be about: a page
    #: the bound never reached, a guest that could not be reached, or a url off the book's own host are
    #: none of them an answer the site gave.
    unanswered: set[str] = set()
    spent = 0
    bound = topup_pages(db)
    for _ in range(TOPUP_PASSES):
        if vm is None or checks.get("unavailable") or not checks.get("graded", True):
            # Evidence too thin to grade is the site's answer, not the draft's, and the caller parks on
            # it: going and fetching a page or two would turn "this site gave us one page" into a
            # verdict about a draft nobody can grade.
            break
        # The guest replays from the DOM for a browser tier, so a page the walk only fetched over
        # HTTP is one this draft cannot read and has to go and get rendered.
        browser = str(checks.get("tier") or "") == "browser"
        wanted = [
            u
            for u in (checks.get("needed") or ())
            if u not in evidence_urls(evidence, browser=browser)
            and u not in asked
            # A top-up only ever asks the book's own host, so a url off it can never come back and a
            # verdict must not be downgraded for a page nobody was ever going to be sent to get.
            and (not seed_host or host_of(u) == seed_host)
        ]
        if not wanted or spent >= bound:
            break
        wanted = wanted[: bound - spent]
        if not path:
            # A top-up merges into the stored document; with no path there is nothing to merge into,
            # and gathering `extra` alone would answer with the top-up's pages and nothing else.
            _, path = store.put_text(EVIDENCE_KIND, novel_id, json.dumps(evidence))
        asked.update(wanted)
        spent += len(wanted)
        try:
            # A site the first walk rendered is a site whose pages are read through the browser, and
            # the pieces asked for since are no less rendered; merging keeps the DOMs already paid for.
            evidence, path = gather(
                db, store, vm, url=url, novel_id=novel_id, evidence_path=path, render=walked_dom(evidence), extra=wanted
            )
        except Pipeline as e:
            db.event("adapter", f"{site_id}: the pages this draft needed could not be fetched: {e}", novel_id=novel_id)
            break
        # What came back is what the site answered: a browser-tier page whose render failed still
        # came back, and "the site answered none of them" has to be about the site, not the render.
        answered = {str(p.get("url")) for p in (evidence.get("pages") or []) if isinstance(p, dict)}
        declined = {str(f.get("url")) for f in (evidence.get("failures") or []) if isinstance(f, dict)}
        gained = [u for u in wanted if u in answered]
        # Only a refusal the guest recorded is the site's answer. A url the budget stranded was never
        # put on the wire, and the site cannot have declined what it never saw.
        unanswered.update(u for u in wanted if u in declined and u not in answered)
        db.event(
            "adapter",
            f"{site_id}: this draft needed {len(wanted)} page(s) the evidence did not hold; "
            + (
                f"{len(gained)} came back and the draft was graded again"
                if gained
                else "the site answered none of them, so the draft was graded on what it already had"
            ),
            novel_id=novel_id,
        )
        if not gained:
            # The evidence gained no page, so the next check would grade the pages it just graded
            # and answer the same way: the verdict stands on what it already had.
            break
        checks = check(db, store, vm, site_id=site_id, source=source, evidence=evidence, novel_id=novel_id, sleep=sleep)
    # A verdict that passed while naming a page the site was asked for and did not answer has not seen
    # the whole chapter, and it does not activate on one.
    unheld = [u for u in (checks.get("needed") or ()) if u in unanswered]
    if unheld and checks.get("ok") and checks.get("graded", True) and not checks.get("unavailable"):
        finding = {
            "kind": "coverage",
            "detail": (
                f"the draft's chapters need page(s) the site did not answer, e.g. {unheld[:3]}, and a check "
                "that passed without them is a check on a chapter this site has not been shown to serve"
            ),
            "blocking": True,
        }
        said = json.loads(store.text_of(str(checks.get("path") or "")))
        said["ok"] = False
        said["findings"] = [finding, *(said.get("findings") or [])]
        said["blocking"] = [f for f in said["findings"] if f.get("blocking")]
        _, check_path = store.put_text(CHECK_KIND, novel_id, json.dumps(said))
        checks = {**checks, "ok": False, "findings": said["findings"], "blocking": said["blocking"], "path": check_path}
        db.event(
            "adapter",
            f"{site_id}: the check passed on a draft that needs page(s) the site did not answer; the verdict is downgraded",
            novel_id=novel_id,
        )
    return checks, path, evidence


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
    render: bool = True,
) -> int | None:
    """Queue a drafting run. `findings` is the reason a second round exists.

    `render` walks the site through the browser as well as over HTTP. It is the default because the
    bytes alone cannot answer whether an extract is the page; passing False is for a walk whose
    evidence is already in hand, where `evidence_path` must then be set or new pages replace them.
    """
    held = repo.adapter_row(db, site_id)
    if held is not None and str(held["state"]) != "active":
        db.event("adapter", f"{site_id} is {held['state']}: no draft queued for it", novel_id=novel_id)
        return None
    payload = {
        "url": url,
        "site_id": site_id,
        "round": round_,
        "evidence": "" if render else evidence_path,
        "render": bool(render),
        "findings": findings or [],
        "prior_draft": prior_draft,
    }
    if render:
        db.event("adapter", f"{site_id} round {round_}: the site will be walked through the browser this time", novel_id=novel_id)
    return jobs_enqueue(db, "adapter_draft", novel_id=novel_id, payload=payload)


# What a round says when the bytes it was given are not the page. A finding of either kind means the
# next round is shown the rendered page instead of being asked to read the same bytes again.
RENDER_KINDS = frozenset({"needs_browser", "browser"})


def wants_render(findings: list[dict] | None, evidence: dict | None = None) -> bool:
    """Should the next round pay for rendered pages?

    Only when something said the bytes are not the page, and only while the last walk could still
    answer it: pages that already carry a DOM have, a box with no browser never will, and a walk
    whose renders all errored has not — that one earns the ask again.
    """
    if not any(str(f.get("kind") or "") in RENDER_KINDS for f in findings or []):
        return False
    held = evidence or {}
    pages = held.get("pages") or []
    if any(p.get("rendered_b64") for p in pages):
        return False
    return not held.get("rendered") or any(p.get("render_error") for p in pages)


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
        db,
        store,
        vm,
        url=url,
        novel_id=novel_id,
        evidence_path=str(payload.get("evidence") or ""),
        render=bool(payload.get("render")),
    )
    walked = path != str(payload.get("evidence") or "")
    if walked:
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
            "rewalk": walked,
        }
        if not prior["source"]:
            raise Pipeline(
                f"round {round_} was queued without the draft it is supposed to correct ({payload.get('prior_draft') or 'no path given'})"
            )
    return draft_job(novel_id=novel_id, url=url, site_id=site_id, round_=round_, evidence=evidence, prior=prior)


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
        repo.set_novel_state(db, novel_id, "failed", error=reason)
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
            # A refusal is about the bytes and the sync will not send them again; anything else is the
            # guest not answering, and the worker's sync loop tries that one on every pass.
            db.event(
                "adapter",
                f"{site_id} installed but not in the guest yet: {e.detail}"
                + (
                    " (the guest refused these bytes, so the worker will not push them again until the source changes)"
                    if e.status == scrape_contract.GUEST_REFUSED_S
                    else " (the worker will push it again)"
                ),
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
        reason = f"the adapter was accepted but could not probe the URL it was written for: {e.detail}"
        repo.set_novel_state(db, novel_id, "failed", error=reason)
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
    metadata.enqueue_metadata(db, novel_id=novel_id)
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
    detail = "; ".join(f"{f.get('kind')}: {f.get('detail')}" for f in findings)
    text = f"adapter drafting for `{site_id}` {lead} ({rounds} round(s))."
    if detail:
        text = text[:-1] + f": {detail}."
    text += (
        " The evidence, each draft and each check are stored; the novel needs an adapter written by "
        "hand or a second look at what was fetched."
    )
    repo.set_novel_state(db, novel_id, "failed", error=text)
    db.event("adapter", text, novel_id=novel_id)


def rounds_allowed(db: DB) -> int:
    settings = dict(db.setting("provider") or {})
    return max(1, int(settings.get("adapter_rounds") or 3))


def note(db: DB, novel_id: int, text: str) -> None:
    """One line for the operator's timeline. Cheap, and the only trace a parked round leaves."""
    db.event("adapter", text, novel_id=novel_id)
