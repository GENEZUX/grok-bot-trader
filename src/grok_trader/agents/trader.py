"""Execution Trader: turns the Risk Officer's approved weights into paper orders. Nothing else."""

from __future__ import annotations

import math

from ..state import iso
from .base import Agent


class ExecutionTrader(Agent):
    name = "execute"
    title = "Execution Trader"
    mission = "Executes only approved targets on paper, journals and reconciles fills."
    never = "Never trades on its own idea, never increases a size, never touches a live account."

    def run(self) -> dict:
        x = self.desk.settings.execution
        risk = self.board.read("risk", {}) or {}
        approved = risk.get("approved", {})
        broker = self.desk.broker
        positions = broker.positions()
        symbols = sorted(set(approved) | set(positions))
        raw_prices = {sym: float(self.desk.price(sym)) for sym in symbols}
        prices = {sym: px for sym, px in raw_prices.items() if math.isfinite(px) and px > 0}
        for sym in symbols:
            if sym not in prices:
                self._event(self.name, "guard", f"skipped {sym}: invalid price {raw_prices[sym]!r}")
        equity = broker.equity(prices)
        if not (math.isfinite(equity) and equity >= 0):
            self._event(self.name, "guard", f"aborted execution: invalid equity {equity!r}")
            raise ValueError(f"invalid equity: {equity!r}")
        plans = []
        for sym in symbols:
            if sym not in prices:
                continue
            px = prices[sym]
            cur_q = float(positions.get(sym, 0.0))
            tgt_w = float(approved.get(sym, 0.0))
            if not (math.isfinite(cur_q) and math.isfinite(tgt_w)):
                self._event(self.name, "guard", f"skipped {sym}: non-finite qty={cur_q!r} or target={tgt_w!r}")
                continue
            cur_w = cur_q * px / equity if equity > 0 else 0.0
            closing = tgt_w == 0.0 and cur_q != 0.0
            if not closing and abs(tgt_w - cur_w) < x.rebalance_band:
                continue
            delta = tgt_w * equity / px - cur_q
            if not math.isfinite(delta):
                self._event(self.name, "guard", f"skipped {sym}: non-finite delta {delta!r}")
                continue
            if abs(delta) * px < x.min_order_usd:
                continue
            plans.append((sym, "buy" if delta > 0 else "sell", abs(delta), px, cur_w, tgt_w))
        fills = []
        for sym, side, qty, px, cur_w, tgt_w in sorted(plans, key=lambda p: p[1] != "sell"):  # sells first
            if side == "buy" and broker.name == "paper":
                cash = float(broker.acct["cash"])
                cost_per_unit = px * (1 + (x.slippage_bps + x.fee_bps) / 1e4)
                if not (math.isfinite(cash) and math.isfinite(cost_per_unit) and cost_per_unit > 0):
                    self._event(self.name, "guard", f"skipped {sym}: invalid cash/cost ({cash!r}, {cost_per_unit!r})")
                    continue
                qty = min(qty, max(0.0, cash) / cost_per_unit)
                if not (math.isfinite(qty) and qty * px >= x.min_order_usd):
                    continue
            f = broker.submit(sym, side, qty, px)
            reason = f"rebalance {cur_w:+.1%} -> {tgt_w:+.1%}"
            row = {
                "time": iso(self.desk.now()),
                "symbol": sym,
                "side": side,
                "qty": round(f.qty, 6),
                "price": round(f.price, 4),
                "notional": round(f.notional, 2),
                "fee": round(f.fee, 2),
                "slippage_bps": f.slippage_bps,
                "reason": reason,
                "broker": broker.name,
            }
            self.board.journal(row)
            self._event(self.name, "fill", f"{side.upper()} {f.qty:.4f} {sym} @ {f.price:,.2f} ({reason})")
            fills.append(row)
        equity_after = broker.mark(prices, at=iso(self.desk.now()))
        after = broker.positions()
        expected = {sym: positions.get(sym, 0.0) for sym in symbols}
        for row in fills:
            expected[row["symbol"]] += row["qty"] if row["side"] == "buy" else -row["qty"]
        breaks = [sym for sym in symbols if abs(after.get(sym, 0.0) - expected.get(sym, 0.0)) > 1e-6]
        if breaks:
            self._event(self.name, "reconcile_break", f"positions differ from journal: {breaks}")
        doc = {
            "at": iso(self.desk.now()),
            "equity": round(equity_after, 2),
            "fills": fills,
            "positions": {k: round(v, 6) for k, v in after.items()},
            "reconcile_breaks": breaks,
        }
        self.board.write("execution", doc)
        return {
            "summary": f"{len(fills)} fills, equity ${equity_after:,.0f}, "
            f"{len(after)} open positions" + (f", {len(breaks)} breaks" if breaks else ""),
            **doc,
        }
