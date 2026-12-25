"""
Tests for the pieces that are easy to get quietly wrong: where the invisible
text lands, that it really is invisible, that the page still renders
identically, and that the original file is untouched.

Run:  .runtime\\env\\python -m unittest test_app        (Windows)
      .runtime/env/bin/python -m unittest test_app             (macOS / Linux)

The OCR tests skip themselves if Tesseract is not installed.
"""

from __future__ import annotations

import hashlib
import io
import shutil
import unittest
import warnings
from pathlib import Path

import pymupdf as fitz
from PIL import Image

import app as A
import make_sample

SAMPLE = Path(make_sample.OUT)

# Werkzeug's test client hands back lazily-closed file wrappers for send_file
# responses; the warnings are noise, not leaks in this app.
warnings.filterwarnings("ignore", category=ResourceWarning)

# Page 3's flattened grey block, in unrotated PDF coordinates, derived from
# make_sample.py: x = MARGIN .. PAGE_W - MARGIN, y = 166 .. 341.
BLOCK_UNROTATED = fitz.Rect(56, 166, 539, 341)


def block_view_norm(page: fitz.Page) -> dict:
    """
    Where the grey block sits in the *rendered* image, normalised 0..1.

    This is the shape the browser posts. Going through `rotation_matrix` is what
    makes rotation tests meaningful rather than circular - and
    `test_block_norm_matches_rendered_pixels` anchors this helper itself against
    the actual pixels.
    """
    view = (fitz.Rect(BLOCK_UNROTATED) * page.rotation_matrix).normalize()
    pr = page.rect
    return {
        "x0": (view.x0 - pr.x0) / pr.width, "y0": (view.y0 - pr.y0) / pr.height,
        "x1": (view.x1 - pr.x0) / pr.width, "y1": (view.y1 - pr.y0) / pr.height,
    }


def find_grey_block(page: fitz.Page, dpi: int = 100) -> tuple[float, float, float, float]:
    """Locate the grey block by scanning rendered pixels; returns view-normalised rect."""
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
    w, h = img.size
    px = img.load()
    xs, ys = [], []
    for y in range(0, h, 2):
        for x in range(0, w, 2):
            r, g, b = px[x, y]
            # block fill is (0.94, 0.94, 0.92) -> roughly (240, 240, 235)
            if 232 <= r <= 245 and 232 <= g <= 245 and 228 <= b <= 240 and r - b >= 3:
                xs.append(x)
                ys.append(y)
    if not xs:
        raise AssertionError("grey block not found in the rendered page")
    return min(xs) / w, min(ys) / h, max(xs) / w, max(ys) / h


def _ensure_sample() -> None:
    if not SAMPLE.exists():
        make_sample.main()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_sample()
        A.WORK_DIR.mkdir(exist_ok=True)
        cls.client = A.app.test_client()
        cls.doc_ids: list[str] = []

    @classmethod
    def tearDownClass(cls):
        for doc_id in cls.doc_ids:
            shutil.rmtree(A.WORK_DIR / doc_id, ignore_errors=True)

    def upload(self, data: bytes, name: str = "test.pdf") -> str:
        res = self.client.post(
            "/api/upload",
            data={"pdf": (io.BytesIO(data), name)},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        doc_id = res.get_json()["doc_id"]
        type(self).doc_ids.append(doc_id)
        return doc_id

    def save(self, doc_id: str, boxes: list[dict]) -> dict:
        res = self.client.post("/api/save", json={"doc_id": doc_id, "boxes": boxes})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    @staticmethod
    def norm_hits(page: fitz.Page, needle: str) -> list[tuple[float, float, float, float]]:
        pr = page.rect
        return [(
            (h.x0 - pr.x0) / pr.width, (h.y0 - pr.y0) / pr.height,
            (h.x1 - pr.x0) / pr.width, (h.y1 - pr.y0) / pr.height,
        ) for h in page.search_for(needle)]


class TestUploadAndRender(Base):
    def test_page_metadata(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        meta = A._meta(doc_id)
        self.assertEqual(len(meta["pages"]), 4)
        self.assertAlmostEqual(meta["pages"][0]["width"], 595, delta=1)
        self.assertAlmostEqual(meta["pages"][0]["height"], 842, delta=1)

    def test_render_png_and_cache(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        for _ in range(2):  # second call comes from the on-disk cache
            res = self.client.get(f"/api/page/{doc_id}/0.png?dpi=120")
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.headers["Content-Type"], "image/png")
            self.assertGreater(len(res.data), 5000)
        self.assertTrue((A.WORK_DIR / doc_id / "render" / "p0_120.png").exists())

    def test_rejects_bad_input(self):
        cases = [
            (b"not a pdf at all", "x.pdf"),
            (b"whatever", "x.txt"),
        ]
        for data, name in cases:
            res = self.client.post(
                "/api/upload",
                data={"pdf": (io.BytesIO(data), name)},
                content_type="multipart/form-data",
            )
            self.assertEqual(res.status_code, 400, name)

    def test_rejects_bad_doc_ids(self):
        self.assertEqual(self.client.get("/api/page/nope/0.png").status_code, 400)
        self.assertEqual(self.client.get("/api/page/" + "a" * 32 + "/0.png").status_code, 404)

    def test_page_out_of_range(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        self.assertEqual(self.client.get(f"/api/page/{doc_id}/99.png").status_code, 404)

    def test_static_assets(self):
        for path in ("/", "/static/app.js", "/static/style.css"):
            self.assertEqual(self.client.get(path).status_code, 200, path)


class TestInvisibleText(Base):
    RECT = {"x0": 0.15, "y0": 0.30, "x1": 0.85, "y1": 0.40}

    def test_text_is_searchable_and_invisible(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "PATCHED MARKER 42"}])
        self.assertEqual(out["boxes_applied"], 1)

        doc = fitz.open(out["output_path"])
        try:
            page = doc[0]
            self.assertIn("PATCHED MARKER 42", page.get_text("text"))
            streams = b"".join(doc.xref_stream(x) for x in page.get_contents())
            self.assertIn(b"3 Tr", streams, "text render mode 3 (invisible) missing")
        finally:
            doc.close()

    def test_appearance_unchanged(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "INVISIBLE"}])
        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            for i in range(original.page_count):
                before = original[i].get_pixmap(dpi=110).tobytes("png")
                after = patched[i].get_pixmap(dpi=110).tobytes("png")
                self.assertEqual(before, after, f"page {i + 1} changed visually")
        finally:
            original.close()
            patched.close()

    def test_original_file_untouched(self):
        before = hashlib.sha256(SAMPLE.read_bytes()).hexdigest()
        doc_id = self.upload(SAMPLE.read_bytes())
        self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "SOMETHING"}])
        stored = A.WORK_DIR / doc_id / "original.pdf"
        self.assertEqual(hashlib.sha256(stored.read_bytes()).hexdigest(), before)
        self.assertEqual(hashlib.sha256(SAMPLE.read_bytes()).hexdigest(), before)

    def test_lands_inside_requested_box(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "ALIGNMENT PROBE"}])
        doc = fitz.open(out["output_path"])
        try:
            hits = self.norm_hits(doc[0], "ALIGNMENT PROBE")
            self.assertEqual(len(hits), 1)
            x0, y0, x1, y1 = hits[0]
            self.assertAlmostEqual(x0, self.RECT["x0"], delta=0.01)
            self.assertGreaterEqual(y0, self.RECT["y0"] - 0.03)
            self.assertLessEqual(y1, self.RECT["y1"] + 0.03)
            self.assertLessEqual(x1, self.RECT["x1"] + 0.03)
        finally:
            doc.close()

    def test_block_norm_matches_rendered_pixels(self):
        """
        Anchor: the helper the rotation tests rely on must agree with the pixels
        the user actually sees, at every rotation.
        """
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                doc = fitz.open(SAMPLE)
                try:
                    page = doc[2]
                    page.set_rotation(rotation)
                    expected = block_view_norm(page)
                    x0, y0, x1, y1 = find_grey_block(page)
                    self.assertAlmostEqual(x0, expected["x0"], delta=0.02)
                    self.assertAlmostEqual(y0, expected["y0"], delta=0.02)
                    self.assertAlmostEqual(x1, expected["x1"], delta=0.02)
                    self.assertAlmostEqual(y1, expected["y1"], delta=0.02)
                finally:
                    doc.close()

    def test_rotated_pages_land_on_what_the_user_boxed(self):
        """
        A box drawn over the rendered grey block must place text *on that block*
        in the PDF, for every /Rotate value.

        Comparing insert position against search_for() would prove nothing here:
        both APIs work in unrotated space, so a wrong view->unrotated mapping
        stays invisible. The independent reference is BLOCK_UNROTATED, taken from
        make_sample.py and cross-checked against rendered pixels above.
        """
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                src = fitz.open(SAMPLE)
                src[2].set_rotation(rotation)
                data = src.tobytes()
                norm = block_view_norm(src[2])
                src.close()

                doc_id = self.upload(data, f"rot{rotation}.pdf")
                out = self.save(doc_id, [{
                    "page": 2, "rect": norm, "replace": False, "text": "ROTATION PROBE",
                }])
                doc = fitz.open(out["output_path"])
                try:
                    page = doc[2]
                    self.assertEqual(page.rotation, rotation, "/Rotate not preserved")
                    hits = page.search_for("ROTATION PROBE")
                    self.assertEqual(len(hits), 1, "probe text not found")
                    landed = hits[0]
                    target = fitz.Rect(BLOCK_UNROTATED) + (-6, -6, 6, 6)
                    self.assertTrue(
                        target.contains(landed),
                        f"rot {rotation}: text landed at {tuple(round(v) for v in landed)}, "
                        f"outside the boxed block {tuple(round(v) for v in target)}",
                    )
                finally:
                    doc.close()

    def test_ocr_crop_follows_the_rendered_orientation(self):
        """
        The OCR crop is clipped in view space, so a 90 degree page must yield a
        crop that is taller than wide - proof the clip did not use text space.
        """
        if not A._tesseract_info()["available"]:
            self.skipTest("Tesseract is not installed")
        for rotation, expect_tall in ((0, False), (90, True), (180, False), (270, True)):
            with self.subTest(rotation=rotation):
                src = fitz.open(SAMPLE)
                src[2].set_rotation(rotation)
                data = src.tobytes()
                norm = block_view_norm(src[2])
                src.close()

                doc_id = self.upload(data, f"crop{rotation}.pdf")
                res = self.client.post("/api/ocr", json={
                    "doc_id": doc_id, "page": 2, "rect": norm, "psm": 6, "ocr_dpi": 200,
                })
                self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
                w, h = res.get_json()["crop_size"]
                self.assertEqual(h > w, expect_tall, f"rot {rotation}: crop is {w}x{h}")

    def test_multiline_becomes_one_line_each(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": 1,
            "rect": {"x0": 0.1, "y0": 0.25, "x1": 0.9, "y1": 0.45},
            "text": "LINE ALPHA\nLINE BETA\n\nLINE GAMMA\n   ",
        }])
        self.assertEqual(out["lines_written"], 3, "blank lines should be dropped")
        doc = fitz.open(out["output_path"])
        try:
            text = doc[1].get_text("text")
            ys = []
            for needle in ("LINE ALPHA", "LINE BETA", "LINE GAMMA"):
                self.assertIn(needle, text)
                ys.append(self.norm_hits(doc[1], needle)[0][1])
            self.assertEqual(ys, sorted(ys), "lines must stay in reading order")
        finally:
            doc.close()

    def test_multiple_boxes_and_pages(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [
            {"page": 0, "rect": {"x0": 0.1, "y0": 0.25, "x1": 0.5, "y1": 0.28}, "text": "BOX ONE"},
            {"page": 0, "rect": {"x0": 0.1, "y0": 0.30, "x1": 0.5, "y1": 0.33}, "text": "BOX TWO"},
            {"page": 1, "rect": {"x0": 0.1, "y0": 0.25, "x1": 0.9, "y1": 0.30}, "text": "BOX THREE"},
            {"page": 0, "rect": {"x0": 0.1, "y0": 0.5, "x1": 0.5, "y1": 0.55}, "text": "   "},
            {"page": 42, "rect": {"x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.2}, "text": "IGNORED"},
        ])
        self.assertEqual(out["boxes_applied"], 3, "empty and out-of-range boxes skipped")
        doc = fitz.open(out["output_path"])
        try:
            self.assertIn("BOX ONE", doc[0].get_text())
            self.assertIn("BOX TWO", doc[0].get_text())
            self.assertIn("BOX THREE", doc[1].get_text())
            self.assertNotIn("IGNORED", doc[0].get_text() + doc[1].get_text())
        finally:
            doc.close()

    def test_accents_survive_and_unsupported_reported(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": 0, "rect": self.RECT,
            "text": "café naïve señor “quoted” – dash 中",
        }])
        self.assertEqual(out["unsupported_chars"], ["中"])
        doc = fitz.open(out["output_path"])
        try:
            text = doc[0].get_text("text")
            self.assertIn("café naïve señor", text)
            self.assertIn('"quoted"', text, "curly quotes should be folded to ASCII")
        finally:
            doc.close()

    def test_save_validation(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        self.assertEqual(
            self.client.post("/api/save", json={"doc_id": doc_id, "boxes": []}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/save", json={"doc_id": doc_id, "boxes": [
                {"page": 0, "rect": self.RECT, "text": ""}]}).status_code, 400)
        self.assertEqual(
            self.client.post("/api/save", json={"doc_id": doc_id, "boxes": [
                {"page": 0, "rect": {"x0": .5, "y0": .5, "x1": .5001, "y1": .5001},
                 "text": "tiny"}]}).status_code, 400)

    def test_download_requires_a_save(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        self.assertEqual(self.client.get(f"/api/download/{doc_id}").status_code, 404)
        self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "DOWNLOAD ME"}])
        res = self.client.get(f"/api/download/{doc_id}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["Content-Type"], "application/pdf")
        self.assertTrue(res.data.startswith(b"%PDF"))


class TestReplaceExistingText(Base):
    """Page 3 of the sample carries a deliberately wrong *invisible* OCR layer."""

    BAD_PAGE = 2
    # Page 3 has three header lines, so its grey block spans y 166-341pt of 842.
    # Staying inside it matters: the visible caption sits just below at y~367.
    BAD_BLOCK = {"x0": 0.094, "y0": 0.200, "x1": 0.906, "y1": 0.400}
    # Page 1's paragraph is real, visible text.
    VISIBLE_AREA = {"x0": 0.05, "y0": 0.115, "x1": 0.95, "y1": 0.165}

    def test_sample_has_a_bad_invisible_layer(self):
        doc = fitz.open(SAMPLE)
        try:
            self.assertEqual(doc.page_count, 4)
            page = doc[self.BAD_PAGE]
            rect = A._rect_from_norm(page, self.BAD_BLOCK)
            visible, invisible = A._region_text(page, rect)
            self.assertIn("QF-348O-<", invisible, "garbled OCR text should be present")
            self.assertEqual(visible, "", "the block itself has no visible text")
        finally:
            doc.close()

    def test_replacing_removes_the_bad_text(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "replace": True,
            "text": "STATION 22 - OUTFLOW READINGS\nFlow rate 214.9 L/min\n"
                    "Turbidity 1.2 NTU\nSample ID QF-3480-C",
        }])
        self.assertGreater(out["chars_removed"], 0)

        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertNotIn("QF-348O-<", text, "garbled text survived the replace")
            self.assertNotIn("5amp1e", text)
            self.assertIn("Sample ID QF-3480-C", text, "corrected text missing")
            self.assertIn("Turbidity 1.2 NTU", text)
        finally:
            doc.close()

    def test_replacing_an_invisible_layer_keeps_pixels_identical(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "replace": True,
            "text": "Sample ID QF-3480-C",
        }])
        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            before = original[self.BAD_PAGE].get_pixmap(dpi=110).tobytes("png")
            after = patched[self.BAD_PAGE].get_pixmap(dpi=110).tobytes("png")
            self.assertEqual(before, after, "clearing invisible text changed the page")
        finally:
            original.close()
            patched.close()

    def test_replace_off_keeps_both_texts(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "replace": False,
            "text": "Sample ID QF-3480-C",
        }])
        self.assertEqual(out["chars_removed"], 0)
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertIn("QF-348O-<", text, "old text should survive when replace is off")
            self.assertIn("Sample ID QF-3480-C", text)
        finally:
            doc.close()

    def test_replace_defaults_on_when_the_box_says_nothing(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "text": "REPLACED BY DEFAULT",
        }])
        self.assertGreater(out["chars_removed"], 0)

    def test_request_level_flag_can_disable_replacement(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        res = self.client.post("/api/save", json={
            "doc_id": doc_id, "replace_existing": False,
            "boxes": [{"page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "text": "KEEP BOTH"}],
        })
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["chars_removed"], 0)

    def test_visible_text_is_never_deleted(self):
        """Boxing an area of real, drawn text must not erase a single word."""
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": 0, "rect": self.VISIBLE_AREA, "replace": True, "text": "NEW TEXT ON TOP",
        }])
        self.assertEqual(out["chars_removed"], 0, "visible text must not be removed")

        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            text = patched[0].get_text("text")
            self.assertIn("This paragraph has a proper text layer.", text)
            self.assertIn("search it, and copy it out of the PDF", text)
            self.assertIn("NEW TEXT ON TOP", text)
            self.assertEqual(
                original[0].get_pixmap(dpi=110).tobytes("png"),
                patched[0].get_pixmap(dpi=110).tobytes("png"),
                "the page must still look identical",
            )
        finally:
            original.close()
            patched.close()

    def test_whole_page_box_keeps_all_visible_text(self):
        """The blunt case: select everything, and only hidden OCR text goes."""
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": {"x0": 0, "y0": 0, "x1": 1, "y1": 1},
            "replace": True, "text": "WHOLE PAGE REPLACEMENT",
        }])
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertIn("Quarterly Field Report - Page 3", text, "title must survive")
            self.assertIn("throw the bad text away.", text, "body must survive")
            self.assertIn("(The grey block above is an image.", text, "caption must survive")
            self.assertNotIn("QF-348O-<", text, "hidden bad OCR text should be gone")
            self.assertIn("WHOLE PAGE REPLACEMENT", text)
        finally:
            doc.close()

    def test_partly_covered_hidden_line_goes_entirely(self):
        """
        Selections never line up with the OCR layer's own boxes, so a line that is
        clearly targeted must go whole rather than leaving a fragment behind.
        """
        doc_id = self.upload(SAMPLE.read_bytes())
        # Covers roughly the left quarter of the block: well past the 20% mark of
        # each hidden line, but nowhere near their right-hand ends.
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE,
            "rect": {"x0": 0.094, "y0": 0.200, "x1": 0.30, "y1": 0.400},
            "replace": True, "text": "WHOLE LINES GONE",
        }])
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            for fragment in ("5amp1e", "QF-348O-<", "Turb1d1ty", "l.Z NTU",
                             "F1ow ra7e", "Z14.9"):
                self.assertNotIn(fragment, text,
                                 f"{fragment!r} left behind - line not fully cleared")
            self.assertIn("WHOLE LINES GONE", text)
        finally:
            doc.close()

    def _two_hidden_lines(self) -> bytes:
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        page.insert_text((50, 100), "NEIGHBOUR LINE", fontsize=20, render_mode=3)
        page.insert_text((50, 150), "TARGET LINE", fontsize=20, render_mode=3)
        data = doc.tobytes()
        doc.close()
        return data

    def _saved_text(self, out: dict, page_no: int = 0) -> str:
        with fitz.open(out["output_path"]) as doc:
            return doc[page_no].get_text("text")

    def test_coverage_threshold_decides_what_a_save_deletes(self):
        """
        Checked on the saved file, not on the plan: the selection rectangle is
        cleared as well as the chosen lines, and used to take lines below the
        threshold with it.
        """
        data = self._two_hidden_lines()
        with fitz.open("pdf", data) as doc:
            line = fitz.Rect(doc[0].get_texttrace()[0]["bbox"])
        for covered, survives in ((0.03, True), (0.06, True), (0.19, True),
                                  (0.25, False), (0.60, False)):
            with self.subTest(covered=covered):
                doc_id = self.upload(data, "threshold.pdf")
                out = self.save(doc_id, [{
                    "page": 0, "text": "NEW",
                    "rect": {"x0": 0.05, "y0": (line.y1 - line.height * covered) / 800,
                             "x1": 0.95, "y1": 160 / 800},
                }])
                text = self._saved_text(out)
                self.assertEqual("NEIGHBOUR LINE" in text, survives, repr(text))
                self.assertNotIn("TARGET LINE", text)

    def test_threshold_applies_sideways_too(self):
        data = self._two_hidden_lines()
        with fitz.open("pdf", data) as doc:
            line = fitz.Rect(doc[0].get_texttrace()[0]["bbox"])
        for covered, survives in ((0.10, True), (0.30, False)):
            with self.subTest(covered=covered):
                doc_id = self.upload(data, "sideways.pdf")
                out = self.save(doc_id, [{
                    "page": 0, "text": "NEW",
                    "rect": {"x0": line.x0 / 600, "y0": line.y0 / 800,
                             "x1": (line.x0 + line.width * covered) / 600, "y1": line.y1 / 800},
                }])
                self.assertEqual("NEIGHBOUR LINE" in self._saved_text(out), survives)

    def test_tightly_spaced_neighbours_survive(self):
        """Glyph boxes of close lines overlap; clearing one must not take the others."""
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        for i, line in enumerate(("FIRST gjpq", "SECOND -._,'", "THIRD Wxyz")):
            page.insert_text((50, 100 + 10 * i), line, fontsize=12, render_mode=3)
        data = doc.tobytes()
        doc.close()

        doc_id = self.upload(data, "tight.pdf")
        spans = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
        target = next(s for s in spans if "SECOND" in s["text"])
        # A thin box along the middle of the line, clear of the neighbours' 20%.
        rect = dict(target["rect"])
        height = rect["y1"] - rect["y0"]
        rect["y0"] += height * 0.35
        rect["y1"] -= height * 0.35
        text = self._saved_text(self.save(doc_id, [{
            "page": 0, "rect": rect, "delete_only": True, "text": ""}]))
        self.assertIn("FIRST gjpq", text)
        self.assertIn("THIRD Wxyz", text)
        self.assertNotIn("SECOND", text)

    def test_slanted_hidden_line_goes_entirely(self):
        """Scans are rarely straight, so OCR layers often sit at a slight angle."""
        for angle in (2, -3, 30, 90):
            with self.subTest(angle=angle):
                doc = fitz.open()
                page = doc.new_page(width=600, height=800)
                start = fitz.Point(150, 400)
                page.insert_text(start, "slanted hidden line of ocr text goes here",
                                 fontsize=12, render_mode=3,
                                 morph=(start, fitz.Matrix(angle)))
                rects = [r for s in page.get_texttrace() for r in A._core_rects(s)]
                A._clear_invisible_text(page, rects)
                self.assertEqual(page.get_text("text").strip(), "")
                doc.close()

    def test_deleted_characters_are_counted_outside_the_box_too(self):
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        page.insert_text((50, 100), "Invoice total amount due", fontsize=20, render_mode=3)
        word = page.search_for("Invoice")[0]
        data = doc.tobytes()
        doc.close()
        doc_id = self.upload(data, "word.pdf")
        out = self.save(doc_id, [{
            "page": 0, "text": "Invoice",
            "rect": {"x0": word.x0 / 600, "y0": word.y0 / 800,
                     "x1": word.x1 / 600, "y1": word.y1 / 800}}])
        self.assertEqual(out["chars_removed"], len("Invoicetotalamountdue"))

    def test_plan_reports_whole_lines_and_kept_lines(self):
        with fitz.open("pdf", self._two_hidden_lines()) as doc:
            page = doc[0]
            line = fitz.Rect(page.get_texttrace()[0]["bbox"])
            part = fitz.Rect(line.x0, line.y0, line.x0 + line.width * 0.4, line.y1)
            doomed, kept, _ = A._targeted_spans(page, part, [])
            self.assertEqual([A._span_text(s) for s in doomed], ["NEIGHBOUR LINE"])
            self.assertTrue(A._sticks_out(doomed[0], part))
            self.assertFalse(A._sticks_out(doomed[0], line))
            self.assertEqual(kept, [])

            sliver = fitz.Rect(line.x0, line.y0, line.x0 + line.width * 0.1, line.y1)
            doomed, kept, _ = A._targeted_spans(page, sliver, [])
            self.assertEqual(doomed, [])
            self.assertEqual([A._span_text(s) for s in kept], ["NEIGHBOUR LINE"])

    def test_hidden_text_shapes_are_all_recognised(self):
        """Mode 3 is the common case, but zero opacity and white fill also hide text."""
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "mode three", fontname="helv", fontsize=11, render_mode=3)
        page.insert_text((72, 130), "white fill", fontname="helv", fontsize=11, color=(1, 1, 1))
        page.insert_text((72, 160), "real ink", fontname="helv", fontsize=11)
        try:
            kinds = {}
            for span in page.get_texttrace():
                text = "".join(chr(c[0]) for c in span["chars"]).strip()
                kinds[text] = A._is_hidden(span)
            self.assertTrue(kinds.get("mode three"), "render mode 3 is hidden")
            self.assertTrue(kinds.get("white fill"), "white-filled text is hidden")
            self.assertFalse(kinds.get("real ink"), "black text is visible")
        finally:
            doc.close()

    def test_clip_only_text_is_cleared_via_the_selection(self):
        """
        Render mode 7 paints nothing and does not appear in get_texttrace() at all,
        so it can only be cleared through the selection rectangle. That is allowed
        because the area holds no visible text.
        """
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.draw_rect(fitz.Rect(50, 200, 500, 300), fill=(0.9, 0.9, 0.88))
        page.insert_text((60, 260), "cl1p m0de junk 0CR", fontname="helv",
                         fontsize=12, render_mode=7)
        data = doc.tobytes()
        doc.close()

        probe = fitz.open("pdf", data)
        try:
            self.assertIn("cl1p m0de junk 0CR", probe[0].get_text("text"),
                          "clip-mode text should still extract")
            self.assertEqual(
                [s for s in probe[0].get_texttrace()], [],
                "clip-mode text is invisible to get_texttrace - the reason for the "
                "selection-rectangle fallback")
        finally:
            probe.close()

        doc_id = self.upload(data, "clipmode.pdf")
        out = self.save(doc_id, [{
            "page": 0, "rect": {"x0": 0.05, "y0": 0.20, "x1": 0.90, "y1": 0.40},
            "replace": True, "text": "clip mode junk OCR",
        }])
        patched = fitz.open(out["output_path"])
        try:
            text = patched[0].get_text("text")
            self.assertNotIn("cl1p m0de junk 0CR", text, "clip-mode text survived")
            self.assertIn("clip mode junk OCR", text)
        finally:
            patched.close()

    def test_appearance_guard_refuses_a_damaging_deletion(self):
        """
        Last line of defence: if clearing changed the render for any reason, the
        page is restored and the save reports it instead of shipping lost words.
        """
        doc_id = self.upload(SAMPLE.read_bytes())
        original_visible = A._visible_boxes  # force a misclassification
        try:
            A._visible_boxes = lambda page, buried=frozenset(): []
            out = self.save(doc_id, [{
                "page": 0, "rect": self.VISIBLE_AREA, "replace": True, "text": "SHOULD NOT DAMAGE",
            }])
        finally:
            A._visible_boxes = original_visible

        self.assertEqual(out["pages_appearance_guarded"], 1,
                         "the guard should have caught the damage")
        self.assertEqual(out["chars_removed"], 0)

        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            self.assertIn("This paragraph has a proper text layer.",
                          patched[0].get_text("text"), "visible words must be restored")
            self.assertEqual(
                original[0].get_pixmap(dpi=110).tobytes("png"),
                patched[0].get_pixmap(dpi=110).tobytes("png"),
                "the restored page must render identically",
            )
            self.assertIn("SHOULD NOT DAMAGE", patched[0].get_text("text"),
                          "the correction itself should still be applied")
        finally:
            original.close()
            patched.close()

    def test_invisible_glyphs_under_visible_text_are_protected(self):
        """
        A hidden glyph sitting under real ink cannot be redacted without taking
        the ink too, so it is reported as protected instead.
        """
        doc = fitz.open(SAMPLE)
        page = doc[0]
        # Lay hidden text on exactly the baseline of page 1's first visible
        # paragraph line (y = MARGIN + 44 in make_sample.py), so the glyph boxes
        # genuinely overlap real ink.
        page.insert_text(fitz.Point(56, 100), "ghost text over real words",
                         fontname="helv", fontsize=11, render_mode=3)
        data = doc.tobytes()
        doc.close()

        doc_id = self.upload(data, "overlap.pdf")
        out = self.save(doc_id, [{
            "page": 0, "rect": self.VISIBLE_AREA, "replace": True, "text": "SAFE",
        }])
        self.assertGreater(out["lines_protected"], 0,
                           "hidden lines overlapping ink should be reported as protected")

        patched = fitz.open(out["output_path"])
        try:
            self.assertIn("This paragraph has a proper text layer.",
                          patched[0].get_text("text"), "visible words must survive")
        finally:
            patched.close()

    def test_multiple_boxes_on_one_page_all_get_cleared(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [
            {"page": self.BAD_PAGE, "rect": {"x0": 0.1, "y0": 0.205, "x1": 0.9, "y1": 0.30},
             "replace": True, "text": "FIRST HALF"},
            {"page": self.BAD_PAGE, "rect": {"x0": 0.1, "y0": 0.30, "x1": 0.9, "y1": 0.395},
             "replace": True, "text": "SECOND HALF"},
        ])
        self.assertEqual(out["boxes_applied"], 2)
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertIn("FIRST HALF", text)
            self.assertIn("SECOND HALF", text)
            self.assertNotIn("5amp1e", text)
            self.assertNotIn("F1ow ra7e", text)
        finally:
            doc.close()

    def test_replacement_on_rotated_pages(self):
        """Clearing must hit the boxed block, not some rotation-shifted region."""
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                src = fitz.open(SAMPLE)
                src[self.BAD_PAGE].set_rotation(rotation)
                data = src.tobytes()
                norm = block_view_norm(src[self.BAD_PAGE])
                src.close()

                doc_id = self.upload(data, f"rot-replace{rotation}.pdf")
                out = self.save(doc_id, [{
                    "page": self.BAD_PAGE, "rect": norm, "replace": True,
                    "text": "ROTATED REPLACEMENT",
                }])
                doc = fitz.open(out["output_path"])
                try:
                    page = doc[self.BAD_PAGE]
                    self.assertEqual(page.rotation, rotation)
                    text = page.get_text("text")
                    self.assertIn("ROTATED REPLACEMENT", text)
                    self.assertNotIn("QF-348O-<", text, "bad text survived")
                    self.assertIn("throw the bad text away.", text,
                                  "header outside the box must be left alone")
                finally:
                    doc.close()

    def test_region_text_separates_visible_from_invisible(self):
        doc = fitz.open(SAMPLE)
        try:
            visible_rect = A._rect_from_norm(doc[0], self.VISIBLE_AREA)
            visible, invisible = A._region_text(doc[0], visible_rect)
            self.assertIn("This paragraph", visible)
            self.assertEqual(invisible, "")

            block = A._rect_from_norm(doc[self.BAD_PAGE], self.BAD_BLOCK)
            visible, invisible = A._region_text(doc[self.BAD_PAGE], block)
            self.assertIn("Turb1d1ty", invisible)
            self.assertEqual(visible, "")

            empty_rect = A._rect_from_norm(doc[0], {"x0": 0.05, "y0": 0.75, "x1": 0.4, "y1": 0.8})
            self.assertEqual(A._region_text(doc[0], empty_rect), ("", ""))
        finally:
            doc.close()

    def test_ocr_reports_both_kinds_of_existing_text(self):
        if not A._tesseract_info()["available"]:
            self.skipTest("Tesseract is not installed")
        doc_id = self.upload(SAMPLE.read_bytes())

        res = self.client.post("/api/ocr", json={
            "doc_id": doc_id, "page": self.BAD_PAGE, "rect": self.BAD_BLOCK, "psm": 6})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertIn("QF-348O-<", body["existing_invisible_text"])
        self.assertFalse(body["existing_invisible_sticks_out"])
        self.assertEqual(body["existing_visible_text"], "")

        # Half a line boxed: the panel must show all of what will be deleted.
        half = {**self.BAD_BLOCK, "x1": 0.30}
        body = self.client.post("/api/ocr", json={
            "doc_id": doc_id, "page": self.BAD_PAGE, "rect": half, "psm": 6}).get_json()
        self.assertIn("QF-348O-<", body["existing_invisible_text"])
        self.assertTrue(body["existing_invisible_sticks_out"])

        res = self.client.post("/api/ocr", json={
            "doc_id": doc_id, "page": 0, "rect": self.VISIBLE_AREA, "psm": 6})
        body = res.get_json()
        self.assertIn("This paragraph", body["existing_visible_text"])
        self.assertEqual(body["existing_invisible_text"], "")


class TestHiddenSpanListing(Base):
    """The /api/hidden endpoint backs the clickable outlines in the viewer."""

    BAD_PAGE = 2

    def test_lists_hidden_text_with_view_space_rects(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        res = self.client.get(f"/api/hidden/{doc_id}/{self.BAD_PAGE}")
        self.assertEqual(res.status_code, 200)
        spans = res.get_json()["spans"]
        self.assertEqual(len(spans), 4, "page 3 has four hidden lines")

        joined = " ".join(s["text"] for s in spans)
        self.assertIn("QF-348O-<", joined)
        self.assertIn("Turb1d1ty", joined)

        for span in spans:
            rect = span["rect"]
            for key in ("x0", "y0", "x1", "y1"):
                self.assertGreaterEqual(rect[key], 0)
                self.assertLessEqual(rect[key], 1)
            self.assertLess(rect["x0"], rect["x1"])
            self.assertLess(rect["y0"], rect["y1"])
        ys = [s["rect"]["y0"] for s in spans]
        self.assertEqual(ys, sorted(ys), "spans should come back in reading order")

    def test_visible_text_is_not_listed(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        spans = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
        joined = " ".join(s["text"] for s in spans)
        self.assertNotIn("This paragraph", joined)
        self.assertEqual(spans, [], "page 1 has no hidden text at all")

    def test_rects_match_where_the_text_really_is(self):
        """A listed rect, sent straight back as a selection, must clear that line."""
        doc_id = self.upload(SAMPLE.read_bytes())
        spans = self.client.get(f"/api/hidden/{doc_id}/{self.BAD_PAGE}").get_json()["spans"]
        target = next(s for s in spans if "QF-348O-<" in s["text"])

        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": target["rect"],
            "delete_only": True, "text": "",
        }])
        self.assertEqual(out["boxes_deleted_only"], 1)
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertNotIn("QF-348O-<", text, "clicking the outline should clear it")
            self.assertIn("Turb1d1ty", text, "other hidden lines must be left alone")
        finally:
            doc.close()

    def test_rects_are_view_space_on_rotated_pages(self):
        for rotation in (90, 180, 270):
            with self.subTest(rotation=rotation):
                src = fitz.open(SAMPLE)
                src[self.BAD_PAGE].set_rotation(rotation)
                data = src.tobytes()
                src.close()

                doc_id = self.upload(data, f"hidden-rot{rotation}.pdf")
                spans = self.client.get(
                    f"/api/hidden/{doc_id}/{self.BAD_PAGE}").get_json()["spans"]
                target = next(s for s in spans if "QF-348O-<" in s["text"])
                out = self.save(doc_id, [{
                    "page": self.BAD_PAGE, "rect": target["rect"],
                    "delete_only": True, "text": "",
                }])
                doc = fitz.open(out["output_path"])
                try:
                    self.assertNotIn("QF-348O-<", doc[self.BAD_PAGE].get_text("text"),
                                     f"rot {rotation}: rect did not map back correctly")
                finally:
                    doc.close()

    def test_reports_untraceable_clip_mode_text(self):
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "clip only text here", fontname="helv",
                         fontsize=11, render_mode=7)
        data = doc.tobytes()
        doc.close()

        doc_id = self.upload(data, "cliponly.pdf")
        body = self.client.get(f"/api/hidden/{doc_id}/0").get_json()
        self.assertEqual(body["spans"], [], "clip-mode text cannot be outlined")
        self.assertGreater(body["untraceable_chars"], 0,
                           "the UI needs to know outlines are incomplete")

    def test_bad_requests(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        self.assertEqual(self.client.get(f"/api/hidden/{doc_id}/99").status_code, 404)
        self.assertEqual(self.client.get("/api/hidden/nope/0").status_code, 400)


class TestTextBuriedUnderImage(Base):
    """
    Sample page 4: ordinary black OCR text painted *before* the scan image, so the
    picture hides it completely. Nothing about the span says "hidden", which is why
    burial is settled by rendering rather than by reading render modes.
    """

    BURIED_PAGE = 3
    BLOCK = {"x0": 0.094, "y0": 0.200, "x1": 0.906, "y1": 0.400}

    def test_span_looks_like_ordinary_text(self):
        doc = fitz.open(SAMPLE)
        try:
            page = doc[self.BURIED_PAGE]
            span = next(s for s in page.get_texttrace()
                        if "QF-5Ol7-D" in "".join(chr(c[0]) for c in s["chars"]))
            self.assertEqual(span["type"], 0, "it is a normal fill span")
            self.assertEqual(span["opacity"], 1.0)
            self.assertEqual(tuple(span["color"]), (0.0, 0.0, 0.0), "plain black")
            self.assertIsNone(A._hidden_kind(span),
                              "nothing about the span alone marks it as hidden")
        finally:
            doc.close()

    def test_burial_is_detected_by_rendering(self):
        doc = fitz.open(SAMPLE)
        try:
            page = doc[self.BURIED_PAGE]
            buried = A._confirm_buried(page, SAMPLE, self.BURIED_PAGE)
            texts = ["".join(chr(c[0]) for c in s["chars"])
                     for s in page.get_texttrace() if s.get("seqno") in buried]
            joined = " ".join(texts)
            self.assertIn("QF-5Ol7-D", joined, "buried OCR line should be found")
            self.assertIn("Turb1d1ty", joined)
            self.assertNotIn("Quarterly Field Report", joined,
                             "the visible title must not be called buried")
            self.assertNotIn("grey block above", joined,
                             "the visible caption must not be called buried")
        finally:
            doc.close()

    def test_listed_as_hidden_with_a_reason(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        spans = self.client.get(
            f"/api/hidden/{doc_id}/{self.BURIED_PAGE}").get_json()["spans"]
        joined = " ".join(s["text"] for s in spans)
        self.assertIn("QF-5Ol7-D", joined, "buried text should be outlined in the UI")
        kinds = {s["kind"] for s in spans}
        self.assertEqual(kinds, {"behind image"})
        for span in spans:
            self.assertNotIn("Quarterly Field Report", span["text"])

    def test_ocr_reports_it_as_hidden_not_visible(self):
        if not A._tesseract_info()["available"]:
            self.skipTest("Tesseract is not installed")
        doc_id = self.upload(SAMPLE.read_bytes())
        res = self.client.post("/api/ocr", json={
            "doc_id": doc_id, "page": self.BURIED_PAGE, "rect": self.BLOCK, "psm": 6})
        self.assertEqual(res.status_code, 200)
        body = res.get_json()
        self.assertIn("QF-5Ol7-D", body["existing_invisible_text"])
        self.assertEqual(body["existing_visible_text"], "",
                         "buried text must not be reported as visible")

    def test_deleting_it_works_and_changes_no_pixels(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BURIED_PAGE, "rect": self.BLOCK, "replace": True,
            "text": "Sample ID QF-5017-D",
        }])
        self.assertGreater(out["chars_removed"], 0)
        self.assertEqual(out["pages_appearance_guarded"], 0)

        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            text = patched[self.BURIED_PAGE].get_text("text")
            self.assertNotIn("QF-5Ol7-D", text, "buried garbage survived")
            self.assertNotIn("5TAT1ON 3l", text)
            self.assertIn("Sample ID QF-5017-D", text)
            self.assertIn("Quarterly Field Report - Page 4", text, "title intact")
            self.assertIn("(The grey block above is an image.", text, "caption intact")
            self.assertEqual(
                original[self.BURIED_PAGE].get_pixmap(dpi=110).tobytes("png"),
                patched[self.BURIED_PAGE].get_pixmap(dpi=110).tobytes("png"),
                "the page must look exactly the same",
            )
        finally:
            original.close()
            patched.close()

    def test_text_on_top_of_an_image_is_not_buried(self):
        """The mirror case: same geometry, opposite draw order, must stay visible."""
        scratch = fitz.open()
        sp = scratch.new_page(width=200, height=60)
        sp.draw_rect(fitz.Rect(0, 0, 200, 60), fill=(0.85, 0.85, 0.82))
        png = sp.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")
        scratch.close()

        doc = fitz.open()
        page = doc.new_page(width=300, height=200)
        page.insert_image(fitz.Rect(20, 40, 280, 120), stream=png)
        page.insert_text((30, 90), "CAPTION OVER IMAGE", fontname="helv", fontsize=13)
        data = doc.tobytes()
        doc.close()

        probe = fitz.open("pdf", data)
        try:
            span = next(s for s in probe[0].get_texttrace()
                        if "CAPTION" in "".join(chr(c[0]) for c in s["chars"]))
            self.assertIsNone(A._hidden_kind(span))
        finally:
            probe.close()

        doc_id = self.upload(data, "ontop.pdf")
        listed = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
        self.assertEqual(listed, [], "text drawn on top of an image is not hidden")

        out = self.save(doc_id, [{
            "page": 0, "rect": {"x0": 0.05, "y0": 0.15, "x1": 0.95, "y1": 0.60},
            "replace": True, "text": "NEW TEXT",
        }])
        self.assertEqual(out["chars_removed"], 0, "visible caption must survive")
        patched = fitz.open(out["output_path"])
        try:
            self.assertIn("CAPTION OVER IMAGE", patched[0].get_text("text"))
        finally:
            patched.close()

    def test_a_page_mixing_buried_and_on_top_text(self):
        """
        The group probe fails here, so each span has to be tested individually:
        one line under the image, one over it, same image.
        """
        scratch = fitz.open()
        sp = scratch.new_page(width=300, height=100)
        sp.draw_rect(fitz.Rect(0, 0, 300, 100), fill=(0.88, 0.88, 0.85))
        png = sp.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")
        scratch.close()

        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        block = fitz.Rect(30, 50, 370, 170)
        page.insert_text((40, 90), "BURIED LINE HERE", fontname="helv", fontsize=12)
        page.insert_image(block, stream=png)
        page.insert_text((40, 150), "ON TOP LINE HERE", fontname="helv", fontsize=12)
        data = doc.tobytes()
        doc.close()

        doc_id = self.upload(data, "mixed.pdf")
        listed = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
        texts = [s["text"] for s in listed]
        self.assertIn("BURIED LINE HERE", texts, "the buried line should be found")
        self.assertNotIn("ON TOP LINE HERE", texts, "the visible line must not be")

        out = self.save(doc_id, [{
            "page": 0, "rect": {"x0": 0.02, "y0": 0.10, "x1": 0.98, "y1": 0.60},
            "replace": True, "text": "REPLACEMENT",
        }])
        patched = fitz.open(out["output_path"])
        original = fitz.open("pdf", data)
        try:
            text = patched[0].get_text("text")
            self.assertNotIn("BURIED LINE HERE", text, "buried line should be gone")
            self.assertIn("ON TOP LINE HERE", text, "visible line must survive")
            self.assertEqual(
                original[0].get_pixmap(dpi=110).tobytes("png"),
                patched[0].get_pixmap(dpi=110).tobytes("png"))
        finally:
            patched.close()
            original.close()


class TestNothingElseIsLost(Base):
    """Deleting hidden text must not take links, bookmarks, layers and so on along."""

    AREA = {"x0": 0.05, "y0": 0.05, "x1": 0.95, "y1": 0.30}

    @staticmethod
    def _page():
        doc = fitz.open()
        return doc, doc.new_page(width=600, height=800)

    @staticmethod
    def _dark_banner(page):
        page.draw_rect(fitz.Rect(40, 60, 560, 110), fill=(0.1, 0.1, 0.3))
        page.insert_text((60, 95), "WHITE TITLE", fontsize=20, color=(1, 1, 1))

    def test_links_and_pending_redactions_survive(self):
        doc, page = self._page()
        page.insert_text((60, 120), "see examp1e.com", render_mode=3)
        page.insert_text((60, 600), "VISIBLE ELSEWHERE")
        page.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(60, 108, 150, 124),
                          "uri": "https://example.com"})
        page.add_highlight_annot(fitz.Rect(60, 130, 200, 150))
        page.add_redact_annot(fitz.Rect(50, 585, 250, 610))   # left pending by someone
        doc_id = self.upload(doc.tobytes(), "links.pdf")
        doc.close()
        out = self.save(doc_id, [{"page": 0, "rect": self.AREA, "text": "see example.com"}])
        self.assertEqual(out["pages_appearance_guarded"], 0)
        with fitz.open(out["output_path"]) as saved:
            page = saved[0]
            self.assertEqual([k["uri"] for k in page.get_links()], ["https://example.com"])
            self.assertEqual(sorted(a.type[1] for a in page.annots()), ["Highlight", "Redact"])
            text = page.get_text("text")
            self.assertNotIn("examp1e", text)
            self.assertIn("VISIBLE ELSEWHERE", text)

    def test_white_text_on_a_dark_background_is_visible(self):
        doc, page = self._page()
        self._dark_banner(page)
        page.insert_text((60, 160), "garbage ocr", render_mode=3)
        page.insert_text((60, 190), "white on white", color=(1, 1, 1))
        doc_id = self.upload(doc.tobytes(), "white.pdf")
        doc.close()
        spans = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
        self.assertEqual({s["text"]: s["kind"] for s in spans},
                         {"garbage ocr": "invisible", "white on white": "white"})
        out = self.save(doc_id, [{"page": 0, "rect": self.AREA, "text": "NEW"}])
        self.assertEqual(out["pages_appearance_guarded"], 0)
        with fitz.open(out["output_path"]) as saved:
            text = saved[0].get_text("text")
        self.assertIn("WHITE TITLE", text)
        self.assertNotIn("garbage ocr", text)
        self.assertNotIn("white on white", text)

    def test_refused_deletion_keeps_bookmarks_and_links(self):
        doc = fitz.open()
        for _ in range(3):
            doc.new_page(width=600, height=800).insert_text((60, 95), "REAL WORDS")
        doc[0].insert_link({"kind": fitz.LINK_GOTO, "page": 1, "to": fitz.Point(0, 0),
                            "from": fitz.Rect(10, 10, 90, 30)})
        toc = [[1, "One", 1], [1, "Two", 2], [1, "Three", 3]]
        doc.set_toc(toc)
        doc_id = self.upload(doc.tobytes(), "toc.pdf")
        doc.close()
        real = A._visible_boxes
        try:
            A._visible_boxes = lambda page, buried=frozenset(): []   # force a refusal
            out = self.save(doc_id, [{"page": 1, "rect": self.AREA, "text": "NEW"}])
        finally:
            A._visible_boxes = real
        self.assertEqual(out["pages_appearance_guarded"], 1)
        with fitz.open(out["output_path"]) as saved:
            self.assertEqual(saved.get_toc(), toc)
            self.assertEqual([k["page"] for k in saved[0].get_links()], [1])
            self.assertIn("REAL WORDS", saved[1].get_text("text"))

    def test_text_in_a_switched_off_layer_survives(self):
        doc, page = self._page()
        layer = doc.add_ocg("Spanish", on=False)
        page.insert_text((60, 120), "TEXTO EN ESPANOL", oc=layer)
        page.insert_text((60, 180), "garbage ocr", render_mode=3)
        doc_id = self.upload(doc.tobytes(), "layers.pdf")
        doc.close()
        out = self.save(doc_id, [{"page": 0, "rect": self.AREA, "text": "NEW"}])
        with fitz.open(out["output_path"]) as saved:
            self.assertNotIn("garbage ocr", saved[0].get_text("text"))
            A._switch_layers_on(saved)
            data = saved.tobytes()
        with fitz.open("pdf", data) as everything:
            self.assertIn("TEXTO EN ESPANOL", everything[0].get_text("text"))

    def test_burial_is_judged_correctly_on_rotated_pages(self):
        png = io.BytesIO()
        Image.new("RGB", (340, 120), (225, 225, 217)).save(png, "PNG")
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                doc = fitz.open()
                page = doc.new_page(width=400, height=600)
                page.insert_text((40, 90), "BURIED LINE", fontsize=12)
                page.insert_image(fitz.Rect(30, 50, 370, 170), stream=png.getvalue())
                page.insert_text((40, 150), "VISIBLE CAPTION", fontsize=12)
                page.set_rotation(rotation)
                doc_id = self.upload(doc.tobytes(), "buried.pdf")
                doc.close()
                spans = self.client.get(f"/api/hidden/{doc_id}/0").get_json()["spans"]
                self.assertEqual([s["text"] for s in spans], ["BURIED LINE"])
                out = self.save(doc_id, [{
                    "page": 0, "rect": {"x0": 0, "y0": 0, "x1": 1, "y1": 1}, "text": "NEW"}])
                self.assertEqual(out["pages_appearance_guarded"], 0)
                with fitz.open(out["output_path"]) as saved:
                    text = saved[0].get_text("text")
                self.assertIn("VISIBLE CAPTION", text)
                self.assertNotIn("BURIED LINE", text)


class TestWrittenText(Base):
    def test_text_reads_left_to_right_on_rotated_pages(self):
        """Text must fill the box and run the way the reader sees the page."""
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                doc = fitz.open()
                page = doc.new_page(width=600, height=800)
                page.set_rotation(rotation)
                w, h = page.rect.width, page.rect.height
                doc_id = self.upload(doc.tobytes(), "direction.pdf")
                doc.close()
                out = self.save(doc_id, [{
                    "page": 0, "text": "The quick brown fox jumps over the dog\nsecond line",
                    "rect": {"x0": 50 / w, "y0": 100 / h, "x1": 450 / w, "y1": 140 / h}}])
                with fitz.open(out["output_path"]) as saved:
                    page = saved[0]
                    turn = page.rotation_matrix
                    lines = [ln for b in page.get_text("dict")["blocks"] for ln in b["lines"]]
                    self.assertEqual(len(lines), 2)
                    boxes = []
                    for line in lines:
                        dx, dy = line["dir"]
                        self.assertAlmostEqual(dx * turn.a + dy * turn.c, 1, places=3)
                        self.assertAlmostEqual(dx * turn.b + dy * turn.d, 0, places=3)
                        boxes.append((fitz.Rect(line["bbox"]) * turn).normalize())
                    self.assertAlmostEqual(boxes[0].x0, 50, delta=2)
                    self.assertGreater(boxes[0].width, 300)
                    self.assertLess(boxes[0].y0, boxes[1].y0, "first line goes on top")
                    for box in boxes:
                        self.assertIn(box, fitz.Rect(45, 92, 455, 148))

    def test_every_cp1252_character_survives(self):
        doc = fitz.open()
        doc.new_page()
        doc_id = self.upload(doc.tobytes(), "euro.pdf")
        doc.close()
        text = "Price €50 œuvre Šimon Žižek ™ • ‰ ƒ ñ é ü ß"
        out = self.save(doc_id, [{
            "page": 0, "text": text, "rect": {"x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.2}}])
        self.assertEqual(out["unsupported_chars"], [])
        with fitz.open(out["output_path"]) as saved:
            self.assertEqual(saved[0].get_text("text").strip(), text)


class TestErrors(Base):
    RECT = {"x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.2}

    def _upload_error(self, data: bytes, name: str = "x.pdf") -> str:
        before = set(A.WORK_DIR.iterdir())
        res = self.client.post("/api/upload", data={"pdf": (io.BytesIO(data), name)},
                               content_type="multipart/form-data")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(set(A.WORK_DIR.iterdir()), before, "nothing left behind")
        return res.get_json()["message"]

    def test_rejected_uploads_say_why(self):
        png = io.BytesIO()
        Image.new("RGB", (50, 50)).save(png, "PNG")
        with self.assertLogs(A.app.logger, "ERROR"):
            self.assertIn("damaged", self._upload_error(b"nope"))
        self.assertIn("not really a PDF", self._upload_error(png.getvalue()))
        doc = fitz.open()
        doc.new_page()
        aes = fitz.PDF_ENCRYPT_AES_256
        locked = doc.tobytes(encryption=aes, user_pw="u", owner_pw="o")
        restricted = doc.tobytes(encryption=aes, owner_pw="o",
                                 permissions=fitz.PDF_PERM_PRINT)
        doc.close()
        self.assertEqual(self._upload_error(locked),
                         "password-protected PDFs are not supported")
        self.assertIn("encrypted", self._upload_error(restricted))

    def test_malformed_requests_are_rejected_with_a_reason(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        good = {"page": 0, "rect": self.RECT, "text": "x"}
        for body in ([1], {"doc_id": 5, "boxes": [good]},
                     {"doc_id": doc_id, "boxes": ["x"]},
                     {"doc_id": doc_id, "boxes": [{**good, "page": None}]},
                     {"doc_id": doc_id, "boxes": [{**good, "text": 5}]},
                     {"doc_id": doc_id, "boxes": [{**good, "rect": "x"}]},
                     {"doc_id": doc_id, "boxes": [
                         {**good, "rect": {**self.RECT, "x0": float("nan")}}]}):
            with self.subTest(body=str(body)[-60:]):
                res = self.client.post("/api/save", json=body)
                self.assertEqual(res.status_code, 400)
                self.assertTrue(res.get_json()["message"])
        res = self.client.post("/api/ocr", json={"doc_id": doc_id, "page": "abc"})
        self.assertEqual(res.status_code, 400)

    def test_one_tiny_box_does_not_block_the_others(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [
            {"page": 0, "rect": self.RECT, "text": "GOOD ONE"},
            {"page": 0, "rect": {"x0": 1, "y0": 0.1, "x1": 1, "y1": 0.2}, "text": "BAD ONE"}])
        self.assertEqual((out["boxes_applied"], out["boxes_too_small"]), (1, 1))

    def test_very_long_filename(self):
        for stem in ("a" * 245, "\u00e9" * 120):
            doc_id = self.upload(SAMPLE.read_bytes(), stem + ".pdf")
            out = self.save(doc_id, [{"page": 0, "rect": self.RECT, "text": "x"}])
            self.assertTrue(Path(out["output_path"]).exists())
            self.assertEqual(self.client.get(out["download_url"]).status_code, 200)

    def test_unknown_static_file_is_a_plain_404(self):
        self.assertEqual(self.client.get("/static/nope.js").status_code, 404)


class TestDeleteOnlyBoxes(Base):
    BAD_PAGE = 2
    BLOCK = {"x0": 0.094, "y0": 0.200, "x1": 0.906, "y1": 0.400}

    def test_delete_only_writes_no_text(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": self.BAD_PAGE, "rect": self.BLOCK, "delete_only": True, "text": "",
        }])
        self.assertEqual(out["boxes_applied"], 0)
        self.assertEqual(out["boxes_deleted_only"], 1)
        self.assertEqual(out["lines_written"], 0)
        self.assertGreater(out["chars_removed"], 0)

        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertNotIn("QF-348O-<", text)
            self.assertIn("Quarterly Field Report - Page 3", text, "page text intact")
        finally:
            doc.close()

    def test_empty_box_without_the_flag_is_still_ignored(self):
        """An empty OCR result must never be taken as "delete this area"."""
        doc_id = self.upload(SAMPLE.read_bytes())
        res = self.client.post("/api/save", json={"doc_id": doc_id, "boxes": [
            {"page": self.BAD_PAGE, "rect": self.BLOCK, "text": "   ", "replace": True},
        ]})
        self.assertEqual(res.status_code, 400, "nothing to do -> rejected")

    def test_delete_only_mixes_with_normal_boxes(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [
            {"page": self.BAD_PAGE, "rect": {"x0": 0.094, "y0": 0.200, "x1": 0.906, "y1": 0.28},
             "delete_only": True, "text": ""},
            {"page": self.BAD_PAGE, "rect": {"x0": 0.094, "y0": 0.28, "x1": 0.906, "y1": 0.400},
             "text": "Sample ID QF-3480-C"},
        ])
        self.assertEqual(out["boxes_applied"], 1)
        self.assertEqual(out["boxes_deleted_only"], 1)
        doc = fitz.open(out["output_path"])
        try:
            text = doc[self.BAD_PAGE].get_text("text")
            self.assertIn("Sample ID QF-3480-C", text)
            self.assertNotIn("5TAT1ON", text)
            self.assertNotIn("QF-348O-<", text)
        finally:
            doc.close()

    def test_delete_only_still_cannot_touch_visible_text(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.save(doc_id, [{
            "page": 0, "rect": {"x0": 0.05, "y0": 0.115, "x1": 0.95, "y1": 0.165},
            "delete_only": True, "text": "",
        }])
        self.assertEqual(out["chars_removed"], 0)
        original = fitz.open(SAMPLE)
        patched = fitz.open(out["output_path"])
        try:
            self.assertIn("This paragraph has a proper text layer.",
                          patched[0].get_text("text"))
            self.assertEqual(
                original[0].get_pixmap(dpi=110).tobytes("png"),
                patched[0].get_pixmap(dpi=110).tobytes("png"))
        finally:
            original.close()
            patched.close()


class TestSanitize(unittest.TestCase):
    def test_typographic_folding(self):
        clean, dropped = A._sanitize("“A” – B… ’")
        self.assertEqual(clean, '"A" - B... \'')
        self.assertEqual(dropped, [])

    def test_unsupported_replaced_once_each(self):
        clean, dropped = A._sanitize("a中文b中")
        self.assertEqual(clean, "a??b?")
        self.assertEqual(dropped, ["中", "文"])

    def test_newlines_preserved(self):
        clean, _ = A._sanitize("one\ntwo")
        self.assertEqual(clean, "one\ntwo")


class TestOcr(Base):
    # The grey block on sample page 1 sits at roughly y 150-325pt of 842.
    BLOCK = {"x0": 0.094, "y0": 0.208, "x1": 0.906, "y1": 0.417}
    LINE = {"x0": 0.120, "y0": 0.316, "x1": 0.500, "y1": 0.334}  # "Turbidity ... 3.7 NTU"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not A._tesseract_info()["available"]:
            raise unittest.SkipTest("Tesseract is not installed")

    def ocr(self, doc_id, rect, **kw):
        payload = {"doc_id": doc_id, "page": 0, "rect": rect}
        payload.update(kw)
        res = self.client.post("/api/ocr", json=payload)
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        return res.get_json()

    def test_reads_image_only_block(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.ocr(doc_id, self.BLOCK, psm=6)
        for needle in ("Flow rate", "Turbidity", "QF-2291-B"):
            self.assertIn(needle, out["text"])
        self.assertTrue(out["preview"].startswith("data:image/png;base64,"))

    def test_single_line_mode(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.ocr(doc_id, self.LINE, psm=7)
        self.assertIn("3.7", out["text"])
        self.assertIn("NTU", out["text"])

    def test_reports_existing_text_in_region(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.ocr(doc_id, {"x0": 0.05, "y0": 0.05, "x1": 0.95, "y1": 0.20})
        self.assertIn("Quarterly Field Report", out["existing_visible_text"])
        self.assertEqual(out["existing_invisible_text"], "")

    def test_preprocessing_flags_accepted(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        out = self.ocr(doc_id, self.LINE, psm=7, binarize=True, ocr_dpi=600)
        self.assertIn("NTU", out["text"])
        # invert is for light-on-dark scans; here it just must not blow up.
        inverted = self.ocr(doc_id, self.LINE, psm=7, invert=True)
        self.assertIn("text", inverted)
        self.assertIn("preview", inverted)

    def test_out_of_range_dpi_is_clamped_not_rejected(self):
        """Absurd DPI values must be clamped server-side, never crash."""
        doc_id = self.upload(SAMPLE.read_bytes())
        high = self.ocr(doc_id, self.LINE, psm=7, ocr_dpi=99999)
        self.assertIn("Turbidity", high["text"])
        # The low end is clamped to 150 dpi, which still reads (less reliably).
        low = self.ocr(doc_id, self.LINE, psm=7, ocr_dpi=1)
        self.assertIn("Turbidity", low["text"])

    def test_parameter_validation(self):
        doc_id = self.upload(SAMPLE.read_bytes())
        bad = [
            {"psm": 5},                      # unsupported segmentation mode
            {"lang": "../etc/passwd"},       # injection attempt
        ]
        for kw in bad:
            payload = {"doc_id": doc_id, "page": 0, "rect": self.BLOCK}
            payload.update(kw)
            self.assertEqual(self.client.post("/api/ocr", json=payload).status_code, 400, kw)

        self.assertEqual(self.client.post(
            "/api/ocr", json={"doc_id": doc_id, "page": 0}).status_code, 400)
        self.assertEqual(self.client.post(
            "/api/ocr", json={"doc_id": doc_id, "page": 42, "rect": self.BLOCK}).status_code, 404)


def _png_bytes(w: int, h: int, colour: tuple[int, int, int] = (170, 170, 170)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(buf, format="PNG")
    return buf.getvalue()


def _norm(page: fitz.Page, view: fitz.Rect) -> dict:
    """A view-space rect as the normalised 0..1 shape the browser posts."""
    pr = page.rect
    return {
        "x0": (view.x0 - pr.x0) / pr.width, "y0": (view.y0 - pr.y0) / pr.height,
        "x1": (view.x1 - pr.x0) / pr.width, "y1": (view.y1 - pr.y0) / pr.height,
    }


class TestRotatedInsertionGeometry(Base):
    """
    The layer is laid out in *view* space, so a wide box stays wide at every
    /Rotate value.

    `test_rotated_pages_land_on_what_the_user_boxed` only asserts containment in
    the block rect, which a degenerate sliver satisfies. These check the shape:
    laying out in unrotated space turned a 483 x 175 pt box on a /Rotate 90 page
    into a 1.4 pt wide vertical line at fontsize 1.
    """

    PROBE = "ROTATION PROBE"

    def test_layer_fills_the_drawn_box_at_every_rotation(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                src = fitz.open(SAMPLE)
                src[2].set_rotation(rotation)
                data = src.tobytes()
                norm = block_view_norm(src[2])
                src.close()

                doc_id = self.upload(data, f"geom{rotation}.pdf")
                out = self.save(doc_id, [{
                    "page": 2, "rect": norm, "replace": False, "text": self.PROBE,
                }])
                doc = fitz.open(out["output_path"])
                try:
                    page = doc[2]
                    hits = page.search_for(self.PROBE)
                    self.assertEqual(len(hits), 1, "probe text not found")
                    # Back into the space the user drew in.
                    view_hit = (hits[0] * page.rotation_matrix).normalize()
                    drawn = (fitz.Rect(BLOCK_UNROTATED)
                             * page.rotation_matrix).normalize()

                    self.assertGreater(
                        view_hit.width, drawn.width * 0.5,
                        f"text should span the box the user drew, got "
                        f"{view_hit.width:.1f} pt of {drawn.width:.1f} pt")
                    self.assertGreater(
                        view_hit.width, view_hit.height,
                        "a horizontal box must produce a horizontal line")
                    self.assertLessEqual(
                        view_hit.height, drawn.height + 2,
                        "the line must stay inside the box vertically")
                    self.assertAlmostEqual(view_hit.x0, drawn.x0, delta=6)
                finally:
                    doc.close()

    def test_font_size_is_not_collapsed_by_rotation(self):
        sizes = {}
        for rotation in (0, 90, 180, 270):
            src = fitz.open(SAMPLE)
            src[2].set_rotation(rotation)
            data = src.tobytes()
            norm = block_view_norm(src[2])
            src.close()

            doc_id = self.upload(data, f"size{rotation}.pdf")
            out = self.save(doc_id, [{
                "page": 2, "rect": norm, "replace": False, "text": self.PROBE,
            }])
            doc = fitz.open(out["output_path"])
            try:
                span = next(s for s in doc[2].get_texttrace()
                            if self.PROBE in "".join(chr(c[0]) for c in s["chars"]))
                sizes[rotation] = round(span["size"], 1)
            finally:
                doc.close()

        self.assertGreater(min(sizes.values()), 10,
                           f"font collapsed on some rotation: {sizes}")
        # 90/270 legitimately differ from 0/180: rotating the page makes the same
        # block appear narrow and tall on screen, and the layer is fitted to the
        # box the user drew there. What must not happen is a collapse to ~1pt,
        # which is what laying out in unrotated space produced.
        self.assertEqual(sizes[0], sizes[180], f"same shape on screen: {sizes}")
        self.assertEqual(sizes[90], sizes[270], f"same shape on screen: {sizes}")
        # And the size must actually follow the on-screen box: at 90/270 the same
        # block is narrow, so the fitted size has to come down. Equal sizes at
        # every rotation is the signature of fitting to the unrotated rect, which
        # is what put the layer sideways.
        self.assertLess(sizes[90], sizes[0],
                        f"size must follow the box as drawn on screen: {sizes}")


class TestBurialProbeOnRotatedPages(Base):
    """
    `get_pixmap(clip=)` reads view space while span bboxes are unrotated, so the
    burial probe has to convert. Without that, a /Rotate 180 page renders blank
    on both sides of the experiment, every visible span looks buried, the
    blanket rect takes the visible text with it, and the appearance guard then
    throws away every deletion on the page.
    """

    HIDDEN = "GARBLED 0CR LAYER"
    CAPTION = "CAPTION OVER IMAGE"

    def _build(self, rotation: int) -> bytes:
        doc = fitz.open()
        page = doc.new_page(width=300, height=200)
        page.insert_image(fitz.Rect(0, 0, 300, 200), stream=_png_bytes(300, 200))
        page.insert_text(fitz.Point(20, 60), self.HIDDEN, fontname="helv",
                         fontsize=12, render_mode=3)
        page.insert_text(fitz.Point(20, 150), self.CAPTION, fontname="helv",
                         fontsize=12)
        page.set_rotation(rotation)
        data = doc.tobytes()
        doc.close()
        return data

    def test_hidden_layer_is_cleared_at_every_rotation(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                data = self._build(rotation)
                probe = fitz.open("pdf", data)
                # The band the hidden line occupies, in view space.
                view = (fitz.Rect(15, 45, 250, 65)
                        * probe[0].rotation_matrix).normalize()
                norm = _norm(probe[0], view)
                probe.close()

                doc_id = self.upload(data, f"burial{rotation}.pdf")
                out = self.save(doc_id, [{
                    "page": 0, "rect": norm, "delete_only": True, "text": "",
                }])
                self.assertEqual(out["pages_appearance_guarded"], 0,
                                 "nothing visible was at risk, so no guard")
                self.assertGreater(out["chars_removed"], 0)

                doc = fitz.open(out["output_path"])
                try:
                    words = doc[0].get_text("text")
                    self.assertNotIn(self.HIDDEN, words,
                                     "the hidden layer should be gone")
                    self.assertIn(self.CAPTION, words,
                                  "the visible caption must survive")
                finally:
                    doc.close()

    def test_visible_text_over_an_image_is_never_called_buried(self):
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                data = self._build(rotation)
                # _confirm_buried reads the file from disk for its probe, so the
                # document has to exist as an upload.
                doc_id = self.upload(data, f"nb{rotation}.pdf")
                src = A._original_pdf(doc_id)
                doc = fitz.open(src)
                try:
                    buried = A._confirm_buried(doc[0], src, 0)
                    texts = " ".join(
                        "".join(chr(c[0]) for c in s["chars"])
                        for s in doc[0].get_texttrace()
                        if s.get("seqno") in buried
                    )
                    self.assertNotIn(self.CAPTION, texts,
                                     "visible caption misclassified as buried")
                finally:
                    doc.close()


class TestBlanketRectSparesNeighbours(Base):
    """
    A hidden line below `COVERAGE_TO_DELETE` must survive, and that means keeping
    it out of the blanket selection rect as well: `apply_redactions()` drops
    every glyph its rectangles touch, so a blanket rect covering the whole
    selection deleted barely clipped neighbours regardless of the threshold.
    """

    TARGET = "TARGET LINE TO REPLACE"
    NEIGHBOUR = "NEIGHBOUR LINE KEEP ME"

    def _build(self) -> bytes:
        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_text(fitz.Point(40, 100), self.TARGET, fontname="helv",
                         fontsize=12, render_mode=3)
        page.insert_text(fitz.Point(40, 130), self.NEIGHBOUR, fontname="helv",
                         fontsize=12, render_mode=3)
        data = doc.tobytes()
        doc.close()
        return data

    def test_barely_clipped_neighbour_survives_a_save(self):
        data = self._build()
        doc = fitz.open("pdf", data)
        neighbour = next(fitz.Rect(s["bbox"]) for s in doc[0].get_texttrace()
                         if self.NEIGHBOUR in "".join(chr(c[0]) for c in s["chars"]))
        # Cover the target fully, then reach ~10% into the neighbour's height.
        cut = neighbour.y0 + neighbour.height * 0.1
        norm = _norm(doc[0], fitz.Rect(30, 85, 380, cut))
        coverage = (A._area(fitz.Rect(30, 85, 380, cut) & neighbour)
                    / A._area(neighbour))
        doc.close()
        self.assertLess(coverage, A.COVERAGE_TO_DELETE,
                        "the neighbour must be below the delete threshold")

        doc_id = self.upload(data, "spare.pdf")
        out = self.save(doc_id, [{
            "page": 0, "rect": norm, "replace": True, "text": "CORRECTED LINE",
        }])
        doc = fitz.open(out["output_path"])
        try:
            words = doc[0].get_text("text")
            self.assertNotIn(self.TARGET, words, "the selected line should go")
            self.assertIn(self.NEIGHBOUR, words,
                          "a 10% clipped line must survive: the blanket rect "
                          "has to carve its row out")
            self.assertIn("CORRECTED LINE", words)
        finally:
            doc.close()

    def test_clip_only_reach_is_kept_outside_the_spared_row(self):
        """The blanket rect still exists, just banded, so mode-7 text is reachable."""
        data = self._build()
        doc = fitz.open("pdf", data)
        try:
            page = doc[0]
            neighbour = next(fitz.Rect(s["bbox"]) for s in page.get_texttrace()
                             if self.NEIGHBOUR in "".join(chr(c[0]) for c in s["chars"]))
            sel = fitz.Rect(30, 85, 380, neighbour.y0 + neighbour.height * 0.1)
            rects, protected = A._clearable_rects(page, sel, A._visible_boxes(page))
            self.assertFalse(protected)
            bands = [r for r in rects if abs(r.x0 - sel.x0) < 0.01]
            self.assertTrue(bands, "a blanket band must remain")
            for band in bands:
                self.assertFalse(band.intersects(neighbour),
                                 "no band may touch the spared line")
        finally:
            doc.close()


class TestAppearanceGuardKeepsPageIdentity(Base):
    """
    The guard used to replace the page (delete_page + insert_pdf), which made a
    new page object: outline destinations resolved to -1, form fields were
    renamed, and the caller's own page handle went stale. It now verifies on a
    copy and simply never applies a damaging deletion.
    """

    def _build(self) -> bytes:
        doc = fitz.open()
        page = doc.new_page(width=300, height=200)
        page.insert_text(fitz.Point(30, 100), "VISIBLE HEADING", fontname="helv",
                         fontsize=14)
        widget = fitz.Widget()
        widget.field_name = "fld1"
        widget.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        widget.rect = fitz.Rect(30, 150, 200, 170)
        widget.field_value = "keep me"
        page.add_widget(widget)
        doc.set_toc([[1, "Chapter One", 1]])
        data = doc.tobytes()
        doc.close()
        return data

    def test_guarded_page_keeps_toc_widgets_and_pixels(self):
        data = self._build()
        doc_id = self.upload(data, "identity.pdf")

        # Force the damaging path: with no visible boxes known, the blanket rect
        # covers the heading.
        real = A._visible_boxes
        A._visible_boxes = lambda page, buried=frozenset(): []
        try:
            out = self.save(doc_id, [{
                "page": 0, "rect": {"x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0},
                "replace": True, "text": "CORRECTION",
            }])
        finally:
            A._visible_boxes = real

        self.assertEqual(out["pages_appearance_guarded"], 1, "guard must fire")

        before = fitz.open("pdf", data)
        after = fitz.open(out["output_path"])
        try:
            self.assertEqual(
                before[0].get_pixmap(dpi=A.VERIFY_DPI).tobytes("png"),
                after[0].get_pixmap(dpi=A.VERIFY_DPI).tobytes("png"),
                "a guarded page must render identically")
            self.assertEqual([e[:3] for e in before.get_toc()],
                             [e[:3] for e in after.get_toc()],
                             "outline destinations must survive the guard")
            self.assertEqual([w.field_name for w in before[0].widgets()],
                             [w.field_name for w in after[0].widgets()],
                             "form field names must survive the guard")
            self.assertIn("VISIBLE HEADING", after[0].get_text("text"))
            self.assertIn("CORRECTION", after[0].get_text("text"),
                          "the correction is still written")
        finally:
            before.close()
            after.close()


class TestReportedCounts(Base):
    """`chars_removed` and `lines_protected` describe what actually happened."""

    def test_protected_lines_are_counted_once_per_span(self):
        doc = fitz.open()
        page = doc.new_page(width=400, height=200)
        page.insert_text(fitz.Point(40, 100), "VISIBLE INK HERE", fontname="helv",
                         fontsize=12)
        page.insert_text(fitz.Point(40, 100), "HIDDEN OVER INK", fontname="helv",
                         fontsize=12, render_mode=3)
        data = doc.tobytes()
        norm = _norm(page, fitz.Rect(30, 85, 380, 105))
        doc.close()

        doc_id = self.upload(data, "protected.pdf")
        box = {"page": 0, "rect": norm, "replace": True, "text": "X"}
        one = self.save(doc_id, [dict(box)])
        three = self.save(doc_id, [dict(box), dict(box), dict(box)])
        self.assertEqual(one["lines_protected"], three["lines_protected"],
                         "the same spared line must not be counted once per box")

    def test_chars_removed_counts_the_whole_span_that_was_cleared(self):
        text = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        doc = fitz.open()
        page = doc.new_page(width=400, height=200)
        page.insert_text(fitz.Point(40, 100), text, fontname="helv", fontsize=12,
                         render_mode=3)
        span = next(fitz.Rect(s["bbox"]) for s in page.get_texttrace())
        data = doc.tobytes()
        # Clip horizontally: the selection covers only the left third, but the
        # span is cleared whole, so the count must be the whole span.
        norm = _norm(page, fitz.Rect(span.x0 - 2, span.y0 - 2,
                                     span.x0 + span.width / 3, span.y1 + 2))
        doc.close()

        doc_id = self.upload(data, "counted.pdf")
        out = self.save(doc_id, [{
            "page": 0, "rect": norm, "delete_only": True, "text": "",
        }])
        self.assertEqual(out["chars_removed"], len(text),
                         "a whole-span deletion must be counted whole")
        doc = fitz.open(out["output_path"])
        try:
            self.assertNotIn(text, doc[0].get_text("text"))
        finally:
            doc.close()


class TestClearablePromiseMatchesSave(Base):
    """
    What `/api/ocr` says it will delete has to be what `/api/save` deletes.
    `_region_text` qualifies a span on a bare intersection, which promised
    deletions the coverage threshold then declined.
    """

    def test_sub_threshold_text_is_not_reported_as_clearable(self):
        doc = fitz.open()
        page = doc.new_page(width=400, height=300)
        page.insert_text(fitz.Point(40, 130), "BARELY TOUCHED LINE",
                         fontname="helv", fontsize=12, render_mode=3)
        span = next(fitz.Rect(s["bbox"]) for s in page.get_texttrace())
        sel = fitz.Rect(30, 90, 380, span.y0 + span.height * 0.1)

        _, invisible = A._region_text(page, sel)
        self.assertIn("BARELY", invisible,
                      "the span does intersect, hence the old promise")

        doomed, kept, _ = A._targeted_spans(page, sel, A._visible_boxes(page))
        self.assertEqual(doomed, [], "but nothing of it would actually be deleted")
        self.assertIn("BARELY", " ".join(map(A._span_text, kept)))
        doc.close()


class TestErrorsAreJson(Base):
    def test_abort_bodies_are_json_with_a_message(self):
        res = self.client.post(
            "/api/upload",
            data={"pdf": (io.BytesIO(b"not a pdf"), "x.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.headers["Content-Type"].split(";")[0],
                         "application/json")
        body = res.get_json()
        self.assertTrue(body.get("message"),
                        "the frontend reads `message` for its banner")

    def test_not_found_is_json_too(self):
        res = self.client.get("/api/page/" + "a" * 32 + "/0.png")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.headers["Content-Type"].split(";")[0],
                         "application/json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
