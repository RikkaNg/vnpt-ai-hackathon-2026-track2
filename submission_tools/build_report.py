"""Tạo file submission/bao_cao_ky_thuat.pdf từ submission_tools/bao_cao_ky_thuat.html.

Ưu tiên Microsoft Edge / Chrome headless (--print-to-pdf) để hiển thị chuẩn CSS Grid, SVG
và dấu tiếng Việt; tự động kiểm tra số trang <= 5 theo đúng quy định của BTC.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "submission_tools" / "bao_cao_ky_thuat.html"
PDF_PATH = ROOT / "submission" / "bao_cao_ky_thuat.pdf"
MAX_PAGES = 5

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "google-chrome",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
]


def find_browser() -> str | None:
    for candidate in BROWSER_CANDIDATES:
        p = Path(candidate)
        if p.is_file():
            return str(p)
        found = shutil.which(candidate)
        if found:
            return found
    return None


def render_with_browser(browser: str, html_path: Path, pdf_path: Path) -> None:
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    file_url = html_path.resolve().as_uri()
    cmd = [
        browser,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--no-pdf-header-footer",
        f"--print-to-pdf={pdf_path.resolve()}",
        file_url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0 or not pdf_path.is_file() or pdf_path.stat().st_size == 0:
        raise RuntimeError(
            f"Browser render failed (rc={res.returncode}): {res.stderr or res.stdout}"
        )


def render_with_pymupdf(html_path: Path, pdf_path: Path) -> None:
    import pymupdf

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    html = html_path.read_text(encoding="utf-8")
    story = pymupdf.Story(html=html)
    writer = pymupdf.DocumentWriter(str(pdf_path))
    mediabox = pymupdf.paper_rect("a4")
    where = mediabox + (36, 36, -36, -36)
    more = True
    while more:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()


def verify_pdf(pdf_path: Path) -> int:
    import pymupdf

    doc = pymupdf.open(pdf_path)
    n_pages = len(doc)
    doc.close()
    if n_pages > MAX_PAGES:
        raise SystemExit(
            f"[LOI] bao_cao_ky_thuat.pdf co {n_pages} trang, vuot gioi han <= {MAX_PAGES} trang cua BTC!"
        )
    return n_pages


def main() -> None:
    if not HTML_PATH.is_file():
        raise SystemExit(f"Khong tim thay file nguon: {HTML_PATH}")

    browser = find_browser()
    if browser:
        print(f"[build_report] Dang xuat PDF bang trinh duyet: {browser}")
        render_with_browser(browser, HTML_PATH, PDF_PATH)
    else:
        print("[build_report] Khong thay Edge/Chrome, dung fallback PyMuPDF Story...")
        render_with_pymupdf(HTML_PATH, PDF_PATH)

    n_pages = verify_pdf(PDF_PATH)
    size_kb = PDF_PATH.stat().st_size / 1024.0
    print(f"[OK] Da tao {PDF_PATH} ({n_pages} trang, {size_kb:.1f} KB — hop le <= {MAX_PAGES} trang).")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[LOI] {exc}", file=sys.stderr)
        raise SystemExit(1)
