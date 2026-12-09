import io
import shutil
import subprocess
import tempfile
import warnings
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import pymupdf as fitz
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.config import settings

_PDF_MIME = "application/pdf"
_DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_IMAGE_MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
_ALLOWED_TYPES = {
    ".pdf": _PDF_MIME,
    ".docx": _DOCX_MIME,
    **_IMAGE_MIMES,
}


@dataclass(frozen=True)
class PageImage:
    page_number: int
    image: bytes
    quality_score: float
    text: str = ""


class IntakeError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _detect_type(data: bytes) -> str:
    if data.startswith(b"%PDF-") or data[:1024].lstrip().startswith(b"%PDF-"):
        return _PDF_MIME
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"PK\x03\x04"):
        return _DOCX_MIME
    raise IntakeError(
        "UNSUPPORTED_FILE_TYPE",
        "Upload a PDF, DOCX, PNG, or JPEG document.",
        status_code=415,
    )


def validate_upload(
    data: bytes, filename: str, declared_content_type: str | None
) -> str:
    if not data:
        raise IntakeError("EMPTY_FILE", "The uploaded file is empty.", 400)
    if len(data) > settings.max_upload_size_bytes:
        max_size_mb = settings.max_upload_size_bytes / (1024 * 1024)
        raise IntakeError(
            "FILE_TOO_LARGE",
            f"The file exceeds the {max_size_mb:g} MB limit.",
            413,
        )

    extension = Path(filename).suffix.lower()
    declared_type = _ALLOWED_TYPES.get(extension)
    if declared_type is None:
        raise IntakeError(
            "UNSUPPORTED_FILE_TYPE",
            "Upload a PDF, DOCX, PNG, or JPEG document.",
            status_code=415,
        )

    detected_type = _detect_type(data)
    if detected_type != declared_type:
        raise IntakeError(
            "TYPE_MISMATCH",
            "The file contents do not match the filename extension.",
        )
    if declared_content_type and declared_content_type not in {
        detected_type,
        "application/octet-stream",
    }:
        raise IntakeError(
            "TYPE_MISMATCH",
            "The file content type does not match the detected file type.",
        )

    if detected_type == _PDF_MIME:
        _validate_pdf(data)
    elif detected_type == _DOCX_MIME:
        _validate_docx(data)
    else:
        _validate_image(data)

    return detected_type


def ensure_within_page_limit(page_count: int) -> None:
    """Reject documents longer than the configured maximum page count."""
    if page_count > settings.max_document_pages:
        raise IntakeError(
            "TOO_MANY_PAGES",
            f"This document has {page_count} pages. Documents may contain at "
            f"most {settings.max_document_pages} pages, so it was not extracted.",
        )


def _validate_pdf(data: bytes) -> int:
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise IntakeError(
                "FILE_ENCRYPTED", "Password-protected PDFs are not supported."
            )
        page_count = len(reader.pages)
        ensure_within_page_limit(page_count)
        root = reader.trailer["/Root"].get_object()
        if any(key in root for key in ("/OpenAction", "/AA")):
            raise IntakeError(
                "PDF_UNSAFE", "PDF files with automatic actions are not supported."
            )
        names = root.get("/Names")
        if names is not None:
            names = names.get_object()
            if "/JavaScript" in names or "/EmbeddedFiles" in names:
                raise IntakeError(
                    "PDF_UNSAFE",
                    "PDF files with scripts or embedded files are not supported.",
                )
        for page in reader.pages:
            width = float(page.mediabox.width) * 200 / 72
            height = float(page.mediabox.height) * 200 / 72
            if width * height > settings.max_image_pixels:
                raise IntakeError(
                    "IMAGE_TOO_LARGE",
                    "A rendered PDF page would exceed the image pixel limit.",
                )
            if "/AA" in page:
                raise IntakeError(
                    "PDF_UNSAFE", "PDF files with automatic actions are not supported."
                )
            for annotation in page.get("/Annots", []):
                annotation = annotation.get_object()
                action = annotation.get("/A")
                if action is not None:
                    action = action.get_object()
                    if action.get("/S") in {"/JavaScript", "/Launch"}:
                        raise IntakeError(
                            "PDF_UNSAFE",
                            "PDF files with scripts or launch actions are not supported.",
                        )
    except IntakeError:
        raise
    except (PdfReadError, OSError, ValueError, KeyError, TypeError) as exc:
        raise IntakeError("FILE_CORRUPT", "The PDF is corrupt or unreadable.") from exc

    if page_count < 1:
        raise IntakeError("FILE_CORRUPT", "The PDF contains no pages.")
    return page_count


def _validate_docx(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 5000 or sum(entry.file_size for entry in entries) > 200_000_000:
                raise IntakeError(
                    "DOCX_UNSAFE", "The DOCX archive exceeds safe processing limits."
                )
            for entry in entries:
                if entry.flag_bits & 0x1:
                    raise IntakeError(
                        "FILE_ENCRYPTED", "Encrypted DOCX files are not supported."
                    )
                compressed_size = max(entry.compress_size, 1)
                if entry.file_size / compressed_size > 100:
                    raise IntakeError(
                        "DOCX_UNSAFE", "The DOCX archive compression ratio is unsafe."
                    )
                normalized_name = entry.filename.lower()
                if (
                    "vbaproject.bin" in normalized_name
                    or normalized_name.startswith("word/embeddings/")
                ):
                    raise IntakeError(
                        "DOCX_UNSAFE",
                        "DOCX files containing macros or embedded objects are not supported.",
                    )
            required_files = {"[Content_Types].xml", "word/document.xml"}
            if not required_files.issubset(archive.namelist()):
                raise IntakeError("FILE_CORRUPT", "The DOCX file is incomplete.")
            if archive.testzip() is not None:
                raise IntakeError("FILE_CORRUPT", "The DOCX archive is corrupt.")
            for name in archive.namelist():
                if name.endswith(".rels"):
                    relationship_data = archive.read(name)
                    if b'TargetMode="External"' in relationship_data:
                        raise IntakeError(
                            "DOCX_UNSAFE",
                            "DOCX files with external links are not supported.",
                        )
    except IntakeError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise IntakeError("FILE_CORRUPT", "The DOCX file is corrupt or unreadable.") from exc


def _validate_image(data: bytes) -> None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.format not in {"PNG", "JPEG"} or getattr(image, "n_frames", 1) != 1:
                    raise IntakeError(
                        "UNSUPPORTED_IMAGE",
                        "Only single-frame PNG and JPEG images are supported.",
                    )
                width, height = image.size
                if width * height > settings.max_image_pixels:
                    raise IntakeError(
                        "IMAGE_TOO_LARGE",
                        "The image exceeds the 40 megapixel limit.",
                    )
                image.verify()
    except IntakeError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise IntakeError("FILE_CORRUPT", "The image is corrupt or unreadable.") from exc


def iter_document_pages(path: Path, content_type: str) -> Iterator[PageImage]:
    if content_type == _PDF_MIME:
        yield from _render_pdf(path)
    elif content_type == _DOCX_MIME:
        yield from _render_docx(path)
    else:
        yield _render_image(path)


def document_page_count(path: Path, content_type: str) -> int:
    if content_type == _PDF_MIME:
        return _validate_pdf(path.read_bytes())
    if content_type != _DOCX_MIME:
        return 1

    with tempfile.TemporaryDirectory(prefix="profserv-docx-") as output_dir:
        pdf_path = _convert_docx(path, Path(output_dir))
        return _validate_pdf(pdf_path.read_bytes())


def _render_pdf(path: Path) -> Iterator[PageImage]:
    try:
        with fitz.open(path) as document:
            matrix = fitz.Matrix(200 / 72, 200 / 72)
            for page_index, page in enumerate(document):
                pixmap = page.get_pixmap(matrix=matrix, alpha=False)
                yield PageImage(
                    page_number=page_index + 1,
                    image=pixmap.tobytes("png"),
                    quality_score=0.5,
                    text=page.get_text("text", sort=True),
                )
    except IntakeError:
        raise
    except (fitz.FileDataError, OSError, RuntimeError, ValueError) as exc:
        raise IntakeError("CONVERSION_FAILED", "The PDF page could not be rendered.") from exc


def _render_docx(path: Path) -> Iterator[PageImage]:
    with tempfile.TemporaryDirectory(prefix="profserv-docx-") as output_dir:
        pdf_path = _convert_docx(path, Path(output_dir))
        _validate_pdf(pdf_path.read_bytes())
        yield from _render_pdf(pdf_path)


def _convert_docx(path: Path, output_dir: Path) -> Path:
    office_binary = shutil.which("soffice") or shutil.which("libreoffice")
    if office_binary is None:
        raise IntakeError(
            "DOCX_CONVERSION_UNAVAILABLE",
            "DOCX conversion requires LibreOffice. Save this document as PDF or install LibreOffice.",
        )
    try:
        subprocess.run(
            [
                office_binary,
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(output_dir),
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise IntakeError(
            "CONVERSION_FAILED", "The DOCX document could not be converted."
        ) from exc
    pdf_path = output_dir / f"{path.stem}.pdf"
    if not pdf_path.exists():
        raise IntakeError(
            "CONVERSION_FAILED", "The DOCX document could not be converted."
        )
    return pdf_path


def _render_image(path: Path) -> PageImage:
    try:
        with Image.open(path) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            output = io.BytesIO()
            image.save(output, format="PNG")
            return PageImage(page_number=1, image=output.getvalue(), quality_score=0.5)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise IntakeError("CONVERSION_FAILED", "The image could not be prepared.") from exc
