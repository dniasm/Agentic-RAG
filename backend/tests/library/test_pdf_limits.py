"""Limits on untrusted PDFs: too many pages are refused (ingest and editing), reading one stops at its time limit
(text and OCR), and the editor never renders a page too large to hold in memory."""
from types import SimpleNamespace

import pymupdf
import pytest

from backend.config.settings import settings
from backend.library import pdf_edit
from services.document import ingestion, ocr


def _pdf(path, pages: int, size=(612, 792)):
    doc = pymupdf.open()
    for n in range(pages):
        doc.new_page(width=size[0], height=size[1]).insert_text((72, 100), f"Page {n + 1} is about pumps and valves.")
    doc.save(str(path))
    doc.close()
    return path


def test_a_pdf_within_the_limits_is_read(tmp_path):
    pages, count = ingestion.load_file(_pdf(tmp_path / "ok.pdf", 3))
    assert count == 3 and [d.metadata["page"] for d in pages] == [1, 2, 3]


def test_ingest_refuses_a_pdf_with_too_many_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pdf_max_pages", 3)
    with pytest.raises(ingestion.IngestionError, match="4 pages; the limit is 3"):
        ingestion.load_file(_pdf(tmp_path / "long.pdf", 4))


def test_ingest_stops_at_the_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pdf_job_seconds", -1)   # already out of time at the first page
    with pytest.raises(ingestion.IngestionError, match="took longer than"):
        ingestion.load_file(_pdf(tmp_path / "slow.pdf", 2))


def test_ocr_stops_at_the_deadline_and_keeps_what_it_read(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    doc = pymupdf.open()
    for _ in range(3):   # pages with a picture and no text layer: what OCR reads
        doc.new_page().insert_image(pymupdf.Rect(72, 72, 172, 172), pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 8, 8), 0))
    doc.save(str(path))
    doc.close()
    monkeypatch.setattr(settings, "ocr_enabled", True)
    monkeypatch.setattr(ocr, "tesseract", lambda: "tesseract")
    clock = iter([0.0, 0.0, 99.0])   # in time for pages 1 and 2, then past the deadline
    # ocr's own name for the time module only: patching time.monotonic itself would break gRPC's deadlines
    monkeypatch.setattr(ocr, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    read = []
    monkeypatch.setattr(ocr, "page_text", lambda page, program, cached_only=False: read.append(page.number) or "text")
    assert list(ocr.read_pages(path, [1, 2, 3], deadline=50.0)) == [1, 2]
    assert read == [0, 1]


def test_the_editor_refuses_a_pdf_with_too_many_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "pdf_max_pages", 2)
    with pytest.raises(pdf_edit.CantKeepLayout, match="3 pages"):
        pdf_edit.PdfText(_pdf(tmp_path / "long.pdf", 3))


def test_the_editor_never_renders_a_huge_page(tmp_path):
    with pymupdf.open(str(_pdf(tmp_path / "poster.pdf", 1, size=(14400, 14400)))) as doc:   # 200 x 200 inches
        with pytest.raises(pdf_edit.CantKeepLayout, match="too large"):
            pdf_edit._render(doc[0])
    with pymupdf.open(str(_pdf(tmp_path / "letter.pdf", 1))) as doc:
        assert pdf_edit._render(doc[0]).shape == (1584, 1224, 3)   # a letter page at 2x renders as before
