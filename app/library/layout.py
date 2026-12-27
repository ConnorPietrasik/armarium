"""Where a novel's library lives on disk, and what it is allowed to contain."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.library.entries import Entry, slug_base
from app.library.entries import read as read_entry

CAST = "cast"
STYLE = "style.md"
QUESTIONS = "open-questions.md"
#: The directory a job ships the cards it was shown under (`library/cast/`), which is why a run that
#: mirrors its input back names them `library/cast/x.md`. One level of it is the job's, not the
#: library's, so `resolve` takes it off rather than refusing a card the agent meant to write.
JOB_DIR = "library"

STYLE_SEED = """# Style

Register and rules for this novel, read by every agent that touches it.

- Keep the narrator's register; do not polish a flat line into a literary one.
- Foods, dishes and specific garments keep their Chinese names
  (饺子 → jiaozi, not 'dumpling'; 包子 → baozi; 麻婆豆腐 → Mapo Tofu; 汉服 → hanfu, 旗袍 →
  qipao, not 'a silk robe'); materials are translated (丝绸 → silk); measurements keep
  their unit (one li).
- Familiar forms of address and nicknames are rendered naturally — 哥哥 → gege,
  老赵 → Lao Zhao, a 小名 as Miao'er. There is no fixed scheme for them; only a person's
  canonical name is pinned.

Names. The per-entry `target` pins one name; this is the pattern that makes a name seen for the
first time come out shaped like the ones already decided.

- Persons are transliterated: 明野 → Ming Ye. Every other name is judged once, on its own —
  including a 绰号 whose meaning the story leans on (剑魔 → Sword Demon, 及时雨 → Timely Rain):
  translate it when the meaning reads naturally in English and says something about the thing
  (天材阁 → Heavenly Material Pavilion, a shop named for what it sells), transliterate it when
  it is a poetic name and a translation would read worse (青云宗 → Qingyun Sect, 落霞谷 →
  Luoxia Valley, 玄天剑 → Xuantian Sword). When in doubt, transliterate: it never
  misleads, and a bad translation is worse than a transliteration.
- A translated name carries its whole meaning or none of it: 合欢宗 → Joyful Union Sect, never
  "Union Sect"; 炼骨诀 → Bone-Tempering Formula, never "Tempering Formula" — the generic half of a
  name (诀, 功, 剑, 宗) is part of the name too. A dropped morpheme reads like a placeholder and
  tells the reader nothing.
- A `literal` is what the name means when the `target` does not say it: 明野 → Ming Ye, literal
  "bright field". A translated name needs none (及时雨 → Timely Rain). Say what the characters mean,
  not the story, in a few words of English — never a note about the target.
- Ranks and offices are translated, not transliterated: 掌门 → sect leader, 长老 → elder,
  弟子 → disciple.
"""

QUESTIONS_SEED = """# Open questions

Things the system cannot decide and a human can. One item per line.
"""


class LibraryPath(Exception):
    """A path the library refuses to be."""


def root_beside(store_root: str | Path) -> Path:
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
    def style_path(self) -> Path:
        return self.root / STYLE

    @property
    def questions_path(self) -> Path:
        return self.root / QUESTIONS

    def entry_path(self, slug: str) -> Path:
        return self.cast_dir / f"{slug}.md"

    def relative(self, path: str | Path) -> str:
        return Path(path).resolve().relative_to(self.root.resolve()).as_posix()

    def ensure(self) -> Path:
        self.cast_dir.mkdir(parents=True, exist_ok=True)
        if not self.style_path.exists():
            self.style_path.write_text(STYLE_SEED, encoding="utf-8")
        if not self.questions_path.exists():
            self.questions_path.write_text(QUESTIONS_SEED, encoding="utf-8")
        return self.root

    def read_all(self) -> tuple[list[tuple[Path, Entry, str]], list[str]]:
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
        """Turn a path an agent named into a real path, or refuse."""
        raw = str(rel or "").strip()
        if not raw:
            raise LibraryPath("empty path")
        given = Path(raw)
        if given.is_absolute() or ".." in given.parts:
            raise LibraryPath(f"'{raw}': must be a relative path inside the novel's library")
        if given.parts[:1] == (JOB_DIR,):
            given = Path(*given.parts[1:])
        target = (self.root / given).resolve()
        root = self.root.resolve()
        if root not in target.parents and target != root:
            raise LibraryPath(f"'{raw}': resolves outside {root}")
        try:
            relpath = target.relative_to(root).as_posix()
        except ValueError as e:
            raise LibraryPath(f"'{raw}': outside the library") from e
        if relpath in (STYLE, QUESTIONS):
            return target
        if relpath.startswith(f"{CAST}/") and target.suffix == ".md" and "/" not in relpath[len(CAST) + 1 :]:
            return target
        raise LibraryPath(f"'{raw}': not a file the agents write (allowed: {CAST}/*.md, {STYLE}, {QUESTIONS})")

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
    if recorded:
        return Library(int(novel_id), Path(recorded))
    return Library(int(novel_id), Path(root) / dir_name(novel_id, title))


def for_novel(cfg, novel_id: int, *, title: str = "", recorded: str = "") -> Library:
    return at(root_for(cfg), novel_id, title=title, recorded=recorded)
