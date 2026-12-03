"""Bounded native-text PDF inspection; no OCR or automatic source admission.

``parse_pdf_fixture`` is a fixture-only semantic probe. Untrusted production
bytes must enter through ``extract_pdf`` and its Linux process resource gate.
"""

from dataclasses import asdict, dataclass
import io
import json
import os
from pathlib import Path
import subprocess
import sys


MAX_RAW_BYTES = 2_000_000
MAX_PAGES = 32
MAX_PAGE_STREAM_BYTES = 1_000_000
MAX_TOTAL_STREAM_BYTES = 4_000_000
MAX_TEXT_CHARS = 200_000
MAX_OUTPUT_BYTES = 1_000_000
MAX_WORKER_SECONDS = 5
MAX_WORKER_VMEM_BYTES = 512 * 1024 * 1024


@dataclass(frozen=True)
class PdfPage:
    number: int
    text: str
    tables: tuple[tuple[tuple[str, ...], ...], ...]
    regions: tuple[tuple[str, float, float, float, float], ...]
    table_boxes: tuple[tuple[float, float, float, float], ...]


@dataclass(frozen=True)
class PdfExtractionResult:
    reason: str
    pages: tuple[PdfPage, ...] = ()


def _inside(box, outer):
    return (box["x0"] >= outer[0] - 1 and box["x1"] <= outer[2] + 1
            and box["top"] >= outer[1] - 1 and box["bottom"] <= outer[3] + 1)


def parse_pdf_fixture(raw, *, expected_pages):
    """Inspect only frozen, small test bytes; production uses ``extract_pdf``.

    A caller-provided page count is not accepted as an oracle by admission;
    the fixed registry must bind it to independent complete-source evidence.
    """
    if type(raw) is not bytes:
        return PdfExtractionResult("invalid_pdf")
    if len(raw) > MAX_RAW_BYTES:
        return PdfExtractionResult("oversize_pdf")
    if (not raw.startswith(b"%PDF-") or type(expected_pages) is not int
            or not 1 <= expected_pages <= MAX_PAGES):
        return PdfExtractionResult("invalid_pdf")
    try:
        from pypdf import PdfReader
        import pdfplumber

        reader = PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted:
            return PdfExtractionResult("encrypted_pdf")
        count = len(reader.pages)
        if count > MAX_PAGES:
            return PdfExtractionResult("oversize_pdf")
        if count != expected_pages:
            return PdfExtractionResult("missing_page")
        pages = []
        total_stream = 0
        total_text = 0
        with pdfplumber.open(io.BytesIO(raw)) as document:
            if len(document.pages) != count:
                return PdfExtractionResult("parser_disagreement")
            for number, (pypdf_page, page) in enumerate(zip(reader.pages, document.pages), 1):
                stream = pypdf_page.get_contents()
                stream_size = len(stream.get_data()) if stream is not None else 0
                total_stream += stream_size
                if (stream_size > MAX_PAGE_STREAM_BYTES
                        or total_stream > MAX_TOTAL_STREAM_BYTES):
                    return PdfExtractionResult("oversize_pdf")
                if page.images or pypdf_page.images or page.curves or page.annots:
                    return PdfExtractionResult("visual_context_unverified")
                text = page.extract_text() or ""
                other = pypdf_page.extract_text() or ""
                if not text.strip() or " ".join(text.split()) != " ".join(other.split()):
                    return PdfExtractionResult("parser_disagreement")
                total_text += len(text)
                if total_text > MAX_TEXT_CHARS:
                    return PdfExtractionResult("oversize_pdf")
                tables = page.find_tables()
                if len(tables) > 20:
                    return PdfExtractionResult("oversize_pdf")
                for drawing in (*page.lines, *page.rects):
                    if not any(_inside(drawing, table.bbox) for table in tables):
                        return PdfExtractionResult("visual_context_unverified")
                grids = []
                for table in tables:
                    rows = table.extract()
                    if (not rows or len(rows) > 100 or not rows[0]
                            or len(rows[0]) > 20 or any(len(row) != len(rows[0])
                            or any(type(cell) is not str or not cell.strip()
                                   for cell in row) for row in rows)):
                        return PdfExtractionResult("unresolved_table")
                    grids.append(tuple(tuple(cell.strip() for cell in row) for row in rows))
                lines = page.extract_text_lines(return_chars=False)
                if len(lines) > 20_000:
                    return PdfExtractionResult("oversize_pdf")
                regions = tuple((line["text"], round(line["x0"], 2),
                                 round(line["top"], 2), round(line["x1"], 2),
                                 round(line["bottom"], 2)) for line in lines)
                pages.append(PdfPage(number, text, tuple(grids), regions,
                                     tuple(tuple(round(value, 2) for value in table.bbox)
                                           for table in tables)))
        return PdfExtractionResult("complete", tuple(pages))
    except (Exception, MemoryError):
        return PdfExtractionResult("invalid_pdf")


def extract_pdf(raw, *, expected_pages):
    """Parse untrusted bytes only under Linux process limits and wall timeout."""
    if type(raw) is not bytes:
        return PdfExtractionResult("invalid_pdf")
    if len(raw) > MAX_RAW_BYTES:
        return PdfExtractionResult("oversize_pdf")
    if (type(expected_pages) is not int or not 1 <= expected_pages <= MAX_PAGES
            or not raw.startswith(b"%PDF-")):
        return PdfExtractionResult("invalid_pdf")
    if sys.platform != "linux":
        return PdfExtractionResult("unsupported_platform")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1"}
    try:
        process = subprocess.run(
            [sys.executable, "-m", "src.acquisition.pdf", "--bounded-worker",
             str(expected_pages)], input=raw, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=Path(__file__).resolve().parents[2],
            env=env, timeout=MAX_WORKER_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return PdfExtractionResult("resource_limit")
    if process.returncode != 0 or len(process.stdout) > MAX_OUTPUT_BYTES:
        return PdfExtractionResult("resource_limit")
    try:
        value = json.loads(process.stdout)
        if (type(value) is not dict or type(value.get("reason")) is not str
                or type(value.get("pages")) is not list
                or len(value["pages"]) > MAX_PAGES):
            raise ValueError
        pages = tuple(PdfPage(int(page["number"]), page["text"],
                    tuple(tuple(tuple(cell for cell in row) for row in table)
                          for table in page["tables"]),
                    tuple(tuple(region) for region in page["regions"]),
                    tuple(tuple(box) for box in page["table_boxes"]))
                    for page in value["pages"])
        result = PdfExtractionResult(value["reason"], pages)
        if (result.reason == "complete" and len(pages) != expected_pages
                or result.reason != "complete" and pages):
            raise ValueError
        return result
    except (ValueError, TypeError, KeyError, OverflowError):
        return PdfExtractionResult("invalid_worker_result")


def _cap_soft_limit(resource_module, limit, value):
    current = resource_module.getrlimit(limit)
    soft = (value if current[0] == resource_module.RLIM_INFINITY
            else min(value, current[0]))
    resource_module.setrlimit(limit, (soft, current[1]))


def _bounded_worker(expected_pages):
    import resource
    try:
        for limit, value in ((resource.RLIMIT_AS, MAX_WORKER_VMEM_BYTES),
                             (resource.RLIMIT_CPU, 3),
                             (resource.RLIMIT_FSIZE, 0),
                             (resource.RLIMIT_CORE, 0),
                             (resource.RLIMIT_NOFILE, 64)):
            _cap_soft_limit(resource, limit, value)
        raw = sys.stdin.buffer.read(MAX_RAW_BYTES + 1)
        result = parse_pdf_fixture(raw, expected_pages=expected_pages)
        payload = json.dumps(asdict(result), separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
        if len(payload) > MAX_OUTPUT_BYTES:
            payload = b'{"reason":"oversize_pdf","pages":[]}'
        sys.stdout.buffer.write(payload)
    except (OSError, ValueError, MemoryError):
        sys.exit(2)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--bounded-worker":
    try:
        _bounded_worker(int(sys.argv[2]))
    except ValueError:
        sys.exit(2)
