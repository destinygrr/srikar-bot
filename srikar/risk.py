from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Tuple

from .config import Settings


class RiskManager:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self.trades = 0
        self.realized = 0.0
        self.last_loss_at: Optional[datetime] = None
        self.halted_reason = ""

    def can_enter(self, now: datetime) -> Tuple[bool, str]:
        c = self.cfg
        if self.halted_reason:
            return False, self.halted_reason
        if self.trades >= c.max_trades_per_day:
            return False, f"max trades per day reached ({c.max_trades_per_day})"
        if self.realized <= -c.max_daily_loss:
            self.halted_reason = f"daily loss limit hit ({self.realized:.0f} <= -{c.max_daily_loss:.0f})"
            return False, self.halted_reason
        if self.last_loss_at and now < self.last_loss_at + timedelta(minutes=c.cooldown_min):
            return False, "cooling down after a losing trade"
        return True, "ok"

    def size(self, ask: float, lot_size: int) -> Tuple[int, str]:
        c = self.cfg
        per_lot = ask * lot_size
        if per_lot <= 0:
            return 0, "invalid premium"
        lots = min(c.max_lots, int(c.max_capital_per_trade // per_lot))
        while lots > 0 and c.sl_pct * per_lot * lots > c.max_loss_per_trade:
            lots -= 1
        if lots < 1:
            return 0, (f"1 lot costs {per_lot:.0f} (max capital/trade {c.max_capital_per_trade:.0f}) or risks "
                       f"{c.sl_pct * per_lot:.0f} (max loss/trade {c.max_loss_per_trade:.0f})")
        return lots, "ok"

    def record(self, net_pnl: float, when: datetime) -> None:
        self.trades += 1
        self.realized += net_pnl
        if net_pnl < 0:
            self.last_loss_at = when
