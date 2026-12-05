from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

DEFAULT_CURRENCY_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "currency_exponents.json"
)
QUANTITY_SCALE = 10_000


def as_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def to_minor(value: Any, exponent: int) -> int:
    scale = Decimal(10) ** exponent
    return round_half_up(as_decimal(value) * scale)


def to_scaled_quantity(value: Any) -> int:
    return round_half_up(as_decimal(value) * QUANTITY_SCALE)


def line_amount_minor(quantity_scaled: int, unit_price_minor: int) -> int:
    numerator = Decimal(quantity_scaled * unit_price_minor)
    return round_half_up(numerator / QUANTITY_SCALE)


@dataclass(frozen=True)
class CurrencyTable:
    exponents: dict[str, int]

    @classmethod
    def load(cls, path: str | Path = DEFAULT_CURRENCY_PATH) -> "CurrencyTable":
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(exponents=dict(payload["exponents"]))

    def exponent(self, currency: str) -> int | None:
        return self.exponents.get(currency)


@lru_cache(maxsize=1)
def get_currency_table() -> CurrencyTable:
    return CurrencyTable.load()