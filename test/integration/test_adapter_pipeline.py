"""The adapter pipeline end to end: a URL nobody can read yet, and a working adapter at the end.

Nothing here talks to a real site. The pages are generated and served on loopback by the mock site, the
guest is the offline mock box, and the "model" is the fake `pi` — which matters more here than anywhere
else in the suite, because the subject of a drafting run is *code*. The default answer for the drafter
role is the shipped reference adapter with the test's own host added to its `hosts`, which is exactly the
case where a drafter did its job: the module runs, it parses the pages it was written from, and the
reviewer has nothing blocking. A bad draft is scripted.

The assertions are about the parts a model cannot talk past. Not "did a draft come back" — that is the
mock's doing — but: was the draft *executed over the evidence*, was the guest asked to run it too, did a
blocking finding stop it, did the bound stop it, and did the thing that finally went active get to prove
itself on the URL a person actually pasted. Those are the decisions the pipeline owns, and they are the
ones a persuasive `report.md` cannot move.

`site_request_gap_s` is zero here because the suites share one host and the shipped pacing is one
request per hour; the polite-scrape path has its own tests where the bound is the subject.
"""

from __future__ import annotations

import json
import pathlib
from pathlib import Path

import pytest

from adapters.registry import sha256 as adapter_sha256
from app import jobs, repo, translate_contract
from app.api.submit import create_submit_app
from app.db import DB
from app.store import Store
from app.vm_client import VMClient
from app.worker import Worker
from test.integration.conftest import Listener
from test.mocks.pi import PiRun

EXAMPLES = Path(__file__).resolve().parents[2] / "adapters" / "examples"
SHAPE_A_SOURCE = (EXAMPLES / "shape_a.py").read_text(encoding="utf-8")
ROUTER_HOST = "router.test"
ROUTER_PORT = 8443
ROUTER_IP = "203.0.113.77"  # TEST-NET-3: the address a suite is allowed to name


class _Worker(Worker):
    """A worker that resolves the router locally.

    Dispatch resolves the router's name into the literal addresses the guest's firewall is made of, and
    a suite that did that with the real resolver would pass at one desk and fail in an airplane.
    """

    def router_resolver(self, host: str, port: int):
        assert host == ROUTER_HOST, f"the worker resolved something the settings did not name: {host}"
        return [(2, 2, 6, "", (ROUTER_IP, port))]


def _source_for(host: str) -> str:
    """The reference adapter, with this test's host added to the ones it claims.

    String surgery on shipped example code, and it is deliberate: the drafted module has to *claim* the
    host the mock site is served on or the acceptance check's routing rule rightly refuses it, and the
    honest way to show "the adapter matched and then scraped" is to hand the drafter's role a module
    that would pass for real rather than to weaken the check.
    """
    patched = SHAPE_A_SOURCE.replace("hosts = HOSTS", f"hosts = HOSTS + ({host!r},)", 1)
    assert f"hosts = HOSTS + ({host!r},)" in patched, "shape_a changed shape; this patch needs updating"
    return patched


def _draft(host: str) -> PiRun:
    return PiRun(
        files={
            "out/adapter.py": _source_for(host),
            "out/report.md": (
                "# report\n\nshape: the listed-pages example; every selector quoted from pages/.\n"
                "hosts: as declared.\npoliteness: safe.\nbulk: offered by the landing page.\n"
            ),
        }
    )


def _clean_review() -> PiRun:
    return PiRun(files={"findings.md": "- [cosmetic] other: no blocking findings\n"})


def _blocking_review() -> PiRun:
    return PiRun(
        files={
            "findings.md": (
                "- [blocking] chrome_in_body: samples/0002-…md opens with the breadcrumb that is in\n"
                "  pages/02-…html above the article, so the container rule is too wide\n"
            )
        }
    )


def _bad_draft() -> PiRun:
    """A draft that will not even be loaded: the plainest way a model reaches for a network."""
    return PiRun(
        files={
            "out/adapter.py": SHAPE_A_SOURCE + "\nimport socket\n",
            "out/report.md": "# report\n\nI needed one more page and fetch was not available.\n",
        }
    )


@pytest.fixture
def pipe_db(tmp_path) -> DB:
    return DB.open(tmp_path / "pipe.sqlite3")


@pytest.fixture
def pipe_store(tmp_path) -> Store:
    return Store.open(tmp_path / "store")


@pytest.fixture
def store(pipe_store: Store) -> Store:
    """Override the shared fixture so the listener, the worker and the tests share one store."""
    return pipe_store


@pytest.fixture
def submit_server(pipe_db: DB, pipe_store: Store, submit_token: str, vm):
    """The machine listener, on this suite's database, and *holding a VM client*.

    The client is the point. A drafted adapter has to be executed by the guest as well as by the app,
    and that decision is made while the answer is being accepted — so a listener built without a way to
    reach the box would silently test half the rule, and report a clean check that only one machine ran.
    """
    client = VMClient("127.0.0.1", vm.port, submit_token)
    with Listener(create_submit_app(pipe_db, pipe_store, submit_token, vm=client)) as srv:
        yield srv


@pytest.fixture
def pipe(pipe_db, pipe_store, submit_server, vm, site, monkeypatch) -> dict:
    """Settings, worker and guest, wired the way `app/main.py` wires them."""
    monkeypatch.setenv("ARMARIUM_LLM_API_KEY", "mock-llm-key")
    pipe_db.set_setting(
        "provider",
        {
            "base_url": f"http://{ROUTER_HOST}:{ROUTER_PORT}/v1",
            "model": "some-model",
            "runtime": "pi",
            "roles": {},
            "agent_timeout_s": 60,
            "site_request_gap_s": 0,
            "adapter_evidence_pages": 6,
            "adapter_evidence_budget_s": 600,
        },
    )
    worker = _Worker(
        db=pipe_db,
        store=pipe_store,
        vm=VMClient("127.0.0.1", vm.port, "vm-token"),
        submit_url=submit_server.base_url,
        adapter_dir=pipe_store.root / "adapters",
        # Derived from the shipped list, minus the scrape types this suite does not need: a fixture
        # that names its own job types is a fixture that stops noticing new ones.
        types=tuple(t for t in Worker.types if t not in ("scrape", "poll")),
    )
    url = site.url("/read/27965/2.html")
    novel_id = repo.create_novel(pipe_db, url, state="drafting", adapter_id="shape_a")
    return {
        "db": pipe_db,
        "store": pipe_store,
        "vm": vm,
        "worker": worker,
        "url": url,
        "host": site.base_url.split("//", 1)[1].split(":", 1)[0],
        "site_id": "shape_a",
        "novel_id": novel_id,
    }


def _start(pipe: dict, **payload) -> int:
    from app import adapter_loop

    adapter_loop.enqueue_draft(
        pipe["db"],
        novel_id=pipe["novel_id"],
        url=pipe["url"],
        site_id=pipe["site_id"],
        **payload,
    )
    return int(pipe["db"].conn.execute("select id from jobs order by id desc limit 1").fetchone()["id"])


def _queue(db: DB) -> list[dict]:
    """What is still waiting.

    `jobs.queue` answers "show a human the queue" and therefore includes the rows that finished — useful
    in the operations view, misleading in an assertion about the pipeline's next step.
    """
    return [j for j in jobs.queue(db, 50) if j["state"] in ("ready", "claimed")]


def _runs(db: DB) -> list[dict]:
    return [
        dict(r)
        for r in db.conn.execute(
            "select role, state, reason, tokens_in, tokens_out from agent_runs order by dispatched_at"
        ).fetchall()
    ]


def test_a_good_draft_is_checked_and_then_reviewed(pipe):
    """Draft → run the draft → review. The review is queued by the check, not by the model's say-so."""
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"])}
    job_id = _start(pipe)

    pipe["worker"].tick(max_jobs=1)

    row = dict(pipe["db"].conn.execute("select * from jobs where id = ?", (job_id,)).fetchone())
    assert row["state"] == "done", row
    queued = _queue(pipe["db"])
    assert [j["type"] for j in queued] == ["adapter_review"], "a check that passed queues a reviewer"
    # the draft is stored, and the check that decided it is stored beside it
    draft = json.loads(
        pipe["db"]
        .conn.execute("select payload_json from jobs where type = 'adapter_review' order by id desc limit 1")
        .fetchone()["payload_json"]
    )
    assert pipe["store"].text_of(draft["draft"]).find("ShapeAAdapter") > 0
    assert pipe["store"].text_of(draft["check"]), "the reviewer is sent the machine's findings"
    # nothing is installed yet: a passing check is not an activation
    assert repo.active_adapter(pipe["db"], "shape_a") is None
    assert (
        pipe["db"]
        .conn.execute("select count(*) n from agent_runs where role = 'adapter_reviewer'")
        .fetchone()["n"]
        == 0
    )


def test_the_draft_is_executed_by_the_guest_as_well_as_the_app(pipe):
    """Two machines run the same code over the same bytes, and both answers are kept.

    The app wrote this module. That is precisely why it is not allowed to be the only grader, and the
    guest's verdict is recorded separately (`guest_said`) rather than merged into a single boolean, so a
    disagreement — or a run graded only by the machine that wrote the code — stays visible in the record.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"])}
    before = len(vm.journal)
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    logged = [str(j["message"]) for j in vm.journal]
    assert len(vm.journal) > before, f"the guest was not asked to run the draft at all: {logged}"
    # Not the last line: the run's own journal entry is written by the box as it posts home, and that
    # races the check the app asks for while it accepts the answer.
    assert any("checked shape_a: ok" in line for line in logged), logged
    check_payload = json.loads(
        pipe["store"].text_of(
            json.loads(
                pipe["db"]
                .conn.execute(
                    "select payload_json from jobs where type = 'adapter_review' order by id desc limit 1"
                )
                .fetchone()["payload_json"]
            )["check"]
        )
    )
    assert check_payload["guest_said"] is True, check_payload["findings"]
    assert check_payload["app_said"] is True
    assert check_payload["ok"] and not check_payload["blocking"]


def test_the_evidence_is_gathered_once_and_reused_by_the_next_round(pipe):
    """Round two is shown the pages round one failed on, and the site is asked only once.

    Re-fetching would be a second set of requests *and* a moving target: the reviewer cannot say "the
    second attempt fixed it" about a different set of pages, and the politeness ledger belongs to the
    site, not to our patience.
    """
    vm = pipe["vm"]
    pipe["db"].set_setting("provider", {**(pipe["db"].setting("provider") or {}), "adapter_rounds": 2})
    vm.pi_script = {"adapter_drafter": _bad_draft()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)  # round 1: refused, a second draft is queued
    assert [j["type"] for j in _queue(pipe["db"])] == ["adapter_draft"]
    pipe["worker"].tick(max_jobs=1)  # round 2, same evidence
    assert vm.evidence_calls == 1, f"the site was walked {vm.evidence_calls} times for one novel"
    second = vm.translate_jobs[-1]
    assert second["files"].get("previous/adapter.py"), "round two was not shown the file it corrects"
    assert "socket" in second["files"]["findings.md"], "…or told why it was sent back"


def test_a_draft_that_keeps_failing_parks_the_novel_instead_of_spinning(pipe):
    """The bound is real: after `adapter_rounds` the novel is failed, with the findings attached."""
    vm = pipe["vm"]
    pipe["db"].set_setting("provider", {**(pipe["db"].setting("provider") or {}), "adapter_rounds": 2})
    vm.pi_script = {"adapter_drafter": _bad_draft()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)
    pipe["worker"].tick(max_jobs=1)
    assert _queue(pipe["db"]) == [], "a third round was queued past the bound"
    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed"
    assert "shape_a" in (novel["error"] or "") and "socket" in (novel["error"] or ""), novel["error"]
    assert repo.active_adapter(pipe["db"], "shape_a") is None


def test_a_reviewers_finding_sends_the_draft_back_and_a_clean_one_activates_it(pipe):
    """A reviewer can block a draft; it cannot activate one, and it cannot clear a failed check."""
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _blocking_review()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)  # draft -> checks ok -> review queued
    pipe["worker"].tick(max_jobs=1)  # review blocks -> another draft, carrying the finding
    queued = _queue(pipe["db"])
    assert [j["type"] for j in queued] == ["adapter_draft"], queued
    assert queued[0]["payload"]["round"] == 2
    assert queued[0]["payload"]["findings"][0]["kind"] == "chrome_in_body"
    assert repo.active_adapter(pipe["db"], "shape_a") is None

    # now the same pipeline with a reviewer that is satisfied
    vm.pi_script["adapter_reviewer"] = _clean_review()
    pipe["worker"].tick(max_jobs=1)  # round-2 draft (same evidence, same good source)
    pipe["worker"].tick(max_jobs=1)  # review clean -> activate + probe + queue the scrape
    active = repo.active_adapter(pipe["db"], "shape_a")
    assert active is not None, [j["type"] for j in _queue(pipe["db"])]
    assert active["source"] == "agent", "a drafted adapter is recorded as drafted, not as hand-written"
    assert active["pi_session_id"], "the drafting run's id is the only link back to what the model saw"
    assert pipe["host"] in json.loads(active["hosts_json"]), (
        "an adapter installed with an empty host list is invisible to the next URL for the same site: "
        "the operator pastes a second book and the pipeline drafts a second adapter for a host already "
        "read — `hosts_json` came back `[]` on the first live activation"
    )
    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "queued" and novel["title"], novel["error"]
    scrape = [j for j in _queue(pipe["db"]) if j["type"] == "scrape"]
    assert scrape and scrape[0]["payload"]["adapter"] == "shape_a", (
        "under the key the worker actually reads: the pipeline wrote `adapter_id` and the worker read "
        "`adapter`, so every first scrape after activation reached the box with no adapter named and the "
        "guest was left to guess by host — the one thing rule 16 says must never happen, and the reason a "
        "site worked at 21:00 and failed at 21:05"
    )
    assert novel["adapter_id"] == "shape_a", (
        "the novel row carries its adapter: a poll, a follow-up visit and a human pressing Scrape all "
        "arrive an hour later with a URL and nothing else, and the row is where they find the name"
    )


def test_a_second_adapter_for_one_site_supersedes_the_first(pipe, tmp_path):
    """One site, one active row — because `materialize()` can only write one file per site.

    Two active rows for one `site_id` is two digests for one site: the directory holds whichever source
    was written last, the guest is pushed whichever digest the sync happened to read, and `GET
    /api/adapters` shows the operator two statements that cannot both be true. A real scratch database
    had exactly that, from a manual install that ran beside the pipeline's own.
    """
    from adapters import examples
    from app import adapters_runtime, doctor
    from app.env import Config

    db, store = pipe["db"], pipe["store"]
    source = pathlib.Path(examples.shape_a.__file__).with_suffix(".py").read_text()
    site = "dup_site_test"
    first = adapters_runtime.install(
        db, store, site_id=site, source=source, version="1.0.0", hosts=("a.example",)
    )
    second = adapters_runtime.install(
        db, store, site_id=site, source=source, version="1.0.1", hosts=("a.example",)
    )
    assert first["digest"] == second["digest"], (
        "the same source is the same object, and both rows point at a fact"
    )

    rows = [r for r in adapters_runtime.active_rows(db) if str(r["site_id"]) == site]
    live = [r for r in rows if str(r["state"]) == "active"]
    assert len(live) == 1, [tuple(r) for r in rows]
    assert str(live[0]["adapter_version"]) == "1.0.1", "the newer source is the one in service"
    assert str(rows[0]["state"]) == "superseded", "and the older row says so instead of lying about the site"
    assert store.text_of(first["path"]) == source, "superseded is a pointer move, not a deletion"

    twin = db.conn.execute(
        "insert into adapters(site_id, adapter_version, hosts_json, state, source, created_at, diff_path) "
        "values(?,?,?,?,?,?,?)",
        (site, "9.9.9", "[]", "active", "manual", 1.0, second["path"]),
    )
    assert twin.rowcount == 1
    cfg = Config(db_path=db.path, store_root=str(tmp_path / "store"), adapter_dir=str(tmp_path / "adapters"))
    check = doctor.check_adapter_registry(cfg, db, store)
    assert check.state == doctor.FAIL and site in check.detail, (
        "a database with two active rows for one site has to be shouted about, because the doctor is the "
        "only place an operator learns that the guest and the table disagree"
    )


def test_activated_adapter_reaches_the_guest_by_digest(pipe):
    """The adapter is *in* the box, not merely decided: health reports the digest it loaded."""
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _clean_review()}
    _start(pipe)
    for _ in range(4):
        pipe["worker"].tick(max_jobs=1)
    source = _source_for(pipe["host"])
    digests = vm.healthz().get("adapter_digests") or {}
    # The whole digest, not a prefix: the point of reporting it is that two machines can *prove* they
    # hold the same bytes, and a truncated comparison proves nothing about the bytes after the twelfth.
    assert digests.get("shape_a") == adapter_sha256(source), digests


def test_a_job_for_a_host_no_adapter_claims_starts_the_pipeline(ui_client_with_vm, db, vm):
    """`POST /api/novels` on an unknown host is a queue row and a sentence, not an error page.

    The request must not *do* the work: step one is a paced walk over somebody's web server, and this
    handler answers a browser. It names the site id the adapter will have, because every later dispatch
    has to name its adapter and guessing which one owns a URL is the bug this system already refuses.
    """
    unknown = "http://novel-site.test/read/42/1.html"
    r = ui_client_with_vm.post("/api/novels", json={"url": unknown})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["adapter"] == {"site_id": "novel_site_test", "state": "drafting", "host": "novel-site.test"}
    novel = repo.get_novel(db, body["novel_id"])
    assert novel["state"] == "drafting" and novel["adapter_id"] == "novel_site_test"
    queued = _queue(db)
    assert [j["type"] for j in queued] == ["adapter_draft"]
    assert queued[0]["payload"]["site_id"] == "novel_site_test"
    assert vm.probes == [], "the app did not ask the guest to probe with an adapter that does not exist"


def test_the_drafter_and_reviewer_are_separate_runs_with_separate_tools(pipe):
    """The reviewer is a second agent with its own brief, not the drafter asked again.

    Asserted on the dispatches rather than on the settings, because the settings can say `pi` while the
    worker quietly runs a chat completion: what matters is that two job directories went to the box, for
    two roles, and that neither was handed a shell.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _clean_review()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)
    pipe["worker"].tick(max_jobs=1)
    roles = [(j["role"], sorted(j["tools"])) for j in vm.translate_jobs]
    assert [r[0] for r in roles] == ["adapter_drafter", "adapter_reviewer"], roles
    for role, tools in roles:
        assert "bash" not in tools, f"{role} was dispatched with a shell"
        assert "write" in tools
    # and the reviewer was shown the draft, the report, the checks and the pages — not the examples
    review = vm.translate_jobs[-1]["files"]
    assert review["adapter.py"] and review["report.md"] and review["checks.json"]
    assert any(k.startswith("pages/") for k in review), sorted(review)
    assert not any(k.startswith("examples/") for k in review), sorted(review)
    assert not any(k.startswith("previous/") for k in review), "a reviewer does not need the history"


def test_the_pipeline_runs_both_roles_in_the_box_and_obeys_the_page_bound(pipe):
    """The pipeline's two structural promises: the roles are agent runs, and the evidence pass is as
    long as the operator said and no longer.

    There is no `runtime` setting to check any more, so the first half is now a fact about the
    contract rather than about settings: a role the app can only dispatch to the guest is a role named
    in `ROLE_OUTPUTS`, and this suite starts with the drafter's job being built at all.
    """
    assert {"adapter_drafter", "adapter_reviewer"} <= set(translate_contract.ROLE_OUTPUTS), (
        "an adapter role with no contract has no way to run"
    )
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"])}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)
    gathered = vm.evidence_limits[-1]
    assert gathered == 6, f"the configured page bound was ignored: {gathered}"
    runs = _runs(pipe["db"])
    assert runs[0]["role"] == "adapter_drafter" and runs[0]["state"] == "done", runs
    assert runs[0]["tokens_in"] > 0 and runs[0]["tokens_out"] > 0, "a run that cost nothing ran nothing"


def test_a_one_page_sample_is_not_a_verdict(pipe):
    """A draft is not graded on evidence the pipeline never got, and the operator is told why.

    The thin sample is a fact about the site and the politeness tier, not about the model: a battery run
    over one page reports that page's shape and invents nothing else. Redrafting against it would spend
    a model call to learn the same nothing, and installing it because a reviewer found nothing to
    complain about would read as proof of something that was never tested. So the novel parks, with the
    count and the tier in the sentence — the two things that decide whether to retry or re-tune.
    """
    vm = pipe["vm"]
    pipe["db"].set_setting(
        "provider", {**(pipe["db"].setting("provider") or {}), "adapter_evidence_pages": 1}
    )
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _clean_review()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    assert _queue(pipe["db"]) == [], "a thin sample queued a redraft instead of stopping for a human"
    check_row = json.loads(
        pipe["db"]
        .conn.execute("select payload_json from jobs where type = 'adapter_draft' order by id desc limit 1")
        .fetchone()["payload_json"]
    )
    graded = json.loads(pipe["store"].text_of(check_row["evidence"] or ""))
    assert vm.evidence_limits == [1], vm.evidence_limits
    assert len([p for p in graded["pages"] if p.get("raw_b64")]) <= 1, graded["pages"]
    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed" and "page" in (novel["error"] or ""), novel["error"]
    assert "tier" in (novel["error"] or "") or "tier" in str(
        [dict(e) for e in pipe["db"].recent_events(6, novel_id=pipe["novel_id"])]
    ), novel["error"]
    assert repo.active_adapter(pipe["db"], "shape_a") is None, "an ungraded draft was installed anyway"
    assert vm.healthz().get("adapter_digests") == {}, "the guest was handed an adapter nobody graded"


def test_a_site_the_guest_may_not_visit_is_told_that_way(pipe, monkeypatch):
    """The egress list is the operator's door, so the refusal has to name it.

    The pipeline must not quietly decide which hosts the box may reach — a tool-using agent reading
    hostile text does not get to choose the firewall — so a refusal is correct behaviour. What would be
    wrong is a park that says "could not be reached" while the operator has no idea a door was shut, and
    a drafting loop that asks for the same refused page every round.
    """
    from app.vm_client import VMError

    def refused(*_a, **_kw):
        raise VMError(f"409: {pipe['url']} is not on the site allowlist")

    monkeypatch.setattr(pipe["worker"].vm, "fetch_pages", refused)
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed", novel["error"]
    assert pipe["host"] in (novel["error"] or ""), novel["error"]
    assert "Operations" in (novel["error"] or ""), novel["error"]
    assert _queue(pipe["db"]) == [], "a refused host was retried instead of parked"


def test_a_draft_that_writes_nothing_parks_the_novel_instead_of_leaving_it_drafting(pipe):
    """A refused drafting run ends the novel's state, not just the run's.

    Measured live: the drafter thought for 20 741 output tokens, settled with a thinking block as its
    last message and wrote no file; the guest refused it; the run was filed, the queue row closed, and
    the novel sat in `drafting` forever — a screen saying *still working* on a system that had stopped
    intending anything. A chapter that is refused keeps its previous text; a host that is refused has
    nothing else to be, so the refusal has to land on the novel.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": {}}  # settles with no files, the way the real run did
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed", novel
    assert "out/adapter.py" in (novel["error"] or ""), novel["error"]
    assert _queue(pipe["db"]) == [], "nothing was produced, and the queue still holds work"
    assert repo.active_adapter(pipe["db"], "shape_a") is None
    run = pipe["db"].conn.execute("select state, reason from agent_runs").fetchone()
    assert run["state"] == "refused" and "out/adapter.py" in run["reason"], dict(run)


def test_an_adapter_recorded_by_another_process_is_pushed_without_a_restart(
    pipe_db, pipe_store, vm, submit_token
):
    """The operator's own door is a different process, and the guest used to never hear about it.

    `python -m app.adapters_runtime install` is how an adapter arrives on a fresh server (the RUNBOOK's
    first-deploy sequence), and `install` loads into the registry of the process that ran it. The worker's
    sync walked *its* registry — a table it had never read — so the row was active, the doctor was happy,
    and the guest was pushed nothing until the service was restarted, at which point every scrape said
    "no adapter matches" (AGENTS rule 36) about an adapter the database says is installed.

    So the sync reads the table. A cold `Registry` here is the worker's, not the installer's.
    """
    from adapters.registry import Registry
    from app import adapters_runtime

    adapters_runtime.install(pipe_db, pipe_store, site_id="shape_a", source=SHAPE_A_SOURCE, version="1.0.0")
    guest = VMClient("127.0.0.1", vm.port, submit_token)
    cold = Registry()
    assert "shape_a" not in cold, "this is the process that never ran the installer"

    out = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store, registry=cold)
    assert out and out["pushed"] == ["shape_a"], out
    assert "shape_a" in cold, "the process that pushed it now holds it too, not just the box"
    assert guest.healthz()["adapter_digests"], "and the guest answers with what it loaded, not what it was told"

    again = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store, registry=cold)
    assert again["pushed"] == [], "compared by digest: a box that already holds it is not asked twice"

    adapters_runtime.quarantine(pipe_db, "shape_a", "the operator took it out of service")
    after = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store, registry=Registry())
    assert after["wanted"] == [], "an active row is what travels; a quarantined one never is"


def test_an_active_row_with_no_object_behind_it_is_named_and_not_pushed(
    pipe_db, pipe_store, vm, submit_token
):
    """A row is a pointer, and a pointer to nothing must not become a crash or a silent skip.

    The store is immutable and the table is the decision, so a row whose object is gone means somebody
    moved state by hand. The pass keeps running for the sites that do work and says which one did not.
    """
    from adapters.registry import Registry
    from app import adapters_runtime

    adapters_runtime.install(
        pipe_db, pipe_store, site_id="ghost_site_test", source=SHAPE_A_SOURCE, version="1.0.0"
    )
    guest = VMClient("127.0.0.1", vm.port, submit_token)
    row = pipe_db.conn.execute(
        "update adapters set diff_path = ? where site_id = 'ghost_site_test'", ("adapters/9/missing.py",)
    )
    assert row.rowcount == 1

    out = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store, registry=Registry())
    assert out["wanted"] == [], out
    events = [str(r["message"]) for r in pipe_db.conn.execute("select message from events").fetchall()]
    assert any("ghost_site_test" in m and "no stored source" in m for m in events), events
