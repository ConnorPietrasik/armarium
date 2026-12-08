"""One glossary entry as a markdown file: frontmatter for the machine, prose for the reader.

The entry is the thing a human wants to read and edit, so it is a file rather than a row:
`cast/xi-zhi.md` opens in any editor, its body is prose about a person, and the machine fields
are a small block of `key: value` at the top. No YAML dependency — the block is deliberately
limited to what an entry needs (`key: value`, `[a, b]` lists, true/false, integers), because a
full parser is a way for an agent to invent fields nothing reads.

Unknown keys are kept and re-emitted: a human who adds `hair: silver` to a file must not lose it
the first time the librarian touches that entry.

Two things here decide who may write what, and both exist because a translation agent is
well-behaved and still gets things wrong. The thorough model in the first live chapter raised
"mislabeled pronoun" findings about a character whose gender the design had already settled — it
read chapter 1, which genuinely misleads, and reasoned correctly from it. So:

    locked: [gender, target]   the fields a human has decided; an agent may read, not write
    ## note                    prose a human owns; an agent may read, not write

Everything else an agent may edit — and it edits *slots*, replacing `## who` rather than appending
to the file, because a body that accretes "confirmed she/her again, ch 118" is a prompt that grows
forever, which is the whole cost curve this library was built to flatten.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.text.chunks import word_count

DELIM = "---"

# Machine fields, in the order they are written. Anything else in the block is a human's and is
# carried through untouched.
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

# What a name is. A clan, a sword technique, a pill and a mountain are all entries here, and the
# distinction matters for more than tidiness: a sect has no gender, and a check that forgets that
# is how a college ended up blamed for a character's pronouns.
KINDS = ("person", "place", "org", "technique", "item", "term", "other")
DEFAULT_KIND = "term"

# The fields a decision can be made about. `term` is not one of them: renaming is a new file, and
# the counters are the index's business, never the file's.
LOCKABLE = ("target", "literal", "aliases", "gender", "role", "kind")

# `locked: true` means these. It is the pair a chapter can plausibly get wrong and a human cannot
# afford to have quietly changed.
DEFAULT_LOCKED = ("gender", "target")

GENDERS = ("male", "female", "neutral", "unknown")

# The prose sections an agent may replace, and what each may hold. `note` is a human's; a section
# name that is not in AGENT_SLOTS is treated as a human's too, so adding `## habits` protects it
# without anyone having to configure anything.
AGENT_SLOTS = ("who", "voice", "ties")
HUMAN_SLOTS = ("note",)

# An entry is a card, not a dossier. These are the ceilings an agent's write is measured against;
# a human writing a longer note outranks them, and `index_block()` keeps the prompt short either
# way by rendering one line per name, not the entry.
SLOT_WORDS = 80
ENTRY_WORDS = 200

# A term may be used as a file name when it is word characters, dots and dashes only — which CJK
# is. `re.UNICODE` matters: `\w` without it strips every Chinese name down to nothing.
SAFE_NAME = re.compile(r"^[^./\\][\w.\-]{0,59}$", re.UNICODE)
WORD = re.compile(r"[\w]+", re.UNICODE)
SECTION = re.compile(r"^##[ \t]+(.+?)[ \t]*$", re.MULTILINE)


class EntryError(ValueError):
    """The file says something impossible, or forbids what was asked."""


def name_list(value) -> tuple[str, ...]:
    """A list field (`aliases`, and anything like it) as a tuple, however it was written.

    A bare scalar used to reach `Entry` as a string and `tuple(...)` took it one character at a time:
    `aliases: 青云门` became the three aliases 青, 云 and 门 — each of which matches half the book, and
    all of which the index then believed and the reader was told about. `[a, b]`, `a, b` and one bare
    name are all accepted, because a person editing a card writes whichever of those they feel like
    and the file is meant to stay hand-editable.
    """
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
    """Normalise what `locked:` says. A bool means the default pair, a list means exactly those
    fields, and a name nothing can lock is an error rather than a lock that silently does nothing.
    """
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
            # a sect does not have a gender, so gender is dropped as soon as it stops being a person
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
    """A stable, readable file name. CJK terms keep their own characters: `西稚.md` is both a
    valid path and the name a human would look for. Terms that cannot be a file name (slashes,
    leading dots, leading dashes, control junk) fold to their words plus a digest, and a term
    whose safe name is already taken by a *different* term gets the same digest suffix so two
    entries never share a file."""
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
#
# The body is stored as text and read as sections, so a human's free-form paragraph before the
# first `##` heading stays exactly where they put it. Preamble and any unrecognised heading are
# human-owned; `AGENT_SLOTS` is all an agent may replace.


def body_slots(body: str) -> dict[str, str]:
    """The body split into `{"": preamble, "who": ..., "voice": ...}`. The empty key is the text
    before the first heading, which belongs to whoever typed it."""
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


def has_human_prose(entry: Entry | str) -> bool:
    """Did a person type something into this body?

    Ownership, not a list of names to remember: the preamble and every heading outside `AGENT_SLOTS`
    belong to whoever wrote them (`## note`, `## habits`, anything a future release does not
    recognise), which is what makes protecting a human's prose need no configuration.

    Callers use it to decide what may be refreshed by something unattended. `merge_fields` only ever
    adds — a merge that cannot make a file *smaller* is still quite capable of pasting a sentence
    into the middle of a paragraph somebody wrote, which is why "it never deletes" is not the same
    thing as "it never overwrites a person".
    """
    body = entry if isinstance(entry, str) else entry.body
    return any(str(text or "").strip() for name, text in body_slots(body).items() if name not in AGENT_SLOTS)


def render_body(parts: dict[str, str]) -> str:
    """Sections back to text, dropping empty ones and keeping the order they were read in: a
    human's `## habits` stays where they put it instead of drifting to the bottom of the file
    every time an agent rewrites `## who`."""
    out = []
    for name, value in parts.items():
        text = str(value or "").strip()
        if not text:
            continue
        out.append(text if name == "" else f"## {name}\n{text}")
    return "\n\n".join(out)


# Known sections, preamble first. Anything else in a body is a human's, and keeps its place.
SLOT_ORDER = ("", *AGENT_SLOTS, *HUMAN_SLOTS)


def set_slot(body: str, name: str, text: str, *, agent: bool = False) -> str:
    """Replace one section. An agent may only touch `AGENT_SLOTS`, and only within the budget:
    a librarian that wants to write 300 words about a classmate is telling us something is wrong
    with the brief, and the answer is an error it can see, not a file that quietly doubles."""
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
        # a section nobody knows: keep it where it was rather than moving it to the end of the file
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
            continue  # a stray blank or an indented line: prose, not a field
        key, _, val = raw.partition(":")
        key, val = key.strip(), val.strip()
        if not key:
            continue
        if val.startswith("[") and val.endswith("]"):
            fields[key] = tuple(x.strip().strip("'\"") for x in val[1:-1].split(",") if x.strip())
        else:
            fields[key] = _scalar(val)
    else:
        # no closing delimiter: treat the whole file as prose rather than invent an entry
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
            # quoted so a value containing `:` survives the round trip through `key: value`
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
    """The entry and the digest of the bytes it was read from — the digest is what makes a
    later write refuse to clobber something someone else changed."""
    p = Path(path)
    data = p.read_text(encoding="utf-8")
    slug = p.stem if SAFE_NAME.match(p.stem or "") or p.stem else ""
    return from_text(data, slug=slug), sha256(data)


def write(path: str | Path, entry: Entry) -> str:
    """Write atomically and return the new digest. A half-written entry file is the one failure
    mode that would poison every later read of a novel's cast, so it is a temp file and a
    rename, never an in-place truncate."""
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
    """Change one entry on disk, refusing to lose anyone's work.

    `expect` is the digest the caller read earlier: if the file says otherwise, something else
    wrote it in between (a human with an editor, the librarian for another chapter) and this call
    fails loudly instead of overwriting it. That check is not about trust — it is two writers.

    Without `force`, the caller is an agent, and three things stop it:

      * a field named in `locked:` may not be written;
      * `locked:` itself may not be written — an agent that can lift a lock has no lock;
      * prose goes through `slots=`, into `who` / `voice` / `ties`, within `SLOT_WORDS`.

    `force=True` is human authority and is passed only by the authenticated UI route and the
    operator CLI: it may write a locked field, may write any section, and is not measured against
    the word budget. Locking a field is allowed either way, which is how a decision gets made.
    """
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


def merge_fields(old: Entry, new: Entry) -> Entry:
    """What the librarian is allowed to do to an existing entry: add knowledge, never erase it.
    Aliases accumulate, a set field is not overwritten by an empty one, counters add, and each
    section of incoming prose is added only if that section does not already say it."""
    merged = replace(
        old,
        target=new.target or old.target,
        aliases=tuple(dict.fromkeys(old.aliases + new.aliases)),
        gender=new.gender if old.gender == "unknown" and new.gender != "unknown" else old.gender,
        role=new.role or old.role,
        first_seen=min(x for x in (old.first_seen, new.first_seen) if x is not None)
        if (old.first_seen or new.first_seen)
        else None,
        last_seen=max(x for x in (old.last_seen, new.last_seen) if x is not None)
        if (old.last_seen or new.last_seen)
        else None,
        mentions=old.mentions + new.mentions,
        extra={**new.extra, **old.extra},
    )
    # Prose is merged section by section, and only added: `## who` grows when the incoming text is
    # not already in it, and a body that is nothing *but* prose becomes `## who` — leaving it as a
    # preamble would park it where no librarian may ever write. Section-by-section is also what
    # makes this idempotent: a whole-body substring test breaks the moment a human edits one section,
    # and would paste a second `## who` heading into the middle of the first.
    parts = body_slots(merged.body)
    if parts.get("") and not any(k in parts for k in AGENT_SLOTS + HUMAN_SLOTS):
        parts = {"who": parts.pop(""), **parts}  # a human's other sections stay where they were
    changed = False
    for name, text in body_slots(new.body).items():
        text = str(text or "").strip()
        if not text:
            continue
        key = "who" if name == "" else name
        have = str(parts.get(key) or "")
        if text.lower() in have.lower():
            continue
        parts[key] = f"{have}\n\n{text}".strip()
        changed = True
    if changed:
        merged = replace(merged, body=render_body(parts))
    return merged


def keep_locked(old: Entry, merged: Entry) -> tuple[Entry, list[str]]:
    """Re-apply the decided fields after a merge, and report what the merge wanted to change.

    Without this a lock could be laundered: write the new spelling into the table, run export, and
    the file follows the table. The conflict is reported rather than swallowed because a table and
    a file that disagree is a thing the operator should see.

    What comes back is the *merged* entry with the decided fields put back, not the old entry. This
    used to answer `old` whenever nothing was locked, which quietly threw every merge away: an
    unlocked entry never gained an alias, a role or a gender learned in a later chapter, and
    `export_novel` reported that as `unchanged` — so the bug wore the costume of idempotence.
    """
    out = merged
    conflicts = []
    for key in old.locked:
        if key == "locked":
            continue
        if getattr(merged, key, None) != getattr(old, key, None):
            conflicts.append(
                f"{old.slug}: {key} is decided as {getattr(old, key)!r}, incoming says "
                f"{getattr(merged, key)!r}"
            )
            merged = replace(merged, **{key: getattr(old, key)})
            out = merged
    return out, conflicts
