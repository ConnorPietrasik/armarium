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


@dataclass
class Store:
    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        for k in KINDS:
            (self.root / k).mkdir(parents=True, exist_ok=True)

    @classmethod
    def open(cls, root: str | Path) -> Store:
        return cls(Path(root))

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

    def free_space_gb(self) -> float:
        st = shutil.disk_usage(self.root)
        return round(st.free / 1024**3, 2)

    def on_models_fs(self, expect_prefix: str = "/models") -> bool:
        """Doctor check: this tree must not be sitting on the root filesystem."""
        return str(self.root.resolve()).startswith(expect_prefix)
