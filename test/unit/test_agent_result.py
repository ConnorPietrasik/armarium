"""What a refusal is charged to: the chapter, or the router that stopped the run."""

from __future__ import annotations

from app.agent_result import endpoint_outage

#: What the router answers when the operator changes what it serves.
NOT_SERVED = (
    "the endpoint refused the model's call (model Qwen3.8-27B; 4 calls refused): 404: "
    "{'message': \"no model 'Qwen3.8-27B' is served here (serving: Qwen3.8-Flash-Next, default)\"}"
)


def _p(kind: str, detail: str = "x") -> dict:
    return {"kind": kind, "detail": detail}


def test_a_run_the_router_stopped_with_nothing_written_is_an_outage():
    """The router's sentence and the readback's "no draft.md came back" are one fact, not two."""
    assert endpoint_outage([_p("endpoint", NOT_SERVED), _p("missing", "no draft.md came back")])


def test_an_empty_file_alongside_the_refusal_is_still_an_outage():
    assert endpoint_outage([_p("endpoint", NOT_SERVED), _p("empty", "draft.md is empty")])


def test_a_refusal_of_a_draft_that_came_back_is_not_an_outage():
    """A model that answers badly is a real refusal of a real draft, and stays one."""
    assert not endpoint_outage([_p("endpoint", NOT_SERVED), _p("untranslated", "明野 is still Chinese")])
    assert not endpoint_outage([_p("endpoint", NOT_SERVED), _p("paragraphs", "3 vs 9")])


def test_a_refusal_with_no_endpoint_in_it_is_not_an_outage():
    assert not endpoint_outage([_p("missing", "no draft.md came back")])
    assert not endpoint_outage([])
