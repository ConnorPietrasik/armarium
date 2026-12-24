"""Retranslating a novel from its scraped source: every derived byte and the whole library
go, the novel's work state starts fresh, and every chapter with stored text is re-queued.

It is the operator's door for a book whose translations and library must start over — a
new naming policy, a style that no longer fits the book — without paying the scrape again.
The state, error, progress and last poll go with the rest: what the old queue owed for
chapters with no stored source yet (a scrape, an adapter draft) is re-queued fresh, ready
and un-delayed, never preserved in the state it ended in.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from app import jobs, metadata, repo
from app.db import DB
from app.env import Config, apply_env_file
from app.library.layout import Library, root_for
from app.library.layout import at as library_at
from app.store import Store

# The store kinds that hold *derived* bytes: the translations, what the agents were shown,
# what they answered, and the evidence it left. The source kinds (raw, txt, bulk) and the
# site's knowledge (adapters and its evidence) never move.
DERIVED_KINDS = ("translations", "agent_jobs", "agent_events", "model_output")


class RetranslateError(Exception):
    """Why this novel cannot be retranslated *right now*, in words the operator can act on."""

    def __init__(self, message: str, *, status: int = 409) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _library_dir(novel, novel_id: int, library_base: Path | str) -> Path | None:
    """The novel's own library directory under the base, or None when the rule does not hold."""
    if not str(library_base or "").strip():
        return None
    base = Path(library_base).expanduser().resolve()
    try:
        recorded = novel["library_path"] or ""
    except IndexError:
        recorded = ""
    lib = library_at(base, novel_id, title=novel["title"] or "", recorded=recorded)
    root = lib.root.resolve()
    if root.parent != base or not root.name.startswith(f"{int(novel_id)}-"):
        return None
    return root if root != base else None


# Work the old queue owed that a fresh start still owes: a `scrape` job fetching chapters
# with no stored source yet (a poll only fetches numbers past the max stored, so a gap
# below it would never come back), and an adapter job drafting the site's adapter.
# These are re-queued fresh — ready, with attempts and delays reset — never preserved
# in the state they ended in: a parked scrape after a block is a fresh attempt, not a
# preserved failure. Everything else re-derives from the translate jobs the act queues,
# or is recreated by the poll schedule (`last_poll` is cleared, so a poll is due at once).
OWED_JOB_TYPES = ("scrape", "adapter_draft", "adapter_review")


def retranslate_novel(db: DB, store: Store, novel_id: int, *, library_base: Path | str = "") -> dict:
    novel = repo.get_novel(db, novel_id)
    if novel is None:
        raise RetranslateError("no such novel", status=404)
    if novel["archived"]:
        raise RetranslateError("novel is archived: un-archive it to retranslate it")
    if not str(library_base or "").strip():
        raise RetranslateError("no library base configured: the act wipes the library, so it needs one to wipe")
    lib = _library_dir(novel, novel_id, library_base)
    if lib is None:
        # The recorded `library_path` wins over the base wherever it points (`layout.at`),
        # so a moved ARMARIUM_LIBRARY/ARMARIUM_STORE leaves it outside the base and the
        # wipe cannot safely find the novel's own directory. Refuse rather than delete
        # the index and leave the files behind.
        try:
            recorded = novel["library_path"] or ""
        except IndexError:
            recorded = ""
        raise RetranslateError(
            f"novel {novel_id}'s library_path ({recorded or 'unset'}) is not a directory named"
            f" {int(novel_id)}-* directly under the library base: move the library back under"
            " the base (or fix the recorded path) and retry, so the wipe deletes the right files"
        )
    library_files = len([f for f in lib.rglob("*") if f.is_file()]) if lib.is_dir() else 0

    # One transaction for the rows *and* the re-queue, under a hold: the in-flight check
    # is re-done inside it, so a claim landing between the check and the delete cannot
    # slip past, and a failure after commit leaves chapters `extracted` with jobs queued
    # — never rows wiped with nothing re-queued. The novel goes to `paused` (a held
    # state: the claim gate and every handler hold its chapter, scrape and metadata
    # work) and the filesystem wipes run under that hold, so no worker can claim into a
    # half-wiped store or library; the final state is set only once the wipe is done.
    # A failure in the wipe leaves the novel held with its jobs queued, and a retry
    # re-runs the act — idempotent, not a stranded novel.
    with db.write_transaction():
        novel = repo.get_novel(db, novel_id)
        if novel is None:
            raise RetranslateError("no such novel", status=404)
        if novel["archived"]:
            raise RetranslateError("novel is archived: un-archive it to retranslate it")
        claimed = int(db.conn.execute("select count(*) from jobs where novel_id = ? and state = 'claimed'", (novel_id,)).fetchone()[0])
        dispatched = int(
            db.conn.execute("select count(*) from agent_runs where novel_id = ? and state = 'dispatched'", (novel_id,)).fetchone()[0]
        )
        if claimed or dispatched:
            raise RetranslateError(
                f"novel {novel_id} still has work in flight ({claimed} claimed job(s), {dispatched} "
                "dispatched agent run(s) awaiting an answer): retranslating would delete the rows a worker is about to "
                "write into. Pause the novel to hold its work and let the in-flight runs drain (minutes), "
                "or restart the worker to hand its claims back."
            )
        chapters = [dict(r) for r in db.conn.execute("select * from chapters where novel_id = ?", (novel_id,))]
        requeued = [c for c in chapters if c["current_revision"]]
        translations = int(
            db.conn.execute(
                "select count(*) from translations where chapter_id in (select id from chapters where novel_id = ?)",
                (novel_id,),
            ).fetchone()[0]
        )
        runs = int(db.conn.execute("select count(*) from agent_runs where novel_id = ?", (novel_id,)).fetchone()[0])
        marks = ",".join("?" for _ in OWED_JOB_TYPES)
        owed = [
            (str(r["type"]), r["payload_json"])
            for r in db.conn.execute(
                f"select type, payload_json from jobs where novel_id = ? and state in ('ready', 'failed', 'parked')"
                f" and type in ({marks}) order by id",
                (novel_id, *OWED_JOB_TYPES),
            )
        ]
        stored_numbers = {int(c["number"]) for c in chapters if c["current_revision"] and c["number"] is not None}
        # Scrape jobs merge into one: `enqueue` keeps a single ready scrape per novel, so
        # distinct chapter sets are unioned into the first kept payload, and an unscoped
        # (bulk) scrape supersedes any scoped one, since it fetches everything. An unscoped
        # scrape is always kept: it is the only discovery path for chapters with no row
        # yet, and a poll only fetches numbers past the max stored (never for a complete
        # novel), so dropping it on the strength of the rows present would strand them.
        # One fresh adapter job per type: `enqueue` keeps a single ready row per
        # (type, novel), so a duplicate owed job would otherwise be first-wins —
        # the stale round surviving over the newer one. `owed` is ordered by id,
        # so overwriting keeps the newest payload for each type.
        fresh_by_type: dict[str, dict] = {}
        scrape_payload: dict | None = None
        scrape_chapters: set[int] = set()
        scrape_unscoped = False
        adapter_owed = False
        for job_type, payload_json in owed:
            payload = json.loads(payload_json or "{}")
            if job_type == "scrape":
                wanted = [int(n) for n in (payload.get("chapters") or []) if isinstance(n, (int, float)) and not isinstance(n, bool)]
                if wanted:
                    unstored = [n for n in wanted if n not in stored_numbers]
                    if not unstored or scrape_unscoped:
                        continue
                    if scrape_payload is None:
                        scrape_payload = dict(payload)
                    scrape_chapters.update(unstored)
                elif scrape_payload is None or not scrape_unscoped:
                    scrape_payload = dict(payload)
                    scrape_chapters = set()
                    scrape_unscoped = True
                continue
            fresh_by_type[job_type] = payload
            adapter_owed = True
        fresh: list[tuple[str, dict]] = list(fresh_by_type.items())
        if scrape_payload is not None:
            if not scrape_unscoped:
                scrape_payload["chapters"] = sorted(scrape_chapters)
            fresh.append(("scrape", scrape_payload))
        # A fresh start, not a step over a decision: the old state, error, progress and
        # last poll go, so a poll is due. The final state is set after the wipe
        # (`drafting` only when an adapter job still owns the novel); until then the
        # re-queued work sits under the `paused` hold.
        final_state = "drafting" if adapter_owed else "scraping"
        db.write("delete from agent_runs where novel_id = ?", (novel_id,))
        # The `current_translation` pointer goes first for every chapter, revision or
        # not: it has no delete action, so the translation rows refuse to leave until
        # it is cleared. Chapters with stored source go back to `extracted`; the rest
        # go back to `discovered`, the state they were created in, with their failure
        # cleared — no chapter keeps the old queue's trash.
        db.write(
            "update chapters set state = case when current_revision is not null then 'extracted' else 'discovered' end,"
            " current_translation = null, failure_reason = null where novel_id = ?",
            (novel_id,),
        )
        db.write("delete from translations where chapter_id in (select id from chapters where novel_id = ?)", (novel_id,))
        db.write("delete from metadata_translations where novel_id = ?", (novel_id,))
        db.write("delete from library_index where novel_id = ?", (novel_id,))
        db.write("delete from jobs where novel_id = ?", (novel_id,))
        db.write(
            "update novels set state = 'paused', error = null, progress = null, last_poll = null where id = ?",
            (novel_id,),
        )
        queued = 0
        for ch in requeued:
            if (
                jobs.enqueue(
                    db, "translate", novel_id=novel_id, chapter_id=int(ch["id"]), payload={"revision": int(ch["current_revision"])}
                )
                is not None
            ):
                queued += 1
        for job_type, payload in fresh:
            jobs.enqueue(db, job_type, novel_id=novel_id, payload=payload)
        # The stored English title, synopsis and chapter titles went with the translations: the act
        # re-queues them, or a 完结 novel (which never polls again) would keep its source-language
        # title until a human found the Redo button.
        metadata_queued = metadata.enqueue_metadata(db, novel_id, force=True) is not None

    store_wipe = store.purge_novel(novel_id, kinds=DERIVED_KINDS)
    if lib.is_dir():
        shutil.rmtree(lib)
    # The directory is gone: `ensure` re-seeds it, which is what a fresh `style.md` is.
    # `lib` is the guarded path under the base, never the recorded one.
    Library(int(novel_id), lib).ensure()

    # The wipe is done: release the hold, so the re-queued work is claimable at once.
    # Only if the hold is still in force — a resume landing in the window has already
    # released it and must not be clobbered back.
    db.changed("update novels set state = ? where id = ? and state = 'paused'", (final_state, novel_id))
    row = repo.get_novel(db, novel_id)
    if row is not None:
        final_state = str(row["state"])

    db.event(
        "retranslate",
        f"retranslated from source: {len(requeued)} chapter(s) back to extracted, {translations} translation(s), "
        f"{runs} run(s) and {library_files} library file(s) wiped, {queued} translate job(s) queued",
        novel_id,
    )
    return {
        "ok": True,
        "novel_id": novel_id,
        "title": str(novel["title"] or ""),
        "chapters": len(requeued),
        "queued": queued,
        "translations": translations,
        "runs": runs,
        "library_files": library_files,
        "store_files": store_wipe["files"],
        "store_bytes": store_wipe["bytes"],
        "state": final_state,
        "metadata_queued": metadata_queued,
        "kept": [
            "the scraped source: raw and extracted bytes, the revisions, the chapter list",
            "the site's adapter and pacing",
            "the event log",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m app.retranslate")
    ap.add_argument("--novel", type=int, required=True, help="the novel to retranslate from its scraped source")
    args = ap.parse_args(argv)
    cfg = Config.from_env()
    if not cfg.db_path:
        print("ARMARIUM_DB is not set: the novel lives beside its store", file=sys.stderr)
        return 2
    if not cfg.store_root:
        print("ARMARIUM_STORE is not set: the retranslate wipes the store's derived bytes", file=sys.stderr)
        return 2
    db = DB.open(cfg.db_path)
    store = Store.open(cfg.store_root)
    try:
        out = retranslate_novel(db, store, args.novel, library_base=root_for(cfg))
    except RetranslateError as e:
        print(e.message, file=sys.stderr)
        return 1
    print(
        f"novel {out['novel_id']} ({out['title'][:60] or 'untitled'}): {out['chapters']} chapter(s) re-queued "
        f"({out['queued']} job(s)), {out['translations']} translation(s) + {out['runs']} run(s) wiped, "
        f"{out['library_files']} library file(s) + {out['store_files']} object(s) deleted, state {out['state']}"
    )
    return 0


if __name__ == "__main__":
    apply_env_file()
    raise SystemExit(main())
