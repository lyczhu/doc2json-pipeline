from __future__ import annotations

import base64
import binascii
import os
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.errors import ServiceError
from app.ocr import extract_document_text
from app.validation import validate_document

app = FastAPI(title="doc2json validation service", version="1.0.0")


class ExtractTextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content_base64: str
    filename: str


class ExtractTextResponse(BaseModel):
    engine: str
    chars: int
    text: str


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: Literal["invoice", "not_invoice", "unknown"]
    confidence: float = Field(ge=0, le=1)
    reason: str


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value not in (None, "") else default


class Thresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: float = Field(
        default_factory=lambda: _env_float("CONFIDENCE_DOC_TYPE", 0.9)
    )
    total: float = Field(default_factory=lambda: _env_float("CONFIDENCE_TOTAL", 0.9))
    due_date: float = Field(
        default_factory=lambda: _env_float("CONFIDENCE_DUE_DATE", 0.85)
    )
    vendor: float = Field(
        default_factory=lambda: _env_float("CONFIDENCE_VENDOR", 0.85)
    )
    other: float = Field(default_factory=lambda: _env_float("CONFIDENCE_OTHER", 0.5))

    @field_validator("doc_type", "total", "due_date", "vendor", "other")
    @classmethod
    def within_unit_interval(cls, value: float) -> float:
        if not 0 <= value <= 1:
            raise ValueError("thresholds must be between 0 and 1")
        return value


class ValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    classification: Classification
    extraction: dict[str, Any]
    thresholds: Thresholds = Field(default_factory=Thresholds)
    human_edits: list[str] = Field(default_factory=list)


class ValidateResponse(BaseModel):
    ok: bool
    checks: dict[str, str]
    reason_codes: list[str]
    problem_fields: list[str]
    normalized: dict[str, Any] | None


@app.exception_handler(ServiceError)
async def service_error_handler(request: Request, error: ServiceError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content={"reason_code": error.reason_code, "message": error.message},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/extract-text", response_model=ExtractTextResponse)
def extract_text(
    payload: ExtractTextRequest,
    x_ocr_api_key: Annotated[str | None, Header(alias="X-OCR-API-Key")] = None,
) -> ExtractTextResponse:
    try:
        content = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ServiceError(
            422,
            "unsupported_document",
            "content_base64 is not valid base64.",
        ) from error

    result = extract_document_text(
        content,
        payload.filename,
        provider_name=os.getenv("OCR_PROVIDER", "ocr_space") or "ocr_space",
        api_key=x_ocr_api_key,
    )
    return ExtractTextResponse(engine=result.engine, chars=result.chars, text=result.text)


@app.post("/validate", response_model=ValidateResponse)
def validate(payload: ValidateRequest) -> ValidateResponse:
    result = validate_document(
        payload.classification.model_dump(),
        payload.extraction,
        payload.thresholds.model_dump(),
        payload.human_edits,
    )
    return ValidateResponse.model_validate(result)