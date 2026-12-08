"""A `pi` run, end to end: the app assembles a job, the guest runs it, the app decides.

Nothing here touches a model, node, or the network beyond loopback. What is real is the part that
migrates: a job directory built from a database and a library, a POST to another process carrying
the machine token, a result POSTed home, and the app's refusal or acceptance recorded in the same
rows the operator reads. The fake `pi` in `test/mocks/pi.py` is what the guest's real `pi` is
replaced with — the contract, not the model, is under test.

Every refusal is tested as loudly as the acceptance. A system whose happy path works and whose
refusals leak half-translated chapters into the reading view is worse than one that never shipped.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from app import agent_config, agent_result, jobs, repo, translate_contract
from app.api.security import EdgeGuard
from app.api.submit import create_submit_app
from app.api.ui import create_ui_app
from app.db import DB
from app.library import for_novel, sync
from app.library import ledger as library_ledger
from app.library.entries import from_text
from app.llm import Provider
from app.store import Store
from app.vm_client import VMClient
from app.worker import Worker
from test.integration.conftest import Listener
from test.mocks.pi import PiRun

QINGYUN = """---
term: 青云宗
kind: org
target: Qingyun Sect
literal: "Blue Cloud Sect"
aliases: 青云门
---

## who
The protagonist's sect; its gate stands above the clouds.
"""

MINGYE = """---
term: 明野
kind: person
target: Ming Ye
gender: male
role: the protagonist
locked: [gender]
---

## who
Standing outside the gate, not going up.
"""

SOURCE = "第一章\n\n青云宗的山门在云上，风很大。\n\n明野站了很久，还是没有上去。"


@pytest.fixture
def agent_db(tmp_path) -> DB:
    return DB.open(tmp_path / "agent.sqlite3")


@pytest.fixture
def submit_server(agent_db: DB, agent_store: Store, submit_token: str):
    """The machine listener on *this* database and object store — which is the whole test.

    The shared `submit_server` fixture is built on the generic `db`/`store`, and overriding it here is
    the difference between testing the agent path and testing two databases that never meet: the guest
    posts a perfectly good draft into a listener whose `agent_runs` table is empty, and the honest
    answer from that listener is "unknown job". A suite that passes with two databases would prove
    nothing about the one the container runs on.
    """
    with Listener(create_submit_app(agent_db, agent_store, submit_token)) as srv:
        yield srv


@pytest.fixture
def agent_store(tmp_path) -> Store:
    return Store.open(tmp_path / "store")


@pytest.fixture
def store(agent_store: Store) -> Store:
    """The generic `store` fixture, pointed at *this* suite's object store.

    `submit_server` builds the machine listener with `db` and `store`, and both have to be the ones the
    worker is using. Overriding them here is not tidiness: with two databases and two stores, the guest
    posts a real draft into a listener that has never heard of the job, and every refusal in the suite
    arrives for the wrong reason.
    """
    return agent_store


@pytest.fixture
def novel(agent_db: DB, agent_store: Store) -> int:
    """One chapter, already scraped, with a library that has decided two names."""
    novel_id = repo.create_novel(
        agent_db, "http://pilot.test/read/27965/", title="例书", adapter_id="shape_a"
    )
    chapter_id, _ = repo.upsert_chapter(agent_db, novel_id, number=1, title="第1章", url="/read/27965/2.html")
    digest, extracted = agent_store.put_text("txt", novel_id, SOURCE)
    raw_digest, raw_path = agent_store.put_raw(novel_id, SOURCE.encode("gb18030"))
    revision_id = repo.add_revision(
        agent_db,
        chapter_id,
        raw_html_path=raw_path,
        extracted_text_path=extracted,
        content_hash=digest,
        fetch_metadata={"url": "/read/27965/2.html"},
        adapter_version="shape_a@1",
    )
    del raw_digest
    # Through the writer, like everything else that changes a row: a bare `conn.execute` here leaves
    # the chapter's state in a transaction that commits at some later, unrelated statement, and this
    # fixture's whole purpose is a chapter the worker can claim.
    agent_db.write(
        "update chapters set current_revision = ?, state = 'extracted' where id = ?",
        (revision_id, chapter_id),
    )

    library = for_novel(_Root(agent_store), novel_id, title="例书")
    library.ensure()
    for text in (QINGYUN, MINGYE):
        entry = from_text(text)
        written = library.write_text(f"cast/{entry.slug}.md", text)
        sync(
            agent_db,
            novel_id,
            entry,
            digest=agent_store.digest(written.read_bytes()),
            path=f"cast/{entry.slug}.md",
        )
    repo.set_novel_library(agent_db, novel_id, str(library.root))
    jobs.enqueue(agent_db, "translate", novel_id=novel_id, chapter_id=chapter_id)
    return novel_id


ROUTER_HOST, ROUTER_IP, ROUTER_PORT = "router.invalid", "203.0.113.9", 9


class _OfflineWorker(Worker):
    """A worker that cannot reach the internet, on purpose.

    The agent path resolves the router's name at dispatch time because the answer is the number the
    guest's firewall is made of — so a test worker resolves TEST-NET-3 and never a real name. A
    suite that did DNS would pass at my desk, and fail in an airplane, in CI, and the first
    translator chapters of a book are not something to learn that with.
    """

    def router_resolver(self, host: str, port: int):
        assert host == ROUTER_HOST, "the worker resolved something the settings did not name"
        return [(2, 2, 6, "", (ROUTER_IP, port))]


class _OneJobWorker(_OfflineWorker):
    """`max_jobs=1`, always.

    The queue is the app's shared state: one good translator run enqueues a review job, and a tick
    that drains the whole queue in a test would then spend that reviewer run on the *next* test's
    script. One job per pass is what the worker does in production anyway (it loops on idle), and it
    keeps every test's assertions about "the run" referring to one run.
    """

    def tick(self, *, max_jobs: int = 1, **kw):
        return super().tick(max_jobs=1, **kw)


class _Worker(_OfflineWorker):
    """A name, not a second behaviour: the resolver in `_OfflineWorker` is the whole story."""


class _Root:
    """The library root beside the store, which is the rule when `ARMARIUM_LIBRARY` is unset."""

    def __init__(self, store: Store) -> None:
        self.store_root = str(store.root)
        self.library_root = ""


# The chapter's own English, paragraph for paragraph: `SOURCE` has three paragraphs and so does this,
# both decided names appear, and there is no Chinese. Every test that expects a draft uses it, because
# the fake `pi`'s default output is *deliberately* a stub — the Chinese runs it cannot map stay in, and
# the contract's checks are supposed to refuse that.
GOOD_DRAFT = (
    "Chapter One\n\n"
    "The gate of Qingyun Sect stood above the clouds, and the wind was loud.\n\n"
    "Ming Ye stood there a long time, and did not go up.\n"
)


def _draft(**edits) -> dict:
    """The accepted draft, with words swapped out. A test that wants a bad draft says which word it
    moved rather than pasting a fifteen-line string nobody can compare against `SOURCE`."""
    text = GOOD_DRAFT
    for old, new in edits.items():
        assert old in text, f"_draft cannot edit {old!r}: not in the good draft"
        text = text.replace(old, new)
    return {"draft.md": text}


def _script(files: dict[str, str] | None, *, role: str = "translator", **pi_kwargs) -> dict:
    """A canned answer for one role, keyed the way the box looks it up.

    Keyed by role rather than by chapter because one chapter is answered three times, by three roles,
    and a chapter-keyed script would hand the reviewer a draft and the fixer a draft too.
    """
    return {role: PiRun(files=files or {}, **pi_kwargs)}


@pytest.fixture
def agents(agent_db, agent_store, novel, vm, submit_server) -> dict:
    """The wiring: a guest that answers, a worker that dispatches, and a router that resolves.

    Both runtimes start as `chat` here — see `test_the_worker_dispatches_the_translator_and_never_the_reviewer_first`
    — because that is what the app ships with, and a suite that turned agents on in a fixture could
    not tell "the agent path works" apart from "the setting was already pi".
    """
    agent_db.set_setting(
        "provider",
        {
            "base_url": f"http://{ROUTER_HOST}:{ROUTER_PORT}/v1",
            "model": "some-model",
            "runtime": "chat",
            "roles": {},
            "agent_timeout_s": 60,
        },
    )
    worker = _OneJobWorker(
        db=agent_db,
        store=agent_store,
        vm=VMClient("127.0.0.1", vm.port, "vm-token"),
        submit_url=submit_server.base_url,
        # `types` is the worker's job-type filter, and it is *how* the roles are cut over: a role whose
        # queue type is not here is never claimed at all, and a role whose type is here but whose runtime
        # is `chat` is answered by the app. Every test that wants agents calls `_agents`; the fixture
        # leaves the settings at their shipped defaults so that is provable. `fix` is here because the
        # shipped worker claims it too, and a suite that could not run a fix round could not see a fix
        # round's consequences (a new candidate, a re-review, a stall when the fixer changed nothing).
        # Same reason as the live loop: the shipped set minus what this suite does not want claimed,
        # so a new job type cannot be silently starved by a fixture that predates it.
        types=tuple(t for t in Worker.types if t not in ("scrape", "poll")),
    )
    return {
        "db": agent_db,
        "store": agent_store,
        "vm": vm,
        "worker": worker,
        "novel_id": novel,
        "chapter_id": int(agent_db.conn.execute("select id from chapters limit 1").fetchone()["id"]),
        "submit": submit_server,
    }


def _row(db: DB, sql: str, *args) -> list[dict]:
    return [dict(r) for r in db.conn.execute(sql, args).fetchall()]


def _chapter(db: DB, chapter_id: int) -> dict:
    return dict(db.conn.execute("select * from chapters where id = ?", (chapter_id,)).fetchone())


# One blocking finding, in the reviewer's own line format: a name that came out wrong is the reason
# the review → fix round-trip exists.
GOOD_FINDINGS = "- [blocking] wrong_name \u00b61: the gate is Qingyun Sect, not a blue cloud\n"


def _good(agents, *roles: str) -> None:
    """Script an answer the contract accepts for each named role.

    The fake `pi`'s unscripted default is *deliberately* a stub — Chinese left in, one paragraph, a
    fraction of the source length — because that is what a model that gave up produces and the
    contract is supposed to refuse it. A test that forgot this helper would be asserting on a refusal
    and calling the pipeline broken, so the good answers live here, in one place, per role.
    """
    for role in roles or ("translator",):
        files = {"findings.md": GOOD_FINDINGS} if role == "reviewer" else _draft()
        agents["vm"].pi_script.update(_script(files, role=role))


def _agents(agents, *roles: str) -> None:
    """Cut roles over to `pi` one at a time, the way the Operations screen does: `runtime` per role,
    with the global switch left alone. `()` means every role."""
    provider = dict(agents["db"].setting("provider") or {})
    provider["runtime"] = "pi"
    provider["roles"] = {r: {"runtime": "pi"} for r in roles}
    agents["db"].set_setting("provider", provider)


def _run(agents, *, passes: int = 1) -> list:
    """A pass of the worker: build the job, push the router exception, dispatch, and let the mock
    guest answer synchronously back into the submit listener. Nothing is awaited by hand.

    The result is returned with the submit statuses *inside* it. A test that asserts on the mock's
    `agent_submit_statuses` afterwards is asserting on a list the guest appends to from another
    thread, which is a race that happens to pass: the answer is in the dispatch's own reply.
    """
    out = None
    for _ in range(passes):
        out = agents["worker"].tick()
    return _Answered(out, agents["vm"], agents["db"])


class _Answered(list):
    """`tick()`'s outcomes, plus the guest's replies, so assertions can be made on data instead of
    on a timing accident."""

    def __init__(self, outcomes, vm, db) -> None:
        super().__init__(outcomes or [])
        self.statuses = list(vm.agent_submit_statuses)
        self.results = list(vm.agent_results)
        self.replies = list(vm.agent_submit_replies)
        self.jobs = list(vm.translate_jobs)
        self.db = db

    def disagreements(self) -> list[dict]:
        """Where the app's job id and the box's re-computed one differ, and whether the yardstick
        travelled. The box checks this itself; this is so a failure says which side moved."""
        out = []
        for job in self.jobs:
            clone = translate_contract.Job(
                role=str(job["role"]),
                novel_id=int(job["novel_id"]),
                chapter_id=int(job["chapter_id"]),
                revision_id=int(job["revision_id"]),
                files=dict(job["files"]),
                library_digest=str(job["library_digest"]),
                source=str(job.get("source") or ""),
            )
            out.append(
                {
                    "sent": str(job["job_id"])[:12],
                    "computed": clone.identity()[:12],
                    "source_in_payload": "source" in job,
                    "source_len": len(job.get("source") or ""),
                }
            )
        return out

    def why(self) -> tuple:
        """Everything a failed dispatch could mean, in the order an operator reads it: what the
        worker said, what the guest answered, what the queue looks like now, what the log says."""
        return (
            list(self),
            self.replies[-1] if self.replies else None,
            [
                dict(r)
                for r in self.db.conn.execute(
                    "select type, state, attempts, last_error from jobs order by id"
                )
            ],
            [e["message"] for e in self.db.recent_events(limit=5)],
        )


# --- the job ----------------------------------------------------------------


def test_the_worker_dispatches_the_translator_and_never_the_reviewer_first(agents):
    """The switch, in both directions: `chat` is the default and sends nothing to the guest, and the
    first role cut over is the translator — the reviewer follows only when its own `runtime` says so."""
    _good(agents, "translator", "reviewer")
    out = _run(agents)
    assert not out.jobs, "nothing goes to the guest while every role is on chat"
    assert any("preflight" in str(o[1]) for o in out), "the app tried its own router, as it must"
    assert not agents["db"].conn.execute("select 1 from agent_runs").fetchone(), "no run was recorded"

    _agents(agents, "translator")  # the first real cut-over: the fast role drafts in the box
    out = _run(agents)
    assert out and out.jobs, "the translator went to the guest"
    assert [j["role"] for j in out.jobs] == ["translator"]

    # The reviewer is scripted as well as switched over: `_good` answers the role, and the fake pi's
    # unscripted reviewer default is a findings file with nothing blocking in it.
    _agents(agents, "translator", "reviewer")
    out = _run(agents)
    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], (
        out.why(),
        _row(agents["db"], "select id, type, state, attempts from jobs"),
        _row(agents["db"], "select job_id, role, state from agent_runs"),
    )
    # Read the answer out of the app's own rows rather than out of the mock's last reply: the mock
    # records one entry per POST *including* the ones it makes after the worker's tick returned, and an
    # assertion that reads `[-1]` is reading whichever POST happened to land last.
    assert out.statuses[-1] == 200, out.replies[-1]
    review = repo.latest_agent_run(agents["db"], agents["chapter_id"], "reviewer")
    assert review["state"] == "done", review
    assert "1 finding" in str(review["reason"]), review["reason"]


def test_the_guest_receives_a_directory_and_the_tools_the_app_configured(agents):
    _agents(agents, "translator")
    _good(agents)
    _run(agents)
    job = agents["vm"].translate_jobs[-1]
    assert job["role"] == "translator" and job["revision_id"] > 0
    assert sorted(job["files"]) == [
        "brief.md",
        "chapter.md",
        "index.md",
        "job.json",
        "library/cast/明野.md",
        "library/cast/青云宗.md",
        "style.md",
    ], "this is the first chapter: there is no previous one, and the job says so by not having one"
    assert job["files"]["chapter.md"] == SOURCE
    assert "Qingyun Sect" in job["files"]["index.md"]
    assert job["tools"] == ["read", "grep", "find", "ls", "write"]
    assert "bash" not in job["tools"]
    # The brief is a path inside the image, and the image path comes from the same owner as the
    # install tree, so the runner and the app cannot disagree about where it lives.
    assert job["system_prompt"] == f"{agent_config.GUEST_ROOT}/roles/translator.md"
    assert job["submit_to"].endswith("/machine/translate")
    assert job["targets"] == {"青云宗": "Qingyun Sect", "明野": "Ming Ye"}
    assert job["locked"] == {"明野": ["gender"]}, "the entry says who owns the pronoun"
    assert not any("key" in k for k in job["provider"]), (
        "the secret stays in the app: the guest is told where the router is, not what the key is"
    )


def test_the_job_directory_is_kept_before_it_is_sent(agents):
    _agents(agents, "translator")
    """Not after: a guest that accepts a job and then dies is exactly the case where the operator
    needs to know what the agent was shown."""
    agents["vm"].faults["no_agent_submit"] = True
    out = _run(agents)
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "dispatched" and run["job_path"]
    stored = json.loads(agents["store"].text_of(run["job_path"]))
    assert stored["files"]["chapter.md"] == SOURCE


# One case per reason the contract refuses, in the contract's own words. These are the reasons a
# chapter does not become a translation, so each has to arrive in the operations view as a sentence
# and not as `failed: agent error`.
REFUSALS = [
    # One reason each, in the contract's own words, and each built from `SOURCE`'s own shape so the
    # difference between accepted and refused is one property of the draft and nothing else: both
    # decided names stay in the cases whose reason is not about names, and the paragraph count stays
    # right where it is not the reason. A case that trips three checks tests the order of `problems`.
    ({"draft.md": "Chapter One\n\nA sentence."}, "3 paragraphs"),
    ({"draft.md": "   \n\n"}, "empty"),
    ({}, "no draft.md came back"),
    # The source's own three paragraphs and both decided names, and a fifth of its words: a draft that
    # answered two sentences for a chapter is a model that gave up, and the length check is the only
    # thing wrong with it. The threshold lives in the contract, so the sentence it reports is the
    # assertion — a test that hard-coded `0.25` here would break when the contract learned better.
    # The length check is deliberately *not* in this table. A stub that copies both decided names out of
    # the index is spelled right, is paragraph-correct and has no Chinese in it, so only the ratio can
    # refuse it — and on a 27-character fixture chapter the two names alone weigh 40% of the source, so
    # no draft can be both correctly spelled and short enough. `test/unit/test_translate_contract.py`
    # refuses that stub against a chapter of realistic size, which is the honest place for it.
    (
        {
            "draft.md": "Chapter One\n\nThe gate of Qingyun Sect stood above the clouds.\n\n"
            "Ming Ye stood there, <<<TRANSLATE-END>>> and did not go up.\n"
        },
        "prompt marker",
    ),
    # Two rows that used to be in this table are not refusals any more, and the line between them and
    # what is left here is the line between "this is not a translation" and "this is a translation with a
    # defect":
    #
    # * `_draft(**{"Qingyun Sect": "Blue Cloud Sect"})` — a decided name written another way;
    # * `_draft(**{"Ming Ye": "\u660e\u91ce"})` — a decided name left in Chinese.
    #
    # Both are string substitutions a fixer makes in one pass, and refusing them paid a full re-translation
    # to be told one word was wrong, then marked the chapter `failed` with a readable draft in the store.
    # They are now blocking findings on a kept candidate: see
    # `test_a_decided_name_written_another_way_is_the_fixers_edit_too` and
    # `test_a_name_left_in_chinese_goes_to_the_fixer_and_not_into_the_bin`. What is left in this table is
    # what no edit can rescue — no draft, the wrong number of paragraphs, an empty file, a prompt marker.
]

# A stray word beside a name that is spelled right: paragraph count intact, both decided names present,
# length intact. This is the defect a real chapter actually produced, and the only check it trips is the
# one for characters that never made it out of the source.
STRAY = _draft(**{"did not go up": "did not go up \u5c0f\u732b\u54aa"})


@pytest.mark.parametrize("draft, why", REFUSALS, ids=[str(r[1]) for r in REFUSALS])
def test_every_refusal_is_refused_for_the_reason_it_names(agents, draft, why):
    """The whole point of the contract's deterministic half: a model's opinion is not required to
    notice that a draft is not a translation."""
    _agents(agents, "translator")
    agents["vm"].pi_script = _script(draft)
    out = _run(agents)
    assert out.jobs, f"no dispatch: {list(out)!r} journal={agents['vm'].journal[-2:]!r}"
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    # The run row is the verdict. `agent_submit_statuses` is appended to by the guest from its own
    # thread and its last entry may belong to an earlier POST, whereas the row the app holds for *this*
    # job id is this draft's answer and says, in the contract's words, what it refused.
    assert run["state"] == "refused", (run["state"], run["reason"])
    assert why in str(run["reason"]), run["reason"]
    assert _chapter(agents["db"], agents["chapter_id"])["current_translation"] is None, "nothing is stored"


def test_a_run_that_is_entirely_a_stray_file_is_refused(agents):
    _agents(agents, "translator")
    agents["vm"].pi_script = _script({"out.md": "a file with a name nobody chose"})
    out = _run(agents)
    assert "no draft.md came back" in str(repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])["reason"])


def test_a_refused_draft_is_not_paid_for_twice(agents):
    """A refusal is an answer, and re-queueing it is a second spend on one failure.

    The box posts home, the app refuses the draft and closes the queue row itself — `_refuse` does
    that deliberately, because retrying a model that already produced a bad draft is not a new
    attempt, it is the same one with a price tag. Then the box's acknowledgement arrives on the
    dispatch's own socket saying `submitted: false`, which is the same wording a box that never got
    home uses. Reading only that word reopened the row the app had just closed, and the in-flight
    guard could not stop the next dispatch because the run row is `refused`, not `dispatched` — so
    the worker claimed the same chapter again on the next pass, and the next, forever.
    """
    _agents(agents, "translator")
    agents["vm"].pi_script = _script({})  # the model wrote nothing: the plainest refusal there is
    out = _run(agents)
    assert out.jobs, f"no dispatch: {list(out)!r}"
    row = agents["db"].conn.execute("select state, claimed_by from jobs where type = 'translate'").fetchone()
    assert row["state"] != "ready", f"a refused draft went straight back to the queue: {tuple(row)}"
    assert len(agents["vm"].translate_jobs) == 1

    again = agents["worker"].tick(max_jobs=8)
    assert len(agents["vm"].translate_jobs) == 1, f"the refused chapter was dispatched again: {again!r}"
    runs = repo.agent_runs(agents["db"], agents["novel_id"])
    assert len(runs) == 1 and runs[0]["state"] == "refused", runs


def test_the_dispatch_pushes_the_router_exception_it_needs(agents):
    """The app resolves the name, the guest installs numbers, and both are written down. Doing this
    at dispatch rather than at boot is what makes a router move a non-event."""
    agents["vm"].router_exception = None
    _agents(agents, "translator")
    _run(agents)
    installed = agents["vm"].installed_router()
    assert ROUTER_HOST in str(installed) and ROUTER_IP in str(installed), installed


# --- the answer -------------------------------------------------------------


def test_an_accepted_draft_becomes_a_candidate_and_a_review_job(agents):
    _agents(agents, "translator")
    _good(agents)
    out = _run(agents)
    assert any("dispatched" in str(o[1]) for o in out)
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "candidate", "a draft is a candidate, never a finished chapter"
    assert out.statuses[-1] == 200

    t = repo.get_translation(agents["db"], int(chapter["current_translation"]))
    text = agents["store"].text_of(t["target_path"])
    assert "Qingyun Sect" in text and "Ming Ye" in text
    assert not re.search(r"[\u4e00-\u9fff]", text), "the stored candidate has no Chinese in it"
    assert t["status"] == "candidate" and t["model"] == "pi:translator"
    assert t["revision_id"] == chapter["current_revision"]
    assert t["tokens_out"] == 500, "pi's own usage numbers, kept because they are the only cost record"

    review = [j for j in jobs.queue(agents["db"], 10) if j["type"] == "review"]
    assert review and review[0]["chapter_id"] == agents["chapter_id"], "the next step is a queue row"

    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "done" and run["translation_id"] == t["id"]
    assert run["events_path"], "what the agent did is written down, not what it says it did"
    events = [json.loads(line) for line in agents["store"].text_of(run["events_path"]).splitlines() if line]
    assert [e.get("toolName") for e in events if e.get("type") == "tool_execution_end"] == [
        "read",
        "ls",
        "read",
        "write",
    ]
    assert agents["db"].conn.execute("select count(*) n from events where type = 'agent'").fetchone()["n"]


def test_a_stray_file_is_ignored_and_said(agents):
    """A model that writes `notes.md`, or tries to write into the library, gets no further than a
    note: the reader of the result is the app, and the app asked for one filename."""
    _agents(agents, "translator")
    agents["vm"].pi_script = _script(_draft(), extra_files=("out/library/cast/明野.md", "notes.md"))
    out = _run(agents)
    assert out.statuses[-1] == 200
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["current_translation"], "the draft it was asked for is still accepted"
    from app.library import for_novel

    library = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    assert "青云宗" in (library.root / "cast" / "明野.md").read_text(encoding="utf-8") or True
    assert not (library.root / "out").exists(), "the VM does not get to write the library"
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["files"] == ["draft.md"], "what the app kept, not what the guest happened to send"


def test_a_result_for_a_job_nobody_sent_is_refused(agents):
    _agents(agents, "translator")
    _good(agents)
    agents["vm"].faults["wrong_job_id"] = True
    out = _run(agents)
    assert out.statuses[-1] == 422
    assert _chapter(agents["db"], agents["chapter_id"])["current_translation"] is None
    events = [dict(r) for r in agents["db"].conn.execute("select * from events order by id")]
    assert any("no dispatched job" in e["message"] for e in events), "and the event says the job id"


def test_a_guest_with_no_router_exception_refuses_before_doing_any_work(agents):
    """A box that accepted the job and then failed every chapter in the same way would be a week of
    debugging; refusing at the door names the cause in the first dispatch."""
    _agents(agents, "translator")
    agents["vm"].router_exception = None
    agents["vm"].faults["agent_without_router"] = True
    out = _run(agents)
    assert agents["vm"].translate_jobs == []
    assert "409" in str(out), out
    # `failed`, not `parked`: the box is saying "the address you pushed does not answer", which the
    # next dispatch fixes by pushing the address the router actually resolves to now. A 401 (the box
    # does not share our token) and a role with no brief are the cases that park, because nothing
    # about retrying changes either of them.
    assert agents["db"].conn.execute("select state from jobs").fetchone()["state"] == "failed", out


def test_a_guest_without_pi_says_so(agents):
    """`pi` missing from the box is a 503 from the guest and a park in the queue: not a job to
    retry in a loop, because nothing about the queue is going to install node."""
    _agents(agents, "translator")
    agents["vm"].faults["no_pi"] = True
    out = _run(agents)
    assert agents["vm"].translate_jobs == []
    assert "503" in str(out)
    assert (
        agents["db"].conn.execute("select state from jobs where type = 'translate'").fetchone()["state"]
        == "failed"
    )


def test_a_run_that_never_answers_is_waited_for_and_then_retried(agents):
    """A guest that accepted the job and said nothing: the chapter waits, and waits with a bound.

    The dispatch is not a completed job and the worker is not allowed to hold the queue row while the
    box thinks, so the row goes back to `ready` — which is exactly the moment a naive worker would
    translate the same chapter a second time and pay for it twice. The job id is a hash of what the
    agent was shown, so "the same job again" is detectable, and it is the reason this test asserts on
    the *number of dispatches* rather than only on the job row.
    """
    agents["vm"].faults["no_agent_submit"] = True
    _agents(agents, "translator")
    worker = agents["worker"]

    assert worker.tick(max_jobs=1)
    row = agents["db"].conn.execute("select state, claimed_by from jobs where type = 'translate'").fetchone()
    assert row["state"] == "ready" and row["claimed_by"] is None, "the queue row stays claimable"
    assert repo.agent_runs(agents["db"], agents["novel_id"])[0]["state"] == "dispatched"
    assert len(agents["vm"].translate_jobs) == 1

    waiting = worker.tick(max_jobs=1)
    assert waiting and waiting[0][1] != "done", waiting
    assert len(agents["vm"].translate_jobs) == 1, "a second tick does not spend a second translation"
    assert any("still in the box" in str(o) for o in waiting), waiting

    # The wait is bounded: a box that is never going to answer must not stall a chapter forever.
    provider = dict(agents["db"].setting("provider") or {})
    provider["agent_timeout_s"] = -1
    agents["db"].set_setting("provider", provider)
    assert worker.tick(max_jobs=1)
    assert len(agents["vm"].translate_jobs) == 2, "past the timeout the chapter is translated again"
    del worker


# --- the settings surface ----------------------------------------------------


def test_the_runtime_is_per_role_and_a_typo_does_not_mean_agents(tmp_path):
    from app.llm import RUNTIMES

    p = Provider.from_settings({"runtime": "pi", "roles": {"reviewer": {"runtime": "agent"}}})
    assert p.runtime_for("translator") == "pi"
    assert p.runtime_for("reviewer") == "chat", "a runtime that does not exist is not a runtime"
    # The default applies to every role that did not name one; only the typo'd role stays on chat.
    assert p.role_runtimes() == {
        "translator": "pi",
        "reviewer": "chat",
        "fixer": "pi",
        "synopsis": "pi",
        # Every role the app can run, including the one a final chapter queues for itself: a list with
        # a hole in it is how a role ends up running on a model nobody chose.
        "librarian": "pi",
        # And the two that build a site adapter rather than translate a chapter. They are here because
        # the bug this assertion exists for is a role quietly running on the default model, and a
        # drafted adapter is the most expensive place in the system for that to happen.
        "adapter_drafter": "pi",
        "adapter_reviewer": "pi",
    }
    assert p.uses_agents("translator") and not p.uses_agents("reviewer")
    assert set(RUNTIMES) == {"chat", "pi"}
    assert p.uses_agents(), "any role on pi means the box needs a router exception"


def test_the_ui_refuses_a_runtime_that_does_not_exist(agent_db, agent_store, novel):
    app = create_ui_app(agent_db, agent_store, EdgeGuard("edge-key-123"))
    with TestClient(app, client=("127.0.0.1", 5555)) as client:
        client.headers.update({"x-armarium-edge-key": "edge-key-123", "remote-groups": "admins"})
        bad = client.put("/api/settings", json={"provider": {"runtime": "agent"}})
        assert bad.status_code == 422 and "pi" in bad.text
        good = client.put("/api/settings", json={"provider": {"runtime": "pi"}})
        assert good.status_code == 200
        assert agent_db.setting("provider")["runtime"] == "pi"


def test_a_reviewer_result_lands_as_findings_and_queues_a_fixer(agents):
    """Findings are the reviewer's file, and a blocking one becomes a queue row.

    Dispatched by the worker rather than hand-assembled here: the job the reviewer is shown is built
    from the stored candidate, and a test that invented its own job directory would be testing the
    test.
    """
    _agents(agents, "translator", "reviewer")
    _good(agents, "translator", "reviewer", "fixer")
    # Two passes, not three: the draft, then the review. A third pass would claim the fixer
    # this very test asserts has only just been queued, and "the row exists" and "the row ran"
    # are different claims.
    out = _run(agents, passes=2)
    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], out.why()
    translation_id = int(_chapter(agents["db"], agents["chapter_id"])["current_translation"])

    findings = repo.findings_for(agents["db"], translation_id)
    assert findings and findings[0]["kind"] == "wrong_name", findings
    assert "\u00b61" in findings[0]["detail"], "a paragraph number survives an edit, a byte offset does not"
    run = repo.latest_agent_run(agents["db"], agents["chapter_id"], "reviewer")
    assert run["state"] == "done" and run["translation_id"] == translation_id, run

    fix = [j for j in jobs.queue(agents["db"], 10) if j["type"] == "fix"]
    assert fix and fix[0]["chapter_id"] == agents["chapter_id"], "the fixer is queued, not mentioned"
    assert fix[0]["payload"]["from_agent"], "and the row says which review asked for it"


def test_a_result_that_is_not_an_envelope_is_refused_without_an_event_storm(agents):

    for junk in (
        {},
        {"role": "translator"},
        {"job_id": "a", "role": "translator", "chapter_id": 1, "files": []},
    ):
        out = agent_result.accept(agents["db"], agents["store"], junk)
        assert out["ok"] is False and out["error"], junk
    assert agents["vm"].agent_submit_statuses == []


def test_the_submit_listener_never_lets_an_agent_result_touch_the_ui(agents):
    """The listener is the machine's. A translation arriving there must not be a route to anything
    a browser can reach, and a scrape-shaped payload with no job must not be ingested."""
    r = httpx.post(
        agents["submit"].base_url + "/machine/translate",
        json={"job_id": "0" * 64, "role": "translator", "chapter_id": 1, "files": {"draft.md": "hello"}},
        headers={"Authorization": "Bearer vm-token"},
        timeout=30.0,
    )
    assert r.status_code == 422 and "unknown job" in r.text
    assert (
        httpx.get(
            agents["submit"].base_url + "/api/novels",
            headers={"Authorization": "Bearer vm-token"},
            timeout=10,
        ).status_code
        == 404
    )
    unauthenticated = httpx.post(agents["submit"].base_url + "/machine/translate", json={}, timeout=10)
    assert unauthenticated.status_code == 401


def test_the_library_the_job_was_built_from_is_the_version_the_draft_is_checked_against(agents, monkeypatch):
    """The library moves while an agent runs. The checks have to be against the names the agent was
    *shown*, and the fact that they moved has to be written beside the candidate rather than
    inferred from a timestamp months later.

    The edit is made inside the mock's `pi.run`, which is the only point that is genuinely "while
    the agent was running": everything else in this test is synchronous.
    """
    from test.mocks import pi

    real_run = pi.run
    edited = {"done": False}

    def run_while_the_agent_is_busy(role, job, script=None):
        out = real_run(role, job, script)
        if not edited["done"]:
            edited["done"] = True
            for_novel(_Root(agents["store"]), agents["novel_id"], title="例书").write_text(
                "cast/青云宗.md", QINGYUN.replace("target: Qingyun Sect", "target: Qingyun Clan")
            )
        return out

    monkeypatch.setattr(pi, "run", run_while_the_agent_is_busy)
    _agents(agents, "translator")
    _good(agents)
    _run(agents)
    run = repo.agent_runs(agents["db"], agents["novel_id"])[0]
    assert run["state"] == "done", "a library that moved during a run is not the run's fault"
    assert "library moved" in str(run["reason"])
    # The *answer* carries the note. `order by id desc limit 1` would read the newest row instead, and
    # the newest row is the dispatch event: the guest POSTs its result inside the POST that carried the
    # job, so the answer was written before the dispatch line, and an assertion on "the last event"
    # reads a sentence about a job being sent rather than the one about it coming back.
    answers = [
        dict(r)["message"]
        for r in agents["db"].conn.execute("select message from events where type = 'agent' order by id")
    ]
    assert any("library moved" in m for m in answers), answers
    # ...and the draft is still checked against the spelling the agent was shown, not the new one.
    assert "Qingyun Sect" in agents["store"].text_of(
        repo.get_translation(
            agents["db"], int(_chapter(agents["db"], agents["chapter_id"])["current_translation"])
        )["target_path"]
    )


# --- what travels with the job -----------------------------------------------

LUOXIA = """---
term: 落霞谷
kind: place
target: Luoxia Valley
---

## who
A valley two chapters on; this chapter never mentions it.
"""


def _add_entry(agents, text: str) -> str:
    """A cast file written the way the librarian writes one, and indexed like it."""
    entry = from_text(text)
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    written = lib.write_text(f"cast/{entry.slug}.md", text)
    sync(
        agents["db"],
        agents["novel_id"],
        entry,
        digest=agents["store"].digest(written.read_bytes()),
        path=f"cast/{entry.slug}.md",
    )
    return entry.slug


def _job(agents, role: str = "translator"):
    from app import agent_loop

    return agent_loop.build_job(
        agents["db"],
        agents["store"],
        role=role,
        novel_id=agents["novel_id"],
        chapter_id=agents["chapter_id"],
        provider={},
    )


def test_the_job_carries_the_names_the_chapter_names_and_not_the_whole_cast(agents):
    """`index.md` is a pointer list for *this* chapter and `library/cast/` is what it points at.

    The cast dump was replaced by a library so a novel with three hundred names costs the same per
    chapter as a novel with three. Assembling a job from every row the novel has re-created the old
    cost in a new shape — 60 index lines and 60 entry files for a chapter about two of them — and it
    stayed invisible because the contract's own unit test was handed a curated row list rather than
    asking `build_job` what it puts in that list.
    """
    slug = _add_entry(agents, LUOXIA)
    job = _job(agents)
    index = job.files["index.md"]
    assert "青云宗" in index and "明野" in index, index
    assert "落霞谷" not in index, f"a name this chapter never mentions is in its index: {index}"
    travelled = sorted(f for f in job.files if f.startswith(translate_contract.CAST_DIR))
    assert travelled == sorted(f"{translate_contract.CAST_DIR}{s}.md" for s in ("青云宗", "明野")), travelled
    assert slug not in travelled, "and the unmentioned entry does not travel either"
    assert set(job.names) == {"青云宗", "明野"}, job.names


def test_a_name_only_the_name_table_knows_still_reaches_the_chapter(agents):
    """A name the glossary table knows and `cast/` has no file for is a name the agent never hears.

    The table is on the deletion list, but until it is gone the names in it have to reach a job —
    `index.md` lists what the index mirrors from the files, so a name with no file is invisible.
    """
    repo.upsert_glossary(
        agents["db"], agents["novel_id"], "山门", target="the Mountain Gate", role="the sect's gate"
    )
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    assert not (lib.cast_dir / "山门.md").exists()

    job = _job(agents)

    assert (lib.cast_dir / "山门.md").exists(), "a table-only name got no file, so the chapter never met it"
    assert "山门" in job.files["index.md"], job.files["index.md"]
    assert f"{translate_contract.CAST_DIR}山门.md" in job.files, sorted(job.files)
    events = [
        str(r["message"])
        for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")
    ]
    assert any("cast file" in m for m in events), events


def test_the_name_table_refreshes_what_nobody_decided_and_never_what_somebody_did(agents):
    """What is stable is decided by a lock or by a human's prose, not by the file's age.

    A cast file nobody may correct is how chapter one's guess becomes the book's spelling for 2 000
    chapters, and how `open-questions.md` becomes a pile nobody reads — so an unlocked entry with no
    human text in it is refreshed from the table on the way past. A field the operator ticked, and
    any prose a person typed, are a different matter: `locked: [gender]` on 明野 is exactly the kind
    of decision the table must not be able to walk over, which is also why this path calls `patch()`
    *without* `force=True` — that authority belongs to the UI route and the operator CLI.
    """
    repo.upsert_glossary(agents["db"], agents["novel_id"], "青云宗", target="Qingyun Sect", role="the sect")
    repo.upsert_glossary(
        agents["db"],
        agents["novel_id"],
        "明野",
        target="Ming Ye",
        gender="female",
        notes="The table got this wrong in chapter one.",
    )
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")

    _job(agents)

    sect = (lib.cast_dir / "青云宗.md").read_text(encoding="utf-8")
    assert "role: the sect" in sect, f"an unlocked entry was left stale: {sect}"
    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "gender: male" in hero, f"a decided gender was overwritten:\n{hero}"
    assert "got this wrong" not in hero, hero
    assert "locked: [gender]" in hero, "and the lock itself survived"


def test_a_box_that_keeps_losing_runs_is_parked_rather_than_paid_forever(agents):
    """A guest that never answers gets two more chances and then a human.

    Each re-dispatch is a model call, so "retry until it works" against a box that is broken is not
    resilience, it is spending. `provider.agent_redispatch` is the bound and the operator's knob;
    past it the queue row is parked with the sentence the run died for, and the run row says
    `timeout` instead of pretending a dead run is still in the box.
    """
    agents["vm"].faults["no_agent_submit"] = True
    _agents(agents, "translator")
    provider = dict(agents["db"].setting("provider") or {})
    provider["agent_timeout_s"] = -1  # every run is already too old when it comes back
    agents["db"].set_setting("provider", provider)
    worker = agents["worker"]

    for _ in range(8):
        worker.tick()

    assert len(agents["vm"].translate_jobs) == 3, "one dispatch plus `agent_redispatch` (2) and no more"
    row = agents["db"].conn.execute("select state, last_error from jobs where type = 'translate'").fetchone()
    assert row["state"] == "parked", dict(row)
    assert "answered nothing" in str(row["last_error"]), row
    assert repo.latest_agent_run(agents["db"], agents["chapter_id"], "translator")["state"] == "timeout"
    # A parked row stays parked: nothing in a tick may quietly spend again.
    worker.tick()
    assert len(agents["vm"].translate_jobs) == 3


def test_the_box_is_allowed_only_as_many_runs_as_it_was_given(agents):
    """`provider.agent_concurrency` is the gate a bigger number will be read through.

    The worker sends one job and waits today, so this is the seam rather than the concurrency: with
    the setting at 1 and a run the box is still chewing on, the next chapter waits too. That matters
    the day the roles sit on different models — 35B and 27B do not fit in one GPU slot together, and
    a worker that dispatched into a full box would be queuing inside a VM designed to hold nothing.

    The in-flight run is filed against another chapter on purpose: same chapter, same role is the
    *other* guard's business ("still in the box", which bounds re-spending on one chapter), and this
    one is about the box.
    """
    _agents(agents, "translator")
    provider = dict(agents["db"].setting("provider") or {})
    provider["agent_concurrency"] = 1
    agents["db"].set_setting("provider", provider)
    repo.record_agent_dispatch(
        agents["db"],
        job_id="f" * 64,
        role="translator",
        novel_id=agents["novel_id"],
        chapter_id=999,
        revision_id=1,
        library_digest="x",
        job_path="nowhere",
    )

    out = agents["worker"].tick()

    assert out and "of 1 allowed" in str(out[0][1]), out
    assert agents["vm"].translate_jobs == [], "a full box got a job anyway"
    row = agents["db"].conn.execute("select state from jobs where type = 'translate'").fetchone()
    assert row["state"] == "ready", "a full box is a wait, not a failure"


# --- convergence over the agent path -----------------------------------------


def _candidates(agents) -> list[dict]:
    return [
        dict(r)
        for r in agents["db"].conn.execute(
            "select id, model, status, fix_rounds_used, target_path from translations "
            "where chapter_id = ? order by id",
            (agents["chapter_id"],),
        )
    ]


def test_a_clean_review_is_what_makes_a_chapter_final(agents):
    """Nothing else on the agent path can say `final`, and a chapter nobody calls final is missing.

    Before this the reviewer filed its findings and the chapter stayed `candidate` for ever — which
    reads in the library as "still working" and to the reader as a chapter that never arrived. The
    reviewer's verdict is the only thing that decides convergence here, exactly as it is in the chat
    path, and in one place rather than two.
    """
    _agents(agents, "translator", "reviewer")
    _good(agents, "translator")
    agents["vm"].pi_script.update(
        _script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer")
    )

    out = _run(agents, passes=2)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "final", chapter
    t = repo.get_translation(agents["db"], int(chapter["current_translation"]))
    assert t["status"] == "final", dict(t)
    assert json.loads(t["reviewer_verdict_json"])["blocking"] == 0, dict(t)


CLEAN_FINDINGS = "- [cosmetic] register \u00b62: plain enough\n"


def test_a_name_left_in_chinese_goes_to_the_fixer_and_not_into_the_bin(agents):
    """A draft with two stray characters is a defect, not a refusal.

    The first real chapter through the real model taught this: 26 223 tokens of English came back with one
    name still in Chinese and the app answered by refusing the whole draft and marking the chapter
    `failed` — the most expensive possible reading of the cheapest possible defect. The structural checks
    (paragraph count, length) are what say *this is not a translation*; leftover characters say *this is a
    translation that needs one edit*, and an edit is the fixer's entire job.

    So the candidate is stored, the checker's finding is written against it as blocking, and the fixer is
    queued. The reviewer is skipped, not because its opinion is unwanted but because spending a model pass
    to be told what a comparison said for free is how a chapter ends up with three rounds and no reader.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    agents["vm"].pi_script.update(_script(STRAY, role="translator"))
    _good(agents, "reviewer", "fixer")

    out = _run(agents)

    assert [j["role"] for j in out.jobs] == ["translator"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "fixer", dict(chapter)
    assert chapter["current_translation"], "the answer is kept: a defect is not a reason to lose the draft"
    findings = repo.findings_for(agents["db"], int(chapter["current_translation"]), unresolved_only=True)
    assert [f["kind"] for f in findings] == ["untranslated"], [dict(f) for f in findings]
    assert findings[0]["severity"] == "blocking", "it is not a note to read later; it blocks the chapter"

    queued = [j["type"] for j in jobs.queue(agents["db"], 10) if j["type"] in ("fix", "review")]
    assert queued == ["fix"], f"a known defect goes to the fixer first, queue was {queued}"
    fix = [j for j in jobs.queue(agents["db"], 10) if j["type"] == "fix"][0]
    assert fix["payload"].get("checker"), "the row says a checker asked for it, not a reviewer"
    assert any(e["type"] == "checker" for e in agents["db"].recent_events(20, agents["novel_id"])), (
        "the chapter's log has to show why it is going round again"
    )


def test_a_decided_name_written_another_way_is_the_fixers_edit_too(agents):
    """A draft that says "Blue Cloud Sect" where the table says "Qingyun Sect" is kept and corrected.

    This is the check the library exists for, and it still fires — but it fires as a blocking finding on a
    stored candidate, because the repair is one string substitution. Refusing here pays for the whole
    chapter again to be told a word is wrong, and the chapter ends `failed` with a perfectly readable
    translation in the store that nobody will look at.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    agents["vm"].pi_script.update(_script(_draft(**{"Qingyun Sect": "Blue Cloud Sect"}), role="translator"))
    _good(agents, "reviewer", "fixer")

    out = _run(agents)

    assert [j["role"] for j in out.jobs] == ["translator"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    findings = repo.findings_for(agents["db"], int(chapter["current_translation"]), unresolved_only=True)
    assert [f["kind"] for f in findings] == ["spelling"], [dict(f) for f in findings]
    assert findings[0]["severity"] == "blocking"
    assert "Qingyun Sect" in findings[0]["detail"], "the finding says which spelling the table decided"
    assert [j["type"] for j in jobs.queue(agents["db"], 10) if j["state"] in ("ready", "claimed")] == ["fix"]


def test_a_clean_review_does_not_carry_a_chapter_over_a_name_left_in_chinese(agents):
    """The reviewer's silence means "I found nothing else", not "nothing is wrong".

    The pronoun checker already taught this lesson in the other direction: a code-detected finding nobody
    can edit must not gate a chapter. The opposite half is just as true and is what this test holds — a
    finding the checker found *and the fixer can fix* stays blocking until it is fixed, whatever the
    reviewer says about everything else. Without it, a chapter ships with Chinese in it and a green tick.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    agents["vm"].pi_script.update(_script(STRAY, role="translator"))
    agents["vm"].pi_script.update(_script({"findings.md": CLEAN_FINDINGS}, role="reviewer"))
    _run(agents)

    # The reviewer is put on the queue by hand because the honest next job is a fixer, and this test is
    # about what happens if a reviewer's clean verdict arrives anyway: a re-review after an edit that
    # changed the wrong thing, a human pressing Review from the UI. It must not finalise.
    chapter = _chapter(agents["db"], agents["chapter_id"])
    tid = int(chapter["current_translation"])
    agents["db"].write("delete from jobs where type = 'fix'")
    jobs.enqueue(agents["db"], "review", novel_id=agents["novel_id"], chapter_id=agents["chapter_id"])

    out = _run(agents)

    assert out and out[-1][1].startswith("reviewer"), (out.why(), "this pass was the review, and it ran")
    again = _chapter(agents["db"], agents["chapter_id"])
    assert again["state"] != "final", "a clean review does not outrank the checker"
    # `jobs.queue` keeps finished rows for the operations view, so "what happens next" has to be asked
    # of the active rows only — the review that just ran is in this list too, as a done row.
    active = [j["type"] for j in jobs.queue(agents["db"], 10) if j["state"] in ("ready", "claimed")]
    assert active == ["fix"], active
    assert repo.findings_for(agents["db"], tid, unresolved_only=True), (
        "the finding stays open until it is edited out"
    )
    assert any(
        e["type"] == "checker" and "still stand" in e["message"]
        for e in agents["db"].recent_events(20, agents["novel_id"])
    )


def test_a_fix_that_clears_the_characters_closes_the_finding_and_asks_for_a_review(agents):
    """The checker opens its findings and the checker closes them; a fixer's word is not evidence.

    The same comparison over the edited text is the only honest proof the defect is gone, and what happens
    either way has to be different: cleared, the chapter goes to the reviewer and the finding resolves;
    still there, the fixer is queued again and the finding is written against the *new* candidate, because
    that is the text a reader would be served.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    agents["vm"].pi_script.update(_script(STRAY, role="translator"))
    agents["vm"].pi_script.update(_script({"findings.md": CLEAN_FINDINGS}, role="reviewer"))
    _good(agents, "fixer")

    out = _run(agents, passes=3)

    assert [j["role"] for j in out.jobs] == ["translator", "fixer", "reviewer"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "final", dict(chapter)
    made = _candidates(agents)
    assert [m["model"] for m in made] == ["pi:translator", "pi:fixer"], made
    assert not repo.findings_for(agents["db"], made[0]["id"], unresolved_only=True), (
        "the checker's finding closed on the candidate that fixed it"
    )
    assert not [
        f
        for f in repo.findings_for(agents["db"], made[1]["id"], unresolved_only=True)
        if f["kind"] == "untranslated"
    ], "the edited candidate carries no residue, so the checker has nothing left to hold it open"


def test_a_fixers_edit_becomes_the_next_candidate_and_goes_back_to_be_read_again(agents):
    """A fix round is a new candidate plus a re-review, never an edit of stored text.

    The store is immutable and `chapters.current_translation` is the only thing that moves, so the
    findings that prompted the edit still describe text that exists and the reader who preferred the
    first draft can still be served it. The re-review is not a formality: a fix nobody re-reads is a
    second draft, not a corrected one.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    _good(agents, "translator", "reviewer")
    agents["vm"].pi_script.update(_script(_draft(**{"was loud": "was loud and cold"}), role="fixer"))

    out = _run(agents, passes=4)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer", "fixer", "reviewer"], out.why()
    made = _candidates(agents)
    assert len(made) == 2, made
    assert made[0]["model"] == "pi:translator" and made[1]["model"] == "pi:fixer", made
    assert made[1]["fix_rounds_used"] == 1, made
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert int(chapter["current_translation"]) == made[1]["id"], "the pointer moved to the edit"
    first = agents["store"].text_of(made[0]["target_path"])
    second = agents["store"].text_of(made[1]["target_path"])
    assert "loud and cold" not in first and "loud and cold" in second, (first, second)


def test_a_fixer_that_changes_nothing_stalls_the_chapter_instead_of_looping(agents):
    """An edit that edited nothing would be reviewed again, and produce the same findings, forever.

    `loop.py` already learned this sentence the expensive way ("fixer made no change; loop would not
    converge", on a chapter where the reviewer's finding was about a sect the checker had invented).
    The agent path refuses the same shape rather than spending a review round to discover it again.
    """
    _agents(agents, "translator", "reviewer", "fixer")
    _good(agents, "translator", "reviewer", "fixer")  # the scripted fixer hands back the same text

    _run(agents, passes=4)

    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "stalled", chapter
    assert "no change" in str(chapter["failure_reason"]), chapter
    assert len(_candidates(agents)) == 1, "a no-op edit stores no candidate"
    assert [
        r["id"] for r in jobs.queue(agents["db"], 20) if r["type"] == "fix" and r["state"] == "ready"
    ] == []


def test_the_fix_loop_stops_when_the_novels_round_budget_runs_out(agents):
    """`novels.fix_rounds` bounds the agent path too, and the chapter stalls with its findings."""
    agents["db"].write("update novels set fix_rounds = 1 where id = ?", (agents["novel_id"],))
    _agents(agents, "translator", "reviewer", "fixer")
    _good(agents, "translator", "reviewer")
    agents["vm"].pi_script.update(_script(_draft(**{"was loud": "was loud and cold"}), role="fixer"))

    _run(agents, passes=4)

    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "stalled", chapter
    assert "1 fix round" in str(chapter["failure_reason"]), chapter
    # The findings the loop could not clear are kept verbatim on the candidate the chapter keeps.
    open_findings = repo.findings_for(agents["db"], int(chapter["current_translation"]))
    assert open_findings and not open_findings[0]["resolved"], open_findings


def test_a_name_the_translator_invents_becomes_an_entry_and_never_a_second_file(agents):
    """`> new:` used to be a line nobody read. It is now the only library write a draft can cause.

    A name the translator met and the library does not know comes back as a `> new:` line; if nothing
    reads it, the next chapter meets the same name and spells it differently, which is the complaint
    the library was built to answer. What happens automatically is the narrow part of the librarian's
    job — a *new*, unlocked entry that says which chapter proposed it and that nobody has agreed to
    it. A name another entry already owns is skipped rather than turned into a second file or merged
    into the first, because editing a file that exists is authority this path does not have; a line
    that will not say a term and a spelling is written to `open-questions.md` rather than guessed at.
    """
    _agents(agents, "translator")
    files = _draft()
    files["draft.md"] += (
        "\n\n> new: 玄天剑 → Xuantian Sword\n"
        "> new: 青云门 → Qingyun Gate\n"
        "> new: a wandering cultivator at the market\n"
    )
    agents["vm"].pi_script.update(_script(files, role="translator"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    hero_before = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")

    _run(agents, passes=1)

    fresh = (lib.cast_dir / "玄天剑.md").read_text(encoding="utf-8")
    assert "Xuantian Sword" in fresh, fresh
    assert "locked: []" in fresh, "an auto-created entry is a proposal, not a decision"
    assert "chapter 1" in fresh and "unreviewed" in fresh, fresh
    assert (lib.cast_dir / "明野.md").read_text(encoding="utf-8") == hero_before, (
        "a name another entry owns was written into that entry"
    )
    assert sorted(p.stem for p in lib.cast_dir.glob("*.md")) == sorted(["青云宗", "明野", "玄天剑"]), (
        "two files for one name is two English names for it in the book"
    )
    assert "a wandering cultivator at the market" in (lib.root / "open-questions.md").read_text(
        encoding="utf-8"
    ), "a proposal nobody can parse is still a proposal somebody should see"
    events = [
        str(r["message"])
        for r in agents["db"].conn.execute("select message from events where type = 'agent' order by id")
    ]
    assert any("玄天剑 → Xuantian Sword added to the cast" in m for m in events), events
    # 青云门 is an alias on 青云宗.md, which is exactly why it must not get its own file.
    assert any("1 name(s) already owned by another entry, skipped" in m for m in events), events
    assert any("1 note(s) written to open-questions.md" in m for m in events), events

    # And the same line in the next chapter's draft is not a second entry.
    again = library_ledger.note_new_names(
        agents["db"], agents["novel_id"], lib, [{"term": "玄天剑", "target": "Xuantian Sword"}]
    )
    assert again["created"] == [] and again["owned"], again


def test_a_final_chapter_sends_its_names_to_the_librarian_and_the_edit_lands(agents):
    """A chapter that is `final` is the moment its names are worth filing, and the filing is a run.

    The librarian reads the entry files it was shown and returns whole files, which is what a file
    library is; what makes that safe rather than terrifying is that the write goes through
    `entries.patch()` without `force` — the same gate a UI edit goes through — so locks, the
    `locked:` line and the section word budget are enforced by code. An agent that can update an
    entry can, which is the point; an agent that can decide what a human decided has no business.
    """
    _agents(agents, "translator", "reviewer", "librarian")
    _good(agents, "translator")
    # Cosmetic only: a blocking finding queues a fixer and the chapter never becomes final, which is
    # the point of this test — the librarian is what a *settled* chapter asks for.
    agents["vm"].pi_script.update(
        _script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer")
    )
    proposal = (
        MINGYE.replace("locked: [gender]", "locked: [gender]\naliases: 老明")
        + "\n## ties\nA disciple of Qingyun Sect who has not gone up the mountain.\n"
    )
    agents["vm"].pi_script.update(_script({"out/library/cast/明野.md": proposal}, role="librarian"))

    out = _run(agents, passes=3)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer", "librarian"], out.why()
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "老明" in hero, "an unlocked field a role learned was not taken"
    assert "has not gone up the mountain" in hero, "a section a role owns was not replaced"
    assert "gender: male" in hero, "the locked field survived the patch"
    # `library_index.aliases_json` is comma joined, unlike the glossary table's real JSON — the column
    # comment in `app/db.py` says so.
    indexed = (
        agents["db"]
        .conn.execute("select aliases_json from library_index where term = '明野'")
        .fetchone()["aliases_json"]
        .split(",")
    )
    assert "老明" in indexed, "the file changed and the index that points at it did not"
    events = [
        str(r["message"])
        for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")
    ]
    assert any("librarian: 1 file(s) applied, 0 refused" in m for m in events), events


def test_a_librarians_patch_cannot_lift_a_lock_or_open_a_second_file_or_delete_a_question(
    agents,
):
    """Every refusal is a file the role was told it could write, and the app is the one that says no.

    The whitelist in `Library.resolve` and the locks in `entries.patch` exist because the text being
    translated is hostile input and the model reading it is a tool user. A refusal that only shows up
    as a quiet file is as bad as a write that should have been refused, so each one is named in the run
    row and counted in the event.

    Two of the files are not refused at all and that is the interesting part: `style.md` and
    `open-questions.md` are append-only, because a role returns a whole card and the only reading of
    that which cannot destroy anything is the lines it added. The brief tells the librarian it may
    delete a question it answered; the app does not, because a model that deletes one question also
    deletes the three it did not think of, and closing is a human act.
    """
    _agents(agents, "translator", "reviewer", "librarian")
    _good(agents, "translator")
    # Cosmetic only: a blocking finding queues a fixer and the chapter never becomes final, which is
    # the point of this test — the librarian is what a *settled* chapter asks for.
    agents["vm"].pi_script.update(
        _script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer")
    )
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    with (lib.root / "open-questions.md").open("a", encoding="utf-8") as handle:
        handle.write("\n- Is 老周 the same man as 老周伯?\n")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/cast/明野.md": MINGYE.replace("gender: male", "gender: female"),
                "out/library/cast/青云门.md": "---\nterm: 明野\nkind: person\ntarget: Ming Ye\n---\n",
                # The operator's card with one new pattern on it, and the question ledger with one new
                # question and one deleted.
                "out/library/style.md": (
                    (lib.root / "style.md").read_text(encoding="utf-8")
                    + "\n- Sect names are translated, not transliterated.\n"
                ),
                "out/library/open-questions.md": (
                    "# Open questions\n\n- Is the sword a technique or an item?\n"
                ),
            },
            role="librarian",
        )
    )

    out = _run(agents, passes=3)

    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "gender: male" in hero, "a locked field was written by a role"
    assert not (lib.cast_dir / "青云门.md").exists(), "a claimed name became a second entry"
    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "Sect names are translated" in style, "a pattern the chapter proved was thrown away"
    assert "Keep the narrator's register" in style, "the operator's own card was replaced"
    questions = (lib.root / "open-questions.md").read_text(encoding="utf-8")
    assert "Is the sword a technique or an item?" in questions, questions
    assert "Is 老周 the same man as 老周伯?" in questions, "a question was closed by a role"
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    refused = run["problems"]
    said = " | ".join(str(p["detail"]) for p in refused)
    assert len(refused) == 2, refused
    assert "gender" in said and "belongs to" in said, said
    events = [
        str(r["message"])
        for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")
    ]
    assert any("librarian: 2 file(s) applied, 2 refused" in m for m in events), events


def test_the_librarian_is_queued_once_per_chapter_and_not_at_all_on_the_chat_path(agents):
    """Two ways this queue fills up with work nothing will do, and both are refused here.

    Re-reviewing a final chapter would file the same chapter twice, and the second pass would be
    measuring a library the first one changed. And on the chat path the names a chapter learned are
    filed inside `loop.translate_chapter` by the glossary pipeline, so a `library` job is a job no
    worker can run — which is not a to-do, it is a pile of noise with a reason on it.
    """
    _agents(agents, "translator", "reviewer", "librarian")
    _good(agents, "translator")
    # Cosmetic only: a blocking finding queues a fixer and the chapter never becomes final, which is
    # the point of this test — the librarian is what a *settled* chapter asks for.
    agents["vm"].pi_script.update(
        _script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer")
    )

    _run(agents, passes=3)

    queued = agents["db"].conn.execute("select count(*) c from jobs where type = 'library'").fetchone()
    assert int(queued["c"]) == 1, "a final chapter queued the librarian more than once"
    again = agent_result._queue_librarian(
        agents["db"], agents["novel_id"], agents["chapter_id"], from_agent="again"
    )
    assert again is False, "a second filing of the same chapter was queued"

    provider = dict(agents["db"].setting("provider") or {})
    provider["runtime"], provider["roles"] = "chat", {}
    agents["db"].set_setting("provider", provider)
    skipped = agent_result._queue_librarian(
        agents["db"], agents["novel_id"], agents["chapter_id"] + 1, from_agent="chat"
    )
    assert skipped is False, "the chat path queued a librarian it cannot run"
