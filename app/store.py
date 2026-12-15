"""Blob store (the /models/armarium/store tree, bind-mounted into the app)."""

from __future__ import annotations

import gzip
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path

KINDS = (
    "raw",
    "txt",
    "translations",
    "bulk",
    "model_output",
    "agent_jobs",
    "agent_events",
    "adapters",
    "adapter_evidence",
    "adapter_drafts",
    "adapter_checks",
)


PURGE_KINDS = tuple(k for k in KINDS if k != "adapters")  # an adapter is site knowledge, stored at scope 0


def _novel_dir(root: Path, kind: str, novel_id: int) -> Path:
    """One novel's directory inside one kind, or ValueError."""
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

    def forget(self, path: str) -> None:
        """Delete one object no row points at any more. Outside the store is a bug, not a no-op."""
        p = Path(path).resolve()
        if not p.is_relative_to(self.root.resolve()):
            raise ValueError(f"refusing to delete {path!r}: it is outside the store {self.root}")
        p.unlink(missing_ok=True)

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
        """What this novel occupies, without deleting anything."""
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
        """Delete every object this novel is the only reason for, and report what that was worth."""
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
