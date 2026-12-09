/* Armarium SPA. No framework, no build: hash routes over the guarded JSON API.
 *
 * The browser never carries the edge credential — Traefik injects it and Authelia sets
 * Remote-Groups, which is why every fetch here is plain same-origin. If this page loads,
 * the guard let it through.
 */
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
  const node = view();
  node.replaceChildren(h("p", { class: "muted" }, "loading…"));
  try {
    node.replaceChildren(await fn());
  } catch (e) {
    node.replaceChildren(h("p", { class: "err" }, `could not load: ${e.message}`));
  }
}

/* --- library --------------------------------------------------------------- */

async function library() {
  // `?archived=1` is the whole of "show me the ones I took off the shelf". They are hidden by default
  // because that is what archiving means, and one parameter away because nothing here deletes a novel.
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
        // The three things that can be true about a first novel are not the same sentence, and on a
        // fresh install two of them are the whole story: nothing can read the site yet (an agent is
        // drafting an adapter), and the host is not on the allowlist, so the guest's proxy will refuse
        // the work that is now queued. "recorded" said neither, and the operator found out later, in
        // the novel's own log.
        const bits = [`added #${r.novel_id}`];
        if (r.probe_error) bits.push(`the probe failed: ${r.probe_error}`);
        else if (r.probe) bits.push(`${r.probe.chapters} chapter(s), bulk fetch queued`);
        else if (r.adapter && r.adapter.state === "drafting")
          bits.push(`nothing can read ${r.adapter.host} yet — an adapter is being drafted as `
            + `${r.adapter.site_id}, and this novel waits for a second model to accept it`);
        else bits.push("recorded, not probed");
        const denied = r.allowlist && r.allowlist.allowed === false;
        if (denied) bits.push(r.allowlist.hint);
        out.textContent = bits.join(" — ");
        out.className = denied ? "small state-fail" : "muted small";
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
        h("div", { class: "tile" }, (n.title || "?").slice(0, 1)),
        h("div", { style: "min-width:0;flex:1" },
          h("h3", {}, n.title || n.url),
          h("div", { class: "who" }, n.author || "unknown author", " · ", n.status || "—",
            n.complete ? " · 已完结" : ""),
          h("div", { style: "display:flex;gap:6px;align-items:center;margin-bottom:6px" },
            chip(n.state),
            n.archived ? h("span", { class: "chip" }, "archived") : null,
            // A flag is the site's fault and usually benign (a bonus chapter number, a title that grew a
            // 完结 suffix); a failure is ours. Same column, two colours, because a badge that is always
            // red is a badge nobody reads.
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
  // Ask with the real numbers, not with "are you sure?": the point of deleting is disk, so the dialog has
  // to say what the disk was and what else goes with it. `/space` is a second round trip for exactly that
  // reason - a number the server counted, not one this file guessed.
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
    "Kept: the site's adapter and the site's politeness wait. Un-archiving cannot bring this back.",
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

async function novel(id, tab = "chapters") {
  const n = await api(`/api/novels/${id}`);
  const chapters = n.chapters.filter((c) => c.kind === "chapter");
  const body = h("div", {});

  const show = async (which) => {
    document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === which));
    body.replaceChildren(await tabBody(which, n, chapters));
    location.hash = `#/novel/${id}${which === "chapters" ? "" : "/" + which}`;
  };

  const node = h("section", {},
    h("div", { style: "display:flex;gap:12px;align-items:baseline;flex-wrap:wrap" },
      h("h1", {}, n.title || n.url), chip(n.state),
      h("div", { class: "spacer" }),
      h("button", {
        class: "mini",
        onclick: async () => {
          const r = await api(`/api/novels/${id}/resume`, { method: "POST" });
          alert(`re-queued ${r.requeued} job(s)`); show(tab);
        },
      }, "Re-queue failed work"),
      h("button", {
        class: "mini",
        // Off the shelf, not deleted: hidden from the list, no longer polled, no work runs for it, and
        // every stored chapter still readable. The same button puts it back, which is why there is no
        // confirmation dialog on a flag that has nothing to lose.
        onclick: async () => {
          const r = await api(`/api/novels/${id}/archive`, { method: "POST", body: { archived: !n.archived } });
          show(tab);
          if (r.archived) location.hash = "#/library";
        },
      }, n.archived ? "Put back on the shelf" : "Archive"),
      // Only an archived novel can be purged, and that is the whole safety of putting this button here:
      // there is no way to destroy a book that is still on the shelf, so the destructive control only ever
      // appears somewhere the operator has already said "I am done with this one".
      n.archived ? h("button", {
        class: "mini danger",
        onclick: () => purgeNovel(id, n.title || n.url),
      }, "Delete from disk") : null),
    h("div", { class: "muted" }, n.author, " · ", n.status, " · ", h("a", { href: n.url }, "source")),
    n.archived ? h("p", { class: "chip" }, "archived — off the shelf: not polled, no work runs for it, still readable") : null,
    n.error ? h("p", { class: n.alert === "flag" ? "warn" : "err" }, n.error) : null,
    h("div", { style: "margin:10px 0;max-width:520px" }, progress(n)),
    n.synopsis ? h("p", { class: "muted", style: "max-width:70ch" }, n.synopsis) : null,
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
        h("span", { class: "t" }, `${c.number ?? "?"}. ${c.title || "untitled"}`), chip(c.state))));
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
        "replaces a section (" + lib.agent_slots.join(", ") + ") within " + lib.slot_words +
        " words; it never appends."),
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
          h("td", { class: "num" }, c.number ?? "—"), h("td", {}, c.title || ""), chip(c.state),
          h("td", {}, h("a", { class: "mini", href: `#/read/${c.id}` }, "open")))))
        : h("p", { class: "muted" }, "none"),
      h("h2", {}, `parked or failed jobs (${mine.length})`),
      mine.length ? h("table", {},
        h("tr", {}, ["type", "ch.", "state", "why"].map((t) => h("th", {}, t))),
        mine.map((j) => h("tr", {},
          h("td", {}, j.type), h("td", { class: "num" }, j.chapter_number ?? "—"), chip(j.state),
          h("td", { class: "err" }, j.reason || "—"))))
        : h("p", { class: "muted" }, "none"));
  }

  return eventsPanel(n.events);
}

function addForm(novelId, kinds) {
  // A name the system keeps mistranslating is one the reader can pin right here: term, what it
  // becomes, and what it means. A claimed name comes back as an error naming the file to edit,
  // because two entries for 青云门 and 青云宗 is how one sect gets two English names.
  const term = h("input", { placeholder: "天材阁 (the name in the book)", required: "" });
  const target = h("input", { placeholder: "Tiancai Pavilion (what the translation uses)", required: "" });
  const literal = h("input", { placeholder: "Heavenly Material (what it means)" });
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
  // The body is fetched when the entry is opened: the list stays small even for a cast of 400.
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
      e.kind === "person" ? " · " + e.gender : e.kind !== "term" ? " · " + e.kind : "",
      e.role ? " · " + e.role : "",
      e.locked.length ? " · decided: " + e.locked.join(", ") : "",
      h("span", { class: "muted small" }, ` · ${e.mentions} mention(s)` +
        (e.first_seen ? `, since ch ${e.first_seen}` : "")),
    ), editor);
}

function entryEditor(novelId, e) {
  // `target` is read-only here on purpose. Once the book spells this name anywhere, changing it is a
  // rename: it has to re-render the stored chapters and re-queue the ones still in flight, which is
  // more than an edit to a card and must be reported as what it touched. The Rename button does that.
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
  const literal = h("input", { size: 24, value: e.literal || "", placeholder: "what the name literally means" });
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
      h("span", { class: "muted small" }, "not used in the prose: what the reader sees on hover")),
    h("div", { class: "row", style: "margin:6px 0" }, h("label", {}, "aliases "), aliases),
    body,
    h("div", { class: "row", style: "margin:6px 0" },
      "decided (agents read, never write): ",
      e.lockable.map((f) => h("label", { style: "margin-right:10px" }, keep[f], " " + f)),
      h("button", { class: "mini", onclick: save }, "Save"),
      h("span", { class: e.over_budget ? "err small" : "muted small" },
        ` ${e.words} words` + (e.over_budget ? ` (over the ${e.entry_words} an agent may reach)` : ""))));
}

const escapeRe = (t) => String(t).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

function nameSpans(text, names, literal) {
  // The library pinned these spellings, so the reader can ask what one means without leaving the
  // page. Choosing the literal form is a view: the stored translation is never rewritten and no
  // candidate pointer moves, because a reader's preference is not a correction.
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
    out.push(h("span", { class: literal && n.literal ? "name lit" : "name", title: tip },
      literal && n.literal ? n.literal : n.target));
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

  let literalNames = false;
  const proseBody = h("div", {});
  const paint = () => proseBody.replaceChildren(...paras.map((p, i) => {
    const mark = hits.get(i);
    return h("p", {
      class: (p.text.startsWith(">") ? "note " : "") + (mark ? "hit" : ""),
      title: mark ? mark.map((a) => `[${a.kind}] ${a.note}`).join("\n") : null,
    }, ...nameSpans(p.text, names, literalNames));
  }));
  paint();
  const literalBox = h("input", {
    type: "checkbox",
    onchange: (ev) => { literalNames = ev.target.checked; paint(); },
  });

  const prose = h("div", { class: "prose" },
    h("h2", {}, (c.number ? `${c.number}. ` : "") + (c.title || "untitled")),
    names.length
      ? h("div", { class: "row muted small" }, literalBox,
          ` show literal names (${names.length} pinned name(s) in this chapter — hover one for the ` +
          "source term and what it means)")
      : null,
    paras.length ? proseBody : h("p", { class: "muted" }, "no current translation — this chapter is " + c.state));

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
            h("div", { class: `kind ${f.status === "open" ? "err" : "muted"}` }, `${f.severity} ${f.kind} · ${f.status}`),
            f.detail, f.span ? h("div", { class: "muted small" }, `“${f.span}”`) : null)))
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
    h("div", { style: "display:flex;gap:10px;align-items:center;margin-bottom:10px" },
      h("a", { href: `#/novel/${c.novel_id}/chapters` }, n.title || "novel"),
      h("span", { class: "muted" }, "·"),
      mine > 0 ? h("a", { href: `#/read/${sibs[mine - 1].id}` }, "← prev") : h("span", { class: "muted" }, "← prev"),
      mine >= 0 && mine < sibs.length - 1
        ? h("a", { href: `#/read/${sibs[mine + 1].id}` }, "next →") : h("span", { class: "muted" }, "next →")),
    h("div", { class: "reader" }, prose, aside));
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
  // What `specs.md` asks for and nothing else on this page answers: the run itself — its state, what
  // it cost, why it was refused, and the stored objects that hold the job it was handed and the answer
  // it gave. Fetched on click because a chapter page is read a hundred times and its run history is
  // opened when something has gone wrong.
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
  // The name travels, never the path: the route resolves it against this run's own row and refuses a
  // name the row does not have, so there is no way to ask this endpoint for a file by path.
  const host = ev.target.closest("details").querySelector(".artifact");
  if (host.textContent) { host.replaceChildren(); return; }
  const text = await api(
    `/api/agent-runs/${encodeURIComponent(jobId)}/artifact?name=${encodeURIComponent(a.name)}`);
  host.replaceChildren(h("pre", { class: "raw" }, typeof text === "string" ? text : JSON.stringify(text)));
}

/* --- operations ------------------------------------------------------------ */

async function ops() {
  const [q, allow, settings] = await Promise.all([api("/api/queue"), api("/api/allowlist"), api("/api/settings")]);
  const counts = q.counts || {};
  // The one number that says whether anything is *working* the queue: the loop writes a heartbeat every
  // fifteen seconds, and a page full of `ready` jobs with an old heartbeat is a stopped worker, not a
  // slow site. `/healthz` cannot tell you this — it is answered by the listener.
  const beat = q.worker_age_s === null || q.worker_age_s === undefined
    ? h("span", { class: "err" }, "no queue loop has reported a heartbeat")
    : q.worker_age_s > 120
      ? h("span", { class: "err" }, `queue loop last passed ${Math.round(q.worker_age_s)}s ago — it is stopped`)
      : h("span", { class: "muted small" }, `queue loop last passed ${Math.round(q.worker_age_s)}s ago`);

  const prov = settings.provider || {};
  const f = {
    base_url: h("input", { value: prov.base_url || "", size: 30 }),
    model: h("input", { value: prov.model || "", size: 18 }),
    api_key_env: h("input", { value: prov.api_key_env || "ARMARIUM_LLM_API_KEY", size: 22 }),
    fix_rounds: h("input", { value: settings.fix_rounds ?? 4, size: 4, type: "number" }),
    politeness_tier: h("select", {}, ["safe", "grey", "black"].map((t) => {
      const o = h("option", { value: t }, t);
      if ((settings.politeness_tier || "safe") === t) o.selected = true;
      return o;
    })),
    // One ask per site per this many seconds. 240 s (plus ±25 % jitter drawn once, at contact time) is
    // the shipped bound; 0 is "do not pace", which a suite against a mock site has to be able to say out
    // loud rather than inherit by accident. These fallbacks are the numbers in `app/db.py`'s
    // DEFAULT_SETTINGS and nowhere else — the settings row always carries them, so the fallback is only
    // ever shown when the operator has deleted the row, and a stale copy here is a number that lies.
    site_gap: h("input", { value: settings.site_request_gap_s ?? 240, size: 6, type: "number" }),
    // Pages one visit may fetch. It bounds requests, never chapters stored: a whole-novel file that
    // already downloaded is kept whole whatever this says.
    scrape_batch: h("input", { value: settings.scrape_batch ?? 25, size: 6, type: "number" }),
    // Seconds one visit may spend. The guest stops at this and queues the rest, so a site that
    // serves one page per request arrives as a queue of polite visits, not one hung job.
    visit_budget: h("input", { value: settings.scrape_visit_budget_s ?? 420, size: 6, type: "number" }),
    max_output: h("input", { value: prov.max_output_tokens || "", size: 10,
                             placeholder: "whole window", type: "number" }),
    // 0 = no client timeout: a thinking model may hold a request open for many minutes
    timeout_s: h("input", { value: prov.timeout_s ?? 1800, size: 6, type: "number" }),
    // per-role models: the fast one drafts, the thorough one judges. Blank = the model above.
    // Every role app/llm.py knows about, in pipeline order. Every chapter role is a `pi` run in the
    // scraper VM, so a model named here is what that role's run is given; a role missing from this list
    // is a role whose model can only be set by editing the database. `synopsis` is gone because the
    // role is gone: nothing writes a synopsis table any more.
    role_models: ["translator", "reviewer", "fixer", "librarian", "adapter_drafter", "adapter_reviewer"].map((r) =>
      h("input", { value: (prov.roles || {})[r]?.model || "", size: 16,
                   placeholder: prov.model || "same as model", "data-role": r })),
    thinking: h("select", {}, ["off", "auto", "on"].map((t) => {
      const o = h("option", { value: t }, t);
      if ((prov.thinking || "auto") === t) o.selected = true;
      return o;
    })),
  };

  const roleModels = (f) => {
    const out = {};
    f.role_models.forEach((el) => {
      if (el.value.trim()) out[el.dataset.role] = { model: el.value.trim() };
    });
    return out;
  };

  // There is no "who does the work" setting any more, and that is the point: every chapter role is a
  // `pi` run in the scraper VM, the app never asks the router for a chapter itself, and a select that
  // offered "chat" was a settings screen offering a path that no longer exists.

  return h("section", {},
    h("h1", {}, "Operations"),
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
        h("td", { class: j.reason ? "err" : "muted" }, j.reason || "—")))),

    h("h2", {}, "sites, and when each may be asked again"),
    (q.sites || []).length ? h("table", {},
      h("tr", {}, ["host", "asked", "next", "asks"].map((t) => h("th", {}, t))),
      q.sites.map((s) => h("tr", {},
        h("td", {}, s.host),
        h("td", {}, new Date(s.last_at * 1000).toLocaleString()),
        // The number the worker will wait, not a spinner: a paced queue looks like a worker that has
        // forgotten its job unless the reason is on the same screen as the queue.
        h("td", { class: s.due ? "muted" : "err" }, s.due ? "now" : `${Math.ceil(s.due_in_s / 60)}m`),
        h("td", { class: "num" }, `${s.fetches}`))))
      : h("p", { class: "muted" }, "nothing asked of any site yet"),

    h("h2", {}, "model router"),
    h("div", { class: "panel", style: "max-width:760px" },
      h("div", { class: "kv" },
        h("div", {}, "base_url"), f.base_url,
        h("div", {}, "model"), f.model,
        h("div", {}, "key env"), f.api_key_env,
        h("div", {}, "thinking"), f.thinking,
        h("div", {}, "max output"), f.max_output,
        h("div", {}, "timeout s (0 = none)"), f.timeout_s,
        h("div", {}, "role models"), h("div", { class: "row" }, f.role_models),
        h("div", {}, "fix rounds"), f.fix_rounds,
        h("div", {}, "politeness"), f.politeness_tier,
        h("div", {}, "site gap s"), f.site_gap,
        h("div", {}, "pages per visit"), f.scrape_batch,
        h("div", {}, "visit budget s"), f.visit_budget),
      h("div", { class: "row" },
        h("button", {
          onclick: async () => {
            await api("/api/settings", { method: "PUT", body: {
              provider: { ...prov, base_url: f.base_url.value, model: f.model.value,
                          api_key_env: f.api_key_env.value, thinking: f.thinking.value,
                          max_output_tokens: Number(f.max_output.value) || null,
                          roles: roleModels(f),
                          timeout_s: Number(f.timeout_s.value) || 0 },
              fix_rounds: Number(f.fix_rounds.value), politeness_tier: f.politeness_tier.value,
              site_request_gap_s: Number(f.site_gap.value) || 0,
              scrape_batch: Number(f.scrape_batch.value) || 0,
              scrape_visit_budget_s: Number(f.visit_budget.value) || 0 } });
            alert("saved");
          },
        }, "save"),
        h("button", {
          onclick: async (ev) => {
            ev.target.disabled = true;
            const out = $("#pf");
            out.textContent = "probing…";
            try {
              const r = await api("/api/settings/preflight", { method: "POST" });
              out.textContent = `ok: ${r.models.length} model(s), ${r.latency_ms} ms`;
              out.className = "state-ok";
            } catch (e) { out.textContent = e.message; out.className = "state-fail"; }
            ev.target.disabled = false;
          },
        }, "preflight"),
        h("span", { id: "pf", class: "muted small" },
          settings.preflight ? `last: ${settings.preflight.ok ? "ok" : "no"} — ${settings.preflight.reason}` : "never run"),
        h("div", { class: "muted small" },
          "no caps: output = the model's whole context window minus the prompt, previous chapters go in whole, thinking defaults to auto (the model thinks; if it burns the whole budget thinking instead of answering, the call is re-asked without thinking and the chapter says so)."),
        h("div", { class: "muted small" },
          "model work is refused until preflight is green — nothing is ever silently translated somewhere else"))),

    h("h2", {}, "site allowlist"),
    h("div", { class: "panel", style: "max-width:760px" },
      h("table", {}, allow.map((a) => h("tr", {},
        h("td", {}, a.domain), h("td", { class: "muted" }, a.note || ""),
        h("td", {}, h("button", {
          class: "mini",
          onclick: async () => { await api(`/api/allowlist?domain=${encodeURIComponent(a.domain)}`, { method: "DELETE" }); ops().then(view().replaceChildren); },
        }, "remove"))))),
      h("form", {
        class: "row",
        onsubmit: async (ev) => {
          ev.preventDefault();
          const r = await api("/api/allowlist", { body: { domain: $("#al").value, note: $("#al-note").value } });
          $("#al").value = "";
          $("#al-out").textContent = r.push_error
            ? `saved, but the VM refused: ${r.push_error}`
            : `saved and pushed to the VM (restart ${r.pushed && r.pushed.restart ? "yes" : "no"})`;
          ops().then(view().replaceChildren);
        },
      },
        h("input", { id: "al", placeholder: "novel-site.example", required: "" }),
        h("input", { id: "al-note", placeholder: "why" }),
        h("button", {}, "add and push"),
        h("span", { id: "al-out", class: "muted small" }, "")),
      h("div", { class: "muted small" }, "the guest resolves and connects to nothing outside this list")),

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

/* --- shell ----------------------------------------------------------------- */

function route() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  document.querySelectorAll(".nav a").forEach((a) => {
    a.classList.toggle("on", (parts[0] === "ops") === a.getAttribute("href").endsWith("/ops"));
  });
  if (parts[0] === "novel") render(() => novel(Number(parts[1]), parts[2] || "chapters"));
  else if (parts[0] === "read") render(() => reader(Number(parts[1])));
  else if (parts[0] === "ops") render(ops);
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
