#!/usr/bin/env python3
"""Generate the evaluation sample batch and its ground truth.

One source for both: a fixed seed makes the run byte-for-byte reproducible.

Ground truth is derived from the generation parameters, never reverse-engineered
from the produced PDF - that would flatten the deliberate offset in hard-01.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
import sys
import tempfile
from decimal import Decimal
from datetime import date, timedelta
from pathlib import Path

import pymupdf
from PIL import Image, ImageFilter
from pypdf import PdfReader
import jsonschema

DEFAULT_SEED = 2026120402

PAGE_W, PAGE_H = 595, 842
MARGIN = 50
ROWS_PER_PAGE = 10
QTY_SCALE = 10_000
MAX_SCAN_BYTES = 1_000_000
# Service text-layer threshold: below it the service calls the OCR provider, so a
# text-layer sample must sit well above this line.
TEXT_THRESHOLD_CHARS = 200

CONFIDENCE_KEYS = (
    "vendor_raw",
    "vendor",
    "invoice_number",
    "issue_date",
    "due_date",
    "currency",
    "subtotal",
    "tax",
    "total_amount",
)

VENDORS = (
    {"raw": "NORTHWIND SUPPLY LTD.", "vendor": "Northwind Supply Ltd", "prefix": "NW",
     "street": "12 Bishopsgate", "city_line": "London EC2N 3AR", "country": "GB"},
    {"raw": "BALTIC MARINE PARTS GMBH", "vendor": "Baltic Marine Parts GmbH", "prefix": "BM",
     "street": "Industriestrasse 27", "city_line": "20457 Hamburg", "country": "DE"},
    {"raw": "AURORA PRINT SERVICES BV", "vendor": "Aurora Print Services BV", "prefix": "AP",
     "street": "Havenstraat 14", "city_line": "3011 AA Rotterdam", "country": "NL"},
    {"raw": "CIRRUS LOGISTICS SA", "vendor": "Cirrus Logistics SA", "prefix": "CL",
     "street": "5 Rue des Ateliers", "city_line": "69007 Lyon", "country": "FR"},
    {"raw": "HELVETIA MACHINE WORKS AG", "vendor": "Helvetia Machine Works AG", "prefix": "HM",
     "street": "Bahnhofstrasse 88", "city_line": "8001 Zurich", "country": "CH"},
    {"raw": "TOKAI FASTENERS KK", "vendor": "Tokai Fasteners KK", "prefix": "TF",
     "street": "2-4-1 Shinagawa", "city_line": "140-0002 Tokyo", "country": "JP"},
    {"raw": "GULF MARINE SUPPLY WLL", "vendor": "Gulf Marine Supply WLL", "prefix": "GM",
     "street": "Warehouse 7, Al Quoz", "city_line": "Dubai", "country": "AE"},
    {"raw": "ORION OFFICE SYSTEMS INC", "vendor": "Orion Office Systems Inc", "prefix": "OO",
     "street": "88 Bay Street", "city_line": "M5J 2N8 Toronto", "country": "CA"},
)

# Buyer lines are not in invoice.schema.json; they are printed as distractors so
# the model cannot mistake the bill-to party for the vendor.
BUYERS = (
    ("Meridian Trading Co.", "Unit 4, Riverside Park, Manchester"),
    ("Lakeview Industrial AB", "Sveavagen 12, Stockholm"),
    ("Atlas Components SpA", "Via Torino 41, Milano"),
    ("Bayside Fabrication LLC", "2200 Harbor Blvd, Long Beach"),
)

ITEMS = (
    "Stainless bolt M8x40",
    "Hex nut DIN 934",
    "Hydraulic hose 3/8 in",
    "Thermal paper roll 80mm",
    "Pallet wrap 500mm",
    "Safety gloves size L",
    "Bearing 6204-2RS",
    "Gasket sheet 1.5mm",
    "Cable tie 200mm",
    "Welding rod 3.2mm",
    "Filter cartridge type B",
    "Silicone sealant 310ml",
)

# Price step keeps qty * price divisible by QTY_SCALE, so rounding ambiguity
# never leaks into the clean samples.
QUANTITIES = (10_000, 20_000, 30_000, 15_000, 25_000, 40_000)

LAYOUTS = {
    0: {"title": "left", "meta": "right", "table": "grid"},
    1: {"title": "right", "meta": "left", "table": "stripe"},
    2: {"title": "left", "meta": "left", "table": "box"},
    3: {"title": "center", "meta": "right", "table": "stripe"},
    # Two columns sharing baselines, emitted row by row the way most real generators
    # write a row. A y-merging text extractor glues the columns into one line here.
    "two_column": {"title": "left", "meta": "right", "table": "grid", "per_row_header": True},
    # Visible area stops at clip_x: the unit-price and amount columns and the
    # printed total sit outside the crop box a reader sees, but pypdf still
    # returns them. One sample per text-layer limit.
    "cropbox": {"title": "left", "meta": "left", "table": "grid", "clip_x": 410},
}

TAX_RATES_BP = (0, 700, 1900, 2000)


def div_half_up(numerator: int, denominator: int) -> int:
    """Half-up division for non-negative integers: an exact .5 rounds up."""
    return (2 * numerator + denominator) // (2 * denominator)


def to_major(minor: int, exponent: int) -> float:
    """Minor units to the JSON number stored in ground truth.

    Asserts the decimal round-trip: written as 1480.02 it must read back as
    exactly 148002 minor, otherwise the comparison drifts on the GT side.
    """
    value = minor / 10**exponent
    assert int(Decimal(str(value)) * 10**exponent) == minor, (minor, exponent)
    return value


def fmt_money(minor: int, exponent: int) -> str:
    whole, frac = divmod(abs(minor), 10**exponent)
    text = f"{whole:,}"
    if exponent:
        text += "." + f"{frac:0{exponent}d}"
    return ("-" if minor < 0 else "") + text


def load_exponents(root: Path) -> dict[str, int]:
    data = json.loads((root / "config" / "currency_exponents.json").read_text("utf-8"))
    return data["exponents"]


def make_line(rng: random.Random, used: set[str]) -> dict:
    description = rng.choice(ITEMS)
    while description in used and len(used) < len(ITEMS):
        description = rng.choice(ITEMS)
    used.add(description)

    qty = rng.choice(QUANTITIES)
    step = QTY_SCALE // math.gcd(qty, QTY_SCALE)
    price = step * rng.randrange(max(1, 400 // step), 40_000 // step)
    assert (qty * price) % QTY_SCALE == 0
    return {
        "description": description,
        "qty_4dp": qty,
        "price_minor": price,
        "amount_minor": qty * price // QTY_SCALE,
    }


def make_invoice_spec(
    rng: random.Random,
    sample_id: str,
    kind: str,
    layout: int,
    currency: str,
    exponent: int,
    line_count: int,
    *,
    tax_free: bool = False,
    due_missing: bool = False,
    total_offset_minor: int = 0,
    degradation: dict | None = None,
    expected_route: str = "invoices",
    expected_reason_code: str | None = None,
) -> dict:
    vendor = rng.choice(VENDORS)
    buyer, buyer_address = rng.choice(BUYERS)
    used: set[str] = set()
    lines = [make_line(rng, used) for _ in range(line_count)]

    subtotal = sum(line["amount_minor"] for line in lines)
    rate_bp = 0 if tax_free else rng.choice(TAX_RATES_BP[1:])
    tax = None if tax_free else div_half_up(subtotal * rate_bp, QTY_SCALE)
    total = subtotal + (tax or 0)

    issue = date(2026, 1, 1) + timedelta(days=rng.randrange(0, 280))
    due = None if due_missing else issue + timedelta(days=30)

    return {
        "sample_id": sample_id,
        "filename": f"{sample_id}.pdf",
        "kind": kind,
        "layout": layout,
        "currency": currency,
        "exponent": exponent,
        "vendor_raw": vendor["raw"],
        "vendor": vendor["vendor"],
        "invoice_number": f"{vendor['prefix']}-{issue.year}-{rng.randrange(100, 9999):04d}",
        "address": (vendor["street"], vendor["city_line"], vendor["country"]),
        "buyer": (buyer, buyer_address),
        "issue_date": issue,
        "due_date": due,
        "lines": lines,
        "subtotal": subtotal,
        "tax": tax,
        "tax_rate_bp": rate_bp,
        "total_printed": total + total_offset_minor,
        "degradation": degradation,
        "degradation_applied": None,
        "expected_route": expected_route,
        "expected_reason_code": expected_reason_code,
    }


def build_specs(rng: random.Random, exponents: dict[str, int]) -> list[dict]:
    specs: list[dict] = []

    text_matrix = (
        (0, "EUR"),
        ("two_column", "USD"),
        (0, "JPY"),
        (1, "GBP"),
        (1, "CHF"),
        ("cropbox", "KWD"),
        (2, "USD"),
        (2, "EUR"),
        (2, "GBP"),
        (3, "CHF"),
        (3, "KWD"),
        (3, "JPY"),
    )
    for index, (layout, currency) in enumerate(text_matrix, start=1):
        two_pages = index in (7, 11)
        specs.append(
            make_invoice_spec(
                rng,
                f"txt-{index:02d}",
                "text_pdf",
                layout,
                currency,
                exponents[currency],
                12 if two_pages else rng.randrange(3, 7),
            )
        )

    scan_plan = (
        (0, "EUR", {"dpi": 200, "quality": 82, "rotate": 0.2, "blur": 0.0, "noise": 0.0, "grayscale": False}),
        (1, "USD", {"dpi": 200, "quality": 78, "rotate": 0.4, "blur": 0.3, "noise": 0.0, "grayscale": False}),
        (2, "GBP", {"dpi": 180, "quality": 72, "rotate": 1.0, "blur": 0.5, "noise": 18.0, "grayscale": False}),
        (3, "CHF", {"dpi": 180, "quality": 68, "rotate": -1.2, "blur": 0.6, "noise": 24.0, "grayscale": True}),
        (0, "JPY", {"dpi": 150, "quality": 62, "rotate": 1.5, "blur": 0.9, "noise": 32.0, "grayscale": True}),
    )
    for index, (layout, currency, degradation) in enumerate(scan_plan, start=1):
        specs.append(
            make_invoice_spec(
                rng,
                f"scan-{index:02d}",
                "scan_pdf",
                layout,
                currency,
                exponents[currency],
                rng.randrange(3, 6),
                degradation=degradation,
            )
        )

    specs.append(
        make_invoice_spec(
            rng,
            "hard-01",
            "hard_arithmetic",
            1,
            "EUR",
            exponents["EUR"],
            4,
            total_offset_minor=2,
            expected_route="review",
            expected_reason_code="arithmetic_mismatch",
        )
    )
    specs.append(
        make_invoice_spec(
            rng,
            "hard-02",
            "hard_missing_field",
            2,
            "USD",
            exponents["USD"],
            3,
            tax_free=True,
            due_missing=True,
        )
    )
    specs.append(
        {
            "sample_id": "hard-03",
            "filename": "hard-03.pdf",
            "kind": "hard_non_invoice",
            "layout": 0,
            "degradation": None,
            "degradation_applied": None,
            "expected_route": "review",
            "expected_reason_code": "non_invoice",
            "shipment_number": f"PL-{rng.randrange(1000, 9999)}",
            "ship_date": date(2026, 3, 12) + timedelta(days=rng.randrange(0, 120)),
            "cartons": rng.randrange(12, 96),
            "lines": [{"description": d, "qty_4dp": rng.choice(QUANTITIES)} for d in rng.sample(ITEMS, 4)],
        }
    )

    return specs


def _text(page, x: float, y: float, text: str, size: float = 9, font: str = "helv") -> None:
    page.insert_text((x, y), text, fontsize=size, fontname=font)


def _text_right(page, x_right: float, y: float, text: str, size: float = 9, font: str = "helv") -> None:
    width = pymupdf.get_text_length(text, fontname=font, fontsize=size)
    page.insert_text((x_right - width, y), text, fontsize=size, fontname=font)


def _draw_page_header(page, spec: dict, layout: dict, first: bool) -> None:
    if not first:
        _text(page, MARGIN, 70, f"{spec['vendor']} - continued", 9)
        return

    title = "INVOICE"
    if layout["title"] == "left":
        _text(page, MARGIN, 95, title, 24, "hebo")
    elif layout["title"] == "right":
        _text_right(page, PAGE_W - MARGIN, 95, title, 24, "hebo")
    else:
        _text_right(page, (PAGE_W + pymupdf.get_text_length(title, "hebo", 24)) / 2, 95, title, 24, "hebo")

    street, city_line, country = spec["address"]
    left_blocks = (
        (135, spec["vendor_raw"], 10, "hebo"),
        (150, street, 8, "helv"),
        (162, city_line, 8, "helv"),
        (174, country, 8, "helv"),
        (192, f"VAT {country}{spec['invoice_number'][-4:]}", 8, "helv"),
    )
    right_blocks = (
        ("Invoice No.", spec["invoice_number"]),
        ("Invoice Date", spec["issue_date"].isoformat()),
        ("Due Date", spec["due_date"].isoformat() if spec["due_date"] else "-"),
        ("Currency", spec["currency"]),
        ("Terms", "Net 30"),
    )

    buyer, buyer_address = spec["buyer"]
    x_label = 380 if layout["meta"] == "right" else MARGIN + 250
    x_value = PAGE_W - MARGIN

    if layout.get("per_row_header"):
        # Row-by-row emission: this is what makes a y-merging extractor glue columns.
        for (left_y, text, size, font), (label, value) in zip(left_blocks, right_blocks):
            _text(page, MARGIN, left_y, text, size, font)
            _text(page, x_label, left_y, label + ":", 8)
            _text_right(page, x_value, left_y, value, 8)
    else:
        for left_y, text, size, font in left_blocks:
            _text(page, MARGIN, left_y, text, size, font)

    _text(page, MARGIN, 216, "BILL TO", 7, "hebo")
    _text(page, MARGIN, 229, buyer, 8)
    _text(page, MARGIN, 241, buyer_address, 8)

    if not layout.get("per_row_header"):
        right_y = 135
        for label, value in right_blocks:
            _text(page, x_label, right_y, label + ":", 8)
            _text_right(page, x_value, right_y, value, 8)
            right_y += 15


def _draw_table(page, spec: dict, layout: dict, rows: list[dict], start_y: float) -> float:
    exponent = spec["exponent"]
    x_desc, x_qty, x_unit, x_right = MARGIN, 330, 400, PAGE_W - MARGIN
    y = start_y

    _text(page, x_desc, y, "Description", 8, "hebo")
    _text_right(page, x_qty + 30, y, "Qty", 8, "hebo")
    _text_right(page, x_unit + 55, y, "Unit Price", 8, "hebo")
    _text_right(page, x_right, y, "Amount", 8, "hebo")

    if layout["table"] == "box":
        page.draw_rect(pymupdf.Rect(MARGIN - 6, start_y - 14, PAGE_W - MARGIN + 6, start_y + 18 * len(rows) + 8), width=0.6)
    else:
        page.draw_line(pymupdf.Point(MARGIN - 6, y + 4), pymupdf.Point(PAGE_W - MARGIN + 6, y + 4), width=0.6)

    y += 18
    for row_index, row in enumerate(rows):
        if layout["table"] == "stripe" and row_index % 2 == 1:
            page.draw_rect(pymupdf.Rect(MARGIN - 6, y - 11, PAGE_W - MARGIN + 6, y + 5), color=None, fill=(0.94, 0.94, 0.94))
        _text(page, x_desc, y, row["description"], 8)
        _text_right(page, x_qty + 30, y, fmt_money(row["qty_4dp"], 4).rstrip("0").rstrip("."), 8)
        _text_right(page, x_unit + 55, y, fmt_money(row["price_minor"], exponent), 8)
        _text_right(page, x_right, y, fmt_money(row["amount_minor"], exponent), 8)
        if layout["table"] == "grid":
            page.draw_line(pymupdf.Point(MARGIN - 6, y + 5), pymupdf.Point(PAGE_W - MARGIN + 6, y + 5), width=0.3)
        y += 18

    return y + 10


def _draw_totals(page, spec: dict, layout: dict, y: float, exponent: int) -> float:
    x_label, x_right = 380, PAGE_W - MARGIN
    if layout["table"] == "box":
        page.draw_rect(pymupdf.Rect(x_label - 10, y - 12, PAGE_W - MARGIN + 6, y + 50), width=0.6)

    _text(page, x_label, y, "Subtotal", 9)
    _text_right(page, x_right, y, fmt_money(spec["subtotal"], exponent), 9)
    y += 18

    if spec["tax"] is None:
        _text(page, x_label, y, "Tax", 9)
        _text_right(page, x_right, y, "Tax exempt", 9)
    else:
        percent = spec["tax_rate_bp"] / 100
        _text(page, x_label, y, f"Tax {percent:g}%", 9)
        _text_right(page, x_right, y, fmt_money(spec["tax"], exponent), 9)
    y += 20

    page.draw_line(pymupdf.Point(x_label - 10, y - 14), pymupdf.Point(x_right, y - 14), width=0.6)
    _text(page, x_label, y, "TOTAL DUE", 10, "hebo")
    _text_right(page, x_right, y, f"{spec['currency']} {fmt_money(spec['total_printed'], exponent)}", 10, "hebo")
    return y + 20


def _draw_footer(page, spec: dict) -> None:
    note = "Please quote the invoice number with your payment."
    _text(page, MARGIN, PAGE_H - 60, note, 7)
    _text(page, MARGIN, PAGE_H - 48, "Payment by bank transfer only.", 7)
    _text_right(page, PAGE_W - MARGIN, PAGE_H - 48, spec["sample_id"], 7)


def render_invoice(spec: dict) -> bytes:
    doc = pymupdf.open()
    doc.set_metadata(
        {
            "title": spec["sample_id"],
            "author": "doc2json sample generator",
            "producer": "doc2json-samplegen",
            "creator": "doc2json-samplegen",
            "creationDate": "D:20260101000000Z",
            "modDate": "D:20260101000000Z",
        }
    )
    layout = LAYOUTS[spec["layout"]]
    lines = spec["lines"]
    chunks = [lines[i : i + ROWS_PER_PAGE] for i in range(0, len(lines), ROWS_PER_PAGE)]

    for index, chunk in enumerate(chunks):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        _draw_page_header(page, spec, layout, first=index == 0)
        y = _draw_table(page, spec, layout, chunk, start_y=272 if index == 0 else 130)
        if index == len(chunks) - 1:
            _draw_totals(page, spec, layout, y, spec["exponent"])
        _draw_footer(page, spec)
        if layout.get("clip_x"):
            page.set_cropbox(pymupdf.Rect(0, 0, layout["clip_x"], PAGE_H))

    return doc.tobytes(garbage=3, deflate=True, no_new_id=True)


def render_packing_list(spec: dict) -> bytes:
    doc = pymupdf.open()
    doc.set_metadata(
        {
            "title": spec["sample_id"],
            "author": "doc2json sample generator",
            "producer": "doc2json-samplegen",
            "creator": "doc2json-samplegen",
            "creationDate": "D:20260101000000Z",
            "modDate": "D:20260101000000Z",
        }
    )
    page = doc.new_page(width=PAGE_W, height=PAGE_H)

    _text(page, MARGIN, 95, "PACKING LIST", 22, "hebo")
    _text(page, MARGIN, 135, "CIRRUS LOGISTICS SA", 10, "hebo")
    _text(page, MARGIN, 150, "5 Rue des Ateliers", 8)
    _text(page, MARGIN, 162, "69007 Lyon", 8)

    _text(page, 380, 135, "Shipment No:", 8)
    _text_right(page, PAGE_W - MARGIN, 135, spec["shipment_number"], 8)
    _text(page, 380, 150, "Ship Date:", 8)
    _text_right(page, PAGE_W - MARGIN, 150, spec["ship_date"].isoformat(), 8)
    _text(page, 380, 165, "Cartons:", 8)
    _text_right(page, PAGE_W - MARGIN, 165, str(spec["cartons"]), 8)

    y = 230
    _text(page, MARGIN, y, "Description", 8, "hebo")
    _text_right(page, MARGIN + 420, y, "Qty", 8, "hebo")
    page.draw_line(pymupdf.Point(MARGIN - 6, y + 4), pymupdf.Point(MARGIN + 430, y + 4), width=0.6)

    y += 18
    for row in spec["lines"]:
        _text(page, MARGIN, y, row["description"], 8)
        _text_right(page, MARGIN + 420, y, fmt_money(row["qty_4dp"], 4).rstrip("0").rstrip("."), 8)
        y += 18

    _text(page, MARGIN, y + 30, "Goods received in good condition. No commercial value declared.", 8)
    _text(page, MARGIN, PAGE_H - 48, "Checked and packed by Cirrus Logistics SA.", 7)
    return doc.tobytes(garbage=3, deflate=True, no_new_id=True)


def degrade(pdf_bytes: bytes, params: dict, seed: int) -> tuple[bytes, dict]:
    """Rasterize, degrade, and repack as an image-only PDF so no text layer survives."""
    applied = dict(params)
    source = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    images: list[bytes] = []
    for page_index, page in enumerate(source):
        pix = page.get_pixmap(dpi=params["dpi"])
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        if params["grayscale"]:
            image = image.convert("L").convert("RGB")
        if params["rotate"]:
            image = image.rotate(
                params["rotate"], resample=Image.BICUBIC, expand=True, fillcolor="white"
            )
        if params["blur"]:
            image = image.filter(ImageFilter.GaussianBlur(params["blur"]))
        # Paper tint: without it a 200 dpi JPEG still looks like a digital original.
        image = Image.blend(image, Image.new("RGB", image.size, (250, 247, 238)), 0.18)
        if params["noise"]:
            image = Image.blend(
                image,
                _noise_layer(image.size, seed + page_index),
                min(0.25, params["noise"] / 150),
            )

        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=params["quality"], optimize=True)
        images.append((buffer.getvalue(), image.size))

    quality = params["quality"]
    while True:
        out = pymupdf.open()
        for jpeg, (width, height) in images:
            page = out.new_page(width=PAGE_W, height=round(PAGE_W * height / width))
            page.insert_image(page.rect, stream=jpeg)
        data = out.tobytes(garbage=3, deflate=True, no_new_id=True)
        if len(data) <= MAX_SCAN_BYTES:
            applied["quality"] = quality
            return data, applied
        if quality <= 40:
            raise RuntimeError(f"cannot compress scan under {MAX_SCAN_BYTES} bytes: {len(data)}")
        quality -= 5
        images = [_reencode(jpeg, quality) for jpeg, _ in images]


def _noise_layer(size: tuple[int, int], seed: int) -> Image.Image:
    """Seed-owned noise layer: Image.effect_noise uses a global C RNG and breaks determinism."""
    width, height = size
    raw = random.Random(seed).randbytes(width * height)
    return Image.frombytes("L", size, raw).convert("RGB")


def _reencode(jpeg: bytes, quality: int) -> tuple[bytes, tuple[int, int]]:
    image = Image.open(io.BytesIO(jpeg))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue(), image.size


def build_gt(spec: dict) -> dict:
    gt = {
        "sample_id": spec["sample_id"],
        "filename": spec["filename"],
        "kind": spec["kind"],
        "expected_route": spec["expected_route"],
        "expected_reason_code": spec["expected_reason_code"],
        "degradation": spec["degradation_applied"],
    }

    if spec["kind"] == "hard_non_invoice":
        return gt

    exponent = spec["exponent"]
    gt["fields"] = {
        "doc_type": "invoice",
        "vendor_raw": spec["vendor_raw"],
        "vendor": spec["vendor"],
        "invoice_number": spec["invoice_number"],
        "issue_date": spec["issue_date"].isoformat(),
        "due_date": spec["due_date"].isoformat() if spec["due_date"] else None,
        "currency": spec["currency"],
        "line_items": [
            {
                "description": line["description"],
                "quantity": line["qty_4dp"] / QTY_SCALE,
                "unit_price": to_major(line["price_minor"], exponent),
                "amount": to_major(line["amount_minor"], exponent),
                "confidence": 1.0,
            }
            for line in spec["lines"]
        ],
        "subtotal": to_major(spec["subtotal"], exponent),
        "tax": None if spec["tax"] is None else to_major(spec["tax"], exponent),
        "total_amount": to_major(spec["total_printed"], exponent),
        "confidence": {key: 1.0 for key in CONFIDENCE_KEYS},
    }
    return gt


def generate(specs: list[dict], out_dir: Path, gt_dir: Path) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    gt_dir.mkdir(parents=True, exist_ok=True)

    digests: dict[str, str] = {}
    for spec in specs:
        if spec["kind"] == "hard_non_invoice":
            pdf_bytes = render_packing_list(spec)
        else:
            pdf_bytes = render_invoice(spec)
            if spec["degradation"]:
                seed = int(hashlib.sha256(spec["sample_id"].encode()).hexdigest()[:8], 16)
                pdf_bytes, spec["degradation_applied"] = degrade(pdf_bytes, spec["degradation"], seed)

        (out_dir / spec["filename"]).write_bytes(pdf_bytes)
        gt = build_gt(spec)
        (gt_dir / f"{spec['sample_id']}.json").write_text(
            json.dumps(gt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        digests[spec["sample_id"]] = hashlib.sha256(pdf_bytes).hexdigest()

    return digests


def verify(root: Path, seed: int, expected: dict[str, str]) -> list[str]:
    failures: list[str] = []
    exponents = load_exponents(root)

    tmp_a = Path(tempfile.mkdtemp(prefix="gen-a-"))
    tmp_b = Path(tempfile.mkdtemp(prefix="gen-b-"))
    specs = build_specs(random.Random(seed), exponents)
    digests_a = generate(specs, tmp_a / "s", tmp_a / "gt")
    digests_b = generate(build_specs(random.Random(seed), exponents), tmp_b / "s", tmp_b / "gt")

    if digests_a != digests_b:
        diff = [k for k in digests_a if digests_a[k] != digests_b.get(k)]
        failures.append(f"not deterministic, two runs differ: {diff}")
    if digests_a != expected:
        failures.append("not deterministic, differs from the files this run wrote")

    scan_ids = [sid for sid in digests_a if sid.startswith("scan-")]
    text_ids = [sid for sid in digests_a if sid.startswith("txt-")]

    for sample_id in scan_ids:
        path = tmp_a / "s" / f"{sample_id}.pdf"
        payload = path.read_bytes()
        reader = PdfReader(str(path))
        text = "".join((page.extract_text() or "") for page in reader.pages).strip()
        if text:
            failures.append(f"{sample_id}: scan still has a text layer ({len(text)} chars)")
        if len(reader.pages) != 1:
            failures.append(f"{sample_id}: scan must be a single page, got {len(reader.pages)}")
        if len(payload) > MAX_SCAN_BYTES:
            failures.append(f"{sample_id}: {len(payload)} bytes exceeds the 1 MB OCR free tier")
        if len(payload) < 20_000:
            failures.append(f"{sample_id}: {len(payload)} bytes is suspiciously small")

    for sample_id in text_ids:
        path = tmp_a / "s" / f"{sample_id}.pdf"
        reader = PdfReader(str(path))
        text = "".join((page.extract_text() or "") for page in reader.pages)
        stripped = text.strip()
        if len(stripped) < TEXT_THRESHOLD_CHARS:
            failures.append(
                f"{sample_id}: text layer has only {len(stripped)} chars, "
                f"below the OCR threshold {TEXT_THRESHOLD_CHARS}"
            )

    # The two-column limit needs a sample that actually glues the columns, or §10
    # states a behaviour nothing measures.
    merged_ids = [
        spec["sample_id"] for spec in specs if LAYOUTS[spec["layout"]].get("per_row_header")
    ]
    if not merged_ids:
        failures.append("no sample exercises the merged-column layout")
    for sample_id in merged_ids:
        spec = next(item for item in specs if item["sample_id"] == sample_id)
        path = tmp_a / "s" / f"{sample_id}.pdf"
        text = "".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)
        glued = any(
            spec["vendor_raw"] in line and spec["invoice_number"] in line
            for line in text.splitlines()
        )
        if not glued:
            failures.append(f"{sample_id}: pypdf no longer glues the two columns into one line")

    # The crop-box limit needs its own sample, otherwise §10 states a behaviour
    # nothing measures. Assert the sample still hides the amounts from a reader
    # while pypdf keeps returning them.
    clipped_ids = [
        spec["sample_id"] for spec in specs if LAYOUTS[spec["layout"]].get("clip_x")
    ]
    if not clipped_ids:
        failures.append("no sample carries text outside the crop box")
    for sample_id in clipped_ids:
        path = tmp_a / "s" / f"{sample_id}.pdf"
        page = pymupdf.open(path)[0]
        if page.rect.width >= page.mediabox.width:
            failures.append(f"{sample_id}: crop box covers the whole page")
        text = "".join((p.extract_text() or "") for p in PdfReader(str(path)).pages)
        if "TOTAL DUE" not in text:
            failures.append(f"{sample_id}: pypdf no longer reads the cropped amounts")

    schema = json.loads((root / "schemas" / "invoice.schema.json").read_text("utf-8"))
    key_cells = 0
    for gt_path in sorted((tmp_a / "gt").glob("*.json")):
        gt = json.loads(gt_path.read_text("utf-8"))
        if "fields" not in gt:
            if gt["sample_id"] != "hard-03":
                failures.append(f"{gt['sample_id']}: missing fields but not a non-invoice sample")
            if gt["expected_reason_code"] != "non_invoice":
                failures.append(f"{gt['sample_id']}: non-invoice sample must expect non_invoice")
            continue
        try:
            jsonschema.validate(gt["fields"], schema)
        except jsonschema.ValidationError as error:
            failures.append(f"{gt['sample_id']}: ground truth fails invoice.schema.json -> {error.message}")
        key_cells += 4

    if key_cells != 76:
        failures.append(f"key-field domain must hold 76 cells, got {key_cells}")
    if len(digests_a) != 20:
        failures.append(f"expected 20 samples, got {len(digests_a)}")

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate invoice evaluation samples and ground truth")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--out", default="evals/samples")
    parser.add_argument("--gt", default="evals/ground_truth")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--verify", action="store_true", help="run the self-checks after generating")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    out_dir = Path(args.out) if Path(args.out).is_absolute() else root / args.out
    gt_dir = Path(args.gt) if Path(args.gt).is_absolute() else root / args.gt

    specs = build_specs(random.Random(args.seed), load_exponents(root))
    digests = generate(specs, out_dir, gt_dir)
    print(f"{len(digests)} samples written to {out_dir}, ground truth to {gt_dir}")

    for sample_id, digest in sorted(digests.items()):
        print(f"  {sample_id}  {digest[:16]}")

    if not args.verify:
        return 0

    failures = verify(root, args.seed, digests)
    if failures:
        print("\nself-check failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print(
        "\nself-check passed: determinism, text-layer-free single-page scans under 1 MB, "
        "text-layer length, merged columns still glued, cropped amounts still readable, "
        "ground truth schema, 76 key cells"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())