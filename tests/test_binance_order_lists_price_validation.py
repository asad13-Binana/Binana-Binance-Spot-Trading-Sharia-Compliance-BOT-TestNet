"""Table-driven PRICE_FILTER validation for BinanceOrderLists (binance_order_lists.py).

Covers: missing minPrice/maxPrice/tickSize (each one at a time), empty rule,
None rule, explicit-zero rule (intended pass), boundary price at min/max/tick,
and price violating min/max/tick. Missing fields must NOT pass via default 0
(confirmed defect on release 516cd26); explicit zeros must still pass.
"""
from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime_owner" / "owner" / "freqtrade") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime_owner" / "owner" / "freqtrade"))

from binana.binance_order_lists import BinanceOrderLists, OrderListError  # noqa: E402


def _guard():
    api = SimpleNamespace(publicGetExchangeInfo=lambda _symbol: {"symbols": []})
    return BinanceOrderLists(api)


_VALID = {"minPrice": "0.01", "maxPrice": "100000", "tickSize": "0.01"}


@pytest.mark.parametrize("rule,label,expect_error", [
    (dict(_VALID), "all three fields present", False),
    ({"minPrice": "0", "maxPrice": "0", "tickSize": "0"}, "explicit zeros pass", False),
    ({"maxPrice": "100000", "tickSize": "0.01"}, "missing minPrice", True),
    ({"minPrice": "0.01", "tickSize": "0.01"}, "missing maxPrice", True),
    ({"minPrice": "0.01", "maxPrice": "100000"}, "missing tickSize", True),
    ({}, "empty rule", True),
    (None, "None rule", True),
    ({"minPrice": "0.01", "maxPrice": "100000", "tickSize": "0"}, "tickSize zero explicit", False),
])
def test_validate_price_requires_all_fields(rule, label, expect_error):
    guard = _guard()
    if expect_error:
        with pytest.raises(OrderListError):
            guard._validate_price("100", rule, "tp")
    else:
        guard._validate_price("100", rule, "tp")  # must not raise


@pytest.mark.parametrize("price,rule,label,expect_error", [
    ("0.01", _VALID, "at minPrice", False),
    ("100000", _VALID, "at maxPrice", False),
    ("100.00", _VALID, "aligned to tickSize", False),
    ("100.005", _VALID, "violates tickSize", True),
    ("0.005", _VALID, "below minPrice", True),
    ("100000.01", _VALID, "above maxPrice", True),
])
def test_validate_price_bounds(price, rule, label, expect_error):
    guard = _guard()
    if expect_error:
        with pytest.raises(OrderListError):
            guard._validate_price(price, rule, label)
    else:
        guard._validate_price(price, rule, label)
