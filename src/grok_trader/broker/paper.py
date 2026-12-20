"""Built-in paper broker. No account, no keys: fills at the latest price plus slippage and fees.

The account lives in one JSON file, so every fill and every equity mark can be audited.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from ..state import Blackboard, iso


@dataclass
class Fill:
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    slippage_bps: float

    @property
    def notional(self) -> float:
        return self.qty * self.price


class PaperBroker:
    name = "paper"

    def __init__(self, board: Blackboard, starting_cash: float, fee_bps: float, slippage_bps: float):
        self.board = board
        self.fee_bps = fee_bps
        self.slippage_bps = slippage_bps
        acct = board.read("account")
        if acct is None:
            acct = {
                "cash": starting_cash,
                "positions": {},
                "starting_cash": starting_cash,
                "created": iso(),
                "equity_history": [],
            }
            board.write("account", acct)
        self.acct = acct

    # ---- read ----
    def positions(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for k, v in self.acct["positions"].items():
            q = float(v["qty"])
            if not math.isfinite(q):
                raise ValueError(f"non-finite position qty for {k}: {v['qty']!r}")
            if abs(q) > 1e-12:
                out[k] = q
        return out

    def equity_history(self) -> list[dict]:
        return list(self.acct.get("equity_history", []))

    def equity(self, prices: dict[str, float]) -> float:
        cash = float(self.acct["cash"])
        if not math.isfinite(cash):
            raise ValueError(f"non-finite cash balance: {self.acct['cash']!r}")
        value = 0.0
        for sym, q in self.positions().items():
            px = float(prices.get(sym, self.acct["positions"][sym]["last"]))
            if not (math.isfinite(px) and px > 0):
                raise ValueError(f"invalid price for {sym}: {px!r}")
            value += q * px
        eq = float(cash + value)
        if not math.isfinite(eq):
            raise ValueError(f"non-finite equity computed: {eq!r}")
        return eq

    # ---- write ----
    def submit(self, symbol: str, side: str, qty: float, price: float) -> Fill:
        if side not in ("buy", "sell"):
            raise ValueError(f"invalid order side for {symbol}: {side!r}")
        qty = float(qty)
        price = float(price)
        if not (math.isfinite(qty) and qty > 0):
            raise ValueError(f"invalid order qty for {symbol}: {qty!r}")
        if not (math.isfinite(price) and price > 0):
            raise ValueError(f"invalid order price for {symbol}: {price!r}")
        sign = 1.0 if side == "buy" else -1.0
        fill_px = price * (1.0 + sign * self.slippage_bps / 1e4)
        fee = qty * fill_px * self.fee_bps / 1e4
        existing = self.acct["positions"].get(symbol)
        old_q = float(existing["qty"]) if existing else 0.0
        old_avg = float(existing["avg_price"]) if existing else 0.0
        if not (math.isfinite(old_q) and math.isfinite(old_avg)):
            raise ValueError(f"non-finite existing position for {symbol}: qty={old_q!r}, avg={old_avg!r}")
        new_q = old_q + sign * qty
        if old_q == 0 or (old_q > 0) == (sign > 0):  # opening or adding
            new_avg = (abs(old_q) * old_avg + qty * fill_px) / max(abs(new_q), 1e-12)
        elif abs(new_q) > 1e-12 and (new_q > 0) != (old_q > 0):  # flipped through zero
            new_avg = fill_px
        else:
            new_avg = old_avg
        new_cash = float(self.acct["cash"]) - (sign * qty * fill_px + fee)
        if not all(math.isfinite(x) for x in (fill_px, fee, new_q, new_avg, new_cash)):
            raise ValueError(f"non-finite fill state for {symbol}: px={fill_px!r}, fee={fee!r}, cash={new_cash!r}")
        self.acct["cash"] = new_cash
        if abs(new_q) <= 1e-12:
            self.acct["positions"].pop(symbol, None)
        else:
            self.acct["positions"][symbol] = {"qty": new_q, "avg_price": new_avg, "last": fill_px}
        self.board.write("account", self.acct)
        return Fill(symbol, side, qty, fill_px, fee, self.slippage_bps)

    def mark(self, prices: dict[str, float], at: str | None = None) -> float:
        for sym, pos in self.acct["positions"].items():
            if sym in prices:
                px = float(prices[sym])
                if not (math.isfinite(px) and px > 0):
                    raise ValueError(f"invalid mark price for {sym}: {px!r}")
                pos["last"] = px
        eq = self.equity(prices)
        hist = self.acct.setdefault("equity_history", [])
        hist.append({"at": at or iso(), "equity": round(eq, 2)})
        self.acct["equity_history"] = hist[-5000:]
        self.board.write("account", self.acct)
        return eq
