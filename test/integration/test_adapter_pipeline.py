"""The adapter pipeline end to end: a URL nobody can read yet, and a working adapter at the end."""

from __future__ import annotations

import base64
import json
import pathlib
import sys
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
SHAPE_C_SOURCE = (EXAMPLES / "shape_c.py").read_text(encoding="utf-8")
ROUTER_HOST = "router.test"
ROUTER_PORT = 8443
ROUTER_IP = "203.0.113.77"


class _Worker(Worker):
    """A worker that resolves the router locally."""

    def served_for(self, prov, *, force: bool = False):
        # The guest mock, not a real router, answers the run; say the model is served so
        # the model gate does not hold jobs it is not here to test.
        return (prov.model,) if prov.model else ()

    def router_resolver(self, host: str, port: int):
        assert host == ROUTER_HOST, f"the worker resolved something the settings did not name: {host}"
        return [(2, 2, 6, "", (ROUTER_IP, port))]


def _source_for(host: str) -> str:
    """The reference adapter, with this test's host added to the ones it claims."""
    patched = SHAPE_A_SOURCE.replace("hosts = HOSTS", f"hosts = HOSTS + ({host!r},)", 1)
    assert f"hosts = HOSTS + ({host!r},)" in patched, "shape_a changed shape; this patch needs updating"
    return patched


def _draft(host: str) -> PiRun:
    return PiRun(
        files={
            "out/adapter.py": _source_for(host),
            "out/report.md": (
                "# report\n\nshape: the listed-pages example; every selector quoted from pages/.\n"
                "hosts: as declared.\nbulk: offered by the landing page.\n"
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


def _browser_draft() -> PiRun:
    """A draft that says the page only exists after JavaScript runs — and was shown bytes, not a DOM."""
    patched = SHAPE_A_SOURCE.replace("needs_browser = False", "needs_browser = True", 1)
    assert patched != SHAPE_A_SOURCE, "shape_a changed shape; this patch needs updating"
    return PiRun(
        files={
            "out/adapter.py": patched,
            "out/report.md": "# report\n\nThe bytes are a shell; the chapter is in the DOM.\n",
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
    """The machine listener, on this suite's database, and *holding a VM client*."""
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
        purpose="agent",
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
    """What is still waiting."""
    return [j for j in jobs.queue(db, 50) if j["state"] in ("ready", "claimed")]


def _runs(db: DB) -> list[dict]:
    return [
        dict(r)
        for r in db.conn.execute("select role, state, reason, tokens_in, tokens_out from agent_runs order by dispatched_at").fetchall()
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
    draft = json.loads(
        pipe["db"]
        .conn.execute("select payload_json from jobs where type = 'adapter_review' order by id desc limit 1")
        .fetchone()["payload_json"]
    )
    assert pipe["store"].text_of(draft["draft"]).find("ShapeAAdapter") > 0
    assert pipe["store"].text_of(draft["check"]), "the reviewer is sent the machine's findings"
    assert repo.active_adapter(pipe["db"], "shape_a") is None
    assert pipe["db"].conn.execute("select count(*) n from agent_runs where role = 'adapter_reviewer'").fetchone()["n"] == 0


def test_the_draft_is_executed_only_by_the_guest(pipe):
    """The guest runs the draft and the app never does, and the stored check says so.

    This is the test that matters for the whole design: the app ships the draft to the box that reads
    hostile sites and waits for the answer, instead of running model-written code beside its own keys.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"])}
    before = len(vm.journal)
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    logged = [str(j["message"]) for j in vm.journal]
    assert len(vm.journal) > before, f"the guest was not asked to run the draft at all: {logged}"
    assert any("checked shape_a: ok" in line for line in logged), logged
    check_payload = json.loads(
        pipe["store"].text_of(
            json.loads(
                pipe["db"]
                .conn.execute("select payload_json from jobs where type = 'adapter_review' order by id desc limit 1")
                .fetchone()["payload_json"]
            )["check"]
        )
    )
    assert check_payload["guest_said"] is True, check_payload["findings"]
    assert "app_said" not in check_payload, "the app has no opinion: it ran nothing"
    assert check_payload["ok"] and not check_payload["blocking"]


def test_the_evidence_is_gathered_once_and_reused_by_the_next_round(pipe):
    """Round two is shown the pages round one failed on, and the site is asked only once."""
    vm = pipe["vm"]
    pipe["db"].set_setting("provider", {**(pipe["db"].setting("provider") or {}), "adapter_rounds": 2})
    vm.pi_script = {"adapter_drafter": _bad_draft()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)
    assert [j["type"] for j in _queue(pipe["db"])] == ["adapter_draft"]
    pipe["worker"].tick(max_jobs=1)
    assert vm.evidence_calls == 1, f"the site was walked {vm.evidence_calls} times for one novel"
    second = vm.translate_jobs[-1]
    assert second["files"].get("previous/adapter.py"), "round two was not shown the file it corrects"
    assert "socket" in second["files"]["findings.md"], "…or told why it was sent back"


def test_every_walk_asks_for_the_dom_and_a_walk_that_was_asked_is_not_repeated(pipe):
    """The bytes cannot say whether an extract is the page, so every walk loads each page twice.

    A box with no browser answers that request with nothing — and walking the site a second time to
    ask the same question of the same box is a loop, not a fallback. The novel parks instead, with
    the finding that says why.
    """
    vm = pipe["vm"]
    pipe["db"].set_setting("provider", {**(pipe["db"].setting("provider") or {}), "adapter_rounds": 3})
    vm.pi_script = {"adapter_drafter": _browser_draft()}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    assert vm.evidence_calls == 1 and vm.evidence_renders == [True], "the first walk was asked for the DOM as well as the bytes"
    queued = [j for j in _queue(pipe["db"]) if j["type"] == "adapter_draft"]
    assert len(queued) == 1, queued
    assert queued[0]["payload"]["render"] is False, "the box was already asked; asking again is not an answer"
    assert queued[0]["payload"]["evidence"], "the pages it has are the pages the next round reads"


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
    pipe["worker"].tick(max_jobs=1)
    pipe["worker"].tick(max_jobs=1)
    queued = _queue(pipe["db"])
    assert [j["type"] for j in queued] == ["adapter_draft"], queued
    assert queued[0]["payload"]["round"] == 2
    assert queued[0]["payload"]["findings"][0]["kind"] == "chrome_in_body"
    assert repo.active_adapter(pipe["db"], "shape_a") is None

    vm.pi_script["adapter_reviewer"] = _clean_review()
    pipe["worker"].tick(max_jobs=1)
    pipe["worker"].tick(max_jobs=1)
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
        "guest was left to guess by host, which is how a site worked at 21:00 and failed at 21:05"
    )
    assert novel["adapter_id"] == "shape_a", (
        "the novel row carries its adapter: a poll, a follow-up visit and a human pressing Scrape all "
        "arrive an hour later with a URL and nothing else, and the row is where they find the name"
    )


def test_a_second_adapter_for_one_site_replaces_the_first(pipe, tmp_path, rehost):
    """A site has one adapter, so the version before it is gone and the doctor must be happy with one row."""
    from adapters import examples
    from app import adapters_runtime, doctor, repo
    from app.env import Config

    db, store = pipe["db"], pipe["store"]
    source = pathlib.Path(examples.shape_a.__file__).with_suffix(".py").read_text()
    source = rehost(source.replace('SITE_ID = "shape_a"', 'SITE_ID = "dup_site_test"', 1), "a.example")
    site = "dup_site_test"
    first = adapters_runtime.install(db, store, site_id=site, source=source, version="1.0.0", hosts=("a.example",))
    second = adapters_runtime.install(db, store, site_id=site, source=source + "\n# 1.0.1\n", version="1.0.1", hosts=("a.example",))
    assert first["digest"] != second["digest"], "a changed source is a different object"

    rows = [r for r in adapters_runtime.active_rows(db) if str(r["site_id"]) == site]
    assert len(rows) == 1, [tuple(r) for r in rows]
    assert str(rows[0]["adapter_version"]) == "1.0.1", "the newer source is the site's adapter"
    assert str(rows[0]["state"]) == "active"
    assert repo.active_adapter(db, site)["id"] == rows[0]["id"]
    assert store.text_of(second["path"]).endswith("# 1.0.1\n")

    cfg = Config(db_path=db.path, store_root=str(tmp_path / "store"), adapter_dir=str(tmp_path / "adapters"))
    check = doctor.check_adapter_registry(cfg, db, store)
    assert check.state == doctor.OK and site in check.detail, check.detail


def test_the_doctor_reports_an_installed_adapter_from_the_table_and_store(tmp_path, rehost):
    """The doctor reads the table and the store: whether anything can *execute* an adapter is not its
    question any more, because nothing on this side does."""
    from app import adapters_runtime, doctor
    from app.env import Config

    db = DB.open(tmp_path / "doctor.sqlite3")
    db.init()
    store = Store.open(tmp_path / "store")
    adapters_runtime.install(
        db, store, site_id="shape_a", source=rehost(SHAPE_A_SOURCE, "127.0.0.1"), version="1.0.0", hosts=("127.0.0.1",)
    )
    cfg = Config(db_path=db.path, store_root=str(tmp_path / "store"), adapter_dir=str(tmp_path / "adapters"))
    check = doctor.check_adapter_registry(cfg, db, store)
    assert check.state == doctor.OK, check.detail
    assert "shape_a@1.0.0" in check.detail, check.detail


def test_a_novel_added_after_a_ui_restart_routes_to_the_installed_adapter(db, store, ui_client, rehost):
    """The panel comes up knowing nothing and still routes a new novel to the site's adapter:
    the table is the routing, and there is no adapter source in this process to execute or get burned by."""
    from app import adapters_runtime, repo

    source = rehost(SHAPE_A_SOURCE.replace('SITE_ID = "shape_a"', 'SITE_ID = "panelsite"', 1), "panel.example")
    adapters_runtime.install(db, store, site_id="panelsite", source=source, version="1.0.0", hosts=("panel.example",))
    body = ui_client.post("/api/novels", json={"url": "https://panel.example/read/1"}).json()
    assert body["note"] == "no VM configured: recorded, not probed", body
    assert repo.get_novel(db, body["novel_id"])["adapter_id"] == "panelsite"
    # its own site id, so the module name an exec would leave behind is one nothing else in the suite uses
    assert "armarium_adapter_panelsite" not in sys.modules, "the panel executed nothing"


def test_a_draft_with_no_guest_to_ask_is_a_refusal_not_a_pass(db, store):
    """The check *is* the execution and the guest is the only place it happens: with no VM configured,
    check() comes back blocking — an unexecuted draft is never a silent ok."""
    from app import adapter_loop

    novel_id = repo.create_novel(db, "https://shape-a.example/read/1", state="drafting")
    pages = [
        {"url": "https://shape-a.example/read/1", "raw_b64": base64.b64encode(b"<html>one</html>").decode()},
        {"url": "https://shape-a.example/read/2", "raw_b64": base64.b64encode(b"<html>two</html>").decode()},
    ]
    out = adapter_loop.check(
        db,
        store,
        None,
        site_id="shape_a",
        source=SHAPE_A_SOURCE,
        evidence={"url": pages[0]["url"], "pages": pages},
        novel_id=novel_id,
    )
    assert out["ok"] is False and out["loaded"] is False and out["guest_said"] is None
    assert out["unavailable"] is True, "nothing ran it, and the pipeline has to be able to tell"
    assert out["blocking"] and "no scraper VM" in out["blocking"][0]["detail"]
    events = [str(r["message"]) for r in db.conn.execute("select message from events").fetchall()]
    assert any("never ran" in m and "no scraper VM" in m for m in events), events


def test_an_evidence_set_with_no_page_is_never_sent_to_the_guest(db, store, vm):
    """There is nothing to grade, so the app says so rather than making the guest refuse an empty request
    and blaming it for the app's own empty evidence.
    """
    from app import adapter_loop
    from app.vm_client import VMClient

    novel_id = repo.create_novel(db, "https://shape-a.example/read/1", state="drafting")
    before = len(vm.journal)
    out = adapter_loop.check(
        db,
        store,
        VMClient("127.0.0.1", vm.port, "vm-token"),
        site_id="shape_a",
        source=SHAPE_A_SOURCE,
        evidence={"url": "https://shape-a.example/read/1", "pages": [{"url": "https://shape-a.example/read/1"}]},
        novel_id=novel_id,
    )
    assert len(vm.journal) == before, "an empty request was still sent"
    assert out["evidence_pages"] == 0 and out["graded"] is False
    assert out["unavailable"] is False, "the guest was never asked, so this is not an outage"
    assert out["blocking"] and "no page to send" in out["blocking"][0]["detail"], out["blocking"]


def test_a_draft_the_guest_never_ran_is_parked_and_not_sent_back_to_the_model(pipe):
    """Nobody graded it, so nothing is known about the draft: a redraft would spend a model round
    answering a guest that did not answer.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"])}
    vm.faults["fail_check"] = True
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    row = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert row["state"] == "failed", row
    assert "nothing graded this draft" in str(row["error"]), row["error"]
    assert [j["type"] for j in _queue(pipe["db"])] == [], _queue(pipe["db"])
    assert pipe["db"].conn.execute("select count(*) n from agent_runs where role = 'adapter_reviewer'").fetchone()["n"] == 0


def test_activated_adapter_reaches_the_guest_by_digest(pipe):
    """The adapter is *in* the box, not merely decided: health reports the digest it loaded."""
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _clean_review()}
    _start(pipe)
    for _ in range(4):
        pipe["worker"].tick(max_jobs=1)
    source = _source_for(pipe["host"])
    digests = vm.healthz().get("adapter_digests") or {}
    assert digests.get("shape_a") == adapter_sha256(source), digests


def test_the_row_claims_the_hosts_the_draft_declares(pipe):
    """The guest's verdict carries the hosts the adapter reads, and those are what the row routes on —
    not the host of the URL a person happened to paste.
    """
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": _draft(pipe["host"]), "adapter_reviewer": _clean_review()}
    _start(pipe)
    for _ in range(4):
        pipe["worker"].tick(max_jobs=1)
    row = repo.active_adapter(pipe["db"], "shape_a")
    assert row is not None, "nothing was activated"
    hosts = json.loads(str(row["hosts_json"] or "[]"))
    assert pipe["host"] in hosts, hosts
    assert "shape-a.example" in hosts, f"the row took the pasted host, not what the draft reads: {hosts}"


def test_a_job_for_a_host_no_adapter_claims_starts_the_pipeline(ui_client_with_vm, db, vm):
    """`POST /api/novels` on an unknown host is a queue row and a sentence, not an error page."""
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
    """The reviewer is a second agent with its own brief, not the drafter asked again."""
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
    review = vm.translate_jobs[-1]["files"]
    assert review["adapter.py"] and review["report.md"] and review["checks.json"]
    assert any(k.startswith("pages/") for k in review), sorted(review)
    assert not any(k.startswith("examples/") for k in review), sorted(review)
    assert not any(k.startswith("previous/") for k in review), "a reviewer does not need the history"


def test_the_pipeline_runs_both_roles_in_the_box_and_obeys_the_page_bound(pipe):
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
    """A draft is not graded on evidence the pipeline never got, and the operator is told why."""
    vm = pipe["vm"]
    pipe["db"].set_setting("provider", {**(pipe["db"].setting("provider") or {}), "adapter_evidence_pages": 1})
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
    assert "too thin" in (novel["error"] or "") or "too thin" in str(
        [dict(e) for e in pipe["db"].recent_events(6, novel_id=pipe["novel_id"])]
    ), novel["error"]
    assert repo.active_adapter(pipe["db"], "shape_a") is None, "an ungraded draft was installed anyway"
    assert vm.healthz().get("adapter_digests") == {}, "the guest was handed an adapter nobody graded"


def test_a_site_that_blocks_the_evidence_pass_is_parked_not_retried(pipe, monkeypatch):
    """The site said no, so the draft fails with the host named — the refusal is the site's, and the
    queue is not spun."""
    from app.vm_client import VMError

    def blocked(*_a, **_kw):
        # what VMClient raises when the guest answers a /dispatch/evidence with a 409
        body = '{"error": "403 ' + pipe["url"] + ' the site refused us"}'
        raise VMError(f"the site ended the visit: {body}", status=409)

    monkeypatch.setattr(pipe["worker"].vm, "fetch_pages", blocked)
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed", novel["error"]
    assert pipe["host"] in (novel["error"] or ""), novel["error"]
    assert "guest refused" not in (novel["error"] or ""), novel["error"]
    assert _queue(pipe["db"]) == [], "a blocked site was retried instead of parked"


def test_a_draft_that_writes_nothing_parks_the_novel_instead_of_leaving_it_drafting(pipe):
    """A refused drafting run ends the novel's state, not just the run's."""
    vm = pipe["vm"]
    vm.pi_script = {"adapter_drafter": {}}
    _start(pipe)
    pipe["worker"].tick(max_jobs=1)

    novel = repo.get_novel(pipe["db"], pipe["novel_id"])
    assert novel["state"] == "failed", novel
    assert "out/adapter.py" in (novel["error"] or ""), novel["error"]
    assert _queue(pipe["db"]) == [], "nothing was produced, and the queue still holds work"
    assert repo.active_adapter(pipe["db"], "shape_a") is None
    run = pipe["db"].conn.execute("select state, reason from agent_runs").fetchone()
    assert run["state"] == "refused" and "out/adapter.py" in run["reason"], dict(run)


def test_an_adapter_recorded_by_another_process_is_pushed_without_a_restart(pipe_db, pipe_store, vm, submit_token):
    """A row written elsewhere travels: the pushing process holds nothing and needs to hold nothing."""
    from app import adapters_runtime

    adapters_runtime.install(pipe_db, pipe_store, site_id="shape_a", source=SHAPE_A_SOURCE, version="1.0.0")
    guest = VMClient("127.0.0.1", vm.port, submit_token)

    out = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store)
    assert out and out["pushed"] == ["shape_a"], out
    assert guest.healthz()["adapter_digests"], "and the guest answers with what it loaded, not what it was told"

    again = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store)
    assert again["pushed"] == [], "compared by digest: a box that already holds it is not asked twice"

    adapters_runtime.quarantine(pipe_db, "shape_a", "the operator took it out of service")
    after = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store)
    assert after["wanted"] == [], "an active row is what travels; a quarantined one never is"


def test_an_active_row_with_no_object_behind_it_is_named_and_not_pushed(pipe_db, pipe_store, vm, submit_token):
    """A row is a pointer, and a pointer to nothing must not become a crash or a silent skip."""
    from app import adapters_runtime

    source = SHAPE_A_SOURCE.replace('SITE_ID = "shape_a"', 'SITE_ID = "ghost_site_test"', 1)
    adapters_runtime.install(pipe_db, pipe_store, site_id="ghost_site_test", source=source, version="1.0.0")
    guest = VMClient("127.0.0.1", vm.port, submit_token)
    row = pipe_db.conn.execute("update adapters set diff_path = ? where site_id = 'ghost_site_test'", ("adapters/9/missing.py",))
    assert row.rowcount == 1

    out = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store)
    assert out["wanted"] == [], out
    events = [str(r["message"]) for r in pipe_db.conn.execute("select message from events").fetchall()]
    assert any("ghost_site_test" in m and "no stored source" in m for m in events), events


def test_one_adapter_the_guest_refuses_does_not_stop_the_rest_of_the_sync(pipe_db, pipe_store, vm, submit_token):
    """The guest is the filter: a draft it refuses is one site's finding, not the whole shelf's."""
    from app import adapters_runtime

    fresh = SHAPE_A_SOURCE.replace('SITE_ID = "shape_a"', 'SITE_ID = "freshsite"', 1)
    adapters_runtime.install(pipe_db, pipe_store, site_id="freshsite", source=fresh, version="1.0.0")
    # install() cannot read this draft's site_id statically, so the row is recorded; the guest refuses
    # it when it tries to load it, because SITE_ID.compute() raises there.
    lying = SHAPE_A_SOURCE.replace("    site_id = SITE_ID", "    site_id = SITE_ID.compute()", 1)
    assert lying != SHAPE_A_SOURCE, "shape_a changed shape; this test needs updating"
    adapters_runtime.install(pipe_db, pipe_store, site_id="liarpush", source=lying, version="1.0.0")

    guest = VMClient("127.0.0.1", vm.port, submit_token)
    out = adapters_runtime.sync_to_vm(guest, pipe_db, pipe_store)
    assert out and out["pushed"] == ["freshsite"], out
    events = [str(r["message"]) for r in pipe_db.conn.execute("select message from events").fetchall()]
    assert any("liarpush" in m and "refused by the guest" in m for m in events), events


# --- a site that splits one chapter over several pages -----------------------------------------


@pytest.fixture
def split_site():
    from test.mocks.site_server import SplitSite

    with SplitSite() as s:
        yield s


@pytest.fixture
def split_pipe(tmp_path, split_site):
    """A database, a store and a box, pointed at the shape-C site."""
    from test.mocks.vm_stub import MockVM

    db = DB.open(tmp_path / "split.sqlite3")
    store = Store.open(tmp_path / "split-store")
    with MockVM(site=split_site, token="vm-token", state_dir=tmp_path / "split-vm") as machine:
        db.set_setting(
            "provider",
            {
                "base_url": f"http://{ROUTER_HOST}:{ROUTER_PORT}/v1",
                "model": "some-model",
                "adapter_evidence_pages": 4,
                "adapter_evidence_budget_s": 600,
            },
        )
        seed = split_site.url(f"/{split_site.site.book_id}/dir")
        yield {
            "db": db,
            "store": store,
            "vm": machine,
            "client": VMClient("127.0.0.1", machine.port, "vm-token"),
            "seed": seed,
            "host": split_site.base_url.split("//", 1)[1].split(":", 1)[0],
            "novel_id": repo.create_novel(db, seed, state="drafting", adapter_id="shape_c"),
        }


def test_the_missing_pieces_of_a_split_chapter_are_fetched_before_the_verdict(split_pipe, rehost):
    """The directory links a chapter's first piece and nothing else, so a draft that stitches asks for
    pages the walk never found. Going and getting them is what turns "could not be graded" into a verdict.
    """
    from app import adapter_loop

    pipe = split_pipe
    evidence, path = adapter_loop.gather(pipe["db"], pipe["store"], pipe["client"], url=pipe["seed"], novel_id=pipe["novel_id"])
    assert pipe["vm"].evidence_calls == 1
    assert not [p["url"] for p in evidence["pages"] if p["url"].rsplit("/", 1)[-1].count("_") == 2], "a walk found a piece"

    checks, graded_path, _evidence = adapter_loop.grade(
        pipe["db"],
        pipe["store"],
        pipe["client"],
        site_id="shape_c",
        source=rehost(SHAPE_C_SOURCE, pipe["host"]),
        url=pipe["seed"],
        novel_id=pipe["novel_id"],
        evidence=evidence,
        evidence_path=path,
    )
    blocking = [f for f in checks["findings"] if f["blocking"]]
    assert checks["ok"], blocking
    assert checks["needed"] == [], checks["findings"]
    assert len(checks["samples"]) == 3, checks["findings"]  # the three chapters the walk brought back
    assert pipe["vm"].evidence_calls == 2, "the pages were not fetched, or the walk ran again"
    assert pipe["vm"].evidence_extra[-1], "the second ask walked the site instead of naming pages"
    assert graded_path != path, "the topped-up evidence was not stored"
    held = json.loads(pipe["store"].text_of(graded_path))
    assert [p["url"] for p in held["pages"] if p.get("asked_for")], "the pages a draft asked for are not marked"
    said = " ".join(str(e["message"]) for e in pipe["db"].recent_events(30, pipe["novel_id"]))
    assert "page(s) a draft needed" in said and "graded again" in said, "the operator is not told what happened"


def test_a_draft_that_stores_a_piece_instead_of_a_chapter_is_sent_back(split_pipe, rehost):
    """The pipeline's one opinion about a half chapter: it does not activate, and it says why."""
    from app import adapter_loop

    pipe = split_pipe
    evidence, path = adapter_loop.gather(pipe["db"], pipe["store"], pipe["client"], url=pipe["seed"], novel_id=pipe["novel_id"])
    source = rehost(SHAPE_C_SOURCE, pipe["host"])
    patched = source.replace("total = max(total, piece[1])", "total = 1", 1)
    assert patched != source, "shape_c changed shape; this patch needs updating"
    checks, _path, _evidence = adapter_loop.grade(
        pipe["db"],
        pipe["store"],
        pipe["client"],
        site_id="shape_c",
        source=patched,
        url=pipe["seed"],
        novel_id=pipe["novel_id"],
        evidence=evidence,
        evidence_path=path,
    )
    assert not checks["ok"]
    assert any(f["kind"] == "split" and "part 1 of 2" in f["detail"] for f in checks["blocking"]), checks["findings"]
