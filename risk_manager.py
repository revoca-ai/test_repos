"""
risk_manager.py — Position sizing and risk-gate logic.

All sizing decisions flow through RiskManager so that limits are enforced
in one place.  The bot calls `check_and_size()` before every copy trade;
the method either returns the allowed USD size or raises RiskViolation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)


class RiskViolation(Exception):
    """Raised when a proposed trade would breach a risk rule."""


@dataclass
class PortfolioSnapshot:
    """Light snapshot of our own account taken before each trade."""
    equity: float            # total account value in USD
    used_margin: float       # sum of position notional
    open_positions: int      # number of open positions
    peak_equity: float       # high-water mark (for drawdown calc)

    @property
    def drawdown(self) -> float:
        if self.peak_equity <= 0:
            return 0.0
        return max(0.0, 1.0 - self.equity / self.peak_equity)


@dataclass
class RiskManager:
    # From Config
    max_position_pct: float
    max_trade_usd: float
    min_trade_usd: float
    copy_scale_factor: float
    max_slippage: float
    max_open_positions: int
    max_drawdown: float

    # Runtime state
    _peak_equity: float = field(default=0.0, init=False)
    _paused: bool = field(default=False, init=False)

    # ── Public API ────────────────────────────────────────────────────────────

    def update_peak(self, equity: float) -> None:
        """Call every time we have fresh account data to keep high-water mark up to date."""
        if equity > self._peak_equity:
            self._peak_equity = equity

    def is_paused(self) -> bool:
        return self._paused

    def resume(self) -> None:
        self._paused = False
        log.info("RiskManager: trading resumed")

    def check_and_size(
        self,
        *,
        coin: str,
        source_trade_usd: float,   # notional of the source wallet's trade
        source_account_value: float,  # source wallet's equity (for proportional sizing)
        snapshot: PortfolioSnapshot,
        is_close: bool,            # closing an existing position (risk is lower)
    ) -> float:
        """
        Validates all risk gates and returns the USD size we should use.

        Raises RiskViolation with a human-readable message if a gate fails.
        Returns 0 if the trade should be silently skipped (below min size).
        """
        # Always update peak
        self.update_peak(snapshot.equity)

        # -- Gate 1: drawdown pause ------------------------------------------
        drawdown = snapshot.drawdown
        if drawdown >= self.max_drawdown:
            self._paused = True
            raise RiskViolation(
                f"Portfolio drawdown {drawdown:.1%} ≥ limit {self.max_drawdown:.1%}. "
                "All new trades paused."
            )

        # Resume from pause if drawdown recovered
        if self._paused and drawdown < self.max_drawdown * 0.8:
            self.resume()

        if self._paused and not is_close:
            raise RiskViolation("Bot is paused due to drawdown. Only closes are allowed.")

        # -- Gate 2: max open positions (skip for closes) --------------------
        if not is_close and snapshot.open_positions >= self.max_open_positions:
            raise RiskViolation(
                f"Open positions {snapshot.open_positions} ≥ limit {self.max_open_positions}."
            )

        # -- Sizing: determine raw USD amount ---------------------------------
        if self.copy_scale_factor > 0 and source_account_value > 0:
            # Proportional: mirror the same fraction of the source wallet
            source_fraction = source_trade_usd / source_account_value
            raw_usd = source_fraction * snapshot.equity * self.copy_scale_factor
        else:
            # Fixed: use max_position_pct of our equity
            raw_usd = snapshot.equity * self.max_position_pct

        # -- Gate 3: hard cap per trade --------------------------------------
        sized_usd = min(raw_usd, self.max_trade_usd)

        # -- Gate 4: max position pct of portfolio ---------------------------
        pct_cap = snapshot.equity * self.max_position_pct
        sized_usd = min(sized_usd, pct_cap)

        # -- Gate 5: minimum trade size --------------------------------------
        if sized_usd < self.min_trade_usd:
            log.debug(
                "Trade size $%.2f < min_trade_usd $%.2f — skipping %s",
                sized_usd, self.min_trade_usd, coin,
            )
            return 0.0

        log.debug(
            "RiskManager approved: coin=%s, sized_usd=%.2f (raw=%.2f, "
            "max_trade=%.2f, pct_cap=%.2f, drawdown=%.1f%%)",
            coin, sized_usd, raw_usd, self.max_trade_usd, pct_cap, drawdown * 100,
        )
        return sized_usd

    # ── Helpers ───────────────────────────────────────────────────────────────

    def compute_quantity(self, usd_size: float, current_price: float) -> float:
        """Convert a USD notional to asset quantity."""
        if current_price <= 0:
            raise RiskViolation(f"Invalid price {current_price}")
        return usd_size / current_price

    def slippage(self) -> float:
        """Return the configured slippage tolerance."""
        return self.max_slippage
