"""Where a novel's library lives on disk, and what it is allowed to contain.

The directory is named `<id>-<title-slug>` so someone browsing the disk recognises it, but the
authoritative path is `novels.library_path` in the database: renaming a novel must not orphan a
library, and the id prefix means two novels with the same title cannot collide into one directory.

`resolve()` is the one function to trust for "may this path be written". The librarian runs as a
tool-using agent whose prompt body is scraped text, so its proposed file changes are checked
against a whitelist here — never inside the VM, which holds no writable copy of the library.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.library.entries import Entry, slug_base
from app.library.entries import read as read_entry

CAST = "cast"
SYNOPSIS = "synopsis"
STYLE = "style.md"
QUESTIONS = "open-questions.md"

STYLE_SEED = """# Style

Register and rules for this novel, read by every agent that touches it.

- Keep the narrator's register; do not polish a flat line into a literary one.
- Do not domesticate: food, clothing, ranks, forms of address and measurements stay Chinese.
- Address terms carry hierarchy — 哥哥/哥/大哥 are different words and must not collapse into
  "brother".

Names. The per-entry `target` pins one name; this is the pattern that makes a name seen for the
first time come out shaped like the ones already decided.

- Proper element transliterated, generic element translated: 青云宗 → Qingyun Sect, 天材阁 → Tiancai
  Pavilion, 落霞谷 → Luoxia Valley. Never translate the proper element: 青云 becomes Qingyun, never
  "Blue Cloud" or "Azure Cloud" — one sect, one English name, for the whole book.
- Record what the name literally means in the entry's `literal` field (天材阁 → "Heavenly Material").
  It is not used in the prose; it is how a reader, and the next chapter, knows what was chosen and
  what was given up.
- Techniques, pills and artefacts: translate the meaning when it is a phrase (控鹤功 → Crane-Control
  Art) and transliterate when it is a title (葵花宝典 → Kuihua Baodian). Pick one per novel, here.
- Ranks, offices and forms of address stay Chinese and are annotated on first use, not replaced.
"""

QUESTIONS_SEED = """# Open questions

Things the system cannot decide and a human can. One item per line.
"""


class LibraryPath(Exception):
    """A path the library refuses to be: outside the novel's directory, or not a file type the
    agents are allowed to write."""


def root_beside(store_root: str | Path) -> Path:
    """The one definition of where the library goes when nobody named a directory: beside the
    object store. A library full of hand-edited entries belongs with the translations it explains
    — same filesystem, same backup, same doctor check — and never on the scraper VM's tmpfs."""
    store = str(store_root or "").strip()
    if not store:
        raise ValueError("the library needs ARMARIUM_LIBRARY or ARMARIUM_STORE to say where")
    return Path(store).expanduser().parent / "library"


def root_for(cfg) -> Path:
    """The library root: ARMARIUM_LIBRARY when set, otherwise beside the object store."""
    named = (getattr(cfg, "library_root", "") or "").strip()
    return Path(named) if named else root_beside(getattr(cfg, "store_root", ""))


def dir_name(novel_id: int, title: str | None = "") -> str:
    return f"{int(novel_id)}-{slug_base(title or '') or 'novel'}"


@dataclass(frozen=True)
class Library:
    novel_id: int
    root: Path

    @property
    def cast_dir(self) -> Path:
        return self.root / CAST

    @property
    def synopsis_dir(self) -> Path:
        return self.root / SYNOPSIS

    @property
    def style_path(self) -> Path:
        return self.root / STYLE

    @property
    def questions_path(self) -> Path:
        return self.root / QUESTIONS

    def entry_path(self, slug: str) -> Path:
        return self.cast_dir / f"{slug}.md"

    def synopsis_path(self, chapter_number: int) -> Path:
        return self.synopsis_dir / f"{int(chapter_number):04d}.md"

    def relative(self, path: str | Path) -> str:
        return Path(path).resolve().relative_to(self.root.resolve()).as_posix()

    def ensure(self) -> Path:
        """Create the layout. Seeds style.md and open-questions.md only when absent: a human who
        edited them owns them from then on."""
        self.cast_dir.mkdir(parents=True, exist_ok=True)
        self.synopsis_dir.mkdir(parents=True, exist_ok=True)
        if not self.style_path.exists():
            self.style_path.write_text(STYLE_SEED, encoding="utf-8")
        if not self.questions_path.exists():
            self.questions_path.write_text(QUESTIONS_SEED, encoding="utf-8")
        return self.root

    def read_all(self) -> tuple[list[tuple[Path, Entry, str]], list[str]]:
        """Every readable entry, plus one line per file that could not be read. A corrupt entry
        is reported, never silently dropped: an invisible name is how a novel loses consistency."""
        found: list[tuple[Path, Entry, str]] = []
        broken: list[str] = []
        if not self.cast_dir.exists():
            return found, broken
        for path in sorted(self.cast_dir.glob("*.md")):
            try:
                found.append((path, *read_entry(path)))
            except (OSError, ValueError) as e:
                broken.append(f"{path.name}: {e}")
        return found, broken

    def read(self, slug: str) -> tuple[Path, Entry, str]:
        path = self.entry_path(slug)
        if not path.exists():
            raise FileNotFoundError(f"no cast entry '{slug}' in {self.root}")
        return path, *read_entry(path)

    def find(self, term: str) -> tuple[Path, Entry, str] | None:
        for path, entry, digest in self.read_all()[0]:
            if term in entry.names:
                return path, entry, digest
        return None

    def resolve(self, rel: str | Path, *, write: bool = False) -> Path:
        """Turn a path an agent named into a real path, or refuse.

        Whitelist: `cast/<slug>.md`, `synopsis/<digits>.md`, `style.md`, `open-questions.md`.
        Absolute paths, traversal, anything resolving outside this novel's directory, and
        symlinks pointing out of it are refused — a novel's text is untrusted input, and an agent
        that decides to write `../../.ssh/authorized_keys` must be told no by code, not by a
        prompt.
        """
        raw = str(rel or "").strip()
        if not raw:
            raise LibraryPath("empty path")
        given = Path(raw)
        if given.is_absolute() or ".." in given.parts:
            raise LibraryPath(f"'{raw}': must be a relative path inside the novel's library")
        target = (self.root / given).resolve()
        root = self.root.resolve()
        if root not in target.parents and target != root:
            raise LibraryPath(f"'{raw}': resolves outside {root}")
        try:
            relpath = target.relative_to(root).as_posix()
        except ValueError as e:  # pragma: no cover - the check above already refused it
            raise LibraryPath(f"'{raw}': outside the library") from e
        if relpath in (STYLE, QUESTIONS):
            return target
        if relpath.startswith(f"{CAST}/") and target.suffix == ".md" and "/" not in relpath[len(CAST) + 1 :]:
            return target
        if relpath.startswith(f"{SYNOPSIS}/") and target.suffix == ".md":
            if target.stem.isdigit():
                return target
            raise LibraryPath(f"'{raw}': synopsis files are named by chapter number")
        raise LibraryPath(
            f"'{raw}': not a file the agents write (allowed: {CAST}/*.md, {SYNOPSIS}/NNNN.md, {STYLE}, {QUESTIONS})"
        )

    def text_of(self, rel: str) -> str:
        return self.resolve(rel).read_text(encoding="utf-8")

    def write_text(self, rel: str, text: str) -> Path:
        target = self.resolve(rel, write=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
        return target


def at(root: str | Path, novel_id: int, *, title: str = "", recorded: str = "") -> Library:
    """The library for a novel under a root: the path the database recorded if there is one, so a
    rename never orphans a directory, or a fresh one named `<id>-<title-slug>`."""
    if recorded:
        return Library(int(novel_id), Path(recorded))
    return Library(int(novel_id), Path(root) / dir_name(novel_id, title))


def for_novel(cfg, novel_id: int, *, title: str = "", recorded: str = "") -> Library:
    return at(root_for(cfg), novel_id, title=title, recorded=recorded)
