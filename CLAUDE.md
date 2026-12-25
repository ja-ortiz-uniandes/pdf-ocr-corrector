# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A local-only web tool for patching missing OCR text into PDFs. The user draws a box over a page region,
the backend OCRs just that crop, the user corrects the result, and on save the app writes an **invisible**
text layer at those coordinates so the page looks identical but becomes searchable. See README.md for the
end-user view.

## Commands

```bash
# Run the app (first run downloads Python, Tesseract and deps into .runtime, then opens a browser)
start.bat                    # Windows
./start.sh                   # macOS / Linux

# Run the server directly, without the launcher
.runtime/env/python app.py             # Windows
.runtime/env/bin/python app.py                 # macOS / Linux

# Backend tests (OCR tests self-skip when Tesseract is absent)
.runtime/env/python -W ignore::ResourceWarning -m unittest test_app test_updater

# A single test or class
.runtime/env/python -m unittest test_app.TestInvisibleText.test_rotated_pages_land_on_what_the_user_boxed
.runtime/env/python -m unittest test_app.TestReplaceExistingText

# Regenerate the 4-page test PDF. Pages 1-2 mix a real text layer with an image-only
# block; page 3 adds a deliberately garbled INVISIBLE OCR layer over its block, which
# is the case the `replace` flag exists for; page 4 buries the same kind of text as
# plain black text under the image. The block's position is hard-coded as
# BLOCK_UNROTATED in test_app.py, so changing the layout means updating that constant.
.runtime/env/python make_sample.py

# Inspect / verify a PDF's text layer after a save
.runtime/env/python check_pdf_text.py "work/<doc_id>/output/<name>_ocr-fixed.pdf" --find "some text"

# Why did deletion not remove anything? Show render modes and hidden/visible verdicts
.runtime/env/python check_pdf_text.py "some.pdf" --modes --page 1

# Optional frontend tests (jsdom; the app itself needs no Node.js)
cd tests/ui && npm install && npm test
node ui.test.mjs ../../static/app.js     # or point at any other copy of app.js
```

Env vars: `PDFOCR_PORT` (default 8765, auto-increments if busy), `PDFOCR_HOST`, `PDFOCR_NO_BROWSER=1`,
`TESSERACT_CMD`.

No linter or formatter is configured. Match the surrounding style.

## Architecture

Four files carry all the logic: `app.py`, `static/app.js`, `static/index.html`, `static/style.css`. (`updater.py`
only replaces them with newer ones.)
PyMuPDF (`fitz`) does both page rendering and text insertion, which is why there is no poppler binary,
no pdf.js, and no reportlab overlay-merge step.

### The coordinate contract

**Boxes travel as normalised 0..1 rects relative to `page.rect`.** This is the single most important
invariant; violating it is how zoom-dependent and rotation-dependent bugs get introduced.

- The server renders pages to PNG (`GET /api/page/<doc_id>/<n>.png?dpi=`), so browser and backend share
  one rendering stack by construction rather than by keeping two in agreement.
- The frontend positions box divs in **percentages**, so changing zoom cannot move a box or alter what
  gets saved.
- `_rect_from_norm()` is the only place normalised coords become PDF points.

**There are two coordinate systems and they differ on rotated pages.** Getting this wrong is silent:
everything looks fine at `/Rotate 0`, which most PDFs use.

| space | reported by | used by |
| --- | --- | --- |
| **view** (rotated) | `page.rect`, `get_pixmap()` — what the browser renders and the user draws on | `get_pixmap(clip=...)` — the OCR crop *and* every burial probe; layout of the inserted text |
| **unrotated** (rotation-independent) | never changes when `/Rotate` does | `get_text()`, `search_for()`, `get_texttrace()`, redaction annotations, and `insert_text()`'s anchor point |

`_rect_from_norm()` produces a **view** rect; `_text_rect()` converts it to unrotated space via
`page.derotation_matrix`. Lookups and deletion go through `_text_rect()`; anything handed to
`get_pixmap(clip=...)` must not, and a rect that came from `get_texttrace()` has to be multiplied by
`page.rotation_matrix` on its way there (`_clearing_is_invisible()`).

**Insertion straddles both spaces.** `_insert_invisible_text()` takes the **view** rect, because line
height and font size have to be fitted to the box the user actually drew: on a rotated page the box's
width and height swap in unrotated space, so fitting there turned a wide one-line box into a tall narrow
one and produced a 1.4 pt sliver at fontsize 1. Only the per-line anchor is mapped with
`derotation_matrix`, and `rotate=page.rotation` is passed so glyph advance follows the text on screen.
`TestRotatedInsertionGeometry` pins the shape (width, orientation, fitted size) rather than mere
containment, which a degenerate sliver satisfies.

Beware of writing circular rotation tests: comparing `insert_text()` output against `search_for()` proves
nothing, because both live in unrotated space, so a wrong view→unrotated mapping stays invisible and the
test passes. An earlier version shipped exactly that bug behind exactly that test. The current tests anchor
on `BLOCK_UNROTATED` (taken from `make_sample.py`) and on `find_grey_block()`, which locates the sample's
grey block in the **rendered pixels** — see `test_block_norm_matches_rendered_pixels` and
`test_rotated_pages_land_on_what_the_user_boxed`.

### Region OCR path (`POST /api/ocr`)

Renders **only the clipped region** at up to 900 DPI (never a full-page rasterise), then
`_prep_for_ocr()`: grayscale → upscale if shorter than 120px → optional invert → autocontrast →
unsharp mask → optional Otsu binarise → 12px white margin (Tesseract's line finder needs it).
Returns the OCR text plus a base64 preview of the exact crop that was fed to Tesseract.

Tesseract is located by `TESSERACT_CMD`, then the copy in the packaged build, then the one in `.runtime/env`, then `PATH`, then known Windows/macOS/Linux install paths, so
it works on Windows even when not on PATH. Absence degrades to HTTP 503 with an actionable message, and
`_tesseract_info()` feeds the UI banner and language dropdown.

### Clearing old text (`replace`) — invisible glyphs only

**Hard invariant: visible text is never deleted.** Only render-mode-3 glyphs are removable. A whole-page
box must still leave every drawn word intact (`test_whole_page_box_keeps_all_visible_text`). This is a
structural guarantee, not a warning the user can override — there is no flag that deletes visible text.

Boxes carry a `replace` flag (default on; `replace_existing` sets the request-wide default) controlling
whether the hidden layer goes.

The awkward part: `apply_redactions()` has **no render-mode filter** — it deletes every glyph meeting the
rectangle. Which rectangles get handed to it *is* the safety mechanism.

`_hidden_kind()` decides what counts as an OCR layer rather than content. Real files use several shapes and
missing one makes deletion look broken:

| shape | `get_texttrace()` reports | treated as |
| --- | --- | --- |
| render mode 3 | `type` 3 | hidden (`invisible`) |
| zero opacity | `opacity` 0 | hidden (`transparent`) |
| white fill (old OCR tools) | `type` 0, `color` ≈ (1,1,1), **same as white text on a dark background** | hidden (`white`), decided by experiment |
| painted before the scan image | `type` 0, plain black — **indistinguishable from content** | hidden (`behind image`), decided by experiment |
| clip-only, render mode 7 | **nothing at all** — the span is absent | hidden, but only reachable via the selection rect |
| modes 4/5/6 (clip + paint) | `type` 0 or 1 | visible |

**Burial is decided by rendering, not by draw order.** Some tools write the OCR text first and paint the
scan over it; the text is ordinary black text that nobody can see. Do not try to settle this from
`get_texttrace()["seqno"]` versus `get_image_info()["number"]` — they are *different sequences* (in the
sample's page 4 the image's real slot is 8, the gap in the span seqnos, while `number` reports 6). Instead
`_buried_candidates()` finds spans lying ≥90% inside an image rect and `_confirm_buried()` clears them on
a throwaway copy of the file, comparing renders of just that area. White-filled spans go through the same
test. Each group is tested at once (the common scan case); if that fails, spans are probed individually,
capped at `MAX_BURIAL_PROBES`. Confirmed spans are passed around as a set of `seqno` values (`buried`), and
`_proven_kind(span, buried)` is what decides whether a span may be deleted. `_hidden_kind()` alone is only a
suspicion for white text.

`_targeted_spans()` sorts the hidden lines a selection touches, and `_clearable_rects()` plans the deletion:

- A hidden line at least `COVERAGE_TO_DELETE` (20%) inside the selection is cleared **whole**, including the
  part outside. Selections never align with the OCR layer's own boxes, so per-glyph deletion left fragments;
  this is the behaviour users expect. `/api/ocr` reports the whole line for the same reason.
- Below the threshold the line is kept. One overlapping visible ink is kept too, and its `seqno` returned: a
  **set**, not a count, so several boxes that clip the same line report it once (`lines_protected`).
- If no visible glyph intersects the selection (the normal scan case), the selection rect itself is cleared
  too, which is the only way to reach clip-only mode-7 text. **Lines that must stay are cut out of it first**
  (`_subtract()`); without that it deletes them regardless of the threshold, and invisibly, so the guard sees
  nothing wrong. Redaction matches a glyph's **em box**, not the smaller bbox `get_texttrace()` reports, so
  each cut-out is padded by `max(2pt, 30% of the font size)`.
- Lines are cleared by `_core_rects()`, thin strips along their middle, never by bbox: glyph boxes of closely
  set lines overlap, so a bbox takes the neighbouring lines with it.
- `_off_layer_boxes()` counts text in switched-off layers as visible. It is missing from the render and from
  `get_texttrace()`, so neither the plan nor the appearance guard would notice losing it.

`_clear_invisible_text()` redacts with `add_redact_annot(rect, fill=False)` +
`apply_redactions(images=KEEP_IMAGES, graphics=KEEP_GRAPHICS, text=DROP_TEXT)`. **`fill=False` is
essential** — the default `fill=(1, 1, 1)` paints a white rectangle over the scan.

`apply_redactions()` also deletes every link it touches and applies redactions someone else left pending, and
neither shows up in a render. `_detach_annots()` therefore takes `/Annots` off the page beforehand, and
`save()` puts the untouched value back just before writing the file.

Boxes are grouped by page, and a page's redactions are applied **before** any text is inserted; reversing
that order makes `apply_redactions()` strip the text just written.

**The appearance guard makes the invariant enforced rather than intended.** `_clearing_is_invisible()`
rehearses each page's deletion on a throwaway copy and compares renders at `VERIFY_DPI`; if they differ,
nothing is deleted from that page and `pages_appearance_guarded` is reported. The correction is still
inserted. A misclassified layer therefore fails closed instead of destroying content.
`test_appearance_guard_refuses_a_damaging_deletion` monkey-patches `_visible_boxes` to empty to force that path.

**Verify-then-apply rather than apply-then-undo, deliberately.** An earlier version cleared the live page
and put it back afterwards with `delete_page()` + `insert_pdf()`. That produces a *new* page object, which
silently breaks everything referring to the old one: outline destinations resolved to `-1`, form fields
were renamed (`fld1` → `fld1 [33]`), both surviving `save(garbage=3)`, and the caller's own `page` handle
went stale mid-loop. Restoring only the content stream does not work either, because `apply_redactions()`
rewrites the page's **resources** as well, so the old stream ends up referring to XObjects that no longer
exist (`cannot find XObject resource 'fzImg0'`). `TestAppearanceGuardKeepsPageIdentity` asserts the TOC,
the widget names and the rendered pixels all survive a guarded save.

`chars_removed` compares the whole page's text before and after. Counting `get_text(clip=selection)` instead
under-reported a horizontally clipped span (12 of 28 characters) and double-counted two overlapping boxes.

`check_pdf_text.py --modes` prints each span's render mode and hidden/visible verdict using the app's own
`_proven_kind()`, and flags the character-count gap that indicates clip-only text. It is the first thing to
run when deletion appears to do nothing on a real file.

`_region_text()` returns `(visible_text, invisible_text)` for a region, filtered per glyph rather than via
`get_text(clip=...)`. `/api/ocr` surfaces both so the UI can say "this hidden text will go" and "this
visible text is kept" independently.

**What `/api/ocr` promises must be what `/api/save` does.** `_region_text()` qualifies a span on a bare
`intersects()`, while the save applies `COVERAGE_TO_DELETE` and skips anything overlapping ink, so the UI
used to offer (pre-checked) deletions that then silently did not happen — `chars_removed: 0` with a banner
that still said "Saved". Both therefore use `_targeted_spans()`: `/api/ocr` reports the doomed lines as
`existing_invisible_text` and the spared ones as `existing_kept_text`, and `existing_invisible_sticks_out`
when a doomed line continues outside the box.

Burial verdicts are memoised in `_BURIED_CACHE` keyed by `(doc_id, page)` and shared by `/api/hidden`,
`/api/ocr` and `/api/save` via `_confirm_buried_cached()`. `original.pdf` never changes once uploaded, so
the verdict is good for the document's life. Uncached, `/api/hidden` re-ran up to `MAX_BURIAL_PROBES`
render probes on every visit — 1.5-2.2 s per call on a 3.4 MB scan — which is most of what made paging
feel like the page was flickering.

### Hidden-text outlines (`GET /api/hidden/<doc_id>/<page>`)

The OCR layer is invisible, so the UI outlines it and lets the user click an object instead of guessing
where it sits. The endpoint returns each hidden span's text plus its rect **normalised in view space** —
`(bbox * page.rotation_matrix)` then divided by `page.rect` — which is the inverse of `_text_rect()` and is
what makes a click map straight back to a selection on rotated pages.

Each span also carries an `id` (its `seqno`), and the frontend's `spanKey()` keys regions off that.
Matching on the span's **text** instead collapsed two spans holding the same string onto one: on a page
with two hidden `Total`s, both outlines greyed out after the first click, the second was unreachable
(`select()` early-returns), it survived the save, and a correction typed for it was written at the *first*
one's coordinates. `spanKey()` falls back to text plus position when a span has no `seqno`.

Clicking an outline creates a region prefilled with that text, `replace` forced on, and **no OCR call** —
correcting a misread word should not risk a fresh misread. `sourceKey` links the region to the span so
re-clicking selects instead of duplicating, and claimed outlines render `.used`.

It deliberately does **not** focus the text field, which keeps `Delete` available as a global shortcut:
`Delete` calls `markDeleteOnly()` on the selected region, `Shift+Delete` discards it. That makes clearing a
bad layer a two-key loop (click outline, `Delete`) rather than a trip to the buttons. The keydown handler
still bails while an input is focused, so `Delete` inside the field is ordinary text editing.
`markDeleteOnly()` keeps `text` intact and only sets the flag, so the field can show it struck through and
**Keep text** can undo it; the empty string is substituted at save time.

Clip-only (mode 7) text cannot be outlined at all, so the response also carries `untraceable_chars`; the UI
reports it rather than implying the page is clean.

Drag-versus-tap on an outline is resolved in `pointerup`: a movement under 6px picks the outline up, larger
means the user was drawing a box that happened to start there. Outlines sit at `z-index: 1` under the user's
own boxes so they never steal a click.

### Delete-only regions

A box may carry `delete_only: true` with empty text, which clears the old text and writes nothing (`replace`
is forced on). Empty text *without* that flag is still ignored — otherwise an OCR pass that returned nothing
would silently delete the existing layer. Reported separately as `boxes_deleted_only`.

### Invisible text insertion (`POST /api/save`)

- `render_mode=3` (`INVISIBLE`) — neither fill nor stroke, so glyphs are selectable and searchable but
  never drawn. `test_app.py` asserts `3 Tr` appears in the content stream *and* that rendered page bytes
  stay identical to the original.
- Base-14 Helvetica (`helv`) avoids font embedding but limits the layer to **cp1252**. `_sanitize()` folds
  typographic quotes/dashes and replaces anything unencodable with `?`, returning the dropped characters
  so the UI can report them. `insert_text()` writes one byte per character and turns anything above 255 into
  a dot, so it is handed cp1252 byte values, not the characters. Supporting CJK/Cyrillic/Greek would mean embedding a TTF.
- `_insert_invisible_text()` writes **one PDF text line per input line**, each sized to fit both its share
  of the box height and the box width, measured in **view** space (see the coordinate contract above).
  Text is fitted to the *box*, not to the ink.
- The source document is opened and saved to a new path under `work/<doc_id>/output/`; the original bytes
  are never rewritten. A test hashes the stored original to prove it.

### Working storage

`work/<doc_id>/` (git-ignored) holds `original.pdf`, `meta.json`, `render/p<n>_<dpi>.png` (render cache),
`output/<stem>_ocr-fixed.pdf`, and `boxes.json` (provenance of the last save). `doc_id` is a 32-char hex
UUID and `_doc_dir()` validates it character by character — that check is what keeps path traversal out
of the work directory, so keep it if you refactor.

### Caching

`_no_cache()` sends `no-store` for `/`, `/api/*` and **`/static/*`**. A browser holding a stale `app.js`
after an update is indistinguishable from a broken feature, and there is nothing to gain from caching a
local file. `/api/page/*` is exempt: renders are large and immutable per (page, dpi), so that route sets its
own header. The frontend also guards `el.showhidden` for null, so a stale `index.html` degrades to "no
outlines" instead of throwing and taking the whole script down.

`no-store` is why the expensive work behind `/api/*` is cached in process instead (`_BURIED_CACHE`) and
per page in the frontend (`state.hiddenCache`).

### Error bodies

`_api_error()` renders every error under `/api/*` as `{"error", "message"}` JSON, unexpected exceptions
included, and `api()` in the frontend shows `message` as is. With Werkzeug's default HTML pages the user saw
bare status lines: a password-protected upload reported "BAD REQUEST". Keep new error paths on `abort()`;
they are covered automatically.

### Frontend

Classic script, no modules, no build step, no external requests (a strict local-only tool must not pull
from a CDN). Top-level `const state` holds boxes, selection and the saved flag.

**`renderList()` rebuilds the card list from scratch, destroying live DOM.** Consequences that already
caused one bug:

- `select()` must never call `renderList()` — it returns early on a no-op and otherwise only toggles CSS
  classes via `markSelection()`. Rebuilding on selection change replaced the textarea the user had just
  clicked, silently discarding every keystroke.
- Rebuilds that *are* necessary (add/remove/OCR-complete) save and restore the focused region plus caret
  offset, so an OCR response arriving for one region cannot yank the caret out of another.
- **The caret restore must not move the selection.** `ta.focus()` fires the textarea's focus listener,
  which selects that card — correct for a click, wrong for a restore. `restoringCaret` gates it. Without
  the gate, drawing a box while editing an earlier region handed the selection straight back to that
  region, and because the overlay's `pointerdown` calls `preventDefault()` (so the old field keeps focus)
  `runOcr`'s `typingElsewhere` check then refused to focus the new box: the next keystrokes appended to
  the *previous* region's corrected text. It also swallowed the documented outline + `Delete` loop.
- **`showPage()` early-returns for the page already shown**, and does *not* call `renderList()` at all,
  since no card depends on the current page. The clamp turns Left on page 1, and any out-of-range page
  number, into "the page you are on", which used to re-fetch the render, drop every outline, and rebuild
  the whole sidebar.
- **Hidden outlines are cached per page** (`state.hiddenCache`) and the loader no longer blanks them
  before awaiting, so only the first visit to a page can blink. They cannot simply be left up while
  loading, because they are positioned in the current page's coordinates.
- `loadHidden()`'s staleness guard checks **document and page**. A new upload resets to page 0, so the
  page alone let a reply about the previous document through, and clicking one of its outlines wrote the
  old file's text at the old file's coordinates into the new file.
- **OCR replies never overwrite what was typed while they were on their way.** The field stays editable
  while `b.busy`, and `b.edited` guards the assignment. Pressing **Re-OCR** clears that flag first, since it is
  a request for the reading.
- **A gesture must be torn down on `pointercancel` / `lostpointercapture`** (`endDrag()`), not only on
  `pointerup`. A stale non-null `drag` turned the next plain click into the end of the abandoned drag and
  created a phantom region that ran OCR and was written on save. `.overlay` also sets `touch-action: none`
  so a touch drag cannot become a scroll mid-gesture.

`tests/ui/ui.test.mjs` drives the real `static/app.js` in jsdom against a stubbed backend and guards
exactly these behaviours. It loads the script via an injected inline `<script>` with
`runScripts: 'dangerously'`, because `window.eval()` keeps strict-mode function declarations off `window`.

**Late answers.** Every edit must call `touch()`, which bumps `state.revision`; a save only marks the work as
saved if the revision has not moved since it started. Answers from `/api/ocr` and `/api/hidden` are dropped if
their region or document is gone. `leaveField()` blurs the active field when an outline or box is clicked, or
`Delete` would act on that field.

## Launcher conventions

`app.py` opens the browser (via `threading.Timer`), not the shell scripts — one code path for all
platforms, and it fires after the server is listening.

**Self-contained by design: the user installs nothing.** On the first run `start.sh` / `start.bat` fetch a
pinned, checksummed micromamba, use it to put Python, Tesseract and uv (`environment.yml`) in `.runtime/env`,
then uv installs `requirements.txt` there. Nothing may be written outside the project folder, which is why
`HOME` and the caches are redirected. Each step leaves a copy of the list it installed in `.runtime/env`, so
an interrupted setup or an edited list reruns it. Keep both scripts in step. Delete `.runtime` to start over.

`start.command` exists because macOS Finder opens a double-clicked `.sh` in an editor. `.gitattributes`
forces LF on `*.sh`/`*.command` (CRLF yields `bad interpreter: /usr/bin/env bash^M`) and CRLF on `*.bat`;
both shell scripts are committed with the exec bit set.

## Versioning and releases

`VERSION` at the repo root is the single source of truth (`X.Y.Z`, no leading `v`). Bump it in the same
commit as the change it belongs to, then tag that commit `vX.Y.Z` and push the tag — `.github/workflows/
release.yml` fires on `v*.*.*` tags, checks the tag against `VERSION` (fails the run on drift), and
publishes a GitHub Release with auto-generated notes. There is no separate "cut a release" step beyond
tagging.

### One-click updates (`updater.py`)

`GET /api/update` asks GitHub for the latest release and `POST /api/update` installs it. The check runs when
the page asks, not on the startup path, and any failure just means no offer. Its docstring explains the two
ways of installing; the rules that are easy to break:

- **Nothing is touched until the download has been unpacked in `.update/` and checked** (complete, and its
  `VERSION` is the one offered). `swap()` puts everything back if it fails midway. The packaged build also
  has to start (`--version`) before the old one makes way for it.
- `KEEP` lists what a download may never replace: `work/`, `.runtime/` and the like. Other files are replaced
  one at a time, so anything of the user's in the same folders stays.
- A git checkout is never updated in place, since it may hold unfinished work.
- The app restarts on the same port. That needs the server's socket not to be inherited (Flask makes it
  inheritable) and `SO_REUSEADDR` in `_pick_port()`. The page waits for `boot` in `/api/health` to change, then
  compares versions, so an update that did not take is reported rather than waited for.
- In `start.bat`, starting the app and what follows it must stay on **one line**: the file is replaced while it
  runs, and cmd reads batch files as it goes.
- The new version performs the final swap of a packaged build, so changes to `finish_update()` apply from the
  release that contains them. `_hand_over()` belongs to the old one, so keep `--finish-update <folder>` working.
- Source updates use GitHub's own zip of the tag. Files it needs (`needed` in `_download()`) cannot be renamed
  without stranding the installed copies.

`test_updater.py` covers all of this against a local stand-in for GitHub. The Windows parts (`start.bat`, the
restart in a new window, replacing a running exe) have not been run on Windows yet.

### Portable, zero-install builds (`packaging/`)

`release.yml`'s `build-windows` job produces `pdf-ocr-corrector-windows-portable.zip` and attaches it to
the GitHub Release: a `pyinstaller --onedir` build of `app.py` with Tesseract vendored inside it, so
end users need nothing pre-installed - not Python, not Tesseract. `--onedir` (a folder) rather than
`--onefile` (a self-extracting exe) is deliberate: `--onefile` re-extracts the whole bundle to a fresh
temp directory on *every* launch, which is slow and wasteful once Tesseract's language data is in the
mix (~100MB). `--onedir` just sits there; "portable" here means "zip the folder, move it, run the exe
inside it" rather than "single file."

`packaging/vendor_tesseract_windows.sh` builds the vendored Tesseract folder from two pinned sources
rather than trusting whatever's currently latest: it extracts `tesseract.exe` and its DLLs directly out
of the official NSIS installer *without running it* (`7z x installer.exe` - NSIS installers are
self-extracting 7z archives, no need for a GUI install just to get the files), then separately downloads
`eng.traineddata`/`osd.traineddata` from `tesseract-ocr/tessdata_fast` pinned to a commit. Language data
isn't in the installer archive itself - the installer fetches it from the network during setup - which
is why it needs a second source.

`app.py` splits `BASE_DIR` (where the executable lives - used for `work/`, which must persist across
runs and sit next to the exe, not in a temp extraction dir) from `RESOURCE_DIR` (`sys._MEIPASS` when
frozen - where bundled read-only assets like `static/`, `VERSION`, and the vendored Tesseract were
unpacked to) at import time; see the comment above `BASE_DIR` in `app.py`. `_find_tesseract()` checks
`RESOURCE_DIR/tesseract/tesseract.exe` right after the `TESSERACT_CMD` override, before falling back to
`PATH`/known install locations - the bundled copy should win over a stray system install by default,
since it's the version this build was actually tested against.

The `packaging/pdf-ocr-corrector.spec` file expects vendored assets at `packaging/vendor/<platform>/
tesseract/` (lowercase `platform.system()`) - `windows/` exists and is CI-verified; `darwin/`/`linux/`
don't have a vendoring script yet (see `TODO.md`). Unlike Windows, Tesseract on macOS/Linux is normally
dynamically linked against system libraries (Homebrew's `leptonica`, etc.), not a self-contained folder,
so vendoring it means collecting and rpath-fixing every shared library dependency (`dylibbundler` /
`patchelf`+`ldd`-style tooling) rather than just extracting an installer - a different, harder problem
per OS, not a copy-paste of the Windows script.

`packaging/vendor/`, `packaging/dist/`, and `packaging/build/` are gitignored - the vendored binaries and
build output are regenerated by CI (or `bash packaging/vendor_tesseract_windows.sh <dir>` locally) and
must never be committed.

## TODO.md is encrypted at rest, transparently

`TODO.md` is where outstanding, unimplemented work is tracked - check it for open tasks, and add to it
instead of leaving TODOs only in conversation or commit messages.

`TODO.md` reads and edits as plain text in the working tree; only the committed git blob is ciphertext.
This is `git-age` (https://github.com/prskr/git-age) - a `git-crypt`-style clean/smudge filter, chosen
over `git-crypt` itself because git-crypt has no working Windows distribution (no official Windows
binary, its Chocolatey package is delisted, and the only build path is a full MSYS2 toolchain for one
tool) and over plain SOPS because SOPS's encryption is non-deterministic, which makes a naive git filter
show spurious changes on every commit (see upstream getsops/sops#1137, still open).

`git age install` (run once per machine, writes to the *global* git config) registers the filters;
`.gitattributes` marks which paths go through them (`TODO.md filter=age diff=age merge=age -text`);
`.agerecipients` at the repo root lists the public key(s) allowed to decrypt, and is itself plaintext and
committed. The matching private key lives in `%LOCALAPPDATA%\git-age\keys.txt` on each machine - never
committed, never derivable from anything in the repo - and is backed up in Bitwarden as a Secure Note so
it can be restored on a new device. Adding a second device's key: generate a key there
(`git-age keys generate`), then from a device that already has access run `git-age add-recipient <new
public key>`, which appends it to `.agerecipients`, re-encrypts every tracked file, and commits.

`merge=age` is served by `tools/git-age-merge.sh`, registered **per clone** (the script ships with the
repo, so the path is repo-relative):

```bash
git config merge.age.driver 'bash tools/git-age-merge.sh %O %A %B %L %P'
```

It decrypts the three sides, runs `git merge-file` on the plaintext, and re-encrypts the result, so
conflicts arrive as ordinary markers in readable text. Without it git has no driver for that attribute and
silently falls back to its normal merge, which compares two *ciphertexts*: `-text` makes it a binary
conflict, and resolving that by taking one side drops everything the other machine wrote. The driver
refuses to write anything that is not age-encrypted into `%A`, since `%A` is a blob, not a working-tree
file, and plaintext there would be committed unencrypted.

It also strips CR before merging. `-text` is needed so git does not mangle the ciphertext, but it *also*
opts the file out of the repo's `eol=lf` rule, so a Windows editor can commit CRLF verbatim; merging that
against an LF side makes every line differ and produces a whole-file conflict that looks exactly like a
broken driver. (Found the hard way while testing this: a Python `write_text()` on Windows did it.)

Per-machine setup, all five steps, none of them derivable from the repo: install `git-age`
(`winget install prskr.git-age` on Windows, which appends its own package directory to the user PATH, so
existing shells need a restart before `git-age` resolves); run `git-age install` to register the filters
globally; restore the private key from Bitwarden to `%LOCALAPPDATA%\git-age\keys.txt`; run
`git config --global diff.age.textconv cat` so `git diff` shows plaintext instead of ciphertext noise; and
register the merge driver in each clone (the `git config merge.age.driver ...` line above). Check with
`git config --global --get-regexp '(filter|diff)\.age'`, which must list `filter.age.clean`,
`filter.age.smudge`, `filter.age.required` and `diff.age.textconv`, plus `git config --get merge.age.driver`
inside the clone.

Until those are done the failure looks like two different things: with no filter registered a checkout
leaves *ciphertext* in the working tree (git treats an undefined filter as pass-through, silently), while
with the filter registered but no key present every `git status`, `git add` or checkout touching
`TODO.md` dies with `no identities specified`, since `filter.age.required` is true. The second failure
is the safe one, and is why `required` is set.

**Swapping `.agerecipients` alone does not re-encrypt anything already committed.** `git-age`'s `clean`
filter decrypts HEAD's blob, compares it to the working-tree plaintext, and if they match byte-for-byte
it re-stages HEAD's *original ciphertext verbatim* rather than re-sealing to the current recipients -
this is what keeps unrelated commits from being pure encryption-nonce noise, but it means replacing a
recipient and then just running `git add` silently keeps the file encrypted to the *old* key. This
already happened once: an identity was discarded and replaced, `.agerecipients` was updated, `git add
TODO.md` reported the expected diff, and the commit still shipped ciphertext only the discarded key
could open. After changing `.agerecipients` for any reason other than `add-recipient` (which handles
this itself), run `git-age files re-encrypt` - it decrypts-and-reseals unconditionally, ignoring whether
the plaintext changed, and commits the result itself.

## Git

This repository lives under the `ja-ortiz-uniandes` GitHub account while the machine's default `gh`
account is a different one. `.git/config` carries a repo-local credential helper that fetches the right
token from the `gh` keyring, so `git` fetch/push work without `gh auth switch`. Note that `gh` CLI
commands still act as the globally active account, so anything beyond reading this public repo needs the
right token (`GH_TOKEN=$(gh auth token --user ja-ortiz-uniandes) gh ...`).
