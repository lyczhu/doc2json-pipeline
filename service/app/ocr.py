from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

import httpx
from pypdf import PdfReader

from app.errors import ServiceError

DEFAULT_TEXT_LAYER_MIN_CHARS = 40
OCR_SPACE_MAX_BYTES = 1_000_000
OCR_SPACE_MAX_PAGES = 3
OCR_SPACE_URL = "https://api.ocr.space/parse/image"


@dataclass(frozen=True)
class PdfText:
    text: str
    page_count: int


@dataclass(frozen=True)
class TextExtraction:
    engine: str
    text: str

    @property
    def chars(self) -> int:
        return len(self.text)


class OcrProvider(Protocol):
    name: str

    def check_limits(self, content: bytes, page_count: int) -> None: ...

    def extract(
        self,
        content: bytes,
        filename: str,
        api_key: str | None,
        client: httpx.Client | None = None,
    ) -> str: ...


def read_pdf_text(content: bytes) -> PdfText:
    if not content.startswith(b"%PDF-"):
        raise ServiceError(422, "unsupported_document", "The document is not a PDF.")

    try:
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise ServiceError(
                422,
                "unsupported_document",
                "Encrypted PDFs are not supported.",
            )
        pages = reader.pages
        text = "\n".join((page.extract_text() or "") for page in pages).strip()
        return PdfText(text=text, page_count=len(pages))
    except ServiceError:
        raise
    except Exception as error:
        raise ServiceError(
            422,
            "unsupported_document",
            "The PDF is damaged or cannot be read.",
        ) from error


def _provider_messages(payload: Any) -> list[str]:
    messages = payload.get("ErrorMessage") if isinstance(payload, dict) else None
    if isinstance(messages, str):
        return [messages.strip()] if messages.strip() else []
    if isinstance(messages, list):
        return [str(message).strip() for message in messages if str(message).strip()]
    return []


def _with_detail(message: str, detail: str) -> str:
    suffix = f": {detail.rstrip('.')}" if detail else ""
    return f"{message}{suffix}."


class OcrSpaceProvider:
    name = "ocr_space"
    max_bytes = OCR_SPACE_MAX_BYTES
    max_pages = OCR_SPACE_MAX_PAGES

    def check_limits(self, content: bytes, page_count: int) -> None:
        if len(content) > self.max_bytes or page_count > self.max_pages:
            raise ServiceError(
                413,
                "document_exceeds_limits",
                "The document exceeds the OCR provider limits.",
            )

    def extract(
        self,
        content: bytes,
        filename: str,
        api_key: str | None,
        client: httpx.Client | None = None,
    ) -> str:
        if not api_key:
            raise ServiceError(
                422,
                "ocr_failed",
                "An OCR.space API key is required.",
            )

        owns_client = client is None
        http_client = client or httpx.Client(timeout=30.0)
        try:
            response = http_client.post(
                OCR_SPACE_URL,
                headers={"apikey": api_key},
                data={
                    "language": "eng",
                    "isOverlayRequired": "false",
                    "OCREngine": "3",
                },
                files={"file": (Path(filename).name, content, "application/pdf")},
            )
        except httpx.TimeoutException as error:
            raise ServiceError(504, "ocr_timeout", "The OCR provider timed out.") from error
        except httpx.HTTPError as error:
            raise ServiceError(422, "ocr_failed", "The OCR provider call failed.") from error
        finally:
            if owns_client:
                http_client.close()

        if response.status_code >= 400:
            try:
                error_payload = response.json()
            except ValueError:
                error_payload = None
            detail = "; ".join(_provider_messages(error_payload))
            raise ServiceError(
                422,
                "ocr_failed",
                _with_detail(
                    f"The OCR provider returned HTTP {response.status_code}", detail
                ),
            )

        try:
            payload = response.json()
        except ValueError as error:
            raise ServiceError(422, "ocr_failed", "The OCR provider returned invalid JSON.") from error

        error_flag = payload.get("IsErroredOnProcessing")
        if error_flag is True or str(error_flag).lower() == "true":
            detail = "; ".join(_provider_messages(payload))
            raise ServiceError(
                422,
                "ocr_failed",
                _with_detail("The OCR provider reported an error", detail),
            )

        results = payload.get("ParsedResults") or []
        text = "\n".join(str(result.get("ParsedText") or "") for result in results).strip()
        return text


class AzureDiProvider:
    name = "azure_di"

    def check_limits(self, content: bytes, page_count: int) -> None:
        return None

    def extract(
        self,
        content: bytes,
        filename: str,
        api_key: str | None,
        client: httpx.Client | None = None,
    ) -> str:
        raise ServiceError(
            422,
            "ocr_failed",
            "The azure_di provider is not implemented.",
        )


def get_provider(name: str) -> OcrProvider:
    if name == "ocr_space":
        return OcrSpaceProvider()
    if name == "azure_di":
        return AzureDiProvider()
    raise ServiceError(422, "ocr_failed", f"Unknown OCR provider: {name}")


def extract_document_text(
    content: bytes,
    filename: str,
    *,
    provider_name: str,
    api_key: str | None,
    min_chars: int = DEFAULT_TEXT_LAYER_MIN_CHARS,
    pdf_loader: Any = read_pdf_text,
    provider: OcrProvider | None = None,
) -> TextExtraction:
    if not filename.lower().endswith(".pdf"):
        raise ServiceError(422, "unsupported_document", "The document is not a PDF.")

    parsed = pdf_loader(content)
    if len(parsed.text.strip()) >= min_chars:
        return TextExtraction(engine="pdf_text", text=parsed.text)

    selected = provider or get_provider(provider_name)
    selected.check_limits(content, parsed.page_count)
    text = selected.extract(content, filename, api_key)
    return TextExtraction(engine=selected.name, text=text)