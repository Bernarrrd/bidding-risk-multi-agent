import fitz  # PyMuPDF
from typing import List, Dict, Tuple


def parse_pdf_with_pages(file_bytes: bytes) -> Tuple[List[Dict], str]:
    """
    解析 PDF 二进制流，提取每页文本并注入显式物理页码锚点。
    若返回空列表，说明可能是纯图片扫描件。
    """
    doc = fitz.open(stream=file_bytes, filetype="pdf")
    pages_data = []
    formatted_chunks = []

    for page_idx in range(len(doc)):
        page_num = page_idx + 1
        text = doc[page_idx].get_text("text").strip()
        if text:
            pages_data.append({"page": page_num, "text": text})
            formatted_chunks.append(f"=== [第 {page_num} 页] ===\n{text}")

    doc.close()
    formatted_text = "\n\n".join(formatted_chunks)
    return pages_data, formatted_text
