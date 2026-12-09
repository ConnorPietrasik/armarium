"""The runner inside the guest — `Guest.run_agent` — driven with a fake `pi`.

`test/integration/test_guest_agent.py` proves the guest's scrape half against the mock site, and
`test/integration/test_agent_translate.py` proves the app's half against `test/mocks/vm_stub.py`.
This file proves the third piece, the one that only exists in the image: the code that turns a
dispatched job into a `pi` process and posts the answer home.

It runs the real runner. `pi` is `test/mocks/fake_pi.py`, an executable that records how it was
started and behaves as scripted, and the submit listener is a real uvicorn app on loopback. What
that can catch and a contract test cannot: a brief handed over as a message instead of a system
prompt, tools left unset so pi defaults to its own list (which has a shell in it), an event stream
placed where the agent can `read` it, the API key expanded into a `models.json` the agent can read,
or a job file that writes outside the run directory.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import threading
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import translate_contract
from app.guest import agent as guest_agent
from app.guest.agent import Guest
from test.integration.conftest import Listener

KEY = "sk-test-key-not-a-real-one"


class FakePiEnv(Mapping):
    """The two names the fake `pi` reads, seen live out of `os.environ`.

    The runner's spawn env is an allowlist (`PI_ENV_NAMES`), so a test can no longer reach into a run by
    setting a variable in its own process — which is exactly what the allowlist is for. This is the seam:
    it forwards `FAKE_PI_*` and nothing else, so the assertions below still see the recording while the
    machine token stays where the agent cannot read it.
    """

    def __iter__(self):
        return iter([k for k in os.environ if k.startswith("FAKE_PI_")])

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __getitem__(self, key: str) -> str:
        return os.environ[key]


@pytest.fixture
def pi(tmp_path) -> Path:
    """The fake `pi`, installed as an executable at a path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    target = bin_dir / "pi"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "mocks" / "fake_pi.py", target)
    target.chmod(target.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP)
    return target


@pytest.fixture
def config(tmp_path) -> Path:
    """A miniature `/opt/armarium/agent-config`: the brief, and the template with its placeholders."""
    root = tmp_path / "agent-config"
    (root / "roles").mkdir(parents=True)
    (root / "roles" / "translator.md").write_text(
        "You translate Chinese web novels into English. You do not explain that you cannot.",
        encoding="utf-8",
    )
    shutil.copyfile(
        Path(__file__).resolve().parents[2] / "agent-config" / "models.json.in", root / "models.json.in"
    )
    (root / "roles.json").write_text(
        json.dumps({"never_allow": ["bash"], "roles": {"translator": {"tools": ["read", "write"]}}}),
        encoding="utf-8",
    )
    return root


@pytest.fixture
def recorded(tmp_path) -> dict:
    """Where the fake `pi` writes its account of the invocation, and how the test reads it back.

    It rides the environment because the fake stands in for a *binary*, and `FakePiEnv` is what carries
    it across the runner's env allowlist.
    """
    path = tmp_path / "pi-invocation.json"
    os.environ["FAKE_PI_RECORD"] = str(path)
    out: dict = {"path": path}
    out["read"] = lambda: (
        json.loads(path.read_text(encoding="utf-8"))
        if path.exists()
        else pytest.fail("pi never ran: nothing was recorded")
    )
    yield out
    os.environ.pop("FAKE_PI_RECORD", None)


@pytest.fixture
def guest(tmp_path, pi, config, recorded) -> Guest:
    g = Guest(
        token="machine-token",
        proxy=None,
        state_dir=tmp_path / "guest-state",
        pi_bin=str(pi),
        config_root=config,
        api_key=KEY,
        pi_env_extra=FakePiEnv(),
    )
    server = guest_agent._Server(("127.0.0.1", 0), g)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    g.port = server.server_address[1]
    # The router exception is the precondition for spending anything on a model: no exception, no run.
    g.apply_router("router.example.test", ["203.0.113.9"], 443, note="test")
    yield g
    server.shutdown()
    server.server_close()


@pytest.fixture
def posted() -> list[dict]:
    """One received result per POST, with the envelope the runner sent."""
    return []


@pytest.fixture
def submit_to(posted) -> str:
    app = FastAPI()

    @app.post("/machine/translate")
    async def _submit(request: Request) -> dict:
        posted.append(await request.json())
        return {"ok": True, "accepted": True}

    with Listener(app) as listener:
        yield f"http://127.0.0.1:{listener.port}/machine/translate"


def _payload(**edits) -> dict:
    base = {
        "job_id": "aaaaaaaaaaaaaaaaaaaaaaaabbbbbbbbbbbbbbbbbbbbbbbb",
        "role": "translator",
        "novel_id": 1,
        "chapter_id": 2,
        "revision_id": 3,
        "library_digest": "lib-digest",
        "files": {
            "chapter.md": "# \u7b2c\u4e00\u7ae0\n\n\u660e\u91ce\u7ad9\u5728\u9752\u4e91\u5b97\u7684\u5c71\u95e8\u524d\u3002",
            "index.md": "- \u9752\u4e91\u5b97 \u2192 Qingyun Sect \u00b7 organisation\n",
            "brief.md": "Translate chapter.md into English. Write draft.md and nothing else.",
        },
        "tools": ["read", "grep", "find", "ls", "write"],
        "expects": ["draft.md"],
        "system_prompt": "/opt/armarium/agent-config/roles/translator.md",
        # The shape `app/llm.py` sends: a global model plus per-role overrides, which is the whole
        # reason the translator and the reviewer can be different models.
        "provider": {
            "base_url": "https://router.example.test/v1",
            "model": "workhorse",
            "roles": {"translator": {"model": "thorough"}},
        },
        "submit_to": "",
        "timeout_s": 60,
    }
    base.update(edits)
    return base


def _behaviour(**edits) -> None:
    os.environ["FAKE_PI_BEHAVIOUR"] = json.dumps(
        {"files": {"draft.md": "Chapter One\n\nMing Ye stood before the gate of Qingyun Sect.\n"}, **edits}
    )


@pytest.fixture(autouse=True)
def _no_stale_behaviour():
    os.environ.pop("FAKE_PI_BEHAVIOUR", None)
    yield
    os.environ.pop("FAKE_PI_BEHAVIOUR", None)


# --- the invocation ---------------------------------------------------------


def test_pi_is_started_with_the_roles_own_tools_brief_and_model(guest, submit_to, recorded):
    _behaviour()
    out = guest.run_agent(_payload(submit_to=submit_to))
    assert out["submitted"] is True and out["state"] == "done", out
    seen = recorded["read"]()
    argv = seen["argv"]
    assert seen["brief"].startswith("You translate Chinese web novels"), (
        "the brief has to arrive as --system-prompt: pi's own default prompt is 'you are a coding "
        "assistant', and a translator started with that explains why it cannot translate a novel"
    )
    assert argv[argv.index("--tools") + 1] == "read,grep,find,ls,write"
    assert argv[argv.index("--model") + 1] == "armarium/thorough", (
        "the role's own model wins: the fast one drafts and the thorough one judges, and a runner "
        "that read only the global model would quietly send every role to the same machine"
    )
    assert "--no-session" in argv and "--mode" in argv and "--no-context-files" in argv
    assert "bash" not in argv[argv.index("--tools") + 1]


def test_the_task_card_is_the_message_and_pi_runs_inside_the_job(guest, submit_to, recorded):
    _behaviour()
    guest.run_agent(_payload(submit_to=submit_to))
    seen = recorded["read"]()
    assert seen["argv"][-1] == "Translate chapter.md into English. Write draft.md and nothing else."
    tree = seen["tree"]
    assert "chapter.md" in tree and "brief.md" in tree and "index.md" in tree
    assert seen["home"] == seen["cwd"], "HOME inside the disposable directory: pi writes its state there"


def test_the_agent_cannot_read_its_own_event_stream(guest, submit_to, recorded):
    _behaviour()
    guest.run_agent(_payload(submit_to=submit_to))
    seen = recorded["read"]()
    visible = [p for p in seen["tree"] if "events" in p or p.endswith(".jsonl")]
    assert visible == [], f"the run directory holds the agent's own log: {visible}"


def test_models_json_carries_the_router_and_never_the_key(guest, submit_to, recorded):
    _behaviour()
    guest.run_agent(_payload(submit_to=submit_to))
    models = recorded["read"]()["models"]
    assert "https://router.example.test/v1" in models and "thorough" in models, (
        "the base URL and the model come from the job: they are settings an operator changes in the "
        "UI, and an image that baked them in would be an image that cannot be reconfigured"
    )
    assert "$ARMARIUM_LLM_API_KEY" in models, (
        "the placeholder stays: pi expands it. A rendered file with the key in it sits in the agent's "
        "own --agent-dir, one `read` away from a model fed a chapter written by somebody else"
    )
    argv = recorded["read"]()["argv"]
    assert argv[argv.index("--api-key") + 1] == KEY, (
        "`--api-key` is the one documented source that measurably works against this router; the "
        "command line is no more readable there than in the environment — root and this uid already "
        "hold the key, and pi's `$NAME` interpolation in models.json gave 'no API key' and then sent "
        "the literal placeholder as the password"
    )
    assert KEY not in models


def test_the_usage_in_the_event_stream_is_the_run_cost(guest, submit_to, posted):
    """Every model call in the run, counted once, in the shape pi 1.8.0 really writes.

    The first live run reported `0 in / 0 out` for 165 seconds of a thinking model, because the
    runner read `messageUsage` off `turn_end` — a key pi has never emitted and the mock had
    invented. So this feeds the runner a stream copied from pi's docs/json.md: usage on the
    completed assistant message, two turns because a tool-using run is several paid calls, and a
    `turn_end` that repeats the message rather than adding to it.
    """
    first = {
        "input": 40_000,
        "output": 1_234,
        "cacheRead": 800,
        "cacheWrite": 0,
        "reasoning": 77,
        "totalTokens": 42_111,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }
    second = {**first, "input": 41_000, "output": 2_000, "reasoning": 500}
    turn = lambda n, use: [  # noqa: E731 - a local helper, not an exported factory
        {"type": "turn_start"},
        {
            "type": "message_end",
            "message": {"role": "assistant", "content": [], "stopReason": "toolUse", "usage": use},
        },
        {"type": "tool_execution_end", "toolCallId": f"c{n}", "toolName": "read", "isError": False},
        {"type": "turn_end", "message": {"role": "assistant", "usage": use}, "toolResults": []},
    ]
    _behaviour(
        events=[
            {"type": "session", "version": 3, "id": "s", "timestamp": 1, "cwd": "/tmp"},
            {"type": "agent_start"},
            *turn(1, first),
            *turn(2, second),
            {"type": "agent_end", "messages": [], "willRetry": False},
        ]
    )
    out = guest.run_agent(_payload(submit_to=submit_to))
    assert out["files"] == ["draft.md"]
    assert posted[0]["files"]["draft.md"].startswith("Chapter One")
    use = guest.agent_runs[-1]["usage"]
    assert use["tokens_in"] == 40_000 + 800 + 41_000 + 800, use
    assert use["tokens_out"] == 1_234 + 2_000, use
    assert use["reasoning_tokens"] == 77 + 500, use
    assert use["cache_tokens"] == 1_600, use
    # The app recomputes the same numbers from the events that travel in the result envelope; one
    # arithmetic, two readers, so the chapter log and the box's journal cannot disagree about a cost.
    assert use == translate_contract.usage(posted[0]["events"]), posted[0]["events"]


def test_a_stream_cut_short_reports_the_last_usage_it_saw(guest):
    """Killed mid-call is not free, and `0` is a lie about a paid run."""
    _behaviour(
        rc=1,
        stderr="killed",
        events=[
            {"type": "agent_start"},
            {"type": "message_update", "usage": {"input": 9_000, "output": 12, "reasoning": 4}},
        ],
        files={},
    )
    assert list(guest.state_dir.rglob("*.jsonl")) == [], "nothing has run yet"
    out = guest.run_agent(_payload(submit_to="http://127.0.0.1:1/machine/translate"))
    assert out["state"] == "failed", out
    kept = list(guest.state_dir.rglob("*.jsonl"))
    assert kept, "a failed run keeps its event stream: it is the only account of what happened"
    events = [json.loads(line) for line in kept[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert translate_contract.usage(events)["tokens_in"] == 9_000


def test_only_the_files_the_role_writes_come_back(guest, submit_to, posted):
    _behaviour(files={"draft.md": "Chapter One\n\nQingyun Sect\n", "notes.txt": "the agent's own scribble"})
    guest.run_agent(_payload(submit_to=submit_to))
    assert list(posted[0]["files"]) == ["draft.md"], "the readback names files; a stray one stays in the box"


# --- refusal before spend ---------------------------------------------------


@pytest.mark.parametrize(
    ("edits", "status", "why"),
    [
        ({"tools": ["read", "bash"]}, 422, "bash"),
        ({"role": "ghostwriter"}, 422, "no 'ghostwriter' role"),
        ({"files": {"index.md": "no chapter at all"}}, 422, "no chapter.md"),
        ({"provider": {"base_url": "", "model": ""}}, 422, "pointed at nothing"),
        ({"submit_to": ""}, 422, "nowhere to go"),
    ],
)
def test_an_impossible_job_is_refused_before_pi_starts(guest, recorded, edits, status, why):
    payload = _payload(**edits)
    payload.setdefault("submit_to", "http://127.0.0.1:1/machine/translate")
    with pytest.raises(guest_agent.GuestError) as got:
        guest.run_agent(payload)
    assert got.value.status == status, got.value.reason
    assert why in got.value.reason
    assert not recorded["path"].exists(), "a refusal that forked first has already spent the money"


def test_no_router_exception_means_no_run(guest):
    fresh = Guest(token="t", state_dir=guest.state_dir.parent / "no-router", pi_bin=guest.pi_bin, api_key=KEY)
    with pytest.raises(guest_agent.GuestError) as got:
        fresh.run_agent(_payload(submit_to="http://127.0.0.1:1/machine/translate"))
    assert got.value.status == 409 and "cannot reach the model" in got.value.reason


def test_no_pi_or_no_key_is_a_503_not_a_silence(tmp_path, config, pi):
    missing = Guest(
        token="t",
        state_dir=tmp_path / "no-pi",
        pi_bin=str(tmp_path / "nowhere" / "pi"),
        config_root=config,
        api_key=KEY,
    )
    missing.apply_router("router.example.test", ["203.0.113.9"])
    with pytest.raises(guest_agent.GuestError) as got:
        missing.run_agent(_payload(submit_to="http://127.0.0.1:1/machine/translate"))
    assert got.value.status == 503 and "not installed" in got.value.reason

    broke = Guest(token="t", state_dir=tmp_path / "no-key", pi_bin=str(pi), config_root=config)
    broke.apply_router("router.example.test", ["203.0.113.9"])
    with pytest.raises(guest_agent.GuestError) as got:
        broke.run_agent(_payload(submit_to="http://127.0.0.1:1/machine/translate"))
    assert got.value.status == 503 and "no key" in got.value.reason


def test_a_job_file_that_escalates_out_of_the_run_directory_is_refused(guest, recorded):
    files = dict(_payload()["files"])
    files["../escape.md"] = "written next to the job, not in it"
    with pytest.raises(guest_agent.GuestError) as got:
        guest.run_agent(_payload(files=files, submit_to="http://127.0.0.1:1/machine/translate"))
    assert (
        got.value.status == 422
        and "outside the run directory" in got.value.reason
        or "not a relative" in (got.value.reason)
    )
    assert not recorded["path"].exists()


# --- when the run goes wrong ------------------------------------------------


def test_a_run_that_dies_keeps_its_evidence(guest, submit_to, posted):
    _behaviour(files={}, rc=3, stderr="connect timeout after 10000ms")
    out = guest.run_agent(_payload(submit_to=submit_to))
    assert out["state"] == "failed" and out["submitted"] is False
    assert "pi exited 3" in out["reason"] and "connect timeout" in out["reason"], out["reason"]
    run = guest.agent_runs[-1]
    assert Path(run["kept"]).is_dir() and Path(run["events"]).is_file(), (
        "a failure that deletes its work directory answers 'why' with a return code"
    )
    assert posted == [], "a run that produced nothing invented no result for the app"


def test_a_run_that_cannot_submit_says_it_was_not_submitted(guest, tmp_path):
    _behaviour()
    out = guest.run_agent(_payload(submit_to="http://127.0.0.1:1/machine/translate"))
    assert out["submitted"] is False and out["state"] == "unsubmitted", out
    assert "submit failed" in out["reason"] and out["files"] == ["draft.md"], (
        "the draft existed and the app never heard about it: that is a lost chapter, not a done job"
    )


def test_a_refused_draft_is_reported_as_refused(guest, posted):
    app = FastAPI()

    @app.post("/machine/translate")
    async def _no(request: Request) -> JSONResponse:
        posted.append(await request.json())
        # 200 with `ok: false` on purpose: the real submit listener answers a refused draft with 422,
        # and a box that trusted the status code alone would call that chapter done.
        return JSONResponse({"ok": False, "error": "draft has Chinese left in it"}, status_code=200)

    _behaviour()
    with Listener(app) as listener:
        out = guest.run_agent(_payload(submit_to=f"http://127.0.0.1:{listener.port}/machine/translate"))
    assert out["state"] == "refused" and out["submitted"] is False
    assert "Chinese" in out["reason"], out


def test_the_verdict_the_box_reports_is_the_apps_words_not_its_own(guest, posted):
    """The box has no idea whether a draft was any good; the app decided that.

    Two listeners, one that accepts and one that refuses with a real 422, both spelling the verdict
    out in their body. The runner must hand those sentences on verbatim: the operator reads this
    line in the guest's journal next to a chapter that either has a translation or does not, and
    "draft accepted" beside a chapter with none is how a refused chapter gets ignored for a week.
    """
    accepted = FastAPI()

    @accepted.post("/machine/translate")
    async def _yes(request: Request) -> dict:
        posted.append(await request.json())
        return {"ok": True, "translation_id": 7, "reason": "draft accepted for chapter 1"}

    refused = FastAPI()

    @refused.post("/machine/translate")
    async def _real_422(request: Request) -> JSONResponse:
        posted.append(await request.json())
        # The status code the real listener uses for a refusal, so the 200-with-ok-false above is not
        # the only shape this file has ever seen.
        return JSONResponse({"ok": False, "error": "paragraph 4 vanished"}, status_code=422)

    _behaviour()
    with Listener(accepted) as ok_listener, Listener(refused) as bad_listener:
        good = guest.run_agent(_payload(submit_to=f"http://127.0.0.1:{ok_listener.port}/machine/translate"))
        bad = guest.run_agent(_payload(submit_to=f"http://127.0.0.1:{bad_listener.port}/machine/translate"))
    assert (good["state"], good["submitted"]) == ("done", True), good
    assert good["reason"] == "draft accepted for chapter 1", good
    assert (bad["state"], bad["submitted"]) == ("refused", False), bad
    assert bad["reason"] == "paragraph 4 vanished", bad
    assert bad["status"] == 422, bad


def test_a_library_patch_is_read_back_as_a_tree(guest, submit_to, posted):
    """The librarian's output is a directory, not a file.

    `write: ["out/library/"]` is what `agent-config/roles.json` says today and what the contract
    gate compares, so a runner that only ever looked for flat filenames would answer that role with
    an empty result and the app would refuse a run that had actually finished.
    """
    _behaviour(
        files={
            "out/library/cast/qingyun-zong.md": "---\nterm: \u9752\u4e91\u5b97\ntarget: Qingyun Sect\n---\n"
        }
    )
    out = guest.run_agent(_payload(role="translator", expects=["out/library/"], submit_to=submit_to))
    assert out["state"] == "done", out
    assert list(posted[0]["files"]) == ["out/library/cast/qingyun-zong.md"], posted[0]["files"]


# --- what the box says about itself ----------------------------------------


def test_healthz_answers_whether_agents_could_run_now(guest):
    out = httpx.get(
        f"http://127.0.0.1:{guest.port}/guest/healthz",
        headers={"Authorization": "Bearer machine-token"},
        timeout=10,
    ).json()
    agents = out["agents"]
    assert agents["pi"].endswith("/pi") and agents["key"] is True
    assert agents["briefs"] == ["translator"] and agents["concurrency"] == 1
    assert agents["runs"] == 0 and agents["last"] is None
    assert agents["router"]["pushed"] is True and agents["router"]["addrs"] == ["203.0.113.9"]
    # The doctor's question, answered with something it can compare: `"pushed": true` is true of a
    # box whose exception points at the provider the operator replaced an hour ago, and every agent
    # run since has failed to connect.


def test_healthz_names_the_router_the_agents_can_reach(guest, tmp_path):
    """The digest of the exception in use, not just the fact that one exists.

    `vm_agent_router` asks whether *this box* can reach the router the app is configured with. If
    the box could only say "a hole is open", the doctor would pass an hour after the operator moved
    to another provider — and the failures it is supposed to explain would all be connect timeouts.
    """
    second = Guest(token="t", state_dir=tmp_path / "second", pi_bin=guest.pi_bin, api_key=KEY)
    second.apply_router("other.example.test", ["203.0.113.10", "203.0.113.11"], 8443)
    from app import scrape_contract

    agents = second.healthz()["agents"]
    assert agents["router"]["addrs"] == ["203.0.113.10", "203.0.113.11"] and agents["router"]["port"] == 8443
    assert agents["router_sha256"] == scrape_contract.router_sha256(
        "other.example.test", ["203.0.113.11", "203.0.113.10"], 8443
    ), "the digest is the contract's, so app, mock, guest and doctor agree on which exception is in use"


def test_the_translate_route_answers_202_with_the_apps_verdict(guest, submit_to):
    _behaviour()
    r = httpx.post(
        f"http://127.0.0.1:{guest.port}{translate_contract.DISPATCH_PATH}",
        json=_payload(submit_to=submit_to),
        headers={"Authorization": "Bearer machine-token"},
        timeout=60,
    )
    assert r.status_code == 202 and r.json()["submitted"] is True and r.json()["response"]["accepted"] is True


def test_the_translate_route_refuses_an_impossible_job_the_same_way_the_mock_does(guest):
    r = httpx.post(
        f"http://127.0.0.1:{guest.port}{translate_contract.DISPATCH_PATH}",
        json=_payload(tools=["read", "bash"], submit_to="http://127.0.0.1:1/machine/translate"),
        headers={"Authorization": "Bearer machine-token"},
        timeout=10,
    )
    assert r.status_code == 422 and "bash" in r.json()["error"]


def test_a_site_that_is_only_slow_is_not_reported_as_a_refusal(tmp_path):
    """`Blocked` means two different things and the queue has to say which.

    `HttpFetcher` raises the same exception for a 403 and for a read timeout, distinguished only by
    `status is None`. Both park the job, which is right — a site that will not answer is not something
    to hammer — but "site blocked the scrape" as the meaning of a timeout sends a person looking for a
    block that does not exist, and the answer to a slow site is an hour and a requeue.
    """
    from adapters.base import Blocked

    class NoAnswer:
        recorded: list = []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def fetch(self, url, **kwargs):
            raise Blocked(url, None, "ReadTimeout: timed out")

    class SlowGuest(Guest):
        def fetcher(self):
            return NoAnswer()

    slow = SlowGuest(token="t", state_dir=tmp_path / "slow")
    slow.allowlist = ["shape-a.example"]
    with pytest.raises(guest_agent.GuestError) as got:
        slow.scrape(
            {
                "url": "https://shape-a.example/read/27965/2.html",
                "adapter": "shape_a",
                "mode": "probe",
                "submit_to": "http://127.0.0.1:1/machine/scrape",
            }
        )
    assert got.value.status == 409, "the app still parks: the difference is the sentence, not the state"
    assert "did not answer" in got.value.reason and "ReadTimeout" in got.value.reason, got.value.reason


def test_the_run_asks_for_the_models_own_room(guest, submit_to, recorded):
    """`models.json` names the output limit, because pi's default is what ended the live drafts.

    pi gives a model 16 384 output tokens unless told otherwise and, on an OpenAI-compatible endpoint,
    reasoning and the answer *share* that number. Two real drafting runs died exactly there: 18 570 and
    20 741 output tokens, the last message a thinking block, zero tool calls, no files — an answer cut
    off inside its own reasoning. The rule is no thinking limits (rule 12, and the owner's), so what gets
    fixed here is the number: the run states the model's window, from the app's settings, and a floor when
    the router advertises nothing.
    """
    _behaviour()
    payload = _payload(submit_to=submit_to)
    payload["provider"] = {**payload["provider"], "max_output_tokens": 61000, "context_window": 131072}
    guest.run_agent(payload)
    declared = json.loads(recorded["read"]()["models"])["providers"]["armarium"]["models"][0]
    assert declared["maxTokens"] == 61000 and declared["contextWindow"] == 131072, declared
    assert declared.get("reasoning") is True, "pi's default is `false`, which is a lie about this model"


def test_the_models_json_names_no_thinking_level(guest, submit_to, recorded):
    """The shipped template must not send `reasoning_effort`, and must not try to translate level names.

    Measured on one router with two models, 2026-12-09: `Qwen4-35B` answered `reasoning_effort: medium`
    with 400 `is not a level this model's chat template takes. It takes 'low', 'high' and 'xhigh'`, and
    `Qwen3.8-27B` — same endpoint, one role over — answered `high` with `It takes 'low', 'medium' and
    'xhigh'`. Each model's chat template names its own levels, so a `thinkingLevelMap` here would be true
    for one role and a 400 for another; the only config that works for both is not sending the field.
    """
    _behaviour()
    guest.run_agent(_payload(submit_to=submit_to))
    provider = json.loads(recorded["read"]()["models"])["providers"]["armarium"]
    assert provider.get("compat", {}).get("supportsReasoningEffort") is False, provider
    assert "thinkingLevelMap" not in provider["models"][0], (
        "a level map is per-model truth written into a per-provider file: the next role's model answers 400"
    )


#: pi's own stream for a call the endpoint refused, transcribed from a live run (image 0.2.9, 2026-12-09).
#: `pi` exits 0 after this, which is the whole reason the app needs the sentence: nothing above it fails.
_REFUSAL = {
    "role": "assistant",
    "content": [],
    "api": "openai-completions",
    "provider": "armarium",
    "model": "thorough",
    "usage": {
        "input": 0,
        "output": 0,
        "cacheRead": 0,
        "cacheWrite": 0,
        "reasoning": 0,
        "totalTokens": 0,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    },
    "stopReason": "error",
    "timestamp": 1700000001000,
    "errorMessage": (
        "400: {\"message\":\"reasoning_effort: 'medium' is not a level this model's chat template "
        "takes. It takes 'low', 'high' and 'xhigh'\",\"type\":\"invalid_request_error\","
        "\"code\":\"unsupported_value\"}"
    ),
    "durationMs": 72,
    "thinkingLevel": "medium",
}
_REFUSAL_STREAM = [
    {"type": "session", "version": 3, "id": "fake", "timestamp": 1700000000000, "cwd": "/tmp"},
    {"type": "agent_start"},
    {"type": "turn_start"},
    {"type": "message_start", "message": {"role": "assistant", "content": [], "stopReason": "pending"}},
    {"type": "message_end", "message": _REFUSAL},
    {"type": "turn_end", "message": _REFUSAL, "toolResults": []},
    {"type": "agent_end", "messages": [_REFUSAL], "willRetry": False},
    {"type": "agent_settled", "aborted": False},
]


def test_an_endpoint_that_refused_the_call_sends_the_sentence_home(guest, submit_to, posted):
    """"no draft.md came back" is not a diagnosis, and it is what a 400 from the router looks like.

    The run wrote nothing, so the app would refuse it with that sentence alone; the box has pi's own
    account in its hands and must send it. It also keeps the run directory: the file that sentence came
    from is the thing an operator needs, and a box that deletes its own failed runs is a box that cannot
    be diagnosed after a reboot (rule 17).
    """
    _behaviour(files={}, events=_REFUSAL_STREAM)
    guest.run_agent(_payload(submit_to=submit_to))
    answer = posted[-1]
    sentence = str(answer.get("model_error") or "")
    assert "chat template" in sentence, answer.keys()
    assert "model thorough" in sentence and "thinking level medium" in sentence, sentence
    assert answer.get("kept"), "the refusal deleted the stream it was quoting"
    assert list(guest.jobs_dir.glob("aaaaaaaa*")), "the work directory was swept with the refusal in it"


def test_a_role_that_asked_for_a_bigger_answer_gets_it(guest, submit_to, recorded):
    """Per role, like every other provider number: a role's setting outranks the global one.

    Rule 16 says the roles may differ in `max_output_tokens` and nothing else about them should drift;
    the agent path is not an exception, and a reviewer with a bigger prompt needs the bigger number.
    """
    _behaviour()
    payload = _payload(submit_to=submit_to)
    payload["provider"] = {
        **payload["provider"],
        "max_output_tokens": 61000,
        "roles": {"translator": {"model": "thorough", "max_output_tokens": 44000}},
    }
    guest.run_agent(payload)
    declared = json.loads(recorded["read"]()["models"])["providers"]["armarium"]["models"][0]
    assert declared["maxTokens"] == 44000, declared


def test_the_floor_is_above_what_pi_would_default_to(guest, submit_to, recorded):
    """No numbers anywhere still must not mean 16 384, and no role ships a thinking flag.

    A router that advertises no window is the common case, so the floor is what a real run asks for; and
    the answer to a run that thinks too long is never a smaller thinker — that is how the wrong adapter
    gets written convincingly.
    """
    _behaviour()
    guest.run_agent(_payload(submit_to=submit_to))
    seen = recorded["read"]()
    declared = json.loads(seen["models"])["providers"]["armarium"]["models"][0]
    assert declared["maxTokens"] > 16384 and declared["contextWindow"] >= 131072, declared
    assert "--thinking" not in seen["argv"], seen["argv"]


def test_the_agent_is_spawned_with_an_allowlist_and_not_the_boxs_environment(guest, submit_to, recorded):
    """`/etc/armarium/guest.env` puts the machine token in this process's environment.

    The agent must not inherit it: a `pi` run is model-controlled code reading hostile text, its tool
    list has `read` in it, and `/proc/self/environ` is one open() away. The token is the credential that
    may post into the app's machine listener, and the agent has no use for it — this process posts the
    answer home after the run, not the model. The key is the one secret that does arrive, because a run
    without it answers nothing.
    """
    os.environ["ARMARIUM_SUBMIT_TOKEN"] = "machine-token"
    try:
        _behaviour()
        guest.run_agent(_payload(submit_to=submit_to))
    finally:
        os.environ.pop("ARMARIUM_SUBMIT_TOKEN", None)
    env = recorded["read"]()["env"]
    assert "ARMARIUM_SUBMIT_TOKEN" not in env, env
    assert "ARMARIUM_PANEL_ENV" not in env and "HOME" in env
    assert "PATH" in env, "no PATH and pi's own tools cannot run grep, find or ls"
    assert "PYTHONPATH" in env, "the agent writes scripts against the tree this image installed"


def test_a_long_night_of_failures_does_not_eat_the_guests_ram(guest):
    """Kept evidence is tmpfs, so it is RAM, and RAM is what the next run needs.

    The newest `KEEP_FAILED_RUNS` per directory stay (a failure you cannot read is a failure you cannot
    fix) and older ones go. `protect_s` is the run's own bound times two: a second run in flight is not
    debris, and deleting another run's working directory mid-run is a worse bug than the disk pressure
    this exists to relieve.
    """
    old, fresh = guest.jobs_dir / "old0123456789", guest.jobs_dir / "new0123456789"
    for n in range(guest_agent.KEEP_FAILED_RUNS + 2):
        d = guest.jobs_dir / f"job{n:012d}"
        d.mkdir(parents=True)
        (d / "chapter.md").write_text("x", encoding="utf-8")
        os.utime(d, (1_600_000_000 + n, 1_600_000_000 + n))
    stale_events = guest.state_dir / "events.aaa000000001.1600000000"
    for n in range(guest_agent.KEEP_FAILED_RUNS + 1):
        d = guest.state_dir / f"events.aaa000000001.{1_600_000_000 + n}"
        d.mkdir(parents=True)
        os.utime(d, (1_600_000_000 + n, 1_600_000_000 + n))
    fresh.mkdir()
    old.mkdir()
    os.utime(old, (1_600_000_000, 1_600_000_000))

    assert guest._prune_kept_runs(0.0) >= 2
    assert fresh.is_dir(), "this run's own directory is not debris"
    assert not old.is_dir(), "a day-old kept failure is, once the newest three are accounted for"
    assert not stale_events.is_dir(), "the oldest event stream of four is the one that goes"
    assert sum(1 for p in guest.jobs_dir.iterdir() if p.is_dir()) == guest_agent.KEEP_FAILED_RUNS, (
        "the bucket holds at most KEEP_FAILED_RUNS, newest first — fresh directory included"
    )
    assert sum(1 for p in guest.state_dir.iterdir() if p.name.startswith("events.")) == (
        guest_agent.KEEP_FAILED_RUNS
    ), "every bucket is bounded, not just the one this bug was found in"

    for p in guest.jobs_dir.glob("job*"):
        os.utime(p, None)  # make what is left look recent
    before = list(guest.jobs_dir.glob("job*"))
    guest._prune_kept_runs(86_400.0)
    assert list(guest.jobs_dir.glob("job*")) == before, (
        "inside the protection window nothing is swept, however many there are"
    )
