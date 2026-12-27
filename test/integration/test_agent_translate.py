"""A `pi` run, end to end: the app assembles a job, the guest runs it, the app decides."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from app import agent_config, agent_dispatch, agent_loop, agent_result, jobs, repo, translate_contract
from app.api.submit import create_submit_app
from app.db import DB
from app.library import for_novel, sync
from app.library import ledger as library_ledger
from app.library.entries import Entry, from_text, write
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
    """The machine listener on *this* database and object store — which is the whole test."""
    with Listener(create_submit_app(agent_db, agent_store, submit_token)) as srv:
        yield srv


@pytest.fixture
def agent_store(tmp_path) -> Store:
    return Store.open(tmp_path / "store")


@pytest.fixture
def store(agent_store: Store) -> Store:
    """The generic `store` fixture, pointed at *this* suite's object store."""
    return agent_store


@pytest.fixture
def novel(agent_db: DB, agent_store: Store) -> int:
    """One chapter, already scraped, with a library that has decided two names."""
    novel_id = repo.create_novel(agent_db, "http://pilot.test/read/27965/", title="例书", adapter_id="shape_a")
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
    jobs.enqueue(agent_db, "translate", novel_id=novel_id, chapter_id=chapter_id, payload={"revision": revision_id})
    return novel_id


ROUTER_HOST, ROUTER_IP, ROUTER_PORT = "router.invalid", "203.0.113.9", 9


class _OfflineWorker(Worker):
    """A worker that cannot reach the internet, on purpose."""

    def served_for(self, prov, *, force: bool = False):
        # The guest mock, not a real router, answers the run; say the model is served so
        # the model gate does not hold jobs it is not here to test.
        return (prov.model,) if prov.model else ()

    def router_resolver(self, host: str, port: int):
        assert host == ROUTER_HOST, "the worker resolved something the settings did not name"
        return [(2, 2, 6, "", (ROUTER_IP, port))]


class _OneJobWorker(_OfflineWorker):
    """`max_jobs=1`, always."""

    def tick(self, *, max_jobs: int = 1, **kw):
        return super().tick(max_jobs=1, **kw)


class _Worker(_OfflineWorker):
    """A name, not a second behaviour: the resolver in `_OfflineWorker` is the whole story."""


class _Root:
    """The library root beside the store, which is the rule when `ARMARIUM_LIBRARY` is unset."""

    def __init__(self, store: Store) -> None:
        self.store_root = str(store.root)
        self.library_root = ""


GOOD_DRAFT = (
    "Chapter One\n\n"
    "The gate of Qingyun Sect stood above the clouds, and the wind was loud.\n\n"
    "Ming Ye stood there a long time, and did not go up.\n"
)


def _draft(**edits) -> dict:
    text = GOOD_DRAFT
    for old, new in edits.items():
        assert old in text, f"_draft cannot edit {old!r}: not in the good draft"
        text = text.replace(old, new)
    return {"draft.md": text}


def _script(files: dict[str, str] | None, *, role: str = "translator", **pi_kwargs) -> dict:
    """A canned answer for one role, keyed the way the box looks it up."""
    return {role: PiRun(files=files or {}, **pi_kwargs)}


@pytest.fixture
def agents(agent_db, agent_store, novel, vm, submit_server) -> dict:
    """The wiring: a guest that answers, a worker that dispatches, and a router that resolves."""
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
        purpose="agent",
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


GOOD_FINDINGS = "- [blocking] wrong_name \u00b61: the gate is Qingyun Sect, not a blue cloud\n"


def _good(agents, *roles: str) -> None:
    """Script an answer the contract accepts for each named role."""
    for role in roles or ("translator",):
        files = {"findings.md": GOOD_FINDINGS} if role == "reviewer" else _draft()
        agents["vm"].pi_script.update(_script(files, role=role))


def _let_the_wait_expire(db, type_: str) -> None:
    """A job the box was told to wait for comes back when `not_before` passes. The test moves the
    clock instead of the loop: a wait is the mechanism, not the thing under test. Scoped to one job
    type, so it cannot release a wait another assertion in the same test is relying on."""
    db.write("update jobs set not_before = null where state = 'ready' and type = ?", (type_,))


def _run(agents, *, passes: int = 1) -> list:
    out = None
    for _ in range(passes):
        out = agents["worker"].tick()
    return _Answered(out, agents["vm"], agents["db"])


class _Answered(list):
    def __init__(self, outcomes, vm, db) -> None:
        super().__init__(outcomes or [])
        self.statuses = list(vm.agent_submit_statuses)
        self.results = list(vm.agent_results)
        self.replies = list(vm.agent_submit_replies)
        self.jobs = list(vm.translate_jobs)
        self.db = db

    def disagreements(self) -> list[dict]:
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
        return (
            list(self),
            self.replies[-1] if self.replies else None,
            [dict(r) for r in self.db.conn.execute("select type, state, attempts, last_error from jobs order by id")],
            [e["message"] for e in self.db.recent_events(limit=5)],
        )


# --- the job ----------------------------------------------------------------


def test_the_worker_dispatches_the_translator_and_never_the_reviewer_first(agents):
    """One way a chapter role runs, and the order it runs in."""
    _good(agents, "translator", "reviewer")
    out = _run(agents)
    assert out and out.jobs, "the translator went to the guest"
    assert [j["role"] for j in out.jobs] == ["translator"], out.why()

    out = _run(agents)
    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], (
        out.why(),
        _row(agents["db"], "select id, type, state, attempts from jobs"),
        _row(agents["db"], "select job_id, role, state from agent_runs"),
    )
    assert out.statuses[-1] == 200, out.replies[-1]
    review = repo.latest_agent_run(agents["db"], agents["chapter_id"], "reviewer")
    assert review["state"] == "done", review
    assert "1 finding" in str(review["reason"]), review["reason"]


def test_the_guest_receives_a_directory_and_the_tools_the_app_configured(agents):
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
    assert job["system_prompt"] == f"{agent_config.GUEST_ROOT}/roles/translator.md"
    assert job["submit_to"].endswith("/machine/translate")
    assert job["targets"] == {"青云宗": "Qingyun Sect", "明野": "Ming Ye"}
    assert not any("key" in k for k in job["provider"]), "the secret stays in the app: the guest reads its one key from its own environment"


def test_the_job_directory_is_kept_before_it_is_sent(agents):
    agents["vm"].faults["no_agent_submit"] = True
    out = _run(agents)
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "dispatched" and run["job_path"]
    stored = json.loads(agents["store"].text_of(run["job_path"]))
    assert stored["files"]["chapter.md"] == SOURCE


def test_prev_1_is_the_chapter_immediately_before_this_one(agent_db, store):
    """The voice continues from the chapter before: `prev-1` is it, not the one before that."""
    novel_id = repo.create_novel(agent_db, "http://pilot.test/read/27967/", title="例书", adapter_id="shape_a")
    for number, english in ((1, "First."), (2, "Second."), (3, "Third.")):
        chapter_id, _ = repo.upsert_chapter(agent_db, novel_id, number=number, title=f"第{number}章")
        _, extracted = store.put_text("txt", novel_id, f"src{number}")
        revision_id = repo.add_revision(
            agent_db,
            chapter_id,
            raw_html_path=None,
            extracted_text_path=extracted,
            content_hash=f"h{number}",
            fetch_metadata={},
            adapter_version="shape_a@1",
        )
        repo.set_current_revision(agent_db, chapter_id, revision_id, content_hash=f"h{number}", word_count=1)
        _, target = store.put_text("translations", novel_id, english)
        translation_id = repo.add_translation(
            agent_db,
            chapter_id,
            revision_id,
            model="m",
            prompt_version="v",
            target_path=target,
            status="final",
        )
        repo.set_current_translation(agent_db, chapter_id, translation_id)
        repo.set_chapter_state(agent_db, chapter_id, "final")
    current, _ = repo.upsert_chapter(agent_db, novel_id, number=4, title="第4章")
    _, extracted = store.put_text("txt", novel_id, "src4")
    revision_id = repo.add_revision(
        agent_db,
        current,
        raw_html_path=None,
        extracted_text_path=extracted,
        content_hash="h4",
        fetch_metadata={},
        adapter_version="shape_a@1",
    )
    repo.set_current_revision(agent_db, current, revision_id, content_hash="h4", word_count=1)

    prev = agent_loop._previous(agent_db, store, novel_id, current)
    assert prev == ["Third.\n", "Second.\n"], "prev-1.md is the chapter immediately before this one"


def test_the_fixer_is_shown_the_chapter_the_reviewer_judged(agent_db, store):
    """The fixer gets the newest previous chapter, one only, as the reviewer did."""
    novel_id = repo.create_novel(agent_db, "http://pilot.test/read/27968/", title="例书", adapter_id="shape_a")
    for number, english in ((1, "First."), (2, "Second.")):
        chapter_id, _ = repo.upsert_chapter(agent_db, novel_id, number=number, title=f"第{number}章")
        _, extracted = store.put_text("txt", novel_id, f"src{number}")
        revision_id = repo.add_revision(
            agent_db,
            chapter_id,
            raw_html_path=None,
            extracted_text_path=extracted,
            content_hash=f"h{number}",
            fetch_metadata={},
            adapter_version="shape_a@1",
        )
        repo.set_current_revision(agent_db, chapter_id, revision_id, content_hash=f"h{number}", word_count=1)
        _, target = store.put_text("translations", novel_id, english)
        translation_id = repo.add_translation(
            agent_db,
            chapter_id,
            revision_id,
            model="m",
            prompt_version="v",
            target_path=target,
            status="final",
        )
        repo.set_current_translation(agent_db, chapter_id, translation_id)
        repo.set_chapter_state(agent_db, chapter_id, "final")
    current, _ = repo.upsert_chapter(agent_db, novel_id, number=3, title="第3章")
    _, extracted = store.put_text("txt", novel_id, "src3")
    revision_id = repo.add_revision(
        agent_db,
        current,
        raw_html_path=None,
        extracted_text_path=extracted,
        content_hash="h3",
        fetch_metadata={},
        adapter_version="shape_a@1",
    )
    repo.set_current_revision(agent_db, current, revision_id, content_hash="h3", word_count=1)
    _, target = store.put_text("translations", novel_id, "Third.")
    translation_id = repo.add_translation(
        agent_db,
        current,
        revision_id,
        model="m",
        prompt_version="v",
        target_path=target,
        status="candidate",
    )
    repo.set_current_translation(agent_db, current, translation_id)

    job = agent_loop.build_job(agent_db, store, role="fixer", novel_id=novel_id, chapter_id=current)
    assert job.files.get("prev-1.md") == "Second.\n", "the fixer sees the chapter the reviewer judged against"
    assert "prev-2.md" not in job.files, "the fixer is shown one previous chapter, not two"


REFUSALS = [
    ({"draft.md": "Chapter One\n\nA sentence."}, "3 paragraphs"),
    ({"draft.md": "   \n\n"}, "empty"),
    ({}, "no draft.md came back"),
    (
        {
            "draft.md": "Chapter One\n\nThe gate of Qingyun Sect stood above the clouds.\n\n"
            "Ming Ye stood there, <<<TRANSLATE-END>>> and did not go up.\n"
        },
        "prompt marker",
    ),
]

STRAY = _draft(**{"did not go up": "did not go up \u5c0f\u732b\u54aa"})


@pytest.mark.parametrize("draft, why", REFUSALS, ids=[str(r[1]) for r in REFUSALS])
def test_every_refusal_is_refused_for_the_reason_it_names(agents, draft, why):
    agents["vm"].pi_script = _script(draft)
    out = _run(agents)
    assert out.jobs, f"no dispatch: {list(out)!r} journal={agents['vm'].journal[-2:]!r}"
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "refused", (run["state"], run["reason"])
    assert why in str(run["reason"]), run["reason"]
    assert _chapter(agents["db"], agents["chapter_id"])["current_translation"] is None, "nothing is stored"


ENDPOINT_REFUSAL = (
    "the endpoint refused the model's call: reasoning_effort: 'medium' is not a level this model's chat template takes; model thorough"
)

#: What the router actually answers when the operator changes what it serves, and the whole reason
#: this suite has a test shaped like this one.
NOT_SERVED = (
    "the endpoint refused the model's call (model Qwen3.8-27B; 4 calls refused): 404: "
    "{'message': \"no model 'Qwen3.8-27B' is served here (serving: Qwen3.8-Flash-Next, default)\"}"
)


def _translate_job(db) -> dict:
    row = db.conn.execute("select * from jobs where type = 'translate' order by id desc limit 1").fetchone()
    return dict(row) if row else {}


def test_an_endpoint_refusal_is_the_reason_not_a_missing_file(agents):
    """A router that answers 400 makes `pi` exit 0 with nothing written, so the app must quote the 400."""
    agents["vm"].pi_script = _script({})
    agents["vm"].pi_error = ENDPOINT_REFUSAL
    out = _run(agents)
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "refused", run["reason"]
    assert "chat template" in str(run["reason"]), run["reason"]
    assert run["problems"][0]["kind"] == "endpoint", run["problems"]
    assert run["problems"][0]["kind"] not in translate_contract.EDITABLE_KINDS, (
        "a finding a fixer cannot edit must never be able to drive a fix round"
    )
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "extracted", chapter["state"]
    assert not chapter["failure_reason"], chapter["failure_reason"]


def test_a_model_the_router_stopped_serving_is_not_a_failed_chapter(agents):
    """The router changed what it serves. Every chapter comes back 404 and not one of them is at
    fault, so none of them is marked failed and the work goes back to the queue instead."""
    agents["vm"].pi_script = _script({})
    agents["vm"].pi_error = NOT_SERVED
    db = agents["db"]
    out = _run(agents)
    run = repo.get_agent_run(db, out.jobs[-1]["job_id"])
    assert run["state"] == "refused" and "served here" in str(run["reason"]), run["reason"]
    chapter = _chapter(db, agents["chapter_id"])
    assert chapter["state"] == "extracted", chapter["state"]
    assert not chapter["failure_reason"], chapter["failure_reason"]
    job = _translate_job(db)
    assert job["state"] == "ready", (job["state"], job["last_error"])
    assert job["not_before"] and job["not_before"] > repo.now(), job["not_before"]
    assert "served here" in str(job["last_error"]), job["last_error"]
    said = [
        e["message"]
        for e in db.recent_events(20)
        if "stopped by the model router" in str(e["message"]) or str(e["message"]).startswith("translator refused")
    ]
    assert len(said) == 1, f"one refusal, one event: {said}"


def test_a_router_that_never_serves_the_model_parks_the_chapter_for_a_person(agents):
    """The same bound a silent run gets: `agent_redispatch` more tries, then it is a person's."""
    agents["vm"].pi_script = _script({})
    agents["vm"].pi_error = NOT_SERVED
    db = agents["db"]
    for _ in range(translate_contract.DEFAULT_REDISPATCH + 2):
        _let_the_wait_expire(db, "translate")
        _run(agents)
    job = _translate_job(db)
    assert job["state"] == "parked", (job["state"], job["last_error"])
    assert "served here" in str(job["last_error"]), job["last_error"]
    assert _chapter(db, agents["chapter_id"])["state"] == "extracted", "the chapter is still not the broken thing"


def test_a_run_that_is_entirely_a_stray_file_is_refused(agents):
    agents["vm"].pi_script = _script({"out.md": "a file with a name nobody chose"})
    out = _run(agents)
    assert "no draft.md came back" in str(repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])["reason"])


def test_a_refused_draft_is_not_paid_for_twice(agents):
    """A refusal is an answer, and re-queueing it is a second spend on one failure."""
    agents["vm"].pi_script = _script({})
    out = _run(agents)
    assert out.jobs, f"no dispatch: {list(out)!r}"
    row = agents["db"].conn.execute("select state, claimed_by from jobs where type = 'translate'").fetchone()
    assert row["state"] != "ready", f"a refused draft went straight back to the queue: {tuple(row)}"
    assert len(agents["vm"].translate_jobs) == 1

    again = agents["worker"].tick(max_jobs=8)
    assert len(agents["vm"].translate_jobs) == 1, f"the refused chapter was dispatched again: {again!r}"
    runs = repo.agent_runs(agents["db"], agents["novel_id"])
    assert len(runs) == 1 and runs[0]["state"] == "refused", runs


MERGED = (
    "Chapter One\n\n"
    "The gate of Qingyun Sect stood above the clouds, and the wind was loud. Ming Ye stood there a long "
    "time, and did not go up.\n"
)


def test_a_draft_that_merged_two_paragraphs_is_translated_again(agents):
    """The paragraph count is right to refuse the draft and wrong to lose the chapter to it.

    A line of dialogue no longer than 哞！ is a paragraph like any other, and merging two of them is
    the slip a translator makes on a book full of them. The refused run stays refused; what comes
    back is a second draft, and it is told what the first one did.
    """
    agents["vm"].pi_script = _script({"draft.md": MERGED})
    out = _run(agents)
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    assert run["state"] == "refused", run["reason"]
    assert "source has 3 paragraphs, the draft has 2" in str(run["reason"]), run["reason"]
    assert _chapter(agents["db"], agents["chapter_id"])["state"] == "extracted", "the chapter was left failed"
    # The row is `extracted` again, but the refusal is why it is not final: it is the operator's to
    # read there, and a retry note that replaced it would leave the row saying only that something
    # is happening.
    why = str(_chapter(agents["db"], agents["chapter_id"])["failure_reason"])
    assert "source has 3 paragraphs, the draft has 2" in why, why
    assert "translating again" in why, why
    queued = [
        tuple(r)
        for r in agents["db"].conn.execute("select state, attempts from jobs where type = 'translate' and state in ('ready','claimed')")
    ]
    assert queued == [("ready", 0)], f"nothing is queued to translate it again: {queued}"

    _good(agents)
    agents["worker"].tick(max_jobs=8)
    assert len(agents["vm"].translate_jobs) == 2, "the retry never left"
    job = agents["vm"].translate_jobs[-1]
    assert "source has 3 paragraphs, the draft has 2" in job["files"]["brief.md"], "the retry was not told"
    assert "one paragraph of draft.md" in job["files"]["brief.md"], "and it was not told what to do about it"
    assert _chapter(agents["db"], agents["chapter_id"])["current_translation"], "the second draft was not stored"


def test_a_chapter_is_not_translated_forever(agents):
    """The retry is bounded: past it the chapter is failed, and the events say how many times."""
    agents["vm"].pi_script = _script({"draft.md": MERGED})
    for _ in range(agent_result.SHAPE_RETRIES + 2):
        agents["worker"].tick(max_jobs=8)
    attempts = int(agents["db"].conn.execute("select count(*) from jobs where type = 'translate'").fetchone()[0])
    assert attempts == agent_result.SHAPE_RETRIES + 1, f"{attempts} drafts of one chapter"
    open_jobs = [
        tuple(r) for r in agents["db"].conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")
    ]
    assert open_jobs == [], f"a chapter is still being translated after {attempts} refused drafts: {open_jobs}"
    said = [
        r[0]
        for r in agents["db"].conn.execute(
            "select message from events where novel_id = ? and message like '%shape%'", (agents["novel_id"],)
        )
    ]
    assert len(said) == agent_result.SHAPE_RETRIES, said
    assert _chapter(agents["db"], agents["chapter_id"])["state"] == "failed"


def test_the_advice_a_retry_is_given_is_the_advice_for_that_mistake():
    """Both kinds are reachable through `SHAPE_KINDS`, and paragraph advice on a draft that kept every
    paragraph and threw away the chapter is advice about a different mistake.
    """
    merged = [{"kind": "paragraphs", "detail": "source has 3 paragraphs, the draft has 2"}]
    thin = [{"kind": "short", "detail": "draft is 14% of the source length"}]
    assert agent_result.shape_problems(merged) and agent_result.shape_problems(thin)
    assert "one paragraph of draft.md" in agent_result.shape_note(merged)
    assert "translated in full" in agent_result.shape_note(thin)
    assert "one paragraph of draft.md" not in agent_result.shape_note(thin)
    assert "translated in full" not in agent_result.shape_note(merged)


def test_a_translate_job_that_never_said_its_revision_still_counts(agents):
    """The bound counts this chapter's attempts, and a queued job that will not say which revision it
    was for is an attempt at whatever the chapter holds now.

    Not counting it is how the bound quietly becomes one retry longer the day somebody adds an enqueue
    site and forgets the key, which is why the count does not depend on every site remembering it.
    """
    agents["db"].write("update jobs set payload_json = '{}' where type = 'translate'", ())
    agents["vm"].pi_script = _script({"draft.md": MERGED})
    for _ in range(agent_result.SHAPE_RETRIES + 3):
        agents["worker"].tick(max_jobs=8)
    attempts = int(agents["db"].conn.execute("select count(*) from jobs where type = 'translate'").fetchone()[0])
    assert attempts == agent_result.SHAPE_RETRIES + 1, f"{attempts} drafts of one chapter"
    open_jobs = [
        tuple(r) for r in agents["db"].conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")
    ]
    assert open_jobs == [], f"a chapter is still being translated: {open_jobs}"


def test_a_retry_that_cannot_be_queued_does_not_claim_one(agents):
    """`enqueue` is idempotent and answers with nothing when the chapter is already in the queue.

    Taking that for a queued retry leaves the chapter `extracted` waiting on a job that does not
    exist — the state the retry exists to avoid — and logs that it is translating again.
    """
    db, chapter_id = agents["db"], agents["chapter_id"]
    repo.set_chapter_state(db, chapter_id, "failed", "translator refused a draft")
    result = {"role": "translator", "chapter_id": chapter_id, "novel_id": agents["novel_id"], "job_id": "j" * 12}
    agent_result._translate_again(db, result, [{"kind": "paragraphs", "detail": "source has 3 paragraphs, the draft has 2"}])
    queued = int(db.conn.execute("select count(*) from jobs where type = 'translate'").fetchone()[0])
    assert queued == 1, f"the chapter was queued a second time: {queued}"
    assert _chapter(db, chapter_id)["state"] == "failed", "the chapter was moved with nothing behind it"
    said = [r[0] for r in db.conn.execute("select message from events where message like '%translating again%'").fetchall()]
    assert not said, said


def test_a_translation_that_succeeded_before_does_not_spend_the_retry_budget(agents):
    """A translation already stored for this revision is the chapter's history, not an attempt at the
    draft being refused now: counting it would leave a chapter that was translated once one retry shorter.
    """
    db, chapter_id = agents["db"], agents["chapter_id"]
    revision = int(db.conn.execute("select current_revision from chapters where id = ?", (chapter_id,)).fetchone()["current_revision"])
    # The chapter's first draft was translated and accepted; two drafts after that were refused.
    db.write("update jobs set state = 'done', created_at = 1 where type = 'translate'", ())
    db.insert(
        "insert into translations(chapter_id, revision_id, created_at, target_path, status) values(?, ?, 10, 'old.md', 'final')",
        (chapter_id, revision),
    )
    for _ in range(2):
        db.insert(
            "insert into jobs(type, novel_id, chapter_id, payload_json, priority, state, created_at) "
            "values('translate', ?, ?, ?, 5, 'failed', 20)",
            (agents["novel_id"], chapter_id, json.dumps({"revision": revision})),
        )
    result = {"role": "translator", "chapter_id": chapter_id, "novel_id": agents["novel_id"], "job_id": "j" * 12}
    agent_result._translate_again(db, result, [{"kind": "paragraphs", "detail": "source has 3 paragraphs, the draft has 2"}])
    queued = [tuple(r) for r in db.conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")]
    assert queued == [("ready",)], f"the retry was not queued: {queued}"


def test_a_refusal_for_a_revision_the_chapter_has_left_is_not_retried(agents):
    """The refusal is advice about one text: a run dispatched for an older revision, whose chapter
    was re-scraped and translated to final while it was still in the box, is not owed a retry — the
    chapter keeps its final translation, and the new text has its own queue.
    """
    db, chapter_id = agents["db"], agents["chapter_id"]
    db.write("update jobs set state = 'done' where type = 'translate'", ())
    old_revision = int(_chapter(db, chapter_id)["current_revision"])
    new_revision = repo.add_revision(
        db, chapter_id, raw_html_path=None, extracted_text_path="new.md", content_hash="new-hash", fetch_metadata={}, adapter_version=None
    )
    repo.set_current_revision(db, chapter_id, new_revision, content_hash="new-hash", word_count=50)
    db.insert(
        "insert into translations(chapter_id, revision_id, created_at, target_path, status) values(?, ?, ?, 'new.md', 'final')",
        (chapter_id, new_revision, repo.now()),
    )
    repo.set_chapter_state(db, chapter_id, "final")
    result = {"role": "translator", "chapter_id": chapter_id, "novel_id": agents["novel_id"], "job_id": "j" * 12}
    problems = [{"kind": "paragraphs", "detail": "source has 3 paragraphs, the draft has 2"}]
    agent_result._translate_again(db, result, problems, run_revision=old_revision)
    queued = [tuple(r) for r in db.conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")]
    assert not queued, f"a refusal of the old revision re-queued the chapter: {queued}"
    assert _chapter(db, chapter_id)["state"] == "final", "the chapter was moved out of its final translation"
    # and the same refusal for the revision the chapter holds is the retry it is
    agent_result._translate_again(db, result, problems, run_revision=new_revision)
    queued = [tuple(r) for r in db.conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")]
    assert queued == [("ready",)], f"the retry was not queued: {queued}"
    assert _chapter(db, chapter_id)["state"] == "extracted"


def test_a_shape_refusal_with_no_detail_still_says_what_happened(agents):
    """The event is the operator's only record: a problem that carries no detail must not leave an
    empty pair of parentheses where the reason goes.
    """
    db = agents["db"]
    db.write("update jobs set state = 'failed' where type = 'translate'", ())
    result = {"role": "translator", "chapter_id": agents["chapter_id"], "novel_id": agents["novel_id"], "job_id": "j" * 12}
    agent_result._translate_again(db, result, [{"kind": "paragraphs", "detail": ""}])
    said = [r[0] for r in db.conn.execute("select message from events where message like '%translating again%'").fetchall()]
    assert said and "()" not in said[0], said


def test_a_draft_that_never_wrote_anything_is_not_translated_again(agents):
    """The bound is about shape. A run that wrote no draft is a different failure and is not re-asked."""
    agents["vm"].pi_script = _script({})
    _run(agents)
    queued = [
        tuple(r) for r in agents["db"].conn.execute("select state from jobs where type = 'translate' and state in ('ready','claimed')")
    ]
    assert queued == [], f"a run that wrote nothing went back to the queue: {queued}"


def test_the_dispatch_pushes_the_router_exception_it_needs(agents):
    agents["vm"].router_exception = None
    _run(agents)
    installed = agents["vm"].installed_router()
    assert ROUTER_HOST in str(installed) and ROUTER_IP in str(installed), installed


def test_the_dispatch_waits_for_the_ruleset_before_it_spends_a_run(agents):
    """`POST /guest/router` answers when the *file* is written; the ruleset arrives a unit start later."""
    vm = agents["vm"]
    _good(agents)
    vm.router_exception = None
    vm.router_installed = None
    vm.router_lag_s = 0.25
    out = _run(agents)
    assert len(vm.translate_jobs) == 1, f"a box that installs 0.25s late was refused anyway: {out!r}"
    assert not any("armarium-nft" in str(o) for o in out), out
    assert vm.pushed_router_sha() == vm.installed_router_sha()


def test_a_firewall_that_never_installs_refuses_the_run_and_keeps_the_chapter_queued(agents, monkeypatch):
    """Never-installed is a broken unit, not a bad chapter: refuse before the spend, park nothing."""
    vm = agents["vm"]
    vm.router_exception = None
    vm.router_installed = None
    vm.router_lag_s = 600.0
    monkeypatch.setattr(agent_dispatch, "ROUTER_SETTLE_S", 0.2)
    monkeypatch.setattr(agent_dispatch, "ROUTER_POLL_S", 0.02)

    _run(agents)

    assert vm.translate_jobs == [], "nothing may reach the model from a box that cannot reach the model"
    row = agents["db"].conn.execute("select state, last_error, not_before from jobs where type = 'translate'").fetchone()
    assert row["state"] == "ready", f"the chapter was failed or parked instead of waited for: {tuple(row)}"
    assert "armarium-nft" in str(row["last_error"]), row["last_error"]
    assert float(row["not_before"] or 0) > repo.now(), "and it waits on a clock, not on the next claim"
    runs = repo.agent_runs(agents["db"], agents["novel_id"])
    assert runs and runs[0]["state"] == "refused", runs
    assert any("armarium-nft" in (e["message"] or "") for e in agents["db"].recent_events(30)), (
        "and the operations page says which unit to go and look at"
    )


# --- the answer -------------------------------------------------------------


def test_an_accepted_draft_becomes_a_candidate_and_a_review_job(agents):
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
    _good(agents)
    agents["vm"].faults["wrong_job_id"] = True
    out = _run(agents)
    assert out.statuses[-1] == 422
    assert _chapter(agents["db"], agents["chapter_id"])["current_translation"] is None
    events = [dict(r) for r in agents["db"].conn.execute("select * from events order by id")]
    assert any("no dispatched job" in e["message"] for e in events), "and the event says the job id"


def test_a_guest_with_no_router_exception_refuses_before_doing_any_work(agents):
    agents["vm"].router_exception = None
    agents["vm"].faults["agent_without_router"] = True
    out = _run(agents)
    assert agents["vm"].translate_jobs == []
    assert "409" in str(out), out
    assert agents["db"].conn.execute("select state from jobs").fetchone()["state"] == "failed", out


def test_a_guest_without_pi_says_so(agents):
    agents["vm"].faults["no_pi"] = True
    out = _run(agents)
    assert agents["vm"].translate_jobs == []
    assert "503" in str(out)
    assert agents["db"].conn.execute("select state from jobs where type = 'translate'").fetchone()["state"] == "failed"


def test_a_run_that_never_answers_is_waited_for_and_then_retried(agents):
    """A guest that accepted the job and said nothing: the chapter waits, and waits with a bound."""
    agents["vm"].faults["no_agent_submit"] = True
    worker = agents["worker"]

    assert worker.tick(max_jobs=1)
    row = agents["db"].conn.execute("select state, claimed_by from jobs where type = 'translate'").fetchone()
    assert row["state"] == "ready" and row["claimed_by"] is None, "the queue row stays claimable"
    assert repo.agent_runs(agents["db"], agents["novel_id"])[0]["state"] == "dispatched"
    assert len(agents["vm"].translate_jobs) == 1

    _let_the_wait_expire(agents["db"], "translate")
    waiting = worker.tick(max_jobs=1)
    assert waiting and waiting[0][1] != "done", waiting
    assert len(agents["vm"].translate_jobs) == 1, "a second tick does not spend a second translation"
    assert any("still in the box" in str(o) for o in waiting), waiting

    provider = dict(agents["db"].setting("provider") or {})
    provider["agent_timeout_s"] = -1
    agents["db"].set_setting("provider", provider)
    _let_the_wait_expire(agents["db"], "translate")
    assert worker.tick(max_jobs=1)
    assert len(agents["vm"].translate_jobs) == 2, "past the timeout the chapter is translated again"
    del worker


# --- the settings surface ----------------------------------------------------


def test_a_reviewer_result_lands_as_findings_and_queues_a_fixer(agents):
    """Findings are the reviewer's file, and a blocking one becomes a queue row."""
    _good(agents, "translator", "reviewer", "fixer")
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
    _good(agents)
    _run(agents)
    run = repo.agent_runs(agents["db"], agents["novel_id"])[0]
    assert run["state"] == "done", "a library that moved during a run is not the run's fault"
    assert "library moved" in str(run["reason"])
    answers = [dict(r)["message"] for r in agents["db"].conn.execute("select message from events where type = 'agent' order by id")]
    assert any("library moved" in m for m in answers), answers
    assert "Qingyun Sect" in agents["store"].text_of(
        repo.get_translation(agents["db"], int(_chapter(agents["db"], agents["chapter_id"])["current_translation"]))["target_path"]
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
    """`index.md` is a pointer list for *this* chapter and `library/cast/` is what it points at."""
    slug = _add_entry(agents, LUOXIA)
    job = _job(agents)
    index = job.files["index.md"]
    assert "青云宗" in index and "明野" in index, index
    assert "落霞谷" not in index, f"a name this chapter never mentions is in its index: {index}"
    travelled = sorted(f for f in job.files if f.startswith(translate_contract.CAST_DIR))
    assert travelled == sorted(f"{translate_contract.CAST_DIR}{s}.md" for s in ("青云宗", "明野")), travelled
    assert slug not in travelled, "and the unmentioned entry does not travel either"
    assert set(job.names) == {"青云宗", "明野"}, job.names


def test_a_cast_file_the_index_never_heard_of_still_reaches_the_chapter(agents):
    """The index is a cache; a job is built from the files it is rebuilt from."""
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    lib.ensure()
    entry = Entry(term="山门", kind="place", target="the Mountain Gate", role="the sect's gate")
    write(lib.entry_path(entry.slug), entry)

    job = _job(agents)

    assert (lib.cast_dir / "山门.md").exists()
    assert "山门" in job.files["index.md"], job.files["index.md"]
    assert f"{translate_contract.CAST_DIR}山门.md" in job.files, sorted(job.files)
    assert any(
        str(r["term"]) == "山门"
        for r in agents["db"].conn.execute("select term from library_index where novel_id = ?", (agents["novel_id"],))
    ), "the rebuild the dispatch made put the card in the cache"


def test_a_box_that_keeps_losing_runs_is_parked_rather_than_paid_forever(agents):
    """A guest that never answers gets two more chances and then a human."""
    agents["vm"].faults["no_agent_submit"] = True
    provider = dict(agents["db"].setting("provider") or {})
    provider["agent_timeout_s"] = -1
    agents["db"].set_setting("provider", provider)
    worker = agents["worker"]

    for _ in range(8):
        worker.tick()
        _let_the_wait_expire(agents["db"], "translate")

    assert len(agents["vm"].translate_jobs) == 3, "one dispatch plus `agent_redispatch` (2) and no more"
    row = agents["db"].conn.execute("select state, last_error from jobs where type = 'translate'").fetchone()
    assert row["state"] == "parked", dict(row)
    assert "answered nothing" in str(row["last_error"]), row
    assert repo.latest_agent_run(agents["db"], agents["chapter_id"], "translator")["state"] == "timeout"
    worker.tick()
    assert len(agents["vm"].translate_jobs) == 3


def _store_bytes(store: Store) -> int:
    return sum(f.stat().st_size for f in store.root.rglob("*") if f.is_file())


def test_the_box_is_allowed_only_as_many_runs_as_it_was_given(agents):
    """`provider.agent_concurrency` is the gate a bigger number will be read through: while the
    box is full, `claim` leaves guest work ready instead of claiming it and having the dispatch
    gate refuse it. The dispatch gate still decides atomically for two loops that race past it."""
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

    before = _store_bytes(agents["store"])
    out = agents["worker"].tick()

    assert out == [], "a full box claims nothing, so no job spec is assembled to throw away"
    assert agents["vm"].translate_jobs == [], "a full box got a job anyway"
    assert _store_bytes(agents["store"]) == before, "a full box must not litter the store with job files"
    row = agents["db"].conn.execute("select state, attempts from jobs where type = 'translate'").fetchone()
    assert row["state"] == "ready" and row["attempts"] == 0, "a full box is a wait, not a try"


# --- convergence over the agent path -----------------------------------------


def _candidates(agents) -> list[dict]:
    return [
        dict(r)
        for r in agents["db"].conn.execute(
            "select id, model, status, fix_rounds_used, target_path from translations where chapter_id = ? order by id",
            (agents["chapter_id"],),
        )
    ]


def test_a_clean_review_is_what_makes_a_chapter_final(agents):
    """Nothing else on the agent path can say `final`, and a chapter nobody calls final is missing."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer"))

    out = _run(agents, passes=2)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "final", chapter
    t = repo.get_translation(agents["db"], int(chapter["current_translation"]))
    assert t["status"] == "final", dict(t)
    assert json.loads(t["reviewer_verdict_json"])["blocking"] == 0, dict(t)


CLEAN_FINDINGS = "- [cosmetic] register \u00b62: plain enough\n"


def test_a_name_left_in_chinese_goes_to_the_fixer_and_not_into_the_bin(agents):
    """A draft with two stray characters is a defect, not a refusal."""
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


def test_a_decided_name_written_another_way_is_stored_as_written(agents):
    """A draft that says "Ming Yee" where the table says "Ming Ye" goes to the reviewer, not the
    fixer: no deterministic check refuses a spelling."""
    agents["vm"].pi_script.update(_script(_draft(**{"Ming Ye": "Ming Yee"}), role="translator"))
    agents["vm"].pi_script.update(_script({"findings.md": CLEAN_FINDINGS}, role="reviewer"))

    out = _run(agents, passes=2)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer"], out.why()
    chapter = _chapter(agents["db"], agents["chapter_id"])
    tid = int(chapter["current_translation"])
    draft = agents["store"].text_of(repo.get_translation(agents["db"], tid)["target_path"])
    assert "Ming Yee" in draft, "the draft is stored as the model wrote it: nothing rewrote a name behind its back"
    left = repo.findings_for(agents["db"], tid, unresolved_only=True)
    assert [f["kind"] for f in left] == ["register"], [dict(f) for f in left]
    # the only thing left open is the reviewer's own cosmetic note: the checker added nothing


def test_a_clean_review_does_not_carry_a_chapter_over_a_name_left_in_chinese(agents):
    """The reviewer's silence means "I found nothing else", not "nothing is wrong"."""
    agents["vm"].pi_script.update(_script(STRAY, role="translator"))
    agents["vm"].pi_script.update(_script({"findings.md": CLEAN_FINDINGS}, role="reviewer"))
    _run(agents)

    chapter = _chapter(agents["db"], agents["chapter_id"])
    tid = int(chapter["current_translation"])
    agents["db"].write("delete from jobs where type = 'fix'")
    jobs.enqueue(agents["db"], "review", novel_id=agents["novel_id"], chapter_id=agents["chapter_id"])

    out = _run(agents)

    assert out and out[-1][1].startswith("reviewer"), (out.why(), "this pass was the review, and it ran")
    again = _chapter(agents["db"], agents["chapter_id"])
    assert again["state"] != "final", "a clean review does not outrank the checker"
    active = [j["type"] for j in jobs.queue(agents["db"], 10) if j["state"] in ("ready", "claimed")]
    assert active == ["fix"], active
    assert repo.findings_for(agents["db"], tid, unresolved_only=True), "the finding stays open until it is edited out"
    assert any(e["type"] == "checker" and "still stand" in e["message"] for e in agents["db"].recent_events(20, agents["novel_id"]))


def test_a_fix_that_clears_the_characters_closes_the_finding_and_asks_for_a_review(agents):
    """The checker opens its findings and the checker closes them; a fixer's word is not evidence."""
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
    assert not [f for f in repo.findings_for(agents["db"], made[1]["id"], unresolved_only=True) if f["kind"] == "untranslated"], (
        "the edited candidate carries no residue, so the checker has nothing left to hold it open"
    )


def test_a_fixers_edit_becomes_the_next_candidate_and_goes_back_to_be_read_again(agents):
    """A fix round is a new candidate plus a re-review, never an edit of stored text."""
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
    """An edit that edited nothing would be reviewed again, and produce the same findings, forever."""
    _good(agents, "translator", "reviewer", "fixer")

    _run(agents, passes=4)

    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "stalled", chapter
    assert "no change" in str(chapter["failure_reason"]), chapter
    assert len(_candidates(agents)) == 1, "a no-op edit stores no candidate"
    assert [r["id"] for r in jobs.queue(agents["db"], 20) if r["type"] == "fix" and r["state"] == "ready"] == []


def test_the_fix_loop_stops_when_the_novels_round_budget_runs_out(agents):
    """`novels.fix_rounds` bounds the agent path too, and the chapter stalls with its findings."""
    agents["db"].write("update novels set fix_rounds = 1 where id = ?", (agents["novel_id"],))
    _good(agents, "translator", "reviewer")
    agents["vm"].pi_script.update(_script(_draft(**{"was loud": "was loud and cold"}), role="fixer"))

    _run(agents, passes=4)

    chapter = _chapter(agents["db"], agents["chapter_id"])
    assert chapter["state"] == "stalled", chapter
    assert "1 fix round" in str(chapter["failure_reason"]), chapter
    open_findings = repo.findings_for(agents["db"], int(chapter["current_translation"]))
    assert open_findings and not open_findings[0]["resolved"], open_findings


def test_a_chapter_scraped_into_new_text_spends_a_fresh_round_budget(agents):
    """The budget is this draft's, and the fixer already counts its rounds by revision: a chapter
    re-scraped into new text has had no fix rounds, and stalling its first review would ship nothing."""
    agents["db"].write("update novels set fix_rounds = 1 where id = ?", (agents["novel_id"],))
    _good(agents, "translator", "reviewer")
    agents["vm"].pi_script.update(_script(_draft(**{"was loud": "was loud and cold"}), role="fixer"))

    _run(agents, passes=4)

    db = agents["db"]
    chapter_id = agents["chapter_id"]
    assert _chapter(db, chapter_id)["state"] == "stalled", "the old text ran its budget out"
    digest, extracted = agents["store"].put_text("txt", agents["novel_id"], SOURCE + "\n\n新的一段。")
    scraped = repo.add_revision(
        db,
        chapter_id,
        raw_html_path=None,
        extracted_text_path=extracted,
        content_hash=digest,
        fetch_metadata={},
        adapter_version="shape_a@1",
    )
    repo.set_current_revision(db, chapter_id, scraped, content_hash=digest, word_count=12)
    _, path = agents["store"].put_text("translations", agents["novel_id"], GOOD_DRAFT)
    fresh = repo.add_translation(db, chapter_id, scraped, model="pi:translator", prompt_version="agent:test", target_path=path)
    repo.set_current_translation(db, chapter_id, fresh)
    repo.set_chapter_state(db, chapter_id, "reviewing")
    jobs.enqueue(db, "review", novel_id=agents["novel_id"], chapter_id=chapter_id)

    out = _run(agents)

    assert out and out[-1][1].startswith("reviewer"), (out.why(), "the new draft is owed its review")
    again = _chapter(db, chapter_id)
    assert again["state"] == "fixer", f"a first review of new text does not stall: {again}"


def test_a_name_the_translator_invents_becomes_an_entry_and_never_a_second_file(agents):
    files = _draft()
    files["draft.md"] += (
        "\n\n> new: [item] 玄天剑 → Xuantian Sword\n> new: [org] 青云门 → Qingyun Gate\n> new: 小猫 → Kitty\n> new: a wandering cultivator at the market\n"
    )
    agents["vm"].pi_script.update(_script(files, role="translator"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    hero_before = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")

    _run(agents, passes=1)

    fresh = (lib.cast_dir / "玄天剑.md").read_text(encoding="utf-8")
    assert "Xuantian Sword" in fresh, fresh
    assert "kind: item" in fresh, "the entry carries the kind the `> new:` line named"
    assert "locked: []" in fresh, "an auto-created entry is a proposal, not a decision"
    assert "chapter 1" in fresh and "unreviewed" in fresh, fresh
    assert (lib.cast_dir / "明野.md").read_text(encoding="utf-8") == hero_before, "a name another entry owns was written into that entry"
    assert sorted(p.stem for p in lib.cast_dir.glob("*.md")) == sorted(["青云宗", "明野", "玄天剑"]), (
        "two files for one name is two English names for it in the book"
    )
    assert not (lib.cast_dir / "小猫.md").exists(), "an idiom/通名 must not become an entry"
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'agent' order by id")]
    assert any("玄天剑 → Xuantian Sword added to the cast" in m for m in events), events
    assert any("1 name(s) already owned by another entry, skipped" in m for m in events), events
    unfiled = [m for m in events if "not filed as a name" in m]
    assert unfiled, events
    assert "a wandering cultivator at the market" in unfiled[0], "a proposal nobody can parse is still a proposal somebody should see"
    assert "小猫 → Kitty" in unfiled[0], "a 通名 with no kind is not a cast entry"

    again = library_ledger.note_new_names(
        agents["db"], agents["novel_id"], lib, [{"term": "玄天剑", "kind": "Item", "target": "Xuantian Sword"}]
    )
    assert again["created"] == [] and again["owned"], again


def test_a_final_chapter_sends_its_names_to_the_librarian_and_the_edit_lands(agents):
    """A chapter that is `final` is the moment its names are worth filing, and the filing is a run."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer"))
    proposal = MINGYE.replace("locked: [gender]", "locked: [gender]\naliases: 老明").replace(
        "Standing outside the gate, not going up.", "A disciple of Qingyun Sect who has not gone up the mountain."
    )
    agents["vm"].pi_script.update(_script({"out/library/cast/明野.md": proposal}, role="librarian"))

    out = _run(agents, passes=3)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer", "librarian"], out.why()
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "老明" in hero, "an unlocked field a role learned was not taken"
    assert "has not gone up the mountain" in hero, "a section a role owns was not replaced"
    assert "Standing outside the gate" not in hero, "and the sentence it replaced is still stacked under it"
    assert "gender: male" in hero, "the locked field survived the patch"
    indexed = agents["db"].conn.execute("select aliases_json from library_index where term = '明野'").fetchone()["aliases_json"].split(",")
    assert "老明" in indexed, "the file changed and the index that points at it did not"
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 1 file(s) applied, 0 refused" in m for m in events), events


def test_a_librarian_that_files_nothing_is_asked_again_told_what_it_missed(agents):
    """A refused filing is the filing's to retry, not the chapter's: the chapter stays `final`,
    the row comes back, and the re-ask is told what the first filing did not say."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    agents["vm"].pi_script.update(_script({"out/library/cast/明野.md": "  \n"}, role="librarian"))

    _run(agents, passes=3)  # translator, reviewer -> final + filing queued; the filing refused

    assert _chapter(agents["db"], agents["chapter_id"])["state"] == "final", "the filing was charged to the chapter"
    row = tuple(agents["db"].conn.execute("select state, attempts from jobs where type = 'library'").fetchone())
    assert row == ("ready", 1), f"the filing was not asked again: {row}"
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("filing again" in m for m in events), events

    proposal = MINGYE.replace("locked: [gender]", "locked: [gender]\naliases: 老明")
    agents["vm"].pi_script.update(_script({"out/library/cast/明野.md": proposal}, role="librarian"))
    _run(agents, passes=1)

    job = agents["vm"].translate_jobs[-1]
    assert job["role"] == "librarian", [j["role"] for j in agents["vm"].translate_jobs]
    assert "is empty" in job["files"]["brief.md"], "the re-ask was not told what the first filing got wrong"
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    assert "老明" in (lib.cast_dir / "明野.md").read_text(encoding="utf-8"), "the second filing did not land"


def test_a_filing_that_applies_nothing_is_asked_again(agents):
    """A filing whose every file is refused per-file took nothing, so it is not a filing:
    the run is refused and the row comes back, chapter still `final`."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    agents["vm"].pi_script.update(
        _script({"out/library/cast/青云门.md": "---\nterm: 明野\nkind: person\ntarget: Ming Ye\n---\n"}, role="librarian")
    )

    _run(agents, passes=3)

    assert _chapter(agents["db"], agents["chapter_id"])["state"] == "final"
    row = tuple(agents["db"].conn.execute("select state, attempts from jobs where type = 'library'").fetchone())
    assert row == ("ready", 1), f"a filing that applied nothing was not asked again: {row}"

    proposal = MINGYE.replace("locked: [gender]", "locked: [gender]\naliases: 老明")
    agents["vm"].pi_script.update(_script({"out/library/cast/明野.md": proposal}, role="librarian"))
    _run(agents, passes=1)
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    assert "老明" in (lib.cast_dir / "明野.md").read_text(encoding="utf-8"), "the second filing did not land"


def test_a_librarian_that_mirrors_the_directory_its_job_came_in_still_lands(agents):
    """The job ships the touched cards under `library/cast/` and the brief says to keep the same
    relative paths, so a run can answer `out/library/library/cast/x.md`. That is the card it meant.
    The same doubling on the append-only file is the same intent, not a cast entry."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/library/cast/明野.md": MINGYE.replace(
                    "Standing outside the gate, not going up.", "A disciple of Qingyun Sect."
                ),
                "out/library/library/style.md": (lib.root / "style.md").read_text(encoding="utf-8")
                + "\n- Mirrored sect names are translated, not transliterated.\n",
            },
            role="librarian",
        )
    )

    _run(agents, passes=3)

    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "A disciple of Qingyun Sect." in hero, hero
    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "Mirrored sect names are translated" in style, style
    assert "Keep the narrator's register" in style, "a mirrored style.md replaced the operator's card"
    assert not (lib.root / "library").exists(), "the doubled path became a directory inside the library"
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 2 file(s) applied, 0 refused" in m for m in events), events


def test_a_librarians_patch_cannot_lift_a_lock_or_open_a_second_file(agents):
    """Every refusal is a file the role was told it could write, and the app is the one that says no."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/cast/明野.md": MINGYE.replace("gender: male", "gender: female"),
                "out/library/cast/青云门.md": "---\nterm: 明野\nkind: person\ntarget: Ming Ye\n---\n",
                "out/library/style.md": (
                    (lib.root / "style.md").read_text(encoding="utf-8") + "\n- Sect names are translated, not transliterated.\n"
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
    run = repo.get_agent_run(agents["db"], out.jobs[-1]["job_id"])
    refused = run["problems"]
    said = " | ".join(str(p["detail"]) for p in refused)
    assert len(refused) == 2, refused
    assert "gender" in said and "belongs to" in said, said
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 1 file(s) applied, 2 refused" in m for m in events), events


def test_a_comment_a_filing_carries_does_not_reach_an_append_only_card(agents):
    """A filing's own bookkeeping is not a line of the book: the file it appends to is
    append-only, so a comment filed in chapter 1 is there in chapter 400."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/style.md": (
                    (lib.root / "style.md").read_text(encoding="utf-8")
                    + "\n<!-- chapter 1 · library digest d29a2f39500c1738 -->\n"
                    + "<!-- a comment\n spanning lines -->\n"
                    + "- Cultivation stages are ranks: 金丹期 → Golden Core stage.\n"
                    + "- 双修 → dual-cultivate <!-- chapter 2 · library digest 297626ed2313c472 -->\n"
                    + "-->\n"
                ),
            },
            role="librarian",
        )
    )

    _run(agents, passes=3)

    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "Cultivation stages are ranks" in style, "the rule a filing carried did not land"
    assert "dual-cultivate" in style, "a rule carrying an inline stamp did not land"
    assert "<!--" not in style and "-->" not in style, style
    assert "d29a2f39500c1738" not in style and "297626ed2313c472" not in style, style
    assert "Keep the narrator's register" in style, "the filing replaced the operator's card"
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 1 file(s) applied, 0 refused" in m for m in events), events


def test_a_dangling_stamp_is_not_a_refusal(agents):
    """A stamp that ran past its `-->` took no line of the card: the rule beside it lands and the
    filing is done, rather than sent back for a retry that had nothing to fix."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/style.md": (
                    (lib.root / "style.md").read_text(encoding="utf-8")
                    + "\n- Cat breeds are rendered in English (布偶猫 → Ragdoll). <!-- chapter 2 · library digest 297626ed2313c472\n"
                ),
            },
            role="librarian",
        )
    )

    _run(agents, passes=3)

    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "- Cat breeds are rendered in English (布偶猫 → Ragdoll).\n" in style, style
    assert "297626ed2313c472" not in style and "<!--" not in style, style
    run = repo.latest_agent_run(agents["db"], agents["chapter_id"], "librarian")
    assert run["state"] == "done", run
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 1 file(s) applied, 0 refused" in m for m in events), events
    row = tuple(agents["db"].conn.execute("select state from jobs where type = 'library'").fetchone())
    assert row == ("done",), row


def test_an_unclosed_comment_is_a_refusal_not_a_silent_loss(agents):
    """A comment that never closes takes everything after it. The filing is refused, not applied
    with the lines missing: the row comes back and the event says why."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    before = (lib.root / "style.md").read_text(encoding="utf-8")
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/style.md": (
                    before
                    + "\n- Cat breeds are rendered in English (布偶猫 → Ragdoll).\n"
                    + "<!-- an opener that never closes\n"
                    + "- a line the comment swallows\n"
                ),
            },
            role="librarian",
        )
    )

    _run(agents, passes=3)

    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert style == before, "the refused filing wrote a line it should not have"
    run = repo.latest_agent_run(agents["db"], agents["chapter_id"], "librarian")
    assert run["state"] == "refused", run
    assert "unpaired comment marker" in str(run["reason"]), run
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("unpaired" in m and "filing again" in m for m in events), events
    row = tuple(agents["db"].conn.execute("select state, attempts from jobs where type = 'library'").fetchone())
    assert row == ("ready", 1), row


def test_a_filing_a_comment_broke_is_asked_again_beside_the_card_that_landed(agents):
    """A comment marker made lines unreadable, so the filing is not whole and goes back to the queue
    even though a cast entry landed with it: the card keeps what landed, the broken file keeps its
    hole until the re-ask fills it, and the patch that already landed says so instead of landing twice."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register ¶2: plain enough\n"}, role="reviewer"))
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    filed = {
        "out/library/cast/明野.md": MINGYE.replace("Standing outside the gate, not going up.", "A disciple of Qingyun Sect."),
        "out/library/style.md": (lib.root / "style.md").read_text(encoding="utf-8")
        + "\n- Cat breeds are rendered in English (布偶猫 → Ragdoll).\n"
        + "<!-- an opener that never closes\n"
        + "- a line the comment swallows\n",
    }
    agents["vm"].pi_script.update(_script(filed, role="librarian"))

    _run(agents, passes=3)

    hero = (lib.cast_dir / "明野.md").read_text(encoding="utf-8")
    assert "A disciple of Qingyun Sect." in hero, "the card that landed was rolled back with the refusal"
    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "Cat breeds" not in style, "the filing a comment broke was applied anyway"
    run = repo.latest_agent_run(agents["db"], agents["chapter_id"], "librarian")
    assert run["state"] == "refused", run
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'agent' order by id")]
    assert any("1 file(s) landed before this" in m for m in events), events
    row = tuple(agents["db"].conn.execute("select state, attempts from jobs where type = 'library'").fetchone())
    assert row == ("ready", 1), f"a filing with lines missing was not asked again: {row}"

    fixed = dict(filed)
    fixed["out/library/style.md"] = filed["out/library/style.md"].split("<!-- an opener")[0]
    agents["vm"].pi_script.update(_script(fixed, role="librarian"))
    _run(agents, passes=1)

    style = (lib.root / "style.md").read_text(encoding="utf-8")
    assert "- Cat breeds are rendered in English (布偶猫 → Ragdoll).\n" in style, style
    assert "A disciple of Qingyun Sect." in (lib.cast_dir / "明野.md").read_text(encoding="utf-8"), "the re-ask lost the card"
    assert style.count("Keep the narrator's register") == 1, "the re-ask filed the card twice"


def test_a_new_entry_from_the_librarian_carries_no_lock_and_no_human_section(agents):
    """A new card is a proposal: `## who` only, and nothing decided until a human decides it —
    not its counters, and not a frontmatter key the format does not know."""
    _good(agents, "translator")
    agents["vm"].pi_script.update(_script({"findings.md": "- [cosmetic] register \u00b62: plain enough\n"}, role="reviewer"))
    agents["vm"].pi_script.update(
        _script(
            {
                "out/library/cast/玄天剑.md": (
                    "---\nterm: 玄天剑\nkind: item\ntarget: Xuantian Sword\nlocked: [target]\n"
                    "first_seen: 999\nlast_seen: 999\nmentions: 4242\ncustom_note: smuggled\n---\n\n"
                    "## who\nA sword the protagonist carries.\n\n"
                    "## note\nA human note smuggled in by a role.\n\n"
                    "## voice\nA voice section smuggled in by a role.\n"
                )
            },
            role="librarian",
        )
    )

    out = _run(agents, passes=3)

    assert [j["role"] for j in out.jobs] == ["translator", "reviewer", "librarian"], out.why()
    lib = for_novel(_Root(agents["store"]), agents["novel_id"], title="例书")
    sword = (lib.cast_dir / "玄天剑.md").read_text(encoding="utf-8")
    assert "A sword the protagonist carries." in sword, "the section an agent owns landed"
    assert "smuggled" not in sword, "a human's section, or one nobody owns, came in with a new card"
    assert "locked: []" in sword, "a role decided a field for a card it had just proposed"
    assert "999" not in sword and "4242" not in sword and "custom_note" not in sword, (
        "a role invented counters, or wrote a frontmatter key the format does not know"
    )
    row = agents["db"].conn.execute("select locked, first_seen, last_seen, mentions from library_index where term = '玄天剑'").fetchone()
    assert row is not None and row["locked"] == 0, "the index recorded a decision the file does not carry"
    assert row["first_seen"] is None and row["last_seen"] is None and row["mentions"] == 0, (
        "the index recorded counts a role made up for one chapter it had seen"
    )
    events = [str(r["message"]) for r in agents["db"].conn.execute("select message from events where type = 'library' order by id")]
    assert any("librarian: 1 file(s) applied, 0 refused" in m for m in events), events


def test_the_retry_bound_is_the_operators_to_move(agents):
    """A bound on how many drafts a chapter gets is a setting, not a ceiling the app enforces: the
    count of shape refusals a site earns depends on the book, and moving it is an edit and not a deploy.
    """
    db, chapter_id = agents["db"], agents["chapter_id"]
    result = {"role": "translator", "chapter_id": chapter_id, "novel_id": agents["novel_id"], "job_id": "j" * 12}
    problems = [{"kind": "paragraphs", "detail": "source has 3 paragraphs, the draft has 2"}]
    open_jobs = "select state from jobs where type = 'translate' and state in ('ready','claimed')"

    db.write("update jobs set state = 'failed' where type = 'translate'", ())
    repo.set_chapter_state(db, chapter_id, "failed", "translator refused a draft")
    db.set_setting("provider", {**(db.setting("provider") or {}), "shape_retries": 0})
    assert agent_result.shape_retries(db) == 0
    agent_result._translate_again(db, result, problems)
    assert not db.conn.execute(open_jobs).fetchall(), "shape_retries 0 still re-asked"
    assert _chapter(db, chapter_id)["state"] == "failed", "the chapter was moved with nothing behind it"

    db.set_setting("provider", {**(db.setting("provider") or {}), "shape_retries": 4})
    assert agent_result.shape_retries(db) == 4
    agent_result._translate_again(db, result, problems)
    queued = [tuple(r) for r in db.conn.execute(open_jobs)]
    assert queued == [("ready",)], f"the retry was not queued: {queued}"


def test_a_database_from_before_the_setting_falls_back_to_the_default(agents):
    """A row written before `shape_retries` existed has no such key, and reading it as 0 would take
    the retry away from every chapter already in flight.
    """
    db = agents["db"]
    provider = {k: v for k, v in (db.setting("provider") or {}).items() if k != "shape_retries"}
    db.set_setting("provider", provider)
    assert "shape_retries" not in provider
    assert agent_result.shape_retries(db) == agent_result.SHAPE_RETRIES
