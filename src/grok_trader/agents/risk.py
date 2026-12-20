"""Risk Officer: the only agent allowed to say no to everyone. Plain math, no AI.

- Drawdown throttle: m = max(0, 1 - D / D_max). At D_max the book is flattened and the kill switch engages.
- Daily loss halt: down daily_loss_halt today -> only orders that reduce risk are allowed.
- Gross cap: sum of |weights| <= max_gross.
- Stale data: no new risk on a market whose last bar is too old.
- Kill switch: a file in state/; while it exists every target is zero.
"""

from __future__ import annotations

import math

from ..data import last_bar_time
from ..state import iso
from .base import Agent


def throttle(drawdown: float, max_dd: float) -> float:
    if not math.isfinite(drawdown) or not math.isfinite(max_dd):
        return 0.0
    return max(0.0, 1.0 - drawdown / max_dd) if max_dd > 0 else 1.0


def reduce_only(target: float, current: float) -> float:
    """Allow a move only if it shrinks exposure toward zero. No new positions, no flips, no adding."""
    if current == 0 or target * current <= 0:
        return 0.0
    return target if abs(target) < abs(current) else current


class RiskOfficer(Agent):
    name = "risk"
    title = "Risk Officer"
    mission = "Hard limits: drawdown throttle, daily loss halt, gross cap, kill switch."
    never = "Never raises a limit. Only the human operator can change risk settings."

    def run(self) -> dict:
        s, r = self.desk.settings, self.desk.settings.risk
        targets = dict((self.board.read("portfolio", {}) or {}).get("targets", {}))
        broker = self.desk.broker
        positions = broker.positions()
        symbols = sorted(set(targets) | set(positions))
        bars = {sym: self.desk.bars(sym) for sym in symbols}
        raw_prices = {sym: float(self.desk.price(sym)) for sym in symbols}
        prices = {sym: px for sym, px in raw_prices.items() if math.isfinite(px) and px > 0}
        try:
            equity = broker.equity(prices)
        except ValueError as exc:
            msg = f"KILL: invalid broker state ({exc})"
            if not self.board.killed():
                self.board.kill(msg)
            self._event(self.name, "limit", msg)
            raise
        if not (math.isfinite(equity) and equity > 0):
            msg = f"KILL: invalid equity {equity!r}"
            if not self.board.killed():
                self.board.kill(msg)
            self._event(self.name, "limit", msg)
            raise ValueError(msg)
        raw_hist = [h for h in broker.equity_history() if isinstance(h.get("equity"), (int, float)) and math.isfinite(h["equity"])]
        history = [h["equity"] for h in raw_hist] + [equity]
        peak = max(history)
        drawdown = 1.0 - equity / peak if peak > 0 else 0.0
        today = iso(self.desk.now())[:10]
        prior = [h for h in raw_hist if h["at"][:10] < today]
        day_start = prior[-1]["equity"] if prior else history[0]
        day_pnl = equity / day_start - 1.0 if day_start > 0 else 0.0
        if not (math.isfinite(drawdown) and math.isfinite(day_pnl)):
            msg = f"KILL: non-finite risk metric drawdown={drawdown!r}, day_pnl={day_pnl!r}"
            if not self.board.killed():
                self.board.kill(msg)
            self._event(self.name, "limit", msg)
            raise ValueError(msg)
        current = {
            sym: positions.get(sym, 0.0) * prices[sym] / equity if (equity > 0 and sym in prices) else 0.0
            for sym in symbols
        }

        flags: list[str] = []
        for sym in symbols:
            if sym not in prices:
                targets[sym] = 0.0
                flags.append(f"{sym} invalid price {raw_prices[sym]!r}, target zeroed")
        m = throttle(drawdown, r.max_drawdown)
        if drawdown >= r.max_drawdown and not self.board.killed():
            self.board.kill(f"drawdown {drawdown:.1%} hit the {r.max_drawdown:.0%} limit")
            flags.append("KILL: drawdown limit, book flattened")
        killed = self.board.killed()
        approved = {sym: targets.get(sym, 0.0) * m for sym in symbols}

        gross = sum(abs(v) for v in approved.values())
        if gross > r.max_gross:
            approved = {k: v * r.max_gross / gross for k, v in approved.items()}
            flags.append(f"gross {gross:.0%} scaled to {r.max_gross:.0%}")
        if day_pnl <= -r.daily_loss_halt:
            approved = {k: reduce_only(v, current[k]) for k, v in approved.items()}
            flags.append(f"HALT: down {day_pnl:.1%} today, reduce-only")
        if s.markets.source in ("yahoo", "binance"):
            for sym, b in bars.items():
                age_h = (self.desk.now() - last_bar_time(b)).total_seconds() / 3600.0
                if age_h > r.max_data_age_hours:
                    approved[sym] = reduce_only(approved[sym], current[sym])
                    flags.append(f"{sym} data {age_h:.0f}h old, reduce-only")
        if killed:
            approved = {k: 0.0 for k in approved}
            flags.append(f"KILL SWITCH: {killed}")
        for f in flags:
            self._event(self.name, "limit", f)
        approved = {k: round(v, 4) for k, v in approved.items()}
        doc = {
            "at": iso(self.desk.now()),
            "equity": round(equity, 2),
            "peak": round(peak, 2),
            "drawdown": round(drawdown, 4),
            "throttle": round(m, 3),
            "day_pnl": round(day_pnl, 4),
            "current": {k: round(v, 4) for k, v in current.items()},
            "requested": targets,
            "approved": approved,
            "flags": flags,
            "killed": bool(killed),
        }
        self.board.write("risk", doc)
        return {
            "summary": f"equity ${equity:,.0f}, drawdown {drawdown:.1%}, throttle {m:.2f}, "
            f"{len(flags)} flags" + (" (KILLED)" if killed else ""),
            **doc,
        }
