import base64

import pytest
import httpx
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app import main
from app.errors import ServiceError
from app.ocr import OcrSpaceProvider, PdfText, TextExtraction, extract_document_text, read_pdf_text
from tests.conftest import THRESHOLDS, VALID_EXTRACTION


@pytest.fixture
def client() -> TestClient:
    return TestClient(main.app)


def pdf_bytes(text: str = "") -> bytes:
    if text:
        return b"%PDF-not-a-real-document"
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    from io import BytesIO

    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_threshold_defaults_read_environment(monkeypatch) -> None:
    monkeypatch.setenv("CONFIDENCE_TOTAL", "0.77")

    assert main.Thresholds().total == 0.77


def test_health_returns_ok(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_extract_text_returns_engine_and_chars(client: TestClient, monkeypatch) -> None:
    def fake_extract(content, filename, *, provider_name, api_key, min_chars=40):
        assert filename == "invoice.pdf"
        assert api_key == "test-key"
        return TextExtraction(engine="pdf_text", text="hello")

    monkeypatch.setattr(main, "extract_document_text", fake_extract)
    response = client.post(
        "/extract-text",
        headers={"X-OCR-API-Key": "test-key"},
        json={
            "content_base64": base64.b64encode(pdf_bytes("text")).decode("ascii"),
            "filename": "invoice.pdf",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"engine": "pdf_text", "chars": 5, "text": "hello"}


def test_extract_text_rejects_invalid_base64(client: TestClient) -> None:
    response = client.post(
        "/extract-text",
        json={"content_base64": "not-base64", "filename": "invoice.pdf"},
    )

    assert response.status_code == 422
    assert response.json()["reason_code"] == "unsupported_document"


def test_extract_text_maps_provider_limits(client: TestClient, monkeypatch) -> None:
    def fake_extract(content, filename, *, provider_name, api_key, min_chars=40):
        raise ServiceError(413, "document_exceeds_limits", "too large")

    monkeypatch.setattr(main, "extract_document_text", fake_extract)
    response = client.post(
        "/extract-text",
        json={
            "content_base64": base64.b64encode(pdf_bytes("text")).decode("ascii"),
            "filename": "invoice.pdf",
        },
    )

    assert response.status_code == 413
    assert response.json()["reason_code"] == "document_exceeds_limits"


def test_validate_endpoint_returns_validation_result(client: TestClient) -> None:
    response = client.post(
        "/validate",
        json={
            "classification": {
                "doc_type": "invoice",
                "confidence": 0.95,
                "reason": "invoice",
            },
            "extraction": VALID_EXTRACTION,
            "thresholds": THRESHOLDS,
            "human_edits": [],
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["checks"] == {
        "schema": "pass",
        "classification": "pass",
        "arithmetic": "pass",
        "confidence": "pass",
    }


def test_text_layer_avoids_provider() -> None:
    class FailingProvider:
        name = "ocr_space"

        def check_limits(self, content: bytes, page_count: int) -> None:
            raise AssertionError("provider limits must not be checked")

        def extract(self, content: bytes, filename: str, api_key: str, client=None) -> str:
            raise AssertionError("provider must not be called")

    result = extract_document_text(
        b"pdf",
        "invoice.pdf",
        provider_name="ocr_space",
        api_key="key",
        pdf_loader=lambda _: PdfText(text="x" * 80, page_count=1),
        provider=FailingProvider(),
    )

    assert result.engine == "pdf_text"
    assert result.text == "x" * 80


def test_short_text_layer_falls_back_to_provider() -> None:
    class FakeProvider:
        name = "ocr_space"

        def __init__(self) -> None:
            self.called = False

        def check_limits(self, content: bytes, page_count: int) -> None:
            assert page_count == 1

        def extract(self, content: bytes, filename: str, api_key: str, client=None) -> str:
            self.called = True
            return "ocr text"

    provider = FakeProvider()
    result = extract_document_text(
        b"pdf",
        "invoice.pdf",
        provider_name="ocr_space",
        api_key="key",
        pdf_loader=lambda _: PdfText(text="short", page_count=1),
        provider=provider,
    )

    assert provider.called is True
    assert result.engine == "ocr_space"
    assert result.text == "ocr text"


def test_ocr_space_provider_extracts_text_with_api_key_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["apikey"] == "secret"
        return httpx.Response(
            200,
            json={
                "ParsedResults": [{"ParsedText": "Invoice 123"}],
                "IsErroredOnProcessing": False,
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    text = OcrSpaceProvider().extract(
        b"%PDF-1.4",
        "invoice.pdf",
        "secret",
        client=client,
    )

    assert text == "Invoice 123"


def test_ocr_space_provider_maps_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ServiceError) as error:
        OcrSpaceProvider().extract(b"%PDF-1.4", "invoice.pdf", "secret", client=client)

    assert error.value.status_code == 504
    assert error.value.reason_code == "ocr_timeout"


def test_ocr_space_provider_reports_http_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ServiceError) as error:
        OcrSpaceProvider().extract(b"%PDF-1.4", "invoice.pdf", "secret", client=client)

    assert error.value.reason_code == "ocr_failed"
    assert "429" in error.value.message


def test_ocr_space_provider_reports_provider_error_message() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ErrorMessage": ["E556: Unable to recognize text in the image."],
                "IsErroredOnProcessing": True,
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ServiceError) as error:
        OcrSpaceProvider().extract(b"%PDF-1.4", "invoice.pdf", "secret", client=client)

    assert error.value.reason_code == "ocr_failed"
    assert "E556" in error.value.message


def test_ocr_space_limits_are_enforced() -> None:
    provider = OcrSpaceProvider()

    with pytest.raises(ServiceError) as pages:
        provider.check_limits(b"%PDF-1.4", 4)
    assert pages.value.status_code == 413

    with pytest.raises(ServiceError) as size:
        provider.check_limits(b"x" * 1_000_001, 1)
    assert size.value.status_code == 413


def test_non_pdf_is_rejected() -> None:
    with pytest.raises(ServiceError) as error:
        read_pdf_text(b"not a pdf")

    assert error.value.status_code == 422
    assert error.value.reason_code == "unsupported_document"