"""What each request body takes, as a shape rather than a sentence.

These DESCRIBE and never enforce, exactly as :mod:`app.api.models` does: a route still
reads a plain ``dict``, so a bad key stays the route's own refusal. A field is ``str``
where the route coerces rather than validates — a ``Literal`` here would promise a 422
nothing answers.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.api.models import QuietWindow

__all__ = [
    "NovelBody",
    "QuarantineBody",
    "ArchiveBody",
    "SettingsBody",
    "CastCreateBody",
    "CastEditBody",
    "CastRenameBody",
    "CastTextBody",
]


class Body(BaseModel):
    """A request view. Extra keys are ignored because the routes ignore them."""

    model_config = ConfigDict(extra="ignore")


class NovelBody(Body):
    url: str
    adapter_id: str | None = Field(None, description="run this URL through a named site adapter rather than the one the host implies")
    dispatch: bool = Field(True, description="probe through the guest now; false records the novel and probes nothing")


class QuarantineBody(Body):
    reason: str | None = Field(None, description="why this site is out of service, for the event log")


class ArchiveBody(Body):
    archived: bool = Field(True, description="false puts the novel back on the shelf")


class SettingsBody(Body):
    provider: dict[str, Any] | None = None
    fix_rounds: int | None = None
    site_request_gap_s: int | None = None
    scrape_batch: int | None = None
    scrape_visit_budget_s: int | None = None
    quiet_window: QuietWindow | None = None


class CastCreateBody(Body):
    term: str = Field(description="the source-language name, which is also the file's slug")
    target: str = ""
    kind: str = Field("", description="one of the library's `kinds`: person|place|org|technique|item — a named thing only")
    aliases: list[str] = []
    gender: str = Field("unknown", description="male|female|neutral|unknown")
    role: str = ""
    literal: str = ""
    body: str = ""
    locked: list[str] = Field(default_factory=lambda: ["gender", "target"])


class CastEditBody(Body):
    target: str | None = None
    literal: str | None = None
    kind: str | None = None
    gender: str | None = None
    role: str | None = None
    body: str | None = None
    aliases: list[str] | None = None
    slots: dict[str, str] | None = Field(None, description="one text per agent section")
    locked: list[str] | None = None
    expect: str | None = Field(None, description="the `sha256` the edit was written against")


class CastRenameBody(Body):
    slug: str
    target: str
    requeue: bool = Field(True, description="the chapters that need the agent rather than a re-render")


class CastTextBody(Body):
    name: str = Field(description="style.md or open-questions.md; a cast entry has its own route")
    text: str = ""


#: Every body the document names, by the model that describes it.
BODIES: dict[str, type[BaseModel]] = {
    model.__name__: model
    for model in (NovelBody, QuarantineBody, ArchiveBody, SettingsBody, CastCreateBody, CastEditBody, CastRenameBody, CastTextBody)
}
