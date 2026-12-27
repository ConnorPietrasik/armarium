"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const view = () => $("#view");

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v);  // text only: there is no markup path here, by contract gate
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: opts.body ? { "content-type": "application/json" } : {},
    method: opts.method || (opts.body ? "POST" : "GET"),
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    const reason = (data && data.error) || (data && data.reason) ||
      (typeof data === "string" ? data.slice(0, 200) : res.statusText);
    throw new Error(`${res.status} ${reason}`);
  }
  return data;
}

const pct = (n, d) => (d ? Math.round((100 * n) / d) : 0);
const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "—");

const chip = (state) => h("span", { class: `chip ${state || ""}` }, state || "—");

function progress(novel) {
  const p = novel.progress || {};
  const total = p.total || 0;
  const seg = (cls, n) => (n ? h("i", { class: cls, style: `width:${pct(n, total)}%` }) : null);
  return h("div", {},
    h("div", { class: "bar-track" },
      seg("fill-final", p.final), seg("fill-stalled", p.stalled),
      seg("fill-rejected", p.rejected), seg("fill-queued", total - (p.final || 0) - (p.stalled || 0) - (p.rejected || 0))),
    h("div", { class: "muted small", style: "margin-top:4px" },
      `${p.final || 0}/${total} translated`,
      p.stalled ? ` · ${p.stalled} need a reader` : "",
      p.rejected ? ` · ${p.rejected} rejected` : "",
      p.extracted ? ` · ${p.extracted} queued` : ""));
}

function eventsPanel(events) {
  return h("div", { class: "panel" },
    (events || []).length
      ? events.map((e) => h("div", { class: "evt" },
          h("b", {}, e.type), " ", e.message,
          h("span", { class: "muted small" }, `  ${when(e.created_at)}`)))
      : h("span", { class: "muted" }, "nothing logged yet"));
}

async function render(fn) {
  stopDrainWatch();
  const node = view();
  node.replaceChildren(h("p", { class: "muted" }, "loading…"));
  try {
    node.replaceChildren(await fn());
  } catch (e) {
    node.replaceChildren(h("p", { class: "err" }, `could not load: ${e.message}`));
  }
}

/* --- the update's hold on the queue ----------------------------------------- */

/* A drain stops every loop from claiming while the loops go on beating and the jobs go on waiting,
   which is exactly what a queue that has stopped looks like. The panel therefore has to say the hold
   is there, and how much of it is left — otherwise the first thing an operator sees during an update
   is a queue that appears to have died.

   The countdown re-reads /api/queue on its own timer and replaces this one node, rather than
   re-rendering the page: Operations is where the model router is typed into, and a view that redraws
   itself under the keyboard is worse than one that is a few seconds stale. */

let drainWatch = null;

function stopDrainWatch() {
  if (drainWatch) clearTimeout(drainWatch);
  drainWatch = null;
}

const humanWait = (s) => {
  const total = Math.max(1, Math.round(s));
  if (total < 90) return `${total}s`;
  if (total < 3600) return `${Math.floor(total / 60)}m`;
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  return mins ? `${hours}h ${mins}m` : `${hours}h`;
};

function drainBody(d) {
  const left = d.left_s === null || d.left_s === undefined ? null : d.left_s;
  return h("div", { class: "drain" },
    h("div", {},
      h("b", {}, "Queue held — an update is draining it"),
      " ", h("span", { class: "muted" }, "no new work is dispatched while the runs already out are posted back")),
    h("div", { class: "muted small", style: "margin-top:4px" },
      "Chapters wait; the loops are still alive, and the work runs again once the update finishes. ",
      "This is not a fault."),
    // The expiry is the hold's backstop (the wait plus an hour of slack), not an ETA for the update.
    // Calling it one would have an operator waiting on a number that means something else.
    h("div", { class: "muted small", style: "margin-top:2px" },
      left === null ? "" : `The hold expires on its own in about ${humanWait(left)} — a backstop for an update that was killed, not an estimate. `,
      d.by ? `Set by ${d.by}. ` : "",
      "To let the queue go now: ", h("code", {}, "python -m app.drain --release")));
}

function drainBanner(q) {
  const d = q.drain;
  if (!d || !d.held) return null;
  const box = h("div", { id: "drain-banner" }, drainBody(d));
  const stop = () => {
    if (drainWatch) clearTimeout(drainWatch);
    drainWatch = null;
  };
  const tick = () => {
    drainWatch = setTimeout(async () => {
      drainWatch = null;
      const live = document.getElementById("drain-banner");
      // Gone means navigated away. A *different* banner means a newer render replaced this one, and
      // this closure's timer is not the one that belongs to it.
      if (!live || live !== box) return;
      try {
        const fresh = await api("/api/queue");
        const still = document.getElementById("drain-banner");
        if (!still || still !== box) return;
        if (!fresh.drain || !fresh.drain.held) {
          // The update finished. Take the banner away rather than empty it, and stop watching.
          still.remove();
          stop();
          return;
        }
        still.replaceChildren(drainBody(fresh.drain));
        tick();
      } catch {
        // A missed poll is not worth a broken page, and not worth stopping either: the hold is
        // still held until something says otherwise. But a banner that is gone or replaced while
        // the poll was in flight must not reschedule this closure's timer either.
        if (document.getElementById("drain-banner") !== box) return;
        tick();
      }
    }, 20000);
  };
  tick();
  return box;
}

/* --- library --------------------------------------------------------------- */

async function library() {
  const showArchived = location.hash.includes("archived=1");
  const novels = await api("/api/novels" + (showArchived ? "?archived=1" : ""));
  const form = h("form", {
    class: "row",
    onsubmit: async (ev) => {
      ev.preventDefault();
      const url = $("#add-url").value.trim();
      const out = $("#add-out");
      out.textContent = "probing through the scraper VM…";
      try {
        const r = await api("/api/novels", { body: { url } });
        const bits = [`added #${r.novel_id}`];
        if (r.probe_error) bits.push(`the probe failed: ${r.probe_error}`);
        else if (r.probe) bits.push(`${r.probe.chapters} chapter(s), bulk fetch queued`);
        else if (r.adapter && r.adapter.state === "drafting")
          bits.push(`nothing can read ${r.adapter.host} yet — an adapter is being drafted as `
            + `${r.adapter.site_id}, and this novel waits for a second model to accept it`);
        else bits.push("recorded, not probed");
        out.textContent = bits.join(" — ");
        out.className = "muted small";
        $("#add-url").value = "";
        setTimeout(() => route(), 900);
      } catch (e) { out.textContent = e.message; }
    },
  },
    h("input", { id: "add-url", placeholder: "https://site/read/27965/2.html", required: "" }),
    h("button", {}, "Add novel"),
    h("span", { class: "muted small" }, "the first fetch is one whole-novel TXT, not 61 page loads"),
  );

  return h("section", {},
    h("h1", {}, "Library"),
    h("p", { class: "muted" },
      `${novels.length} novel(s)` + (showArchived ? " — the archived shelf. " : ". ") +
      `A rename re-renders stored text into a new object and moves the pointer; ` +
      `what a model wrote is never thrown away.`),
    form, h("div", { id: "add-out", class: "muted small" }),
    h("label", { class: "muted small", style: "display:flex;gap:6px;align-items:center;margin-top:8px" },
      h("input", {
        type: "checkbox", checked: showArchived ? "" : null,
        onchange: (ev) => { location.hash = ev.target.checked ? "#/library?archived=1" : "#/library"; },
      }),
      "show archived (an archived novel is off the shelf: not polled, no work runs for it, still readable)"),
    h("div", { class: "grid", style: "margin-top:14px" },
      novels.map((n) => h("a", { class: "card novel", href: `#/novel/${n.id}` },
        h("div", { class: "tile" }, (n.title_en || n.title || "?").slice(0, 1)),
        h("div", { style: "min-width:0;flex:1" },
          h("h3", {}, n.title_en || n.title || n.url),
          h("div", { class: "who" }, n.author_en || n.author || "unknown author", " · ", n.status || "—",
            n.complete ? " · 已完结" : ""),
          h("div", { style: "display:flex;gap:6px;align-items:center;margin-bottom:6px" },
            chip(n.state),
            n.archived ? h("span", { class: "chip" }, "archived") : null,
            n.new_chapters
              ? h(
                  "span",
                  { class: "chip new", title: `${n.new_chapters} chapter(s) arrived since you last looked at this novel` },
                  `${n.new_chapters} new`,
                )
              : null,
            n.alert === "flag"
              ? h("span", { class: "chip flag small", title: n.error }, "flag")
              : n.alert
                ? h("span", { class: "err small", title: n.error }, "error")
                : null),
          progress(n),
          h("div", { class: "muted small", style: "margin-top:4px" },
            `${(n.tokens_in || 0) + (n.tokens_out || 0)} tokens counted`,
            n.complete ? " · not polled" : ` · last poll ${when(n.last_poll)}`))))));
}

/* --- novel ---------------------------------------------------------------- */

const TABS = ["chapters", "library", "notes", "anomalies", "activity"];

async function purgeNovel(id, title) {
  let s;
  try { s = await api(`/api/novels/${id}/space`); } catch (e) { alert(e.message); return; }
  const mb = (s.bytes / 1048576).toFixed(1);
  const byKind = Object.entries(s.by_kind || {})
    .filter(([, b]) => b > 0)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3)
    .map(([k, b]) => `${k} ${(b / 1048576).toFixed(1)} MB`)
    .join(", ");
  const lines = [
    `Delete “${title}” from disk?`,
    "",
    `${mb} MB gone: ${s.chapters} chapter(s), ${s.store_files} stored object(s) (${byKind || "nothing in the store"}),`,
    `plus ${s.library_files} library file(s) — the cast cards, which are hand-written and exist nowhere else.`,
    "",
    "Kept: the site's adapter and the site's pacing ledger. Un-archiving cannot bring this back.",
    "",
    "Type the novel's id to confirm.",
  ].join("\n");
  const typed = window.prompt(lines, "");
  if (typed === null) return;
  if (typed.trim() !== String(id)) { alert(`type “${id}” to delete it, or nothing to leave it alone`); return; }
  try {
    const r = await api(`/api/novels/${id}`, { method: "DELETE" });
    alert(`deleted: ${(r.bytes / 1048576).toFixed(1)} MB reclaimed, ${r.files} file(s) removed`);
    location.hash = "#/library?archived=1";
  } catch (e) { alert(e.message); }
}

async function retranslateNovel(id, title) {
  const lines = [
    `Retranslate “${title}” from its scraped source?`,
    "",
    "Wiped: every translation, finding and run, the stored English title/synopsis, and the whole library — the cast cards are hand-written and exist nowhere else,",
    "and style.md comes back as the fresh seed. Re-queued: every chapter that has stored source, and the metadata.",
    "",
    "Kept: the raw and extracted bytes, the site's adapter. Nothing is scraped again.",
  ].join("\n");
  if (!window.confirm(lines)) return;
  try {
    const r = await api(`/api/novels/${id}/retranslate`, { method: "POST" });
    alert(
      `re-queued ${r.queued} chapter(s); wiped ${r.translations} translation(s), ${r.runs} run(s), ` +
        `${r.library_files} library file(s), ${r.store_files} stored object(s)`
    );
    location.hash = "#/library";
  } catch (e) { alert(e.message); }
}

async function novel(id, tab = "chapters") {
  const n = await api(`/api/novels/${id}`);
  const chapters = n.chapters.filter((c) => c.kind === "chapter");
  const body = h("div", {});
  // Looking at the shelf is what retires the badge, so the count this page renders is the one from
  // before that: the library already cleared it.
  api(`/api/novels/${id}/seen`, { method: "POST" }).catch(() => {});

  const show = async (which) => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === which));
    body.replaceChildren(await tabBody(which, n, chapters));
    location.hash = `#/novel/${id}${which === "chapters" ? "" : "/" + which}`;
  };

  // Re-fetch the whole page: `show` re-renders the tab from the `n` captured above,
  // so a state change (pause/resume) would leave the header chip showing the old state.
  const refresh = async () => {
    view().replaceChildren(await novel(id, tab));
  };

  const node = h("section", {},
    h("div", { style: "display:flex;gap:12px;align-items:baseline;flex-wrap:wrap" },
      h("h1", {}, n.title_en || n.title || n.url), chip(n.state),
      h("div", { class: "spacer" }),
      !n.archived && n.state !== "drafting" && n.state !== "paused" ? h("button", {
        class: "mini",
        title: "a person's stop: the novel's work is no longer claimed, so in-flight runs drain and nothing new is dispatched; Re-queue failed work resumes it",
        onclick: async () => {
          try {
            const r = await api(`/api/novels/${id}/pause`, { method: "POST" });
            alert(`paused: ${r.held} job(s) held from the queue, in-flight runs still drain`);
            await refresh();
          } catch (e) { alert(e.message); }
        },
      }, "Pause") : null,
      n.complete && !n.archived ? h("button", {
        class: "mini",
        title: "the site's status read as finished but the book is still running: clear the verdict and poll again",
        onclick: async () => {
          try {
            await api(`/api/novels/${id}/mark-incomplete`, { method: "POST" });
            await refresh();
          } catch (e) { alert(e.message); }
        },
      }, "Mark incomplete") : null,
      !n.archived && n.state !== "drafting" ? h("button", {
        class: "mini",
        onclick: async () => {
          try {
            const r = await api(`/api/novels/${id}/resume`, { method: "POST" });
            alert(`re-queued ${r.requeued} job(s)`);
            await refresh();
          } catch (e) { alert(e.message); }
        },
      }, "Re-queue failed work") : null,
      !n.archived ? h("button", {
        class: "mini",
        title: "retranslate the title, author, synopsis and chapter titles, even when unchanged",
        onclick: async () => {
          try {
            await api(`/api/novels/${id}/metadata/redo`, { method: "POST" });
            alert("metadata retranslation queued");
          } catch (err) { alert(err.message); }
        },
      }, "Redo metadata") : null,
      !n.archived ? h("button", {
        class: "mini danger",
        title: "wipe every translation, finding, run and the whole library (style.md re-seeded); the scraped source stays, every stored chapter is re-queued",
        onclick: () => retranslateNovel(id, n.title || n.url),
      }, "Retranslate from source") : null,
      h("button", {
        class: "mini",
        onclick: async () => {
          const r = await api(`/api/novels/${id}/archive`, { method: "POST", body: { archived: !n.archived } });
          show(tab);
          if (r.archived) location.hash = "#/library";
        },
      }, n.archived ? "Put back on the shelf" : "Archive"),
      n.archived ? h("button", {
        class: "mini danger",
        onclick: () => purgeNovel(id, n.title || n.url),
      }, "Delete from disk") : null),
    h("div", { class: "muted" }, n.author_en || n.author, " · ", n.status, " · ", h("a", { href: n.url }, "source")),
    n.archived ? h("p", { class: "chip" }, "archived — off the shelf: not polled, no work runs for it, still readable") : null,
    n.error ? h("p", { class: n.alert === "flag" ? "warn" : "err" }, n.error) : null,
    h("div", { style: "margin:10px 0;max-width:520px" }, progress(n)),
    (n.synopsis_en || n.synopsis) ? h("p", { class: "muted", style: "max-width:70ch" }, n.synopsis_en || n.synopsis) : null,
    h("div", { class: "kv", style: "margin:12px 0" },
      h("div", {}, "chapters"), h("div", {}, `${chapters.length}` + (n.chapters.length > chapters.length ? " (+front matter)" : "")),
      h("div", {}, "bulk TXT"), h("div", {}, n.bulk_sha256 ? `${n.bulk_bytes} bytes, sha256 ${n.bulk_sha256.slice(0, 16)}…` : "not stored"),
      h("div", {}, "reading at"), h("div", {}, n.last_read_number ? `chapter ${n.last_read_number}` : "never"),
      h("div", {}, "last poll"), h("div", {}, n.complete ? "完结: never polled again" : when(n.last_poll)),
      h("div", {}, "tokens"), h("div", {}, `${n.tokens_in || 0} in / ${n.tokens_out || 0} out (counted, never enforced)`)),
    h("div", { class: "tabs" },
      TABS.map((t) => h("button", { "data-tab": t, onclick: () => show(t) }, t))),
    body);

  await show(TABS.includes(tab) ? tab : "chapters");
  return node;
}

async function tabBody(which, n, chapters) {
  if (which === "chapters") {
    if (!chapters.length) return h("p", { class: "muted" }, "no chapters recorded — the scrape has not come back yet");
    return h("div", { class: "chapters" },
      chapters.map((c) => h("a", { href: `#/read/${c.id}` },
        h("span", { class: "t" }, `${c.number ?? "?"}. ${c.title_en || c.title || "untitled"}`), chip(c.state),
        c.failure_reason ? h("span", { class: `why ${c.state}` }, c.failure_reason) : null)));
  }

  if (which === "library") {
    const lib = await api(`/api/novels/${n.id}/library`);
    const style = h("textarea", { rows: 7, style: "width:100%;font-family:inherit" }, lib.style);
    const questions = h("textarea", { rows: 5, style: "width:100%;font-family:inherit" }, lib.open_questions);
    const saveText = (name, ta) => async () => {
      try {
        await api(`/api/novels/${n.id}/library/text`, { method: "PUT", body: { name, text: ta.value } });
        alert("saved " + name);
      } catch (err) { alert(err.message); }
    };
    return h("div", {},
      h("p", { class: "muted small" },
        "The cast as files: ", h("code", {}, lib.path),
        ". Fields you tick below are decided — agents read them and may not write them. Their prose " +
        "replaces a section (" + lib.agent_slots.join(", ") + "); a section runs long past about " +
        lib.slot_words + " words, which is a hint to trim, not a limit."),
      lib.broken.length
        ? h("p", { class: "err" }, "unreadable entries: " + lib.broken.join(" · "))
        : null,
      h("div", { class: "row", style: "margin:8px 0" },
        h("button", {
          class: "mini",
          onclick: async () => {
            try {
              const r = await api(`/api/novels/${n.id}/library/rebuild`, { method: "POST" });
              alert(`${r.entries} entries in the index, ${r.broken.length} unreadable` +
                (r.stale_removed.length
                  ? "\nindex rows dropped for files that are gone: " + r.stale_removed.join(", ") : ""));
              novel(n.id, "library").then(view().replaceChildren);
            } catch (err) { alert(err.message); }
          },
        }, "rebuild the index from the files"),
        h("span", { class: "muted small" },
          `${lib.entries.length} entries on disk — the files are the truth, the index is a cache`)),
      addForm(n.id, lib.kinds),
      lib.entries.length
        ? h("div", {}, lib.entries.map((e) => entryBlock(n.id, e)))
        : h("p", { class: "muted" },
        "no entries yet — add one below; a drafting role may propose new names, and a proposal becomes an unlocked card"),
      h("h3", {}, "style.md"), style,
      h("button", { class: "mini", onclick: saveText("style.md", style) }, "Save style"),
      h("h3", {}, "open-questions.md"), questions,
      h("button", { class: "mini", onclick: saveText("open-questions.md", questions) }, "Save questions"));
  }

  if (which === "notes") {
    const notes = await api(`/api/novels/${n.id}/notes`);
    return h("table", {},
      h("tr", {}, ["ch.", "kind", "note"].map((t) => h("th", {}, t))),
      notes.length ? notes.map((x) => h("tr", {},
        h("td", { class: "num" }, x.chapter ?? "—"), h("td", {}, x.kind), h("td", {}, x.note)))
        : h("tr", {}, h("td", { colspan: 3, class: "muted" }, "no cultural notes yet")));
  }

  if (which === "anomalies") {
    const q = await api("/api/queue");
    const mine = q.jobs.filter((j) => j.novel_id === n.id && (j.state === "parked" || j.state === "failed"));
    const stalled = chapters.filter((c) => c.state === "stalled" || c.state === "rejected");
    return h("div", {},
      h("h2", {}, `chapters held for a human (${stalled.length})`),
      stalled.length ? h("table", {},
        h("tr", {}, ["#", "title", "state", ""].map((t) => h("th", {}, t))),
        stalled.map((c) => h("tr", {},
          h("td", { class: "num" }, c.number ?? "—"), h("td", {}, c.title_en || c.title || ""), chip(c.state),
          h("td", {}, h("a", { class: "mini", href: `#/read/${c.id}` }, "open")))))
        : h("p", { class: "muted" }, "none"),
      h("h2", {}, `parked or failed jobs (${mine.length})`),
      mine.length ? h("table", {},
        h("tr", {}, ["type", "ch.", "state", "why"].map((t) => h("th", {}, t))),
        mine.map((j) => h("tr", {},
          h("td", {}, j.type), h("td", { class: "num" }, j.chapter_number ?? "—"), chip(j.state),
          h("td", { class: "err" }, j.last_error || "—"))))
        : h("p", { class: "muted" }, "none"));
  }

  return eventsPanel(n.events);
}

function addForm(novelId, kinds) {
  const term = h("input", { placeholder: "明野 (the name in the book)", required: "" });
  const target = h("input", { placeholder: "Ming Ye (what the translation uses)", required: "" });
  const literal = h("input", { placeholder: "bright field (only if the target does not say it)" });
  const kind = h("select", {}, (kinds || []).map((k) => h("option", { value: k }, k)));
  return h("form", {
    class: "row",
    onsubmit: async (ev) => {
      ev.preventDefault();
      try {
        await api(`/api/novels/${novelId}/library`, {
          method: "POST",
          body: {
            term: term.value, target: target.value, literal: literal.value, kind: kind.value,
          },
        });
        novel(novelId, "library").then(view().replaceChildren);
      } catch (err) { alert(err.message); }
    },
  }, term, target, literal, kind, h("button", {}, "Add name"));
}

function entryBlock(novelId, e) {
  const editor = h("div", { class: "muted" }, "loading…");
  const open = async () => {
    if (editor.dataset.loaded) return;
    editor.dataset.loaded = "1";
    try {
      const full = await api(`/api/novels/${novelId}/library/${encodeURIComponent(e.slug)}`);
      editor.replaceChildren(entryEditor(novelId, full));
    } catch (err) {
      editor.replaceChildren(h("span", { class: "err" }, err.message));
    }
  };
  return h("details", { ontoggle: (ev) => ev.target.open && open() },
    h("summary", {},
      h("code", {}, e.term), " → ", e.target || "?",
      e.literal ? ` (lit. "${e.literal}")` : "",
      e.kind === "person" ? " · " + e.gender : e.kind ? " · " + e.kind : "",
      e.role ? " · " + e.role : "",
      e.locked.length ? " · decided: " + e.locked.join(", ") : "",
      h("span", { class: "muted small" }, ` · ${e.mentions} mention(s)` +
        (e.first_seen ? `, since ch ${e.first_seen}` : "")),
    ), editor);
}

function entryEditor(novelId, e) {
  const target = h("input", { size: 20, value: e.target, disabled: "" });
  const rename = async () => {
    const to = prompt(`Rewrite every occurrence of ${e.target || e.term} in this novel to:`);
    if (!to) return;
    try {
      const r = await api(`/api/novels/${novelId}/library/rename`, { body: { slug: e.slug, target: to } });
      alert(`re-rendered ${r.re_rendered.length} chapter(s), re-queued ${r.requeued.length}, ` +
        `${r.unchanged.length} without an occurrence\n` +
        `spellings replaced: ${(r.spellings || []).join(", ")}` +
        (r.annotations_dropped ? `\n${r.annotations_dropped} annotation(s) could not follow and were dropped` : ""));
      novel(novelId, "library").then(view().replaceChildren);
    } catch (err) { alert(err.message); }
  };
  const literal = h("input", { size: 24, value: e.literal || "", placeholder: "what the name means" });
  const kind = h("select", {},
    e.kinds.map((k) => h("option", { value: k, ...(e.kind === k ? { selected: "" } : {}) }, k)));
  const gender = h("select", {},
    ["unknown", "male", "female", "neutral"].map((g) => h("option", { value: g, ...(e.gender === g ? { selected: "" } : {}) }, g)));
  const role = h("input", { size: 16, value: e.role || "", placeholder: "role" });
  const aliases = h("input", { size: 28, value: (e.aliases || []).join(", "), placeholder: "what else the chapter calls them" });
  const body = h("textarea", { rows: 6, style: "width:100%;font-family:inherit" }, e.body || "");
  const keep = {};
  for (const f of e.lockable) keep[f] = h("input", { type: "checkbox", ...(e.locked.includes(f) ? { checked: "" } : {}) });
  const save = async () => {
    const edit = {
      target: target.value, literal: literal.value, kind: kind.value,
      gender: gender.value, role: role.value, body: body.value,
      aliases: aliases.value.split(",").map((a) => a.trim()).filter(Boolean),
      expect: e.sha256,
    };
    delete edit.target; // read-only above; Rename is the door that can move it
    edit.locked = e.lockable.filter((f) => keep[f].checked);
    try {
      const r = await api(`/api/novels/${novelId}/library/${encodeURIComponent(e.slug)}`,
        { method: "PUT", body: edit });
      alert(r.locked.length ? `saved: decided ${r.locked.join(", ")}` : "saved, nothing decided");
      novel(novelId, "library").then(view().replaceChildren);
    } catch (err) {
      alert(err.message);
    }
  };
  return h("div", {},
    h("div", { class: "row", style: "margin:6px 0" },
      h("label", {}, "target "), target,
      h("button", { class: "mini", title: "this is not just a field: the stored chapters are rewritten too",
                    onclick: rename }, "Rename…"),
      h("span", { class: "muted small" }, "renaming re-renders every stored chapter that spells it"),
      h("label", {}, " kind "), kind,
      h("label", {}, " gender "), gender,
      h("label", {}, " role "), role),
    h("div", { class: "row", style: "margin:6px 0" }, h("label", {}, "literal "), literal,
      h("span", { class: "muted small" }, "only when the target does not say it")),
    h("div", { class: "row", style: "margin:6px 0" }, h("label", {}, "aliases "), aliases),
    body,
    h("div", { class: "row", style: "margin:6px 0" },
      "decided (agents read, never write): ",
      e.lockable.map((f) => h("label", { style: "margin-right:10px" }, keep[f], " " + f)),
      h("button", { class: "mini", onclick: save }, "Save"),
      h("span", { class: e.over_budget ? "warn small" : "muted small" },
        ` ${e.words} words` + (e.over_budget ? ` (past the ${e.entry_words} a card usually needs)` : ""))));
}

const escapeRe = (t) => String(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

function keepSpans(text) {
  const re = /«([^«»\n]{1,80})»/g;
  const out = [];
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    const at = m[1].indexOf("→");
    if (at < 0) continue;
    const glyph = m[1].slice(0, at).trim();
    if (!glyph) continue;
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(noteSpan({ class: "kept", title: m[1].slice(at + 1).trim() }, glyph));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/* What a marked-up word says — a pinned name, or a glyph the translator kept. A pointer reads it
   as the `title`; a phone has no hover, so a tap opens the same text under the word. The note is a
   child of the prose, so a re-render takes it away with the page it was opened on. */
let openNote = null;

function closeNote() {
  if (!openNote) return;
  openNote.el.remove();
  openNote = null;
  document.removeEventListener("click", closeNote);
}

function tapName(ev, span) {
  ev.stopPropagation();
  const again = openNote && openNote.span === span;
  closeNote();
  if (again) return;
  const host = span.closest(".prose");
  if (!host) return;
  const el = h("div", { class: "name-note" }, span.getAttribute("data-note"));
  host.append(el);
  const box = host.getBoundingClientRect();
  const at = span.getBoundingClientRect();
  el.style.left = `${Math.max(0, Math.min(at.left - box.left, box.width - el.offsetWidth))}px`;
  el.style.top = `${at.bottom - box.top + 4}px`;
  openNote = { span, el };
  document.addEventListener("click", closeNote);
}

/* One marked-up word and the gloss it carries. With no gloss there is nothing to open, so the
   span stays plain rather than becoming a button that does nothing. */
function noteSpan(attrs, text) {
  const note = String(attrs.title || "");
  if (!note) return h("span", attrs, text);
  return h("span", {
    ...attrs,
    "data-note": note,
    role: "button",
    tabindex: "0",
    onclick: (ev) => tapName(ev, ev.currentTarget),
    onkeydown: (ev) => {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); tapName(ev, ev.currentTarget); }
    },
  }, text);
}

function nameSpans(text, names) {
  if (!text || !names || !names.length) return [text];
  const by = new Map(names.map((n) => [n.target, n]));
  const re = new RegExp(names.map((n) => escapeRe(n.target)).join("|"), "g");
  const out = [];
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    if (!m[0]) break;
    if (m.index > last) out.push(text.slice(last, m.index));
    const n = by.get(m[0]);
    const tip = [n.term, n.literal ? `literally "${n.literal}"` : null, n.role || null]
      .filter(Boolean).join(" · ");
    out.push(noteSpan({ class: "name", title: tip }, n.target));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/* --- reader ---------------------------------------------------------------- */

function paragraphs(text) {
  const out = [];
  let off = 0;
  for (const part of text.split(/\n\n+/)) {
    const at = text.indexOf(part, off);
    out.push({ text: part, start: at, end: at + part.length });
    off = at + part.length;
  }
  return out;
}

async function reader(chapterId) {
  const c = await api(`/api/chapters/${chapterId}`);
  const n = await api(`/api/novels/${c.novel_id}`);
  const sibs = n.chapters.filter((x) => x.kind === "chapter" && x.number !== null && x.number !== undefined);
  const mine = sibs.findIndex((x) => x.id === c.id);
  if (c.number !== null && c.number !== undefined) {
    api(`/api/novels/${c.novel_id}/read/${c.number}`, { method: "POST" }).catch(() => {});
  }

  const text = c.current_translation ? await api(`/api/translations/${c.current_translation}`) : "";
  const names = c.current_translation
    ? ((await api(`/api/translations/${c.current_translation}/names`).catch(() => null)) || {}).names || []
    : [];
  const paras = paragraphs(text);
  const hits = new Map();
  for (const a of c.annotations || []) {
    for (const [i, p] of paras.entries()) {
      if (a.span_end > p.start && a.span_start < p.end) hits.set(i, (hits.get(i) || []).concat(a));
    }
  }

  const proseBody = h("div", {});
  const paint = () => proseBody.replaceChildren(...paras.map((p, i) => {
    const mark = hits.get(i);
    const parts = keepSpans(p.text).flatMap((part) =>
      typeof part === "string" ? nameSpans(part, names) : [part]);
    return h("p", {
      class: (p.text.startsWith(">") ? "note " : "") + (mark ? "hit" : ""),
      title: mark ? mark.map((a) => `[${a.kind}] ${a.note}`).join("\n") : null,
    }, ...parts);
  }));
  paint();

  const prose = h("div", { class: "prose" },
    h("h2", {}, (c.number ? `${c.number}. ` : "") + (c.title_en || c.title || "untitled")),
    names.length
      ? h("div", { class: "muted small" },
          `hover or tap a pinned name for the source term and what it means (${names.length} in this chapter)`)
      : null,
    paras.length
      ? proseBody
      : h("p", { class: "muted" }, "no current translation — this chapter is " + c.state +
          (c.failure_reason ? `: ${c.failure_reason}` : "")));

  const aside = h("aside", {},
    h("div", { class: "panel" },
      h("div", { class: "kv" },
        h("div", {}, "state"), h("div", {}, chip(c.state)),
        h("div", {}, "revision"), h("div", {}, c.revision ? `#${c.revision.id} · ${c.revision.content_hash.slice(0, 12)}` : "—"),
        h("div", {}, "candidate"), h("div", {}, c.translation ? `#${c.translation.id} · ${c.translation.model}` : "—"),
        h("div", {}, "verdict"), h("div", {}, verdict(c.translation)),
        h("div", {}, "tokens"), h("div", {}, c.translation ? `${c.translation.tokens_in} in / ${c.translation.tokens_out} out` : "—"))),

    h("div", { class: "panel" },
      h("h2", { style: "margin-top:0" }, `annotations (${(c.annotations || []).length})`),
      (c.annotations || []).length
        ? h("ol", {}, c.annotations.map((a) => h("li", {},
            h("div", { class: "kind" }, a.kind), a.note)))
        : h("span", { class: "muted" }, "none")),

    h("div", { class: "panel" },
      h("h2", { style: "margin-top:0" }, `findings (${(c.findings || []).length})`),
      (c.findings || []).length
        ? h("ol", {}, c.findings.map((f) => h("li", {},
            h("div", { class: `kind ${f.resolved ? "muted" : "err"}` }, `${f.severity} ${f.kind} · ${f.resolved ? "resolved" : "open"}`),
            f.detail)))
        : h("span", { class: "muted" }, "the reviewer left nothing open")),

    h("div", { class: "panel" },
      h("h2", { style: "margin-top:0" }, "candidates"),
      h("table", {}, (c.history || []).map((t) => h("tr", {},
        h("td", { class: "num" }, `#${t.id}`),
        h("td", {}, chip(t.status)),
        h("td", { class: "muted small" }, `${t.model} · ${t.fix_rounds_used} fix round(s)`),
        h("td", {}, t.id === c.current_translation
          ? h("span", { class: "muted small" }, "current")
          : h("button", {
              class: "mini",
              onclick: async () => {
                await api(`/api/translations/${t.id}/current`, { method: "POST" });
                reader(chapterId).then(view().replaceChildren);
              },
            }, "make current")))))),

    h("div", { class: "panel runs-panel" },
      h("h2", { style: "margin-top:0" }, "agent runs"),
      h("button", { class: "mini", onclick: (ev) => showRuns(ev, chapterId) }, "show the runs"),
      h("div", { class: "runs" })),

    h("div", { class: "panel" },
      h("button", {
        class: "mini",
        onclick: async () => {
          await api(`/api/chapters/${chapterId}/retry`, { method: "POST" });
          alert("re-queued: the role runs again with the library as it now stands");
        },
      }, "re-translate"), " ",
      h("button", { class: "mini", onclick: (ev) => showRaw(ev, chapterId) }, "show scraped bytes")));

  return h("section", {},
    h("div", { class: "reader-bar" },
      h("a", { href: `#/novel/${c.novel_id}/chapters` }, n.title_en || n.title || "novel"),
      h("span", { class: "muted" }, "·"),
      mine > 0 ? h("a", { href: `#/read/${sibs[mine - 1].id}` }, "← prev") : h("span", { class: "muted" }, "← prev"),
      mine >= 0 && mine < sibs.length - 1
        ? h("a", { href: `#/read/${sibs[mine + 1].id}` }, "next →") : h("span", { class: "muted" }, "next →"),
      h("div", { class: "spacer" }),
      textSize(prose)),
    h("div", { class: "reader" }, prose, aside));
}

/* The prose size is this browser's preference, not the novel's: it is kept here, never in the db. */

const SIZE_KEY = "armarium.prose-px";
const SIZE_MIN = 14;
const SIZE_MAX = 26;
const SIZE_DEFAULT = 17.5;

function prosePx() {
  try {
    const saved = Number(localStorage.getItem(SIZE_KEY));
    return saved >= SIZE_MIN && saved <= SIZE_MAX ? saved : SIZE_DEFAULT;
  } catch {
    return SIZE_DEFAULT;
  }
}

function textSize(prose) {
  let px = prosePx();
  const readout = h("span", { class: "muted small" });
  const apply = (next) => {
    px = Math.min(SIZE_MAX, Math.max(SIZE_MIN, Math.round(next * 2) / 2));
    try {
      localStorage.setItem(SIZE_KEY, String(px));
    } catch {
      /* a browser that refuses to remember it still reads at this size */
    }
    prose.style.setProperty("--prose-px", `${px}px`);
    readout.textContent = `${px}px`;
  };
  apply(px);
  const step = (by) => h("button", { class: "mini", title: "prose size", onclick: () => apply(px + by) }, by > 0 ? "A+" : "A\u2212");
  return h("div", { class: "size" }, step(-1), readout, step(1));
}

function verdict(t) {
  if (!t || !t.reviewer_verdict_json) return h("span", { class: "muted" }, "—");
  try {
    const v = JSON.parse(t.reviewer_verdict_json);
    return h("span", {}, `${v.verdict} · completeness ${v.completeness_ratio}` +
      (v.blocking ? ` · ${v.blocking} blocking` : ""));
  } catch { return h("span", { class: "muted" }, "unparsed"); }
}

async function showRaw(ev, chapterId) {
  const host = $("#raw-host");
  if (host && host.textContent) { host.replaceChildren(); return; }
  const text = await api(`/api/chapters/${chapterId}/raw`);
  (host || ev.target.parentElement).replaceChildren(
    h("pre", { class: "raw" }, typeof text === "string" ? text : JSON.stringify(text)));
}

async function showRuns(ev, chapterId) {
  const panel = ev.target.closest(".panel");
  const box = panel.querySelector(".runs");
  ev.target.disabled = true;
  let runs = [];
  try {
    runs = (await api(`/api/chapters/${chapterId}/runs`)).runs || [];
  } catch (e) {
    box.replaceChildren(h("div", { class: "err small" }, e.message));
    return;
  }
  if (!runs.length) {
    box.replaceChildren(h("div", { class: "muted small" },
      "no agent run recorded for this chapter — nothing has ever been dispatched for it"));
    return;
  }
  box.replaceChildren(...runs.map((r) => h("details", { class: "run" },
    h("summary", {}, `${r.role} · ${r.state} · ${when(r.dispatched_at)}`),
    h("div", { class: "kv small" },
      h("div", {}, "tokens"), h("div", {}, `${r.tokens_in} in / ${r.tokens_out} out`
        + (r.reasoning_tokens ? ` (${r.reasoning_tokens} thinking)` : "")),
      h("div", {}, "run"), h("div", {}, String(r.job_id).slice(0, 12)),
      h("div", {}, "finished"), h("div", {}, when(r.finished_at))),
    r.reason ? h("div", { class: "err small" }, r.reason) : null,
    (r.problems || []).length
      ? h("ul", { class: "small" }, (r.problems || []).map((p) =>
          h("li", {}, typeof p === "string" ? p : `${p.kind}: ${p.detail}`)))
      : null,
    (r.files || []).length
      ? h("div", { class: "muted small" }, "returned: " + (r.files || []).map((f) => String(f)).join(", "))
      : null,
    h("div", { class: "small" }, (r.artifacts || []).length
      ? r.artifacts.map((a) => a.present
        ? h("button", { class: "mini", onclick: (e) => showArtifact(e, r.job_id, a) }, a.name)
        : h("span", { class: "muted small", title: a.path }, ` ${a.name} (not in the store) `))
      : h("span", { class: "muted small" }, "nothing kept in the store for this run")),
    h("div", { class: "artifact" }))));
}

async function showArtifact(ev, jobId, a) {
  const host = ev.target.closest("details").querySelector(".artifact");
  if (host.textContent) { host.replaceChildren(); return; }
  const text = await api(
    `/api/agent-runs/${encodeURIComponent(jobId)}/artifact?name=${encodeURIComponent(a.name)}`);
  host.replaceChildren(h("pre", { class: "raw" }, typeof text === "string" ? text : JSON.stringify(text)));
}

/* --- operations ------------------------------------------------------------ */

async function ops() {
  const [q, settings] = await Promise.all([api("/api/queue"), api("/api/settings")]);
  const counts = q.counts || {};
  const beat = q.worker_age_s === null || q.worker_age_s === undefined
    ? h("span", { class: "muted small" }, "no queue loop has reported a heartbeat")
    : q.worker_loops < q.worker_expected
      ? h("span", { class: "err" }, `${q.worker_loops} of ${q.worker_expected} queue loops are reporting`)
      : q.worker_age_s > q.worker_stale_s
        ? h("span", { class: "err" }, `queue loop last passed ${Math.round(q.worker_age_s)}s ago — it is stopped`)
        : h("span", { class: "muted small" }, `queue loop last passed ${Math.round(q.worker_age_s)}s ago`);

  const prov = settings.provider || {};
  const ROLES = ["translator", "reviewer", "fixer", "librarian", "adapter_drafter", "adapter_reviewer"];
  // Legacy rows (no `providers`) are synthesised as one `default` definition; saving writes the new shape.
  let defs = [];
  let roleAssign = {};
  if (prov.providers && typeof prov.providers === "object") {
    defs = Object.entries(prov.providers).map(([id, d]) => ({ id, ...(d || {}) }));
    roleAssign = prov.roles || {};
  } else {
    const baseDef = { id: "default", base_url: prov.base_url || "", model: prov.model || "",
      timeout_s: prov.timeout_s ?? 1800,
      retries: prov.retries ?? 3, context_window: prov.context_window || "", max_output_tokens: prov.max_output_tokens || "",
      extra_headers: prov.extra_headers || {}, extra_body: prov.extra_body || {},
      run_window: prov.run_window || null };
    defs = [baseDef];
    const derivedByUrl = {};
    for (const [role, entry] of Object.entries(prov.roles || {})) {
      if (typeof entry === "string") {
        roleAssign[role] = { provider: "default", model: entry };
        continue;
      }
      let pid = "default";
      const url = String(entry?.base_url || "").replace(/\/$/, "");
      if (url && url !== String(baseDef.base_url || "").replace(/\/$/, "")) {
        // A legacy role on its own base URL becomes a derived definition,
        // as the server-side migration does.
        pid = derivedByUrl[url] || role;
        if (!defs.some((d) => d.id === pid)) {
          derivedByUrl[url] = pid;
          defs.push({ ...baseDef, id: pid, base_url: url });
        }
      }
      roleAssign[role] = { provider: pid, model: entry?.model || "", max_output_tokens: entry?.max_output_tokens || "",
        context_window: entry?.context_window || "" };
    }
  }
  const numOrNull = (v) => (v === "" || v === null || v === undefined ? null : Number(v) || null);
  const jsonObj = (text, what) => {
    if (!String(text || "").trim()) return {};
    let parsed;
    try { parsed = JSON.parse(text); } catch { throw new Error(`${what} is not valid JSON`); }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error(`${what} must be a JSON object`);
    return parsed;
  };

  const f = {
    fix_rounds: h("input", { value: settings.fix_rounds ?? 4, type: "number" }),
    site_gap: h("input", { value: settings.site_request_gap_s ?? 240, type: "number" }),
    scrape_batch: h("input", { value: settings.scrape_batch ?? 50, type: "number" }),
    visit_budget: h("input", { value: settings.scrape_visit_budget_s ?? 3600, type: "number" }),
    quiet_on: h("input", { type: "checkbox", checked: (settings.quiet_window || {}).enabled !== false ? "" : null }),
    quiet_start: h("input", { value: (settings.quiet_window || {}).start ?? "09:00" }),
    quiet_mean: h("input", { value: ((settings.quiet_window || {}).mean_s ?? 32400) / 3600, type: "number" }),
    quiet_spread: h("input", { value: ((settings.quiet_window || {}).spread_s ?? 3600) / 3600, type: "number" }),
    quiet_jitter: h("input", { value: ((settings.quiet_window || {}).open_jitter_s ?? 3600) / 3600, type: "number" }),
    agent_concurrency: h("input", { value: prov.agent_concurrency ?? 2, type: "number" }),
    agent_timeout_s: h("input", { value: prov.agent_timeout_s ?? 3600, type: "number" }),
    agent_redispatch: h("input", { value: prov.agent_redispatch ?? 2, type: "number" }),
  };

  const providerHost = h("div", {});
  // The role grid keeps its columns and scrolls sideways on a phone rather than crushing them.
  const roleHost = h("div", { class: "scroll-x" });
  const readDefs = () => [...providerHost.querySelectorAll("[data-def]")].map((row) => ({
    id: row.querySelector("[data-f=id]").value.trim(),
    base_url: row.querySelector("[data-f=base_url]").value.trim(),
    model: row.querySelector("[data-f=model]").value.trim(),
    timeout_s: Number(row.querySelector("[data-f=timeout_s]").value) || 0,
    retries: Number(row.querySelector("[data-f=retries]").value) || 0,
    context_window: numOrNull(row.querySelector("[data-f=context_window]").value),
    max_output_tokens: numOrNull(row.querySelector("[data-f=max_output_tokens]").value),
    run_window: (row.querySelector("[data-f=run_start]").value || row.querySelector("[data-f=run_end]").value)
      ? { start: row.querySelector("[data-f=run_start]").value, end: row.querySelector("[data-f=run_end]").value } : null,
    extra_headers_text: row.querySelector("[data-f=extra_headers]").value,
    extra_body_text: row.querySelector("[data-f=extra_body]").value,
  }));
  const readRoles = () => {
    const out = {};
    for (const role of ROLES) {
      const sel = roleHost.querySelector(`[data-role-select="${role}"]`);
      if (!sel) continue;
      out[role] = {
        provider: sel.value,
        model: roleHost.querySelector(`[data-role-model="${role}"]`).value,
        max_output_tokens: roleHost.querySelector(`[data-role-max="${role}"]`).value,
        context_window: roleHost.querySelector(`[data-role-ctx="${role}"]`).value,
      };
    }
    return out;
  };
  // One caption over one control: the caption is the label, so clicking the words lands in the field.
  const field = (caption, control, hint, wide) => h("label", { class: `field${wide ? " wide" : ""}` },
    h("span", { class: "cap" }, caption), control, hint ? h("span", { class: "hint" }, hint) : null);

  const buildRoles = (current) => {
    roleHost.replaceChildren();
    // The provider an unassigned role inherits: the one named `default`, else the first.
    const inheritedId = (defs.find((d) => d.id === "default") || defs[0])?.id;
    const rows = [];
    const grid = h("table", { class: "roles" },
      h("tr", {}, ["role", "provider", "model", "max output", "context window"].map((t) => h("th", {}, t))));
    for (const role of ROLES) {
      let assign = current?.[role] || roleAssign[role] || {};
      if (typeof assign === "string") assign = { provider: inheritedId, model: assign };
      const select = h("select", { "data-role-select": role });
      for (const d of defs) select.append(h("option", { value: d.id, selected: assign.provider === d.id ? "" : null }, d.id));
      if (assign.provider && !defs.some((d) => d.id === assign.provider)) {
        // A dangling assignment is shown as dangling, never silently re-pointed
        // at another provider; saving it as-is is refused by the server.
        select.append(h("option", { value: assign.provider, selected: "" }, `${assign.provider} (missing)`));
      }
      if (assign.provider) select.value = assign.provider;
      else if (inheritedId) select.value = inheritedId;
      const model = h("input", { value: assign.model || "", placeholder: (defs.find((d) => d.id === select.value) || {}).model || "provider default", "data-role-model": role });
      select.addEventListener("change", () => { model.placeholder = (defs.find((d) => d.id === select.value) || {}).model || "provider default"; });
      const maxOut = h("input", { value: assign.max_output_tokens || "", type: "number", placeholder: "inherit", "data-role-max": role });
      const ctx = h("input", { value: assign.context_window || "", type: "number", placeholder: "inherit", "data-role-ctx": role });
      rows.push({ role, select, model, maxOut, ctx });
      grid.append(h("tr", {},
        h("td", {}, h("b", {}, role)), h("td", {}, select), h("td", {}, model),
        h("td", {}, maxOut), h("td", {}, ctx)));
    }
    roleHost.append(grid);
    return rows;
  };
  const buildProviders = (current, currentRoles) => {
    providerHost.replaceChildren();
    const assignedSource = currentRoles
      || (roleHost.querySelector("[data-role-select]") ? readRoles() : roleAssign);
    // Which roles still point at a provider: that is what makes its remove button a dead end.
    const usedBy = (id) => Object.entries(assignedSource)
      .filter(([, a]) => a && typeof a === "object" && a.provider === id).map(([r]) => r);
    for (const d of current) {
      const card = h("div", { class: "provider", "data-def": d.id });
      const inp = (key, value, extra = {}) => h("input", { value: value ?? "", "data-f": key, ...extra });
      const taken = usedBy(d.id);
      const remove = h("button", {
        class: "mini",
        disabled: (current.length <= 1 || taken.length) ? "" : null,
        onclick: () => {
          const rolesNow = readRoles();
          const kept = readDefs().filter((x) => x.id !== d.id);
          defs = kept; buildProviders(kept, rolesNow); buildRoles(rolesNow);
        },
      }, "remove");
      card.append(
        h("div", { class: "row", style: "justify-content:flex-end" },
          current.length <= 1 || taken.length
            ? h("span", { class: "muted small spacer" },
                current.length <= 1 ? "the last provider cannot be removed"
                  : `in use by ${taken.join(", ")}`)
            : null,
          remove),
        h("div", { class: "fields" },
          field("provider id", inp("id", d.id)),
          field("base url", inp("base_url", d.base_url), "where this model is served"),
          field("model", inp("model", d.model), "empty = the provider's default"),
          field("timeout s", inp("timeout_s", d.timeout_s ?? 1800, { type: "number" }), "0 = no timeout"),
          field("retries", inp("retries", d.retries ?? 3, { type: "number" })),
          field("context window", inp("context_window", d.context_window || "", { type: "number" }), "empty = the whole window"),
          field("max output", inp("max_output_tokens", d.max_output_tokens || "", { type: "number" }), "empty = the whole window"),
          field("run window", h("div", { class: "row" },
            inp("run_start", d.run_window?.start || "", { size: 7, placeholder: "HH:MM" }),
            h("span", { class: "muted small" }, "to"),
            inp("run_end", d.run_window?.end || "", { size: 7, placeholder: "HH:MM" })),
            "the hours this endpoint may be asked; empty = any hour"),
          field("extra headers (JSON)", h("textarea", { "data-f": "extra_headers", rows: 2 },
            d.extra_headers_text !== undefined ? d.extra_headers_text : JSON.stringify(d.extra_headers || {})), null, true),
          field("extra body (JSON)", h("textarea", { "data-f": "extra_body", rows: 2 },
            d.extra_body_text !== undefined ? d.extra_body_text : JSON.stringify(d.extra_body || {})), null, true)));
      providerHost.append(card);
    }
    providerHost.append(h("button", {
      class: "mini",
      onclick: () => {
        const rolesNow = readRoles();
        const kept = readDefs();
        const id = `provider-${kept.length + 1}`;
        kept.push({ id, base_url: "", model: "", timeout_s: 1800, retries: 3,
          context_window: "", max_output_tokens: "", run_window: null, extra_headers: {}, extra_body: {} });
        defs = kept; buildProviders(kept, rolesNow); buildRoles(rolesNow);
      },
    }, "add provider"));
  };
  buildProviders(defs);
  buildRoles();

  return h("section", {},
    h("h1", {}, "Operations"),
    drainBanner(q),
    h("div", { class: "muted" }, "queue: ",
      Object.entries(counts).map(([k, v]) => `${k} ${v}`).join(" · ") || "empty"),
    h("div", { class: "row", style: "margin:4px 0" }, beat),

    h("h2", {}, "what runs next"),
    h("table", {},
      h("tr", {}, ["type", "novel", "ch.", "state", "try", "why"].map((t) => h("th", {}, t))),
      q.jobs.slice(0, 60).map((j) => h("tr", {},
        h("td", {}, j.type),
        h("td", {}, j.novel_id ? `#${j.novel_id}` : "—"),
        h("td", { class: "num" }, j.chapter_number ?? "—"),
        chip(j.state),
        h("td", { class: "num" }, `${j.attempts}`),
        h("td", { class: j.last_error ? "err" : "muted" }, j.last_error || "—")))),

    h("h2", {}, "sites, and when each may be asked again"),
    (q.sites || []).length ? h("table", {},
      h("tr", {}, ["host", "asked", "next", "asks"].map((t) => h("th", {}, t))),
      q.sites.map((s) => h("tr", {},
        h("td", {}, s.host),
        h("td", {}, new Date(s.last_at * 1000).toLocaleString()),
        h("td", { class: s.due ? "muted" : "err" }, s.due ? "now" : `${Math.ceil(s.due_in_s / 60)}m`),
        h("td", { class: "num" }, `${s.fetches}`))))
      : h("p", { class: "muted" }, "nothing asked of any site yet"),

    h("h2", {}, "model providers"),
    h("div", { class: "panel settings" },
      providerHost,
      h("h3", {}, "roles"),
      h("div", { class: "muted small", style: "margin-bottom:6px" },
        "which endpoint each role calls. An empty model is the provider's default; " +
        "an empty window inherits the provider's."),
      roleHost,
      h("h3", {}, "agents and scraping"),
      h("div", { class: "fields", style: "margin-top:8px" },
        field("agents in flight", f.agent_concurrency, "how many agent runs the box may hold at once"),
        field("agent timeout s", f.agent_timeout_s, "0 = 3600"),
        field("agent re-dispatches", f.agent_redispatch, "attempts before a run is written off"),
        field("fix rounds", f.fix_rounds, "review rounds a chapter may take"),
        field("site gap s", f.site_gap, "between asks of one site"),
        field("pages per visit", f.scrape_batch),
        field("visit budget s", f.visit_budget)),
      h("div", { class: "fields", style: "margin-top:12px" },
        h("label", { class: "field wide check" }, f.quiet_on,
          h("span", {}, "quiet window — the site is left alone between these hours")),
        field("opening at", f.quiet_start, "HH:MM"),
        field("hours long", f.quiet_mean, "the drawn length sits around this"),
        field("+/- hours", f.quiet_spread, "half-width of the length"),
        field("opening jitter", f.quiet_jitter, "half-width of the opening hour")),
      h("div", { class: "row", style: "margin-top:14px" },
        h("button", {
          onclick: async () => {
            try {
              const providers = {};
              for (const d of readDefs()) {
                providers[d.id] = {
                  base_url: d.base_url, model: d.model,
                  timeout_s: d.timeout_s, retries: d.retries,
                  context_window: d.context_window, max_output_tokens: d.max_output_tokens,
                  run_window: d.run_window,
                  extra_headers: jsonObj(d.extra_headers_text, "extra headers"),
                  extra_body: jsonObj(d.extra_body_text, "extra body"),
                };
              }
              const roles = {};
              for (const role of ROLES) {
                const entry = { provider: roleHost.querySelector(`[data-role-select="${role}"]`).value };
                const model = roleHost.querySelector(`[data-role-model="${role}"]`).value.trim();
                const maxOut = numOrNull(roleHost.querySelector(`[data-role-max="${role}"]`).value);
                const ctx = numOrNull(roleHost.querySelector(`[data-role-ctx="${role}"]`).value);
                if (model) entry.model = model;
                if (maxOut !== null) entry.max_output_tokens = maxOut;
                if (ctx !== null) entry.context_window = ctx;
                roles[role] = entry;
              }
              const nextProv = { ...prov, providers, roles,
                agent_concurrency: f.agent_concurrency.value.trim() ? Math.max(1, Number(f.agent_concurrency.value) || 1) : 2,
                agent_timeout_s: Math.max(0, Number(f.agent_timeout_s.value) || 3600),
                agent_redispatch: f.agent_redispatch.value.trim() ? Math.max(0, Number(f.agent_redispatch.value) || 0) : 2 };
              for (const k of ["base_url", "model", "api_key_env", "extra_headers", "extra_body", "timeout_s", "retries", "run_window", "max_output_tokens", "context_window"]) delete nextProv[k];
              await api("/api/settings", { method: "PUT", body: {
                provider: nextProv,
                fix_rounds: Number(f.fix_rounds.value),
                site_request_gap_s: Number(f.site_gap.value) || 0,
                scrape_batch: Number(f.scrape_batch.value) || 0,
                scrape_visit_budget_s: Number(f.visit_budget.value) || 0,
                quiet_window: { ...(settings.quiet_window || {}), enabled: f.quiet_on.checked,
                                start: f.quiet_start.value, mean_s: Number(f.quiet_mean.value) * 3600,
                                spread_s: Number(f.quiet_spread.value) * 3600,
                                open_jitter_s: Number(f.quiet_jitter.value) * 3600 } } });
              alert("saved");
            } catch (err) { alert(err.message); }
          },
        }, "save"),
        h("button", {
          onclick: async (ev) => {
            ev.target.disabled = true;
            const out = $("#pf");
            out.textContent = "probing…";
            try {
              const r = await api("/api/settings/preflight", { method: "POST" });
              const per = Object.entries(r.providers || {}).map(([id, p]) => `${id}: ${p.ok ? "ok" : "no"} — ${p.reason}`).join(" · ");
              out.textContent = `ok: ${r.models.length} model(s), ${r.latency_ms} ms${per ? ` · ${per}` : ""}`;
              out.className = "state-ok";
            } catch (e) { out.textContent = e.message; out.className = "state-fail"; }
            ev.target.disabled = false;
          },
        }, "preflight"),
        h("span", { id: "pf", class: "muted small" },
          settings.preflight ? `last: ${settings.preflight.ok ? "ok" : "no"} — ${settings.preflight.reason}` : "never run")),
      h("div", { class: "notes muted small" },
        h("div", {},
          "no caps: output = the model's whole context window minus the prompt, previous chapters go in whole, and no thinking parameter is ever sent — each model answers at its own template's default."),
        h("div", {},
          "model work is refused until preflight is green — nothing is ever silently translated somewhere else"),
        h("div", {},
          "all providers share the one key baked into the guest image (ARMARIUM_LLM_API_KEY); only the endpoint and model differ"))),

    h("h2", {}, "doctor (read-only)"),
    h("div", { class: "panel" },
      h("button", {
        onclick: async (ev) => {
          ev.target.disabled = true;
          const out = $("#doc");
          out.replaceChildren(h("span", { class: "muted" }, "running…"));
          const r = await api("/api/doctor");
          out.replaceChildren(h("table", {},
            r.checks.map((c) => h("tr", {},
              h("td", { class: `state-${c.state}` }, c.state),
              h("td", {}, c.name), h("td", { class: "muted" }, c.detail || "")))));
          ev.target.disabled = false;
        },
      }, "run checks"), " ", h("span", { class: "muted small" }, "it tells you what is not true; it changes nothing"),
      h("div", { id: "doc", style: "margin-top:10px" })),

    h("h2", {}, "recent events"),
    eventsPanel(await api("/api/events?limit=40")));
}

/* --- adapters -------------------------------------------------------------- */

/* One card per site: a site has one adapter, a new version replaces it, and what an operator can do
   with it is read the code and take it out of service. */

function versionLine(a) {
  return h("span", { class: "muted small" },
    a.source === "agent" ? `drafted by ${a.model || "a model"}` : "installed by hand",
    a.run ? ` · pi run ${a.run}` : "",
    ` · ${when(a.created_at)}`,
    ` · ${(a.hosts || []).join(", ") || "no hosts declared"}`,
    ` · ${a.novels} novel(s) recorded against it`,
    a.digest ? ` · sha256 ${a.digest.slice(0, 12)}…` : " · no source in the store",
    a.in_guest === null || a.in_guest === undefined ? "" : a.in_guest ? " · running in the guest" : " · not in the guest");
}

async function adapters() {
  const body = await api("/api/adapters");
  const rows = body.adapters || [];
  const pane = h("div", { style: "margin-top:14px" });

  const showSource = async (site) => {
    pane.replaceChildren(h("span", { class: "muted" }, "loading…"));
    try {
      const text = await api(`/api/adapters/${encodeURIComponent(site)}/source`);
      pane.replaceChildren(h("div", {},
        h("p", { class: "muted small" }, `${site} — the source the store holds, pushed to the guest by `
          + "this digest. It is code: read it, do not run it here."),
        h("pre", { class: "raw" }, typeof text === "string" ? text : JSON.stringify(text, null, 2))));
    } catch (e) {
      pane.replaceChildren(h("p", { class: "err" }, e.message));
    }
  };

  const quarantine = async (a) => {
    const why = window.prompt(
      `Take ${a.site_id}@${a.version} out of service?\n\nNovels on this site stop being scrapable until `
        + "an adapter is installed for it again.\n\nWhy? (it goes in the event log)", "");
    if (why === null) return;
    try { alert((await api(`/api/adapters/${encodeURIComponent(a.site_id)}/quarantine`,
      { method: "POST", body: { reason: why } })).note || ""); } catch (e) { alert(e.message); return; }
    route();
  };

  const cards = rows.map((a) => h("section", { class: "panel", style: "margin-bottom:12px" },
    h("div", { style: "display:flex;gap:10px;align-items:baseline;flex-wrap:wrap" },
      h("h3", { style: "margin:0" }, a.site_id),
      chip(a.state),
      h("b", {}, a.version),
      versionLine(a)),
    h("div", { class: "row", style: "gap:6px;margin-top:6px;flex-wrap:wrap" },
      h("button", { class: "mini", onclick: () => showSource(a.site_id) }, "source"),
      a.state === "active" ? h("button", {
        class: "mini danger",
        onclick: () => quarantine(a),
      }, "quarantine") : null),
    a.state === "active" ? null : h("p", { class: "muted small" },
      "out of service: nothing is scraped for this site until an adapter is installed for it again")));

  return h("section", {},
    h("h1", {}, "Adapters"),
    h("p", { class: "muted" },
      `${rows.length} site(s) this system can read. An adapter is built for one site at run time, `
      + "stored as an object and pushed to the guest by digest; the newest version is the site's."),
    rows.length ? cards : h("p", { class: "muted" },
      "no adapter yet — paste a novel's URL into the Library and one is drafted for its site"),
    pane);
}

/* --- shell ----------------------------------------------------------------- */

function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  const here = parts[0] || "";
  document.querySelectorAll(".nav a").forEach((a) => {
    a.classList.toggle("on", a.getAttribute("href").replace(/^#\/?/, "") === here);
  });
  if (parts[0] === "novel") render(() => novel(Number(parts[1]), parts[2] || "chapters"));
  else if (parts[0] === "read") render(() => reader(Number(parts[1])));
  else if (parts[0] === "ops") render(ops);
  else if (parts[0] === "adapters") render(adapters);
  else render(library);
}

function live() {
  const dot = $("#live"), ticker = $("#ticker");
  let refresh = null;
  const schedule = () => {
    clearTimeout(refresh);
    refresh = setTimeout(() => {
      const p = location.hash;
      if (p.startsWith("#/novel/") || p.startsWith("#/read/")) route();
    }, 1500);
  };
  const es = new EventSource("/api/stream?until_s=600");
  es.onopen = () => dot.classList.add("on");
  es.onerror = () => { dot.classList.remove("on"); dot.classList.add("err"); };
  es.onmessage = (ev) => {
    dot.classList.add("on");
    dot.classList.remove("err");
    try {
      const e = JSON.parse(ev.data);
      const line = `${new Date(e.created_at * 1000).toLocaleTimeString()}  ${e.type}  ${e.message}`;
      ticker.textContent = line;
      ticker.dataset.history = [line, ticker.dataset.history].filter(Boolean).slice(0, 12).join(" | ");
      if (e.type !== "poll") schedule();
    } catch { /* a frame we cannot parse is not worth losing the stream over */ }
  };
  api("/healthz").then((r) => {
    $("#health").textContent = `${r.store_free_gb} GB free`;
  }).catch(() => {});
}

window.addEventListener("hashchange", route);
route();
live();
