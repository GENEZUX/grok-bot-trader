import math
from datetime import datetime, timezone

import pytest

from grok_trader.agents.risk import RiskOfficer, throttle
from grok_trader.agents.trader import ExecutionTrader
from grok_trader.broker.paper import PaperBroker
from grok_trader.config import Settings
from grok_trader.state import Blackboard


class _FakeDesk:
    def __init__(self, board: Blackboard, broker: PaperBroker, prices: dict[str, float]):
        self.board = board
        self.broker = broker
        self._prices = prices
        self.settings = Settings(home=str(board.home))
        self.settings.markets.source = "synthetic"

    def now(self) -> datetime:
        return datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)

    def price(self, sym: str) -> float:
        return self._prices[sym]

    def bars(self, sym: str):
        return []

    def log(self, agent, status: str, summary: str) -> None:
        return None


def test_paper_broker_rejects_non_finite_orders(tmp_path):
    b = PaperBroker(Blackboard(tmp_path), starting_cash=100_000.0, fee_bps=5, slippage_bps=5)
    for bad_qty, bad_px in [
        (float("nan"), 100.0),
        (1.0, float("nan")),
        (float("nan"), float("nan")),
        (float("inf"), 100.0),
        (1.0, float("-inf")),
        (0.0, 100.0),
        (1.0, 0.0),
    ]:
        with pytest.raises(ValueError):
            b.submit("NVDA", "sell", bad_qty, bad_px)
    assert math.isclose(b.acct["cash"], 100_000.0)
    assert b.positions() == {}


def test_paper_broker_detects_corrupted_state(tmp_path):
    board = Blackboard(tmp_path)
    b = PaperBroker(board, starting_cash=100_000.0, fee_bps=0, slippage_bps=0)
    b.acct["positions"]["NVDA"] = {"qty": float("nan"), "avg_price": float("nan"), "last": 141.0}
    with pytest.raises(ValueError, match="non-finite position qty"):
        b.positions()

    b.acct["positions"] = {}
    b.acct["cash"] = float("nan")
    with pytest.raises(ValueError, match="non-finite cash"):
        b.equity({})


def test_paper_broker_mark_rejects_nan_price(tmp_path):
    board = Blackboard(tmp_path)
    b = PaperBroker(board, starting_cash=10_000.0, fee_bps=0, slippage_bps=0)
    b.submit("NVDA", "buy", 10.0, 100.0)
    with pytest.raises(ValueError, match="invalid mark price"):
        b.mark({"NVDA": float("nan")}, at="2026-12-20T15:00:00+00:00")
    assert b.equity_history() == []
    assert math.isclose(b.acct["positions"]["NVDA"]["last"], 100.0)


def test_trader_skips_nan_price_without_poisoning_account(tmp_path):
    board = Blackboard(tmp_path)
    broker = PaperBroker(board, starting_cash=100_000.0, fee_bps=5, slippage_bps=5)
    board.write("risk", {"approved": {"NVDA": 0.25}})
    desk = _FakeDesk(board, broker, {"NVDA": float("nan")})

    out = ExecutionTrader(desk)()
    assert out["status"] == "ok"
    assert out["fills"] == []
    assert math.isfinite(out["equity"])
    assert math.isclose(broker.acct["cash"], 100_000.0)
    assert broker.positions() == {}
    assert any(e["kind"] == "guard" and "NVDA" in e["message"] for e in board.events())


def test_risk_throttle_and_nan_guards(tmp_path):
    assert throttle(float("nan"), 0.15) == 0.0
    assert throttle(0.05, float("nan")) == 0.0

    board = Blackboard(tmp_path)
    broker = PaperBroker(board, starting_cash=100_000.0, fee_bps=0, slippage_bps=0)
    broker.acct["equity_history"] = [
        {"at": "2026-12-19T12:00:00+00:00", "equity": 100_000.0},
        {"at": "2026-12-19T13:00:00+00:00", "equity": float("nan")},
    ]
    board.write("account", broker.acct)
    board.write("portfolio", {"targets": {"NVDA": 0.5}})
    desk = _FakeDesk(board, broker, {"NVDA": float("nan")})

    out = RiskOfficer(desk)()
    assert out["status"] == "ok"
    assert math.isfinite(out["equity"]) and math.isclose(out["equity"], 100_000.0)
    assert math.isfinite(out["drawdown"]) and out["drawdown"] == 0.0
    assert out["approved"]["NVDA"] == 0.0
    assert any("invalid price" in f for f in out["flags"])


def test_risk_kills_desk_on_non_finite_cash(tmp_path):
    board = Blackboard(tmp_path)
    broker = PaperBroker(board, starting_cash=100_000.0, fee_bps=0, slippage_bps=0)
    broker.acct["cash"] = float("nan")
    board.write("account", broker.acct)
    board.write("portfolio", {"targets": {}})
    desk = _FakeDesk(board, broker, {})

    out = RiskOfficer(desk)()
    assert out["status"] == "error"
    assert "non-finite cash" in out["error"]
    assert board.killed() is not None
