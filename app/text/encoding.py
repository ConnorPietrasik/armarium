"""Encoding detection for fetched bytes.

Raw bytes are always stored exactly as received; the decode is a declared transform
recorded in the chapter revision's metadata. GB18030 is the common case for this
family of CN novel sites (the pilot's bulk TXT is GB18030 + CRLF).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# gb18030 is a superset of gbk/gb2312, so it goes first among the CN codecs.
CANDIDATES = ("utf-8", "gb18030", "big5", "utf-16", "cp936")

META_CHARSET = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9_\-]+)', re.I)
XML_DECL = re.compile(rb"<\?xml[^>]+encoding=[\"']?([A-Za-z0-9_\-]+)", re.I)


@dataclass(frozen=True)
class Decoded:
    text: str
    encoding: str  # what actually decoded it
    declared: str | None  # what the page/file claimed, if anything
    was_utf8: bool
    replacement_chars: int


def sniff_declared(raw: bytes) -> str | None:
    m = META_CHARSET.search(raw[:4096]) or XML_DECL.search(raw[:512])
    return m.group(1).decode("ascii", "ignore").lower() if m else None


def decode_bytes(raw: bytes, prefer: str | None = None) -> Decoded:
    """Decode with the declared encoding when it works, else try the candidate list.

    Raises ValueError when nothing decodes: never silently substitute U+FFFD, because
    a mojibake chapter downstream becomes a translation that looks fluent and is wrong.
    """
    declared = sniff_declared(raw)
    order: list[str] = []
    for enc in (prefer, declared, *CANDIDATES):
        if enc and enc.lower() not in [o.lower() for o in order]:
            order.append(enc.lower())
    for enc in order:
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError, LookupError:
            continue
        return Decoded(
            text=text,
            encoding=enc,
            declared=declared,
            was_utf8=enc == "utf-8",
            replacement_chars=text.count("\ufffd"),
        )
    raise ValueError(f"undecodable bytes (tried {', '.join(order)})")
