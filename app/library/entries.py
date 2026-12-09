"""One glossary entry as a markdown file: frontmatter for the machine, prose for the reader."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.text.normalize import word_count

DELIM = "---"

FIELDS = (
    "term",
    "kind",
    "target",
    "literal",
    "aliases",
    "gender",
    "role",
    "locked",
    "first_seen",
    "last_seen",
    "mentions",
)

KINDS = ("person", "place", "org", "technique", "item", "term", "other")
DEFAULT_KIND = "term"

LOCKABLE = ("target", "literal", "aliases", "gender", "role", "kind")

DEFAULT_LOCKED = ("gender", "target")

GENDERS = ("male", "female", "neutral", "unknown")

AGENT_SLOTS = ("who", "voice", "ties")
HUMAN_SLOTS = ("note",)

SLOT_WORDS = 80
ENTRY_WORDS = 200

SAFE_NAME = re.compile(r"^[^./\\][\w.\-]{0,59}$", re.UNICODE)
WORD = re.compile(r"[\w]+", re.UNICODE)
SECTION = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)


class EntryError(ValueError):
    """The file says something impossible, or forbids what was asked."""


def name_list(value) -> tuple[str, ...]:
    """A list field (`aliases`, and anything like it) as a tuple, however it was written."""
    if value is None or value is False:
        return ()
    raw = [value] if isinstance(value, str) else list(value)
    items: list[str] = []
    for part in raw:
        for piece in str(part).strip().strip("[]").split(","):
            piece = piece.strip().strip("'\"")
            if piece:
                items.append(piece)
    return tuple(dict.fromkeys(items))


def lock_fields(value) -> tuple[str, ...]:
    if value is None or value is False:
        return ()
    if value is True:
        return DEFAULT_LOCKED
    if isinstance(value, str):
        items = [v.strip() for v in value.strip("[]").split(",") if v.strip()]
    else:
        items = [str(v).strip() for v in value if str(v).strip()]
    if len(items) == 1 and items[0].lower() in ("true", "1"):
        return DEFAULT_LOCKED
    if len(items) == 1 and items[0].lower() in ("false", "none", "0"):
        return ()
    bad = [i for i in items if i not in LOCKABLE]
    if bad:
        raise EntryError(f"locked: {'/'.join(bad)} is not a lockable field ({', '.join(LOCKABLE)})")
    return tuple(dict.fromkeys(items))


@dataclass
class Entry:
    term: str
    kind: str = DEFAULT_KIND
    target: str = ""
    literal: str = ""
    aliases: tuple[str, ...] = ()
    gender: str = "unknown"
    role: str = ""
    locked: tuple[str, ...] = ()
    first_seen: int | None = None
    last_seen: int | None = None
    mentions: int = 0
    body: str = ""
    extra: dict[str, str] = field(default_factory=dict)
    slug: str = ""

    def __post_init__(self) -> None:
        if not str(self.term).strip():
            raise EntryError("an entry needs a term")
        self.term = str(self.term).strip()
        self.target = str(self.target or "").strip()
        self.aliases = name_list(self.aliases)
        self.locked = lock_fields(self.locked)
        if not self.slug:
            self.slug = slug_of(self)
        self.gender = self.gender if self.gender in GENDERS else "unknown"
        if self.kind not in KINDS:
            self.gender = "unknown"

    @property
    def is_person(self) -> bool:
        return self.kind == "person"

    @property
    def kind_label(self) -> str:
        return self.kind if self.kind != DEFAULT_KIND else ""

    @property
    def names(self) -> tuple[str, ...]:
        """Everything this entry is called: the source term, its aliases, its English target."""
        return tuple(dict.fromkeys(n for n in (self.term, *self.aliases, self.target) if n))

    @property
    def digest(self) -> str:
        return sha256(serialize(self))

    def protects(self, key: str) -> bool:
        """True when a human has decided this field."""
        return key in self.locked

    def slot(self, name: str) -> str:
        """One section's text, e.g. `entry.slot("who")`."""
        return body_slots(self.body).get(name, "")

    def with_slot(self, name: str, text: str) -> Entry:
        return replace(self, body=set_slot(self.body, name, text, agent=True))

    @property
    def words(self) -> int:
        return word_count(self.body)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def slug_of(term: str | Entry) -> str:
    word = term.term if isinstance(term, Entry) else str(term)
    base = slug_base(word)
    if SAFE_NAME.match(base or ""):
        return base
    return f"{(base or 'entry')[:48]}-{short(word)}"


def slug_base(word: str) -> str:
    folded = "-".join(WORD.findall(str(word) or ""))
    return folded[:60].lower() if folded else ""


def short(word: str) -> str:
    return sha256(str(word))[:8]


def unslug(name: str | Path) -> str:
    p = Path(name)
    return p.stem if p.suffix == ".md" else str(p)


# --- the prose, as sections ------------------------------------------------


def body_slots(body: str) -> dict[str, str]:
    text = str(body or "").strip("\n")
    marks = list(SECTION.finditer(text))
    out: dict[str, str] = {}
    if not marks:
        return {"": text} if text else {}
    if marks[0].start():
        out[""] = text[: marks[0].start()].strip()
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[m.group(1).strip().lower()] = text[m.end() : end].strip()
    return out


def render_body(parts: dict[str, str]) -> str:
    out = []
    for name, value in parts.items():
        text = str(value or "").strip()
        if not text:
            continue
        out.append(text if name == "" else f"## {name}\n{text}")
    return "\n\n".join(out)


SLOT_ORDER = ("", *AGENT_SLOTS, *HUMAN_SLOTS)


def set_slot(body: str, name: str, text: str, *, agent: bool = False) -> str:
    key = str(name or "").strip().lower()
    if agent and key not in AGENT_SLOTS:
        raise EntryError(
            f"## {name} is not yours to write ({' / '.join(AGENT_SLOTS)} are; ## note and anything "
            "else a human added are not)"
        )
    if not key:
        raise EntryError("the preamble is a human's: name a section to write")
    text = str(text or "").strip()
    if agent and text and word_count(text) > SLOT_WORDS:
        raise EntryError(f"## {key} is {word_count(text)} words; an agent's write is capped at {SLOT_WORDS}")
    parts = body_slots(body)
    if key not in SLOT_ORDER:
        marks = list(SECTION.finditer(str(body or "")))
        pos = next((m.start() for m in marks if m.group(1).strip().lower() == key), None)
        if pos is not None and not text:
            return body[:pos].strip() or ""
        if pos is not None:
            end = next(
                (m.start() for m in marks if m.start() > pos),
                len(str(body or "")),
            )
            return (str(body)[:pos].rstrip() + f"\n\n## {key}\n{text}\n\n" + str(body)[end:].strip()).strip(
                "\n"
            )
    parts[key] = text
    return render_body(parts)


# --- the front block -------------------------------------------------------


def _scalar(raw: str):
    v = raw.strip()
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    if v and v.lstrip("-").isdigit():
        return int(v)
    return v.strip("'\"")


def parse(text: str) -> tuple[dict, str]:
    """Split `key: value` frontmatter from the prose. A file with no block is all prose."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != DELIM:
        return {}, text.strip("\n")
    fields: dict = {}
    i = 1
    for i in range(1, len(lines)):
        if lines[i].strip() == DELIM:
            break
        raw = lines[i]
        if not raw.strip() or ":" not in raw or raw.lstrip() != raw:
            continue
        key, _, val = raw.partition(":")
        key, val = key.strip(), val.strip()
        if not key:
            continue
        if val.startswith("[") and val.endswith("]"):
            fields[key] = tuple(x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip())
        else:
            fields[key] = _scalar(val)
    else:
        return {}, text.strip("\n")
    return fields, "\n".join(lines[i + 1 :]).strip("\n")


def serialize(entry: Entry) -> str:
    out = [DELIM]
    for key in FIELDS:
        if key == "term" or key in entry.extra:
            if key == "term":
                out.append(f"term: {entry.term}")
            continue
        value = getattr(entry, key)
        if key == "aliases":
            out.append(f"aliases: [{', '.join(entry.aliases)}]")
        elif key == "literal":
            out.append(f'literal: "{entry.literal}"' if entry.literal else 'literal: ""')
        elif key == "locked":
            out.append(f"locked: [{', '.join(entry.locked)}]" if entry.locked else "locked: []")
        elif value is None:
            continue
        else:
            out.append(f"{key}: {value}")
    for key, value in entry.extra.items():
        out.append(f"{key}: {value}")
    out.append(DELIM)
    out.append("")
    body = str(entry.body or "").strip("\n")
    if body:
        out.append(body)
    return "\n".join(out) + "\n"


def from_text(text: str, *, slug: str = "", term: str = "") -> Entry:
    fields, body = parse(text)
    known = {k: v for k, v in fields.items() if k in FIELDS and k != "term"}
    extra = {k: v for k, v in fields.items() if k not in FIELDS}
    name = str(fields.get("term") or term or "").strip()
    if not name:
        raise EntryError(f"{slug or 'entry'}: frontmatter has no term")
    return Entry(
        term=name,
        kind=known.get("kind", DEFAULT_KIND),
        target=known.get("target", ""),
        literal=known.get("literal", ""),
        aliases=known.get("aliases", ()),
        gender=known.get("gender", "unknown"),
        role=known.get("role", ""),
        locked=known.get("locked", ()),
        first_seen=known.get("first_seen"),
        last_seen=known.get("last_seen"),
        mentions=int(known.get("mentions") or 0),
        body=body,
        extra=extra,
        slug=slug or "",
    )


def to_text(entry: Entry) -> str:
    return serialize(entry)


# --- the file --------------------------------------------------------------


def read(path: str | Path) -> tuple[Entry, str]:
    p = Path(path)
    data = p.read_text(encoding="utf-8")
    slug = p.stem if SAFE_NAME.match(p.stem or "") or p.stem else ""
    return from_text(data, slug=slug), sha256(data)


def write(path: str | Path, entry: Entry) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = to_text(entry)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)
    return sha256(text)


def patch(
    path: str | Path,
    *,
    expect: str | None = None,
    entry: Entry | None = None,
    force: bool = False,
    slots: dict[str, str] | None = None,
    **changes,
) -> tuple[Entry, str]:
    """Change one entry on disk, refusing to lose anyone's work."""
    current, digest = read(path)
    if expect is not None and expect != digest:
        raise EntryError(
            f"{current.slug}: the file changed since it was read "
            f"({expect[:8]}… expected, {digest[:8]}… on disk); nothing was written"
        )
    if "unlock" in changes:
        raise EntryError(
            f"{current.slug}: there is no unlock: pass the fields to keep decided in `locked`, or none"
        )
    wanted = dict(changes)
    if entry is not None:
        wanted = {k: v for k, v in wanted.items() if k != "slug"}
    if not force:
        held = [k for k in wanted if k in current.locked]
        if held:
            raise EntryError(
                f"{current.slug}: {' and '.join(held)} "
                f"{'is' if len(held) == 1 else 'are'} decided (locked: [{', '.join(current.locked)}]) "
                "and this caller is not a human; nothing was written"
            )
        if "locked" in wanted:
            raise EntryError(f"{current.slug}: only a human changes what is locked; nothing was written")
    body = current.body
    for name, text in (slots or {}).items():
        body = set_slot(body, name, text, agent=not force)
    merged = (
        replace(entry, slug=current.slug)
        if entry is not None
        else replace(current, **{k: v for k, v in wanted.items() if v is not None})
    )
    if slots is not None:
        merged = replace(merged, body=body)
    if "locked" in wanted:
        merged.locked = lock_fields(wanted["locked"])
    if not force and merged.words > ENTRY_WORDS:
        raise EntryError(
            f"{current.slug}: this write would make the entry {merged.words} words "
            f"(ceiling {ENTRY_WORDS}); say less or ask in open-questions.md"
        )
    return merged, write(path, merged)
