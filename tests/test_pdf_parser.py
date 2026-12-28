"""Offline tests for core.pdf_parser using dynamically generated PDFs."""

from pathlib import Path

import fitz
import pytest

from core.pdf_parser import parse_pdf_with_pages


def _write_pdf(path: Path, page_texts: list[str]) -> bytes:
    """Create a real PDF with PyMuPDF and return its binary content."""
    doc = fitz.open()
    try:
        for text in page_texts:
            page = doc.new_page()
            if text:
                page.insert_text((72, 72), text, fontsize=11)
        doc.save(str(path))
    finally:
        doc.close()
    return path.read_bytes()


def test_parse_text_pdf_keeps_page_order_and_injects_physical_anchor(tmp_path):
    expected_texts = [
        "Tender Notice Page One",
        "Payment terms prepayment thirty percent",
        "Delivery deadline sixty days",
    ]
    pdf_bytes = _write_pdf(tmp_path / "text_tender.pdf", expected_texts)

    pages_data, formatted_text = parse_pdf_with_pages(pdf_bytes)

    assert pages_data == [
        {"page": index, "text": text}
        for index, text in enumerate(expected_texts, start=1)
    ]
    expected_formatted = "\n\n".join(
        f"=== [第 {index} 页] ===\n{text}"
        for index, text in enumerate(expected_texts, start=1)
    )
    assert formatted_text == expected_formatted
    assert formatted_text.index("=== [第 1 页] ===") < formatted_text.index(
        "=== [第 2 页] ==="
    ) < formatted_text.index("=== [第 3 页] ===")


def test_blank_page_is_skipped_without_renumbering_later_pages(tmp_path):
    pdf_bytes = _write_pdf(
        tmp_path / "with_blank_page.pdf",
        ["First page has text", "", "Third page has text"],
    )

    pages_data, formatted_text = parse_pdf_with_pages(pdf_bytes)

    # 第 2 页没有文本层，不得把原本的第 3 页误标为第 2 页。
    assert pages_data == [
        {"page": 1, "text": "First page has text"},
        {"page": 3, "text": "Third page has text"},
    ]
    assert "=== [第 1 页] ===" in formatted_text
    assert "=== [第 2 页] ===" not in formatted_text
    assert "=== [第 3 页] ===" in formatted_text
    assert formatted_text.count("=== [第 ") == 2


@pytest.mark.parametrize(
    "page_texts",
    [
        pytest.param(["", ""], id="blank-pages"),
        pytest.param(["   ", "   "], id="whitespace-only-pages"),
    ],
)
def test_pdf_without_text_layer_returns_empty_for_caller_interception(
    tmp_path, page_texts
):
    pdf_bytes = _write_pdf(tmp_path / "scan_like.pdf", page_texts)

    pages_data, formatted_text = parse_pdf_with_pages(pdf_bytes)

    # 与 app.py 的拦截契约一致：空列表/空字符串代表扫描件，需提示人工处理。
    assert pages_data == []
    assert formatted_text == ""
