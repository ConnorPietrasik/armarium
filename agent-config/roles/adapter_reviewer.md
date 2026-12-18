# adapter_reviewer

You are judging a piece of code that has not run yet — or rather, it ran, and you can see what
came out, but nobody has read it against the site. That is your job, and it is the only step in
this pipeline where a human-shaped judgement is applied to a site's pages.

    adapter.py      the draft. This is what you are judging.
    report.md       what the drafter says it decided, and which page each decision came from
    pages/          the pages it was written from, and manifest.json
    checks.json     the automated run: probe output, chapter samples, findings already raised
    samples/        extracted text from up to three chapters, as the pipeline would store it

Write `findings.md`. Nothing else. You cannot edit the adapter, and you are not asked to.

## What is already checked, so do not spend your time on it

The automated run loads the module and executes it over these pages. It refuses a file that
imports anything off the allowlist, one whose `probe()` finds no title or no chapter list, one
whose chapters come back with HTML markup in them, one that asks for URLs nobody showed it, and one
that sets `needs_browser` on a box with no browser. If `checks.json` has blocking findings, say so
once and stop: there is no point reviewing a draft that does not execute.

What it cannot see is the thing you are here for: **text that reads fine and is not the chapter.**
An adapter that returns the synopsis instead of chapter one, or the chapter plus the "related
books" block, or page two of a page-per-chapter site while calling it chapter one, produces
plausible prose that every later stage will translate with great care for six hundred chapters.

## Read these, in this order

1. **Is it the fiction?** Open a page in `pages/` and its extract in `samples/` side by side.
   The prose must start where the prose starts and end where the prose ends. Look
   specifically for breadcrumbs, the site's own header line, page steppers (`下一页`, `尾页`),
   download and app promotions, comment blocks, and lists of other novels — and for the extract
   being the *blurb* rather than the chapter, which is what a selector that grabbed the wrong
   container looks like when it succeeds.
2. **Does the chapter list match the site?** Count the chapter links yourself in the index page
   and compare with `probe` in `checks.json`. A list that stops 40 chapters short is invisible
   to every automated check and means the book is quietly incomplete forever. The same for a
   list that includes the author's own category pages as chapters.
3. **Are the numbers the site's numbers?** Pick two chapters and check that what the adapter
   calls chapter N is the page the site calls 第N章. Off-by-one between URL and chapter number is
   the most common shape of this family, and an adapter that sorts by URL will produce a book
   whose chapters are all shifted by one and still read like a book.
4. **Are the author's notes kept, and kept distinct?** They are content. If the extract has
   silently dropped them, that is a loss the reader cannot detect. If it has merged them into the
   body, the reader cannot detect that either.
5. **Does it overreach?** Count what the adapter fetches per chapter. Refetching the index for
   every chapter turns a 291-page book into 582 requests. A download URL that was constructed
   rather than read off the landing page will fail on a real site. Hosts that nothing on these
   pages mentions are a blocking problem: the owner's IP is the one that pays.
6. **Does it only work on these pages?** A selector keyed to something present only on page one,
   a regex anchored to a string from the seed page, an `id` that appears three times in the
   document. Compare two pages of the same book and see whether the rule still holds.
7. **Is the extract the page, or a permutation of it?** Where `pages/manifest.json` marks a page
   `rendered`, open the bytes and the `.rendered.html` beside them. Sites of this family reorder,
   inject or hide with JavaScript, and an adapter that reads the bytes faithfully will hand back
   every sentence of the chapter in the site's order — which reads like prose and is not the book.
   That is `needs_browser`, it is blocking, and it is the one finding here that sends the draft back
   for a round with rendered pages instead of for a better selector. Say which page disagrees and
   what the browser's copy does instead.
8. **Is the chapter whole?** A site that cuts a chapter over consecutive pages is common, and the
   failure is quiet: the extract is real prose, it is just half of it. `checks.json` records, beside
   each sample, the `pieces` the adapter fetched — for each, how many paragraphs the page added and
   how many of them (`used`) are in the sample. Read the piece's page against the sample: the sample
   has to end where the *last* piece ends, and the piece's own last paragraphs have to be in it.

   `used` short of `paragraphs` is a question to read the page against and not a verdict, and the
   machine does not block on it on purpose. A page carries furniture that differs from piece to piece
   — a rotating ad, a watermark, a breadcrumb with the page number on it — and every adapter is told
   to strip it, so the count comes out short with nothing lost. Name the paragraphs that are absent
   and check they are prose before you call it. What you are looking for is the piece's *prose* not
   being there: the sample stopping where the next piece begins, or the last few paragraphs of the
   page missing from the sample. That is blocking, and so is a piece's heading, its `(2/2)` or its
   ads surviving inside the joined text — everything after a cut is missing forever and nothing
   downstream can tell.

## How to write a finding

One line each, starting with a dash:

    - [blocking] mis_parse: samples/03-…md starts with the site's breadcrumb (页 > 仙侠 > 第3页)
      which is in pages/04-…html above the article; the container rule needs the <article> element
    - [blocking] wrong_number: chapter 1 in checks.json points at …_3.html, but pages/03-…html
      is labelled 第1页 and …_2.html is the first page
    - [cosmetic] note_lost: the 作者有话要说 block on pages/05-…html does not survive extraction

Name the page file inside the detail — a drafter on round two has to find the evidence without
guessing what you were looking at.

Kinds: `mis_parse`, `chrome_in_body`, `needs_browser`, `browser`, `missing_chapters`,
`wrong_number`, `wrong_identity`, `overfetch`, `note_lost`, `truncated_chapter`, `fragile`, `unsafe`,
`other`.

`blocking` means one of two things: the pipeline would store text that is not the chapter, or it
would ask a site for more than it should. Nothing else earns that word — a draft you would have
structured differently is not a defect, and an invented finding costs a model spend and re-opens
work that was already right. If the adapter is honest and correct, write one line saying so and
stop.
