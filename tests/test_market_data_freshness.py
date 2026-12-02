"""Table-driven freshness checks for MarketDataService cache (market_data.py get()).

Covers: future-dated snapshot, clock rollback, exact boundary ages, stale age,
and a valid in-window snapshot. A snapshot dated in the future must NOT be
treated as fresh (confirmed defect on release 516cd26).
"""
from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
import json
import os
import sys
import tempfile
from time import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "runtime_owner" / "owner" / "freqtrade") not in sys.path:
    sys.path.insert(0, str(ROOT / "runtime_owner" / "owner" / "freqtrade"))

from binana.market_data import MarketDataService, MarketSnapshot  # noqa: E402

_PAIR = "ETH/USDT"


def _service() -> MarketDataService:
    fd, name = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps({"universe_ready": True, "symbols": {}}))
    svc = MarketDataService(object(), name, {})
    os.unlink(name)
    return svc


def _snap(created_ts: float, state: str = "GOOD") -> MarketSnapshot:
    return MarketSnapshot(
        _PAIR, created_ts, state, D("1"), D("2"), D("1"), D("0"), D("0"),
        None, None, None, None, None, "fresh", "EXECUTION_HEADROOM", "fresh",
        None, D("250"),
    )


@pytest.mark.parametrize("age_seconds,expect_fresh", [
    (0.0, True),          # exactly now is fresh
    (9.9, True),          # inside window
    (19.999, True),       # just inside max_age_seconds is fresh
    (20.001, False),      # just past max_age_seconds is stale
    (60.0, False),        # well stale
    (-0.5, False),        # clock rollback / future timestamp rejected
    (-60.0, False),       # future-dated snapshot rejected
])
def test_get_freshness_window(age_seconds, expect_fresh):
    svc = _service()
    svc.cache[_PAIR] = _snap(time() - age_seconds)
    assert (svc.get(_PAIR) is not None) is expect_fresh


def test_get_missing_pair_returns_none():
    svc = _service()
    assert svc.get(_PAIR) is None
