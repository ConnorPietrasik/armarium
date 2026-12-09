"""Blob store (the /models/armarium/store tree, bind-mounted into the app).

Content-addressed by sha256, so raw HTML and translations are immutable by
construction and "current" stays a pointer on the chapter row. Raw is gzipped at rest:
a 2000-chapter novel is a few hundred MB of text, and root on the server is nearly full,
which is why this tree lives on /models and never on the root filesystem.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

# model_output holds answers the pipeline could not read, kept because an unreadable
# answer is the evidence you need to fix why.
#
# agent_jobs / agent_events are the same argument about agents: what a `pi` run was shown, and what
# it did (its own JSONL: tool calls, retries, usage). A chapter that came out wrong is only
# debuggable after the fact if "it never opened the entry for 明野" is still written down somewhere,
# and a job directory is a few hundred kilobytes against a novel's raw HTML.
# `adapters` holds the source of every adapter the app has accepted: the only durable copy of
# site knowledge, since none of it is committed any more.
KINDS = (
    "raw",
    "txt",
    "translations",
    "bulk",
    "art",
    "model_output",
    "agent_jobs",
    "agent_events",
    "adapters",
    # The adapter pipeline: the pages a draft was written from, the drafts themselves, and the record
    # of running each one over its own evidence. All three outlive the run that made them — a novel
    # parked three weeks ago is only debuggable if "what was the model shown, what did it write, what
    # did it do when executed" are still on disk. None of them is reachable by digest from the reader.
    "adapter_evidence",
    "adapter_drafts",
    "adapter_checks",
)


# What `purge_novel` may remove, which is everything the novel is the only reason for.
#
# `adapters` is excluded and the exclusion is the load-bearing part of this list. An adapter is site
# knowledge, not book knowledge: the `adapters` table has no novel column, the same adapter is used by
# every novel on that host, and its stored source is the only durable copy there is (none of it is
# committed). Deleting `adapters/<novel_id>/` because that novel's run drafted it would leave the table
# pointing at bytes that are gone and take the whole site away from every other novel on it.
PURGE_KINDS = tuple(k for k in KINDS if k != "adapters")


def _novel_dir(root: Path, kind: str, novel_id: int) -> Path:
    """One novel's directory inside one kind, or ValueError.

    The check is not paranoia about a bad argument from a route: this function is the only place in the
    codebase that deletes from the store, and a `novel_id` that arrives as `"../2"` or `0` would otherwise
    be a `rmtree` of somebody else's book or of the kind directory itself.
    """
    if not isinstance(novel_id, int) or isinstance(novel_id, bool) or novel_id <= 0:
        raise ValueError(f"refusing to purge store objects for novel_id {novel_id!r}")
    if kind not in PURGE_KINDS:
        raise ValueError(f"store kind {kind!r} is never purged with a novel")
    d = root / kind / str(novel_id)
    if d.parent != root / kind or not d.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"purge path {d} escapes the store root {root}")
    return d


@dataclass
class Store:
    root: Path
    #: a Store that exists to be *written* creates its kind directories; one that exists to be asked a
    #: question (the doctor) must not, or a root-run doctor lays down root-owned directories inside a
    #: store the service user owns and every put after it fails on the mkdir.
    create: bool = True

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if self.create:
            for k in KINDS:
                (self.root / k).mkdir(parents=True, exist_ok=True)

    @classmethod
    def open(cls, root: str | Path, *, create: bool = True) -> Store:
        return cls(Path(root), create)

    @staticmethod
    def digest(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def path_for(self, kind: str, novel_id: int, digest: str, ext: str) -> Path:
        if kind not in KINDS:
            raise ValueError(f"unknown store kind {kind!r}")
        return self.root / kind / str(novel_id) / f"{digest[:2]}{digest[2:4]}-{digest}.{ext}"

    def put_raw(self, novel_id: int, html: bytes) -> tuple[str, str]:
        """Stored exactly as received, gzipped. Returns (sha256, path)."""
        digest = self.digest(html)
        p = self.path_for("raw", novel_id, digest, "html.gz")
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(gzip.compress(html, mtime=0))
        return digest, str(p)

    def put_bulk(self, novel_id: int, blob: bytes) -> tuple[str, str]:
        digest = self.digest(blob)
        p = self.path_for("bulk", novel_id, digest, "bin.gz")
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(gzip.compress(blob, mtime=0))
        return digest, str(p)

    def put_text(self, kind: str, novel_id: int, text: str, *, ext: str = "md") -> tuple[str, str]:
        data = text.encode("utf-8")
        digest = self.digest(data)
        p = self.path_for(kind, novel_id, digest, ext)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        return digest, str(p)

    def put_art(self, novel_id: int, data: bytes, ext: str = "jpg") -> str:
        digest = self.digest(data)
        p = self.root / "art" / str(novel_id) / f"cover-{digest[:12]}.{ext}"
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        return str(p)

    def read_bytes(self, path: str, *, gzipped: bool = False) -> bytes:
        data = Path(path).read_bytes()
        return gzip.decompress(data) if gzipped else data

    def read_text(self, path: str) -> str:
        return Path(path).read_text(encoding="utf-8")

    def text_of(self, path: str | None) -> str:
        return self.read_text(path) if path else ""

    def used_bytes(self) -> int:
        return sum(f.stat().st_size for f in self.root.rglob("*") if f.is_file())

    def novel_space(self, novel_id: int, *, kinds: tuple[str, ...] = PURGE_KINDS) -> dict:
        """What this novel occupies, without deleting anything.

        A number the operator is shown *before* a purge, because the whole reason the purge exists is disk
        and a confirmation that does not say how much it gives back is a confirmation about nothing. The
        answer counts files as they are on disk (gzipped at rest), not the text they hold.
        """
        files = total = 0
        by_kind: dict[str, int] = {}
        for kind in kinds:
            d = _novel_dir(self.root, kind, novel_id)
            if not d.is_dir():
                continue
            kind_bytes = 0
            for f in d.rglob("*"):
                if f.is_file():
                    files += 1
                    kind_bytes += f.stat().st_size
            by_kind[kind] = kind_bytes
            total += kind_bytes
        return {"bytes": total, "files": files, "by_kind": by_kind}

    def purge_novel(self, novel_id: int, *, kinds: tuple[str, ...] = PURGE_KINDS) -> dict:
        """Delete every object this novel is the only reason for, and report what that was worth.

        The one destruction in the system, and deliberately not reachable by anything except
        `app.purge.purge_novel` — which is the thing that checks the novel is archived, that nothing is in
        flight, and that the operator asked. Objects are named by digest under `<kind>/<novel_id>/`, so a
        novel's bytes are already one directory each and no reference counting across other novels is
        needed; the kind that *is* shared across novels (`adapters`) is not in `PURGE_KINDS` at all.
        """
        space = self.novel_space(novel_id, kinds=kinds)
        for kind in kinds:
            d = _novel_dir(self.root, kind, novel_id)
            if d.is_dir():
                shutil.rmtree(d)
        return space

    def free_space_gb(self) -> float:
        st = shutil.disk_usage(self.root)
        return round(st.free / 1024**3, 2)

    def on_models_fs(self, expect_prefix: str = "/models") -> bool:
        """Doctor check: this tree must not be sitting on the root filesystem."""
        return str(self.root.resolve()).startswith(expect_prefix)
