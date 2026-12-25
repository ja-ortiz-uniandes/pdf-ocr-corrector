"""
PDF OCR Corrector - local-only web tool for patching missing OCR text into PDFs.

Everything runs on 127.0.0.1. Uploaded PDFs stay in ./work and are never sent
anywhere off this machine.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
from collections import Counter
from pathlib import Path

import pymupdf as fitz
import pytesseract
from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from PIL import Image, ImageFilter, ImageOps
from werkzeug.exceptions import HTTPException

from updater import UpdateError, Updater, finish_update

# Frozen (PyInstaller) builds split two directories that are identical when run from
# source: BASE_DIR is where the executable lives, used for anything that must persist
# across runs (work/); RESOURCE_DIR is where bundled read-only assets were extracted
# to (sys._MEIPASS - a fresh temp dir per run for --onefile builds), used for anything
# shipped inside the bundle (static/, VERSION, the vendored Tesseract).
FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = BASE_DIR

WORK_DIR = BASE_DIR / "work"
STATIC_DIR = RESOURCE_DIR / "static"
RUNTIME_ENV = BASE_DIR / ".runtime" / "env"      # made by the start scripts
BUNDLED_TESSERACT = RESOURCE_DIR / "tesseract" / "tesseract.exe"

VERSION = (RESOURCE_DIR / "VERSION").read_text(encoding="utf-8").strip()
GITHUB_REPO = "ja-ortiz-uniandes/pdf-ocr-corrector"
UPDATER = Updater(BASE_DIR, VERSION, GITHUB_REPO, FROZEN)
# Differs on every start, so the browser can tell when a restart has happened.
BOOT_ID = uuid.uuid4().hex

HOST = os.environ.get("PDFOCR_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("PDFOCR_PORT", "8765"))
OPEN_BROWSER = os.environ.get("PDFOCR_NO_BROWSER", "") == ""

# Font used for the invisible text layer. Base-14 Helvetica keeps the output
# PDF small and needs no embedding; its encoding is cp1252 (see _sanitize).
FONT_NAME = "helv"
FONT_METRICS = fitz.Font(FONT_NAME)

# Render mode 3 = "neither fill nor stroke" -> glyphs are invisible but still
# selectable, searchable and copyable.
INVISIBLE = 3

# Redaction flags for clearing a region's old text while leaving the scan
# itself alone: drop text objects, keep images and vector art untouched.
KEEP_IMAGES = fitz.PDF_REDACT_IMAGE_NONE
KEEP_GRAPHICS = fitz.PDF_REDACT_LINE_ART_NONE
DROP_TEXT = fitz.PDF_REDACT_TEXT_REMOVE

# How much of a hidden text object must fall inside the selection for the whole
# object to go. Selections rarely line up with the OCR layer's own boxes, so
# deleting per glyph leaves fragments; deleting the whole line once it is clearly
# targeted is what people actually mean by "fix this line".
COVERAGE_TO_DELETE = 0.20

# Resolution of the before/after comparison that enforces "the page must look
# the same". High enough to catch a stray glyph, cheap enough to run per page.
VERIFY_DPI = 110

MAX_RENDER_PIXELS = 40_000_000  # guard against absurd zoom levels

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 300 * 1024 * 1024  # 300 MB upload cap


# --------------------------------------------------------------------------- #
# Tesseract discovery
# --------------------------------------------------------------------------- #

def _find_tesseract() -> str | None:
    """
    Locate the tesseract binary: TESSERACT_CMD if set, else the copy the start
    scripts downloaded, else one installed on this computer.
    """
    explicit = os.environ.get("TESSERACT_CMD")
    if explicit and Path(explicit).exists():
        return explicit

    if BUNDLED_TESSERACT.exists():      # the Windows portable build
        return str(BUNDLED_TESSERACT)

    for relative in ("bin/tesseract", "Library/bin/tesseract.exe"):
        bundled = RUNTIME_ENV / relative
        if bundled.exists():
            # It remembers where it was first installed, so spell out where its
            # languages are in case the app's folder has been moved since.
            os.environ["TESSDATA_PREFIX"] = str(RUNTIME_ENV / "share" / "tessdata")
            return str(bundled)

    found = shutil.which("tesseract")
    if found:
        return found

    candidates = [
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Tesseract-OCR\tesseract.exe"),
        "/opt/homebrew/bin/tesseract",
        "/usr/local/bin/tesseract",
        "/usr/bin/tesseract",
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    return None


_TESS_CMD = _find_tesseract()
if _TESS_CMD:
    pytesseract.pytesseract.tesseract_cmd = _TESS_CMD


def _tesseract_info() -> dict:
    if not _TESS_CMD:
        return {"available": False, "cmd": None, "version": None, "langs": []}
    try:
        version = str(pytesseract.get_tesseract_version())
    except Exception as exc:  # pragma: no cover - environment dependent
        return {"available": False, "cmd": _TESS_CMD, "version": None,
                "langs": [], "error": str(exc)}
    try:
        langs = sorted(l for l in pytesseract.get_languages(config="") if l != "osd")
    except Exception:
        langs = ["eng"]
    return {"available": True, "cmd": _TESS_CMD, "version": version, "langs": langs}


# --------------------------------------------------------------------------- #
# Document storage helpers
# --------------------------------------------------------------------------- #

def _doc_dir(doc_id: str) -> Path:
    """Resolve a doc's working directory, rejecting anything path-ish."""
    if not isinstance(doc_id, str) or len(doc_id) != 32 or any(c not in "0123456789abcdef" for c in doc_id):
        abort(400, "invalid doc id")
    d = WORK_DIR / doc_id
    if not d.is_dir():
        abort(404, "unknown doc id")
    return d


def _original_pdf(doc_id: str) -> Path:
    path = _doc_dir(doc_id) / "original.pdf"
    if not path.exists():
        abort(404, "original pdf missing")
    return path


def _meta(doc_id: str) -> dict:
    return json.loads((_doc_dir(doc_id) / "meta.json").read_text(encoding="utf-8"))


def _output_name(filename: str) -> str:
    """Name of the corrected file, kept well under the 255-byte filename limit."""
    stem = Path(filename).stem.encode("utf-8")[:180].decode("utf-8", "ignore")
    return f"{stem or 'document'}_ocr-fixed.pdf"


# --------------------------------------------------------------------------- #
# Request parsing
# --------------------------------------------------------------------------- #

def _json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, "expected a JSON object")
    return data


def _int_field(data: dict, name: str, default: int) -> int:
    try:
        return int(data.get(name, default))
    except (TypeError, ValueError, OverflowError):
        abort(400, f"{name} must be a whole number")


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #

def _rect_from_norm(page: fitz.Page, norm: dict) -> fitz.Rect:
    """Convert a normalised (0..1) rect from the browser into page points."""
    rect = _clamped_rect(page, norm)
    if _too_small(rect):
        abort(400, "selection too small")
    return rect


def _too_small(rect: fitz.Rect) -> bool:
    return rect.width < 1 or rect.height < 1


def _clamped_rect(page: fitz.Page, norm: dict) -> fitz.Rect:
    """Like `_rect_from_norm`, but leaves judging the size to the caller."""
    pr = page.rect  # already accounts for /Rotate
    try:
        x0 = float(norm["x0"]); y0 = float(norm["y0"])
        x1 = float(norm["x1"]); y1 = float(norm["y1"])
    except (KeyError, TypeError, ValueError):
        abort(400, "bad rect")
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        abort(400, "bad rect")

    x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
    y0, y1 = sorted((max(0.0, min(1.0, y0)), max(0.0, min(1.0, y1))))

    return fitz.Rect(
        pr.x0 + x0 * pr.width,
        pr.y0 + y0 * pr.height,
        pr.x0 + x1 * pr.width,
        pr.y0 + y1 * pr.height,
    )


def _area(rect: fitz.Rect) -> float:
    """Rect.get_area() is missing from PyMuPDF 1.26.5, so do not rely on it."""
    return 0.0 if rect.is_empty else rect.width * rect.height


def _text_rect(page: fitz.Page, view_rect: fitz.Rect) -> fitz.Rect:
    """
    Convert a rect in *view* space into the space PyMuPDF's text APIs use.

    Two coordinate systems are in play and they differ on rotated pages:

      * view space   - what `page.rect` reports and what `get_pixmap()` renders,
                       i.e. exactly what the browser shows and the user draws on.
      * unrotated    - what `insert_text()`, `get_text()`, `search_for()`,
                       `get_texttrace()` and redaction annotations all operate in.
                       These are rotation-independent: /Rotate does not move them.

    For /Rotate 0 the two coincide, which is why the difference is easy to miss.
    For 90/180/270 the page's width and height swap and text written with a view
    rect lands in the wrong place. test_app.py anchors this against the position
    of the sample's grey block in the *rendered pixels*.
    """
    if not page.rotation:
        return view_rect
    return (view_rect * page.derotation_matrix).normalize()


def _image_rects(page: fitz.Page) -> list[fitz.Rect]:
    """Where each raster image sits, used to spot text that may be buried."""
    out: list[fitz.Rect] = []
    try:
        infos = page.get_image_info()
    except Exception:      # pragma: no cover - malformed page resources
        return out
    for info in infos:
        rect = fitz.Rect(info.get("bbox") or (0, 0, 0, 0))
        if not rect.is_empty:
            out.append(rect)
    return out


def _hidden_kind(span: dict) -> str | None:
    """
    Why a span paints no ink by itself, or None if it might be real content.

    Three shapes are decidable from the span alone:
      * render mode 3 - the standard invisible OCR layer (`type` 3 here)
      * zero opacity  - same intent, different mechanism
      * white fill    - what older OCR tools used before mode 3 caught on. White
                        text on a dark background looks the same from here, so
                        this one is only a suspicion until `_confirm_buried()`
                        has checked it; use `_proven_kind()` to act on it

    A fourth shape is *not* decidable here: ordinary black text painted before the
    scan image, which the picture then covers completely. Draw order cannot be read
    reliably off `get_texttrace()["seqno"]` versus `get_image_info()["number"]` -
    they are different sequences - so burial is settled by experiment instead, in
    `_confirm_buried()`.

    Clip-only text (render mode 7) paints nothing either, but `get_texttrace()`
    does not report it at all - see `_clearable_rects`, which falls back to the
    selection rectangle to catch it.
    """
    if span["type"] == INVISIBLE:
        return "invisible"
    if span.get("opacity") == 0:
        return "transparent"
    color = span.get("color")
    if span["type"] == 0 and color and len(color) == 3 and min(color) >= 0.99:
        return "white"
    return None


def _is_hidden(span: dict) -> bool:
    """Whether a span, judged on its own, looks like an OCR layer."""
    return _hidden_kind(span) is not None


def _proven_kind(span: dict, confirmed: set[int] = frozenset()) -> str | None:
    """
    Why a span is hidden, or None if it is, or might be, visible.

    `confirmed` comes from `_confirm_buried()`. White text and text behind an image
    count as hidden only when they are in it.
    """
    kind = _hidden_kind(span)
    if kind in (None, "white"):
        if span.get("seqno") not in confirmed:
            return None
        return kind or "behind image"
    return kind


def _core_rects(span: dict) -> list[fitz.Rect]:
    """
    Thin strips along the middle of a span, touching every glyph in it.

    Redaction deletes every glyph a rectangle meets, and glyph boxes of closely
    set lines overlap. Clearing a line by its full box would therefore take the
    lines above and below with it; a strip along its middle does not. Slanted
    text gets several short strips, because one straight strip would miss its ends.
    """
    dx, dy = span.get("dir") or (1, 0)
    horizontal = abs(dx) >= abs(dy)
    strips: list[fitz.Rect] = []
    run = None
    middle = half = 0.0

    def flush():
        if run is None:
            return
        if horizontal:
            strips.append(fitz.Rect(run.x0, middle - half, run.x1, middle + half))
        else:
            strips.append(fitz.Rect(middle - half, run.y0, middle + half, run.y1))

    for ch in span["chars"]:
        box = fitz.Rect(ch[3])
        if box.is_empty:
            continue
        centre = (box.y0 + box.y1) / 2 if horizontal else (box.x0 + box.x1) / 2
        thickness = box.height if horizontal else box.width
        if run is not None and abs(centre - middle) <= thickness * 0.05:
            run |= box
        else:
            flush()
            run, middle, half = box, centre, thickness * 0.05
    flush()
    return strips or [fitz.Rect(span["bbox"])]


def _buried_candidates(page: fitz.Page) -> list[dict]:
    """
    Spans that look like content but sit entirely inside a raster image.

    Either the image covers them - a buried OCR layer - or they were painted on
    top of it and are perfectly visible. `_confirm_buried()` decides which.
    """
    images = _image_rects(page)
    if not images:
        return []
    out = []
    for span in page.get_texttrace():
        if _is_hidden(span):
            continue
        box = fitz.Rect(span["bbox"])
        if _area(box) <= 0:
            continue
        if any(_area(box & img) / _area(box) >= 0.9 for img in images):
            out.append(span)
    return out


def _clearing_is_invisible(source: Path, page_no: int, rects: list[fitz.Rect],
                           clip: fitz.Rect | None = None) -> bool:
    """
    Decide by experiment whether clearing `rects` is invisible to the reader.

    Clears them on a throwaway copy of the file and compares renders, of the whole
    page or just of `clip` (unrotated space). Any failure counts as "no", so text
    is only ever deleted once this has actually been shown to be harmless.
    """
    if not rects:
        return False
    probe = fitz.open(source)
    try:
        page, _ = _detach_annots(probe, probe[page_no])
        if clip is not None:
            # get_pixmap() clips in view space, which differs on rotated pages. An
            # unconverted clip renders blank before and after, so all text there
            # would look hidden.
            clip = (clip * page.rotation_matrix).normalize()
        zoom = VERIFY_DPI / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        before = page.get_pixmap(matrix=matrix, clip=clip).tobytes("png")
        _clear_invisible_text(page, rects)
        return page.get_pixmap(matrix=matrix, clip=clip).tobytes("png") == before
    except Exception:      # pragma: no cover - never let a probe break a save
        app.logger.exception("deletion probe failed on page %s", page_no + 1)
        return False
    finally:
        probe.close()


# Cap on individual burial probes per page, so a pathological file cannot turn one
# request into thousands of renders. Each probe only renders one span's area.
MAX_BURIAL_PROBES = 60

# Burial verdicts, keyed by (doc_id, page). `original.pdf` never changes once
# uploaded, so a verdict is good for the life of the document. Without this,
# every /api/hidden re-ran the probes: measured at 1.5-2.2 s per call on a 3.4 MB
# scan, paid again on every page revisit, which is most of what made paging feel
# like the page was flickering.
_BURIED_CACHE: dict[tuple[str, int], frozenset[int]] = {}


def _confirm_buried_cached(doc_id: str, page: fitz.Page, source: Path,
                           page_no: int) -> frozenset[int]:
    key = (doc_id, page_no)
    cached = _BURIED_CACHE.get(key)
    if cached is None:
        cached = frozenset(_confirm_buried(page, source, page_no))
        _BURIED_CACHE[key] = cached
    return cached


def _confirm_buried(page: fitz.Page, source: Path, page_no: int) -> set[int]:
    """
    Sequence numbers of spans proven to be unseen by rendering the page without them.

    Covers the two shapes a span cannot settle by itself: text that may be buried
    under an image, and white text that may sit on a dark background. Each group is
    tried at once, which is the common case for a scan, and is only probed span by
    span when that fails, meaning the page mixes hidden and visible text of that kind.
    """
    white = [s for s in page.get_texttrace() if _hidden_kind(s) == "white"]
    confirmed: set[int] = set()
    for group in (_buried_candidates(page), white):
        group = [s for s in group if s.get("seqno") is not None]
        if _spans_unseen(source, page_no, group):
            confirmed.update(s["seqno"] for s in group)
            continue
        if len(group) < 2:
            continue
        for span in group[:MAX_BURIAL_PROBES]:
            if _spans_unseen(source, page_no, [span]):
                confirmed.add(span["seqno"])
    return confirmed


def _spans_unseen(source: Path, page_no: int, spans: list[dict]) -> bool:
    if not spans:
        return False
    clip = fitz.Rect(spans[0]["bbox"])
    for span in spans[1:]:
        clip |= fitz.Rect(span["bbox"])
    rects = [r for s in spans for r in _core_rects(s)]
    return _clearing_is_invisible(source, page_no, rects, clip + (-2, -2, 2, 2))


def _off_layer_boxes(page: fitz.Page, source: Path, page_no: int) -> list[fitz.Rect]:
    """
    Glyph boxes of text in PDF layers that are currently switched off.

    Such text is content (another language, say) that the reader can switch back
    on, but it is absent from both the render and get_texttrace(), so nothing else
    would notice it being deleted. Found by comparing with a copy that has every
    layer on. If that copy cannot be made, the whole page is treated as occupied.
    """
    if not page.parent.get_ocgs():
        return []

    def glyphs(p):
        for span in p.get_texttrace():
            for ch in span["chars"]:
                yield (ch[0], *(round(v, 1) for v in ch[3])), fitz.Rect(ch[3])

    try:
        with fitz.open(source) as copy:
            _switch_layers_on(copy)
            data = copy.tobytes()
        shown = Counter(key for key, _ in glyphs(page))
        boxes = []
        with fitz.open("pdf", data) as everything:
            for key, box in glyphs(everything[page_no]):
                if shown[key] > 0:
                    shown[key] -= 1
                elif not box.is_empty:
                    boxes.append(box)
        return boxes
    except Exception:      # pragma: no cover - malformed layer settings
        app.logger.exception("could not inspect layers on page %s", page_no + 1)
        return [fitz.Rect(-1e6, -1e6, 1e6, 1e6)]


def _switch_layers_on(doc: fitz.Document) -> None:
    xref, prefix = doc.pdf_catalog(), ""
    for name in ("OCProperties", "D"):
        kind, value = doc.xref_get_key(xref, prefix + name)
        if kind == "xref":
            xref, prefix = int(value.split()[0]), ""
        elif kind == "dict":
            prefix += name + "/"
        else:
            raise ValueError(f"no usable {name} in the PDF catalog")
    doc.xref_set_key(xref, prefix + "BaseState", "/ON")
    doc.xref_set_key(xref, prefix + "OFF", "[]")
    doc.xref_set_key(xref, prefix + "AS", "null")


def _region_text(page: fitz.Page, text_rect: fitz.Rect,
                 buried: set[int] = frozenset()) -> tuple[str, str]:
    """
    Return `(visible_text, invisible_text)` found inside `text_rect`.

    `text_rect` must already be in unrotated space (see `_text_rect`).

    Splitting the two matters because only the invisible half is ever deleted: a
    scanned page's bad OCR layer is drawn in render mode 3, so dropping it changes
    nothing on screen, whereas visible text *is* the page and must survive.
    """
    visible: list[str] = []
    invisible: list[str] = []
    for span in page.get_texttrace():
        if not fitz.Rect(span["bbox"]).intersects(text_rect):
            continue
        chars = "".join(
            chr(ch[0]) for ch in span["chars"]
            if fitz.Rect(ch[3]).intersects(text_rect)
        )
        if not chars.strip():
            continue
        (invisible if _proven_kind(span, buried) else visible).append(chars.strip())
    return " ".join(visible).strip(), " ".join(invisible).strip()


def _visible_boxes(page: fitz.Page, buried: set[int] = frozenset()) -> list[fitz.Rect]:
    """Bounding boxes of every glyph that actually paints ink on this page."""
    boxes: list[fitz.Rect] = []
    for span in page.get_texttrace():
        if _proven_kind(span, buried):
            continue
        for ch in span["chars"]:
            box = fitz.Rect(ch[3])
            if not box.is_empty:
                boxes.append(box)
    return boxes


def _targeted_spans(page: fitz.Page, text_rect: fitz.Rect, visible: list[fitz.Rect],
                    buried: set[int] = frozenset(),
                    ) -> tuple[list[dict], list[dict], list[dict]]:
    """
    Sort the hidden lines a selection touches into `(doomed, kept, protected)`.

    * doomed    - at least `COVERAGE_TO_DELETE` inside the selection: goes whole.
    * kept      - below that threshold: left alone.
    * protected - targeted, but it overlaps visible ink, so it has to stay.
    """
    doomed: list[dict] = []
    kept: list[dict] = []
    protected: list[dict] = []
    for span in page.get_texttrace():
        if not _proven_kind(span, buried):
            continue
        bbox = fitz.Rect(span["bbox"])
        overlap = _area(bbox & text_rect)
        if overlap <= 0:
            continue
        if overlap / _area(bbox) < COVERAGE_TO_DELETE:
            kept.append(span)
        elif any(bbox.intersects(v) for v in visible):
            protected.append(span)
        else:
            doomed.append(span)
    return doomed, kept, protected


def _span_text(span: dict) -> str:
    return "".join(chr(ch[0]) for ch in span["chars"]).strip()


def _sticks_out(span: dict, text_rect: fitz.Rect) -> bool:
    """Whether a line has characters outside the selection."""
    for ch in span["chars"]:
        box = fitz.Rect(ch[3])
        if chr(ch[0]).strip() and not box.is_empty:
            middle = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
            if middle not in text_rect:
                return True
    return False


def _subtract(rect: fitz.Rect, holes: list[fitz.Rect]) -> list[fitz.Rect]:
    """`rect` with `holes` cut out of it, as a list of plain rectangles."""
    pieces = [fitz.Rect(rect)]
    for hole in holes:
        remaining = []
        for p in pieces:
            cut = p & hole
            if cut.is_empty:
                remaining.append(p)
                continue
            remaining += [
                fitz.Rect(p.x0, p.y0, p.x1, cut.y0), fitz.Rect(p.x0, cut.y1, p.x1, p.y1),
                fitz.Rect(p.x0, cut.y0, cut.x0, cut.y1), fitz.Rect(cut.x1, cut.y0, p.x1, cut.y1),
            ]
        pieces = [p for p in remaining if p.width > 0.5 and p.height > 0.5]
    return pieces


def _clearable_rects(page: fitz.Page, text_rect: fitz.Rect,
                     visible: list[fitz.Rect],
                     buried: set[int] = frozenset()) -> tuple[list[fitz.Rect], set[int]]:
    """
    Decide what may be deleted for a selection, returning `(rects, protected)`.

    Redaction has no render-mode filter - it deletes every glyph meeting the
    rectangle - so which rectangles get handed over is the whole safety mechanism.

    Hidden lines at least `COVERAGE_TO_DELETE` inside the selection are cleared
    whole, including the part sticking out, so no fragments are left behind. Lines
    below that, and lines overlapping visible ink, stay.

    If the selection holds no visible text (the normal scan case), the selection
    itself is cleared too. That is the only way to reach hidden text that
    `get_texttrace()` cannot see, such as clip-only render mode 7. The lines that
    must stay are cut out of it first, or it would delete them regardless.
    """
    doomed, kept, protected = _targeted_spans(page, text_rect, visible, buried)
    rects = [r for span in doomed for r in _core_rects(span)]
    if not any(v.intersects(text_rect) for v in visible):
        holes = []
        for span in kept + protected:
            # Redaction matches a glyph's full em box, which is taller than the box
            # get_texttrace() reports by an amount that grows with the font size.
            pad = max(2.0, span["size"] * 0.3)
            holes.append(fitz.Rect(span["bbox"]) + (-pad, -pad, pad, pad))
        rects += _subtract(text_rect, holes)
    # Identities rather than a count, so that several boxes over the same line do
    # not report it several times.
    return rects, {s["seqno"] for s in protected}


def _detach_annots(doc: fitz.Document, page: fitz.Page) -> tuple[fitz.Page, str | None]:
    """
    Take the page's annotations off, returning the page and what to put back.

    Applying redactions deletes every link it touches, and also applies any
    redactions somebody else left pending in the file. With /Annots out of the way
    it can do neither. Set the returned value as the page's /Annots to restore them.
    """
    kind, value = doc.xref_get_key(page.xref, "Annots")
    if kind == "null":
        return page, None
    doc.xref_set_key(page.xref, "Annots", "null")
    return doc.reload_page(page), value


def _text_size(page: fitz.Page) -> int:
    """How many non-blank characters can be extracted from the page."""
    return len("".join(page.get_text("text").split()))


def _clear_invisible_text(page: fitz.Page, rects: list[fitz.Rect]) -> None:
    """
    Delete the glyphs covered by `rects` (unrotated space), leaving pixels alone.

    fill=False matters: add_redact_annot defaults to fill=(1, 1, 1), which would
    paint a white rectangle over the scan.
    """
    if not rects:
        return
    for rect in rects:
        page.add_redact_annot(rect, fill=False)
    page.apply_redactions(images=KEEP_IMAGES, graphics=KEEP_GRAPHICS, text=DROP_TEXT)


def _clamp_zoom(rect: fitz.Rect, zoom: float) -> float:
    """Shrink zoom if the requested pixmap would be unreasonably large."""
    px = (rect.width * zoom) * (rect.height * zoom)
    if px > MAX_RENDER_PIXELS:
        zoom *= (MAX_RENDER_PIXELS / px) ** 0.5
    return max(0.1, zoom)


# --------------------------------------------------------------------------- #
# OCR image preprocessing
# --------------------------------------------------------------------------- #

def _otsu_threshold(img: Image.Image) -> int:
    hist = img.histogram()
    total = sum(hist)
    if not total:
        return 127
    sum_all = sum(i * h for i, h in enumerate(hist))
    sum_b = 0.0
    w_b = 0
    best_var = -1.0
    thr = 127
    for i, h in enumerate(hist):
        w_b += h
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += i * h
        mean_b = sum_b / w_b
        mean_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (mean_b - mean_f) ** 2
        if var > best_var:
            best_var = var
            thr = i
    return thr


def _prep_for_ocr(img: Image.Image, min_height: int = 120,
                  binarize: bool = False, invert: bool = False) -> Image.Image:
    """Grayscale, upscale small crops, boost contrast and sharpen."""
    img = img.convert("L")

    if img.height < min_height:
        factor = min(4.0, min_height / max(1, img.height))
        img = img.resize(
            (max(1, int(img.width * factor)), max(1, int(img.height * factor))),
            Image.LANCZOS,
        )

    if invert:
        img = ImageOps.invert(img)

    img = ImageOps.autocontrast(img, cutoff=1)
    img = img.filter(ImageFilter.UnsharpMask(radius=1.5, percent=160, threshold=3))

    if binarize:
        thr = _otsu_threshold(img)
        img = img.point(lambda p, t=thr: 255 if p > t else 0, mode="L")

    # Small white margin helps Tesseract's line finder.
    return ImageOps.expand(img, border=12, fill=255)


# --------------------------------------------------------------------------- #
# Invisible text layer
# --------------------------------------------------------------------------- #

_TYPOGRAPHIC = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2010": "-", "\u2011": "-",
    "\u2026": "...", "\u00a0": " ", "\u200b": "", "\ufb01": "fi", "\ufb02": "fl",
}


def _sanitize(text: str) -> tuple[str, list[str]]:
    """Map text into the cp1252 range that base-14 Helvetica can encode."""
    for src, dst in _TYPOGRAPHIC.items():
        text = text.replace(src, dst)
    out: list[str] = []
    dropped: list[str] = []
    for ch in text:
        if ch in "\n\r\t":
            out.append(ch)
            continue
        try:
            ch.encode("cp1252")
        except UnicodeEncodeError:
            dropped.append(ch)
            out.append("?")
        else:
            out.append(ch)
    return "".join(out), sorted(set(dropped))


def _insert_invisible_text(page: fitz.Page, view_rect: fitz.Rect, text: str) -> int:
    """
    Lay `text` invisibly inside `view_rect`, one PDF text line per input line.

    Font size is chosen so each line fits both the line's vertical slot and the
    box width, so selection highlights line up with what is on the page. That is
    worked out in view space, where lines run left to right as the reader sees
    them; only the finished position is converted for insert_text(), which also
    needs the page's rotation to make the text run the right way.
    """
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return 0

    line_h = view_rect.height / len(lines)
    for i, line in enumerate(lines):
        width_at_1pt = FONT_METRICS.text_length(line, fontsize=1)
        size = line_h * 0.9
        if width_at_1pt > 0:
            size = min(size, view_rect.width / width_at_1pt)
        size = max(1.0, min(size, 200.0))
        baseline = fitz.Point(view_rect.x0, view_rect.y0 + line_h * i + line_h * 0.8)
        page.insert_text(
            baseline * page.derotation_matrix,
            # insert_text() writes one byte per character and turns anything above
            # 255 into a dot. The font reads those bytes as cp1252, so hand over
            # the cp1252 byte values; otherwise the euro sign and friends are lost.
            line.encode("cp1252").decode("latin-1"),
            fontname=FONT_NAME,
            fontsize=size,
            render_mode=INVISIBLE,
            color=(0, 0, 0),
            rotate=page.rotation,
        )
    return len(lines)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@app.after_request
def _no_cache(resp):
    # /static too: a browser holding a stale app.js after an update looks exactly
    # like a broken feature, and there is nothing to gain from caching locally.
    # Page renders are exempt - they are large, immutable per (page, dpi), and the
    # route sets its own caching header.
    if request.path.startswith("/api/page/"):
        return resp
    if (request.path.startswith("/api/") or request.path == "/"
            or request.path.startswith("/static/")):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


@app.errorhandler(Exception)
def _api_error(exc):
    """Send API errors as JSON, so the browser can show the actual reason."""
    is_http = isinstance(exc, HTTPException)
    if not request.path.startswith("/api/"):
        if is_http:
            return exc
        raise exc
    if not is_http:
        app.logger.exception("unexpected error on %s", request.path)
        return jsonify({"error": "internal_error",
                        "message": "something went wrong inside the app; "
                                   "the console window has the details"}), 500
    message = exc.description
    if exc.code == 413:
        limit = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        message = f"the file is larger than the {limit} MB limit"
    return jsonify({"error": exc.name, "message": message}), exc.code


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/health")
def health():
    return jsonify({
        "ok": True,
        "tesseract": _tesseract_info(),
        "pymupdf": fitz.__doc__.strip() if fitz.__doc__ else "",
        "work_dir": str(WORK_DIR),
        "version": VERSION,
        "boot": BOOT_ID,
    })


@app.get("/api/update")
def update_info():
    return jsonify(UPDATER.check())


@app.post("/api/update")
def install_update():
    """
    Install the given version, answer, then restart.

    Insisting on a JSON body is also what stops other websites from triggering this:
    browsers do not let them send one here.
    """
    version = str(_json_body().get("version") or "")
    try:
        restart = UPDATER.install(version)
    except UpdateError as exc:
        return jsonify({"error": "update_failed", "message": str(exc)}), 502
    # The page that asked is still open and must find the app where it was.
    os.environ["PDFOCR_PORT"] = str(app.config["SERVING_PORT"])
    os.environ["PDFOCR_NO_BROWSER"] = "1"
    threading.Timer(0.5, restart).start()
    return jsonify({"restarting": True})


def _read_pages(path: Path) -> list[dict]:
    """Describe each page of an uploaded file, rejecting what the app cannot edit."""
    with fitz.open(path) as doc:
        if doc.needs_pass:
            abort(400, "password-protected PDFs are not supported")
        if not doc.is_pdf:
            abort(400, "this file is not really a PDF, despite its name")
        if (doc.metadata or {}).get("encryption"):
            # Opens without a password, but restricts copying or editing. Saving
            # would silently strip those restrictions.
            abort(400, "this PDF is encrypted (its owner restricted what can be done "
                       "with it), which is not supported")
        if not doc.page_count:
            abort(400, "this PDF has no pages")
        return [{
            "index": i,
            "width": round(p.rect.width, 2),
            "height": round(p.rect.height, 2),
            "rotation": p.rotation,
            "has_text": bool(p.get_text("text").strip()),
        } for i, p in enumerate(doc)]


@app.post("/api/upload")
def upload():
    f = request.files.get("pdf")
    if f is None or not f.filename:
        abort(400, "no file uploaded")
    if not f.filename.lower().endswith(".pdf"):
        abort(400, "only .pdf files are accepted")

    doc_id = uuid.uuid4().hex
    ddir = WORK_DIR / doc_id
    (ddir / "render").mkdir(parents=True, exist_ok=True)
    target = ddir / "original.pdf"
    f.save(target)

    try:
        pages = _read_pages(target)
    except HTTPException:
        shutil.rmtree(ddir, ignore_errors=True)
        raise
    except Exception:
        app.logger.exception("could not read the uploaded PDF")
        shutil.rmtree(ddir, ignore_errors=True)
        abort(400, "this file is damaged or is not really a PDF")

    meta = {"doc_id": doc_id, "filename": f.filename, "pages": pages}
    (ddir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return jsonify(meta)


@app.get("/api/page/<doc_id>/<int:page_no>.png")
def page_png(doc_id: str, page_no: int):
    dpi = max(50, min(300, request.args.get("dpi", 150, type=int)))
    ddir = _doc_dir(doc_id)
    cached = ddir / "render" / f"p{page_no}_{dpi}.png"
    if not cached.exists():
        doc = fitz.open(_original_pdf(doc_id))
        try:
            if not 0 <= page_no < doc.page_count:
                abort(404, "page out of range")
            page = doc[page_no]
            zoom = _clamp_zoom(page.rect, dpi / 72.0)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            pix.save(cached)
        finally:
            doc.close()
    resp = send_file(cached, mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@app.get("/api/hidden/<doc_id>/<int:page_no>")
def hidden_spans(doc_id: str, page_no: int):
    """
    List the page's hidden text objects so the UI can outline them.

    Rects come back normalised in *view* space, matching what the browser draws
    on, so a click maps straight to a selection.
    """
    source = _original_pdf(doc_id)
    doc = fitz.open(source)
    try:
        if not 0 <= page_no < doc.page_count:
            abort(404, "page out of range")
        page = doc[page_no]
        pr = page.rect
        buried = _confirm_buried_cached(doc_id, page, source, page_no)
        spans = []
        traced = 0
        for span in page.get_texttrace():
            traced += len(span["chars"])
            kind = _proven_kind(span, buried)
            if kind is None:
                continue
            text = _span_text(span)
            if not text:
                continue
            box = fitz.Rect(span["bbox"])
            if box.is_empty:
                continue
            view = (box * page.rotation_matrix).normalize()
            if not view.intersects(pr):
                continue      # off the page: nothing to outline or to click
            spans.append({
                "text": text,
                # Identity, so the UI can tell two spans holding the same string
                # apart. Keying on the text alone made the second "Total" on a
                # page unclickable, and a correction typed after clicking it was
                # written at the first one's coordinates.
                "id": span.get("seqno"),
                "mode": span["type"],
                "kind": kind,
                "rect": {
                    "x0": (view.x0 - pr.x0) / pr.width,
                    "y0": (view.y0 - pr.y0) / pr.height,
                    "x1": (view.x1 - pr.x0) / pr.width,
                    "y1": (view.y1 - pr.y0) / pr.height,
                },
            })

        # Clip-only text (render mode 7) never shows up in get_texttrace(), so it
        # cannot be outlined. Tell the UI how much text is unaccounted for, so it
        # can say "draw a box over it instead" rather than implying there is none.
        extracted = len("".join(page.get_text("text").split()))
        spans.sort(key=lambda s: (round(s["rect"]["y0"], 3), s["rect"]["x0"]))
        return jsonify({
            "spans": spans,
            "untraceable_chars": max(0, extracted - traced),
        })
    finally:
        doc.close()


@app.post("/api/ocr")
def ocr():
    data = _json_body()
    doc_id = data.get("doc_id", "")
    page_no = _int_field(data, "page", 0)
    lang = str(data.get("lang") or "eng")[:64]
    psm = _int_field(data, "psm", 6)
    ocr_dpi = max(150, min(900, _int_field(data, "ocr_dpi", 400)))
    binarize = bool(data.get("binarize"))
    invert = bool(data.get("invert"))

    if psm not in (1, 3, 4, 6, 7, 8, 11, 13):
        abort(400, "unsupported psm")
    if not all(c.isalnum() or c in "+_" for c in lang):
        abort(400, "bad lang code")

    info = _tesseract_info()
    if not info["available"]:
        return jsonify({"error": "tesseract_missing",
                        "message": "Tesseract, the program that reads text, was not found. "
                                   "Start the app with its start script, which "
                                   "downloads it."}), 503

    source = _original_pdf(doc_id)
    doc = fitz.open(source)
    try:
        if not 0 <= page_no < doc.page_count:
            abort(404, "page out of range")
        page = doc[page_no]
        rect = _rect_from_norm(page, data.get("rect") or {})
        zoom = _clamp_zoom(rect, ocr_dpi / 72.0)
        # get_pixmap() clips in view space - the same space the browser drew in.
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=rect, alpha=False)
        raw = Image.open(io.BytesIO(pix.tobytes("png")))
        text_rect = _text_rect(page, rect)
        buried = _confirm_buried_cached(doc_id, page, source, page_no)
        visible_text, _ = _region_text(page, text_rect, buried)
        # Report whole lines, because whole lines are what a save deletes.
        occupied = _visible_boxes(page, buried) + _off_layer_boxes(page, source, page_no)
        doomed, kept, _ = _targeted_spans(page, text_rect, occupied, buried)
        invisible_text = " ".join(filter(None, map(_span_text, doomed)))
        kept_text = " ".join(filter(None, map(_span_text, kept)))
        sticks_out = any(_sticks_out(s, text_rect) for s in doomed)
    finally:
        doc.close()

    prepped = _prep_for_ocr(raw, binarize=binarize, invert=invert)
    config = f"--oem 3 --psm {psm} -c preserve_interword_spaces=1"
    try:
        text = pytesseract.image_to_string(prepped, lang=lang, config=config)
    except pytesseract.TesseractError as exc:
        return jsonify({"error": "tesseract_failed", "message": str(exc)}), 500

    text = "\n".join(ln.rstrip() for ln in text.splitlines())
    text = "\n".join(ln for ln in text.split("\n") if ln.strip())

    preview = raw.copy()
    preview.thumbnail((640, 640), Image.LANCZOS)
    buf = io.BytesIO()
    preview.save(buf, format="PNG")

    return jsonify({
        "text": text,
        "existing_invisible_text": invisible_text,
        "existing_invisible_sticks_out": sticks_out,
        "existing_kept_text": kept_text,
        "existing_visible_text": visible_text,
        "crop_size": [prepped.width, prepped.height],
        "preview": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(),
    })


@app.post("/api/save")
def save():
    data = _json_body()
    doc_id = data.get("doc_id", "")
    boxes = data.get("boxes") or []
    if not isinstance(boxes, list) or not boxes:
        abort(400, "no boxes to save")

    ddir = _doc_dir(doc_id)
    meta = _meta(doc_id)
    out_dir = ddir / "output"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / _output_name(meta["filename"])

    default_replace = bool(data.get("replace_existing", True))

    source = _original_pdf(doc_id)
    doc = fitz.open(source)
    applied = 0
    cleared_only = 0
    too_small = 0
    lines_written = 0
    chars_removed = 0
    lines_protected = 0
    appearance_guard = 0
    dropped_chars: set[str] = set()
    detached: dict[int, str] = {}      # page xref -> /Annots to put back
    try:
        # Group by page so each page's redactions can be applied in one pass
        # before any new text is written: apply_redactions() would otherwise
        # strip the very text just inserted.
        by_page: dict[int, list[tuple[fitz.Rect, fitz.Rect, str, bool]]] = {}
        for box in boxes:
            if not isinstance(box, dict) or not isinstance(box.get("text") or "", str):
                abort(400, "bad box")
            text = (box.get("text") or "").strip()
            # A box with no text is only meaningful when it was explicitly marked
            # for deletion - clicking a hidden text object and choosing to drop it.
            # Otherwise an empty OCR result would silently delete the old text.
            delete_only = bool(box.get("delete_only"))
            if not text and not delete_only:
                continue
            page_no = _int_field(box, "page", 0)
            if not 0 <= page_no < doc.page_count:
                continue
            view_rect = _clamped_rect(doc[page_no], box.get("rect") or {})
            if _too_small(view_rect):
                too_small += 1      # report it, but do not lose the other boxes
                continue
            replace = True if delete_only else bool(box.get("replace", default_replace))
            by_page.setdefault(page_no, []).append((view_rect, text, replace))

        if not by_page:
            abort(400, "every box was too small" if too_small else "every box was empty")

        for page_no, items in sorted(by_page.items()):
            page = doc[page_no]

            to_clear: list[fitz.Rect] = []
            protected_lines: set[int] = set()
            if any(replace for _, _, replace in items):
                # Only hidden text is ever deleted. White text and text under an
                # image count as hidden once proven so by experiment.
                buried = _confirm_buried_cached(doc_id, page, source, page_no)
                occupied = (_visible_boxes(page, buried)
                            + _off_layer_boxes(page, source, page_no))
                for view_rect, _, replace in items:
                    if not replace:
                        continue
                    # The browser draws on the rendered (view) image; finding and
                    # deleting text needs unrotated coordinates instead.
                    rects, protected = _clearable_rects(
                        page, _text_rect(page, view_rect), occupied, buried)
                    to_clear.extend(rects)
                    protected_lines |= protected
                lines_protected += len(protected_lines)

            # The deletion is rehearsed on a throwaway copy first. If anything
            # visible would go with it, it is refused outright rather than handing
            # back a PDF that lost words. The correction is still added.
            if to_clear and not _clearing_is_invisible(source, page_no, to_clear):
                appearance_guard += 1
            elif to_clear:
                page, annots = _detach_annots(doc, page)
                if annots is not None:
                    detached[page.xref] = annots
                before = _text_size(page)
                _clear_invisible_text(page, to_clear)
                chars_removed += max(0, before - _text_size(page))

            for view_rect, text, _ in items:
                if not text:
                    cleared_only += 1      # a delete-only box: nothing to write
                    continue
                clean, dropped = _sanitize(text)
                dropped_chars.update(dropped)
                lines_written += _insert_invisible_text(page, view_rect, clean)
                applied += 1

        for xref, annots in detached.items():
            doc.xref_set_key(xref, "Annots", annots)
        doc.save(str(out_path), garbage=3, deflate=True)
    finally:
        doc.close()

    (ddir / "boxes.json").write_text(
        json.dumps({"filename": meta["filename"], "boxes": boxes}, indent=2),
        encoding="utf-8",
    )

    return jsonify({
        "boxes_applied": applied,
        "boxes_deleted_only": cleared_only,
        "boxes_too_small": too_small,
        "lines_written": lines_written,
        "chars_removed": chars_removed,
        "lines_protected": lines_protected,
        "pages_appearance_guarded": appearance_guard,
        "unsupported_chars": sorted(dropped_chars),
        "output_name": out_path.name,
        "output_path": str(out_path),
        "download_url": f"/api/download/{doc_id}",
    })


@app.get("/api/download/<doc_id>")
def download(doc_id: str):
    ddir = _doc_dir(doc_id)
    meta = _meta(doc_id)
    out_path = ddir / "output" / _output_name(meta["filename"])
    if not out_path.exists():
        abort(404, "nothing saved yet")
    return send_file(out_path, mimetype="application/pdf",
                     as_attachment=True, download_name=out_path.name)


@app.delete("/api/doc/<doc_id>")
def delete_doc(doc_id: str):
    ddir = _doc_dir(doc_id)
    shutil.rmtree(ddir, ignore_errors=True)
    return jsonify({"deleted": doc_id})


# --------------------------------------------------------------------------- #
# Launcher
# --------------------------------------------------------------------------- #

def _pick_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 20):
        with socket.socket() as s:
            if os.name == "posix":
                # Just after a restart the port still looks taken for a while, unless
                # this is set. It could then be shared by mistake, so ask first.
                with socket.socket() as probe:
                    if probe.connect_ex((host, port)) == 0:
                        continue
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return port
            except OSError:
                continue
    raise SystemExit(f"No free port in range {preferred}-{preferred + 19}")


def _announce_update() -> None:
    info = UPDATER.check()
    if info["available"]:
        print(f"  Version {info['latest']} is available (you have {VERSION}): {info['url']}")


def main() -> None:
    if sys.argv[1:2] == ["--finish-update"]:
        finish_update(Path(sys.argv[2]))
        return
    if sys.argv[1:2] == ["--version"]:
        print(VERSION)
        return
    WORK_DIR.mkdir(exist_ok=True)
    UPDATER.clean_up()      # left over from the update that started this version
    port = app.config["SERVING_PORT"] = _pick_port(HOST, DEFAULT_PORT)
    url = f"http://{HOST}:{port}"

    info = _tesseract_info()
    print("=" * 66)
    print(f"  PDF OCR Corrector  v{VERSION}  -  everything stays on this machine")
    print("=" * 66)
    if info["available"]:
        print(f"  Tesseract {info['version']}  ({info['cmd']})")
        print(f"  Languages: {', '.join(info['langs']) or 'none found'}")
    else:
        print("  WARNING: Tesseract not found, so boxes cannot be read. Start the app")
        print("           with start.bat, start.command or start.sh to download it.")
    print(f"  Serving  {url}")
    print("  Press Ctrl+C to stop.")
    print("=" * 66)

    # In the background, so a slow or missing connection never delays the start.
    threading.Thread(target=_announce_update, daemon=True).start()
    if OPEN_BROWSER:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    app.run(host=HOST, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    main()
