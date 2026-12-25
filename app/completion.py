"""Whether the site's own status words say the book is finished.

One vocabulary, read by both ends: the guest turns it into `NovelMeta.complete` and the app reads the
same words back off the status it stores, so neither end can ignore what the other read.
"""

from __future__ import annotations

import re

#: The words a site uses to say a book is done. AGENTS.md rule 4 names 完结, 完本, 已完成, `completed`
#: and `finished` of these; 完結 and 大結局 are their traditional shapes, 全本 another shelf label for
#: the same claim. Matched as substrings, so 已完结 rides on 完结 and 已完結 on 完結.
COMPLETED_STATUSES = ("完结", "完結", "完本", "已完成", "大结局", "大結局", "全本", "completed", "finished")

#: The claim turned around: a status that says the book is still running settles it too, so a flag
#: read by a guest on another vocabulary cannot freeze a serial. `incomplete` is the not-done claim
#: in the same direction.
ONGOING_STATUSES = ("连载中", "更新中", "连载", "ongoing", "in progress", "incomplete")

_COMPLETION = re.compile("|".join(re.escape(word) for word in COMPLETED_STATUSES), re.I)
_ONGOING = re.compile("|".join(re.escape(word) for word in ONGOING_STATUSES), re.I)

# A negation read against the word says the opposite: 未完结 is a serial, `unfinished` is not
# `finished`. Chinese negation sits against the word (a single character, or a phrase like 没有 /
# 不是 / 不曾), and an English `not`/`never`/`un`/`non` anywhere before the word negates it too.
# What is left — a mention with no negation to read — is taken at face value: erring toward
# complete only costs the operator a mark-incomplete, while erring the other way polls for ever.
_NEGATION = re.compile(r"[未不没沒無无非冇]\s*$", re.I)
_NEGATION_PHRASE = ("没有", "不是", "不曾", "未曾", "并未", "並未")
_ENGLISH_NEGATION = re.compile(r"\b(?:not|never|non|un)\b", re.I)


def _negated(prefix: str) -> bool:
    return bool(_NEGATION.search(prefix)) or prefix.rstrip().endswith(_NEGATION_PHRASE) or bool(_ENGLISH_NEGATION.search(prefix))


def completion(status: str | None) -> bool | None:
    """True or False when the status settles it, None when the status says nothing about completion.

    None is a status carrying a word from neither vocabulary — 暂停, `Hiatus` — and a blank one.
    """
    text = (status or "").strip()
    if not text:
        return None
    said = [not _negated(text[: hit.start()]) for hit in _COMPLETION.finditer(text)]
    if said:
        return any(said)
    return False if _ONGOING.search(text) else None
