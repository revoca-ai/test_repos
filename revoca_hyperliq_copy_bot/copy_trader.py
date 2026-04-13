"""
copy_trader.py — Core copy-trading engine.

Architecture
────────────
  CopyTrader
    ├── watches N target wallets via WebSocket userFills subscriptions
    ├── on each fill: runs risk checks → places mirror trade on our account
    └── periodically refreshes account snapshot for drawdown tracking

Fill message shape (WebSocket channel "userFills"):
  {
    "channel": "userFills",
    "data": {
      "isSnapshot": false,      # true on first connect (historic fills — ignored)
      "fills": [
        {
          "coin":          "BTC",
          "px":            "50000.0",   # fill price
          "sz":            "0.1",       # filled quantity
          "side":          "B",         # B = buy, A = sell/ask
          "time":          1700000000000,
          "dir":           "Open Long", # Open Long|Close Long|Open Short|Close Short
          "closedPnl":     "0.0",
          "hash":          "0x...",
          "oid":           12345,
          "crossed":       true,        # taker fill
          "fee":           "0.5",
          "liquidation":   null,
        }
      ]
    }
  }
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from hyperliquid.exchange import Exchange
from hyperliquid.info import Info

from config import Config
from risk_manager import PortfolioSnapshot, RiskManager, RiskViolation

log = logging.getLogger(__name__)

# Directions reported by Hyperliquid fills
_DIR_OPEN_LONG = "Open Long"
_DIR_CLOSE_LONG = "Close Long"
_DIR_OPEN_SHORT = "Open Short"
_DIR_CLOSE_SHORT = "Close Short"

# Deduplicate: ignore a fill hash we've already acted on
_SEEN_HASHES: set[str] = set()
_SEEN_LOCK = threading.Lock()


def _already_seen(fill_hash: str) -> bool:
    with _SEEN_LOCK:
        if fill_hash in _SEEN_HASHES:
            return True
        _SEEN_HASHES.add(fill_hash)
        # Bound the set to avoid unbounded growth
        if len(_SEEN_HASHES) > 50_000:
            _SEEN_HASHES.clear()
        return False


@dataclass
class WalletState:
    """Cached state for a tracked source wallet."""
    address: str
    account_value: float = 0.0
    last_refreshed: float = field(default_factory=time.time)

    def needs_refresh(self, ttl: float = 60.0) -> bool:
        return (time.time() - self.last_refreshed) > ttl


class CopyTrader:
    def __init__(
        self,
        config: Config,
        info: Info,
        exchange: Exchange,
        risk: RiskManager,
    ) -> None:
        self._cfg = config
        self._info = info
        self._exchange = exchange
        self._risk = risk

        # address → WalletState
        self._tracked: dict[str, WalletState] = {}

        # subscription id list for clean shutdown
        self._sub_ids: list[tuple[dict, int]] = []

        self._snapshot_lock = threading.Lock()
        self._my_snapshot: Optional[PortfolioSnapshot] = None

    # ── Public ────────────────────────────────────────────────────────────────

    def set_target_wallets(self, addresses: list[str]) -> None:
        """
        Update the set of wallets to copy.  Unsubscribes from wallets that
        are no longer in the list and subscribes to new ones.
        """
        new_set = {a.lower() for a in addresses}
        old_set = set(self._tracked.keys())

        for addr in old_set - new_set:
            self._unsubscribe(addr)
            del self._tracked[addr]

        for addr in new_set - old_set:
            self._tracked[addr] = WalletState(address=addr)
            self._subscribe(addr)

        log.info("Now tracking %d wallets: %s", len(self._tracked), list(self._tracked))

    def refresh_snapshot(self) -> PortfolioSnapshot:
        """Fetch our own account state and update risk manager peak."""
        my_addr = self._exchange.wallet.address
        state = self._info.user_state(my_addr)
        equity = float(state.get("marginSummary", {}).get("accountValue", 0))
        used_margin = float(state.get("marginSummary", {}).get("totalNtlPos", 0))
        positions = state.get("assetPositions", [])
        open_positions = sum(
            1 for p in positions
            if float(p.get("position", {}).get("szi", 0)) != 0
        )
        snapshot = PortfolioSnapshot(
            equity=equity,
            used_margin=used_margin,
            open_positions=open_positions,
            peak_equity=self._risk._peak_equity,
        )
        self._risk.update_peak(equity)
        with self._snapshot_lock:
            self._my_snapshot = snapshot
        return snapshot

    def shutdown(self) -> None:
        log.info("Shutting down copy trader — unsubscribing all feeds")
        for sub, sub_id in self._sub_ids:
            try:
                self._info.unsubscribe(sub, sub_id)
            except Exception:
                pass
        self._sub_ids.clear()

    # ── Subscriptions ─────────────────────────────────────────────────────────

    def _subscribe(self, address: str) -> None:
        subscription = {"type": "userFills", "user": address}
        try:
            sub_id = self._info.subscribe(subscription, self._make_fill_handler(address))
            self._sub_ids.append((subscription, sub_id))
            log.info("Subscribed to fills for %s (sub_id=%s)", address, sub_id)
        except Exception as exc:
            log.error("Failed to subscribe to %s: %s", address, exc)

    def _unsubscribe(self, address: str) -> None:
        subscription = {"type": "userFills", "user": address}
        remaining = []
        for sub, sub_id in self._sub_ids:
            if sub.get("user") == address:
                try:
                    self._info.unsubscribe(sub, sub_id)
                    log.info("Unsubscribed from %s", address)
                except Exception:
                    pass
            else:
                remaining.append((sub, sub_id))
        self._sub_ids = remaining

    # ── Fill handler ──────────────────────────────────────────────────────────

    def _make_fill_handler(self, source_address: str):
        """Return a closure bound to source_address."""

        def handler(msg: dict) -> None:
            try:
                self._on_fills(source_address, msg)
            except Exception as exc:
                log.exception("Unhandled error in fill handler for %s: %s", source_address, exc)

        return handler

    def _on_fills(self, source_address: str, msg: dict) -> None:
        data = msg.get("data", {})

        # Skip the initial snapshot of historic fills
        if data.get("isSnapshot", False):
            log.debug("Ignoring snapshot fills for %s", source_address)
            return

        fills = data.get("fills", [])
        for fill in fills:
            self._process_fill(source_address, fill)

    def _process_fill(self, source_address: str, fill: dict) -> None:
        fill_hash = fill.get("hash", "")
        if fill_hash and _already_seen(fill_hash):
            return

        coin: str = fill.get("coin", "")
        direction: str = fill.get("dir", "")
        px_str: str = fill.get("px", "0")
        sz_str: str = fill.get("sz", "0")

        # Skip liquidations
        if fill.get("liquidation"):
            log.debug("Skipping liquidation fill for %s %s", source_address, coin)
            return

        try:
            fill_price = float(px_str)
            fill_qty = float(sz_str)
        except ValueError:
            log.warning("Cannot parse fill px=%s sz=%s — skipping", px_str, sz_str)
            return

        source_usd = fill_price * fill_qty

        log.info(
            "[%s] Fill detected: %s %s | dir=%s | px=%s sz=%s (≈$%.2f)",
            source_address[:10], coin, direction, direction, fill_price, fill_qty, source_usd,
        )

        # ── Determine trade intent ────────────────────────────────────────────
        if direction in (_DIR_OPEN_LONG, _DIR_CLOSE_SHORT):
            is_buy = True
        elif direction in (_DIR_CLOSE_LONG, _DIR_OPEN_SHORT):
            is_buy = False
        else:
            log.warning("Unknown direction '%s' — skipping", direction)
            return

        is_close = direction in (_DIR_CLOSE_LONG, _DIR_CLOSE_SHORT)

        # ── Coin filter ───────────────────────────────────────────────────────
        if not self._cfg.coin_allowed(coin):
            log.info("Coin %s filtered out — skipping", coin)
            return

        # ── Get current snapshot ──────────────────────────────────────────────
        with self._snapshot_lock:
            snapshot = self._my_snapshot

        if snapshot is None:
            # Lazily fetch if not yet available
            try:
                snapshot = self.refresh_snapshot()
            except Exception as exc:
                log.error("Cannot get account snapshot: %s — skipping fill", exc)
                return

        # ── Get source wallet account value (for proportional sizing) ─────────
        wallet_state = self._tracked.get(source_address)
        if wallet_state is None:
            return  # untracked (race condition)

        if wallet_state.needs_refresh():
            try:
                src_state = self._info.user_state(source_address)
                wallet_state.account_value = float(
                    src_state.get("marginSummary", {}).get("accountValue", 0)
                )
                wallet_state.last_refreshed = time.time()
            except Exception as exc:
                log.warning("Could not refresh source wallet state: %s", exc)

        # ── Risk sizing ───────────────────────────────────────────────────────
        try:
            sized_usd = self._risk.check_and_size(
                coin=coin,
                source_trade_usd=source_usd,
                source_account_value=wallet_state.account_value,
                snapshot=snapshot,
                is_close=is_close,
            )
        except RiskViolation as exc:
            log.warning("Risk gate blocked trade on %s: %s", coin, exc)
            return

        if sized_usd == 0:
            return  # below min size

        # ── Convert USD to asset quantity ─────────────────────────────────────
        try:
            qty = self._risk.compute_quantity(sized_usd, fill_price)
        except RiskViolation as exc:
            log.warning("Quantity computation failed: %s", exc)
            return

        # ── Execute copy trade ────────────────────────────────────────────────
        slippage = self._risk.slippage()
        self._execute(
            coin=coin,
            is_buy=is_buy,
            is_close=is_close,
            qty=qty,
            ref_price=fill_price,
            slippage=slippage,
            source_address=source_address,
        )

    # ── Order execution ───────────────────────────────────────────────────────

    def _execute(
        self,
        coin: str,
        is_buy: bool,
        is_close: bool,
        qty: float,
        ref_price: float,
        slippage: float,
        source_address: str,
    ) -> None:
        side_str = "BUY" if is_buy else "SELL"
        action_str = "CLOSE" if is_close else "OPEN"
        log.info(
            "Executing copy trade: %s %s %s qty=%.6f ref_px=%.4f slippage=%.1f%%",
            action_str, side_str, coin, qty, ref_price, slippage * 100,
        )

        try:
            if is_close:
                result = self._exchange.market_close(
                    name=coin,
                    sz=qty,
                    slippage=slippage,
                )
            else:
                result = self._exchange.market_open(
                    name=coin,
                    is_buy=is_buy,
                    sz=qty,
                    slippage=slippage,
                )
        except Exception as exc:
            log.error("Order placement failed for %s: %s", coin, exc)
            return

        self._log_result(result, coin, side_str, action_str, source_address)

        # Refresh snapshot after trade so drawdown tracking stays current
        try:
            self.refresh_snapshot()
        except Exception:
            pass

    @staticmethod
    def _log_result(result: dict, coin: str, side: str, action: str, source: str) -> None:
        if not isinstance(result, dict):
            log.warning("Unexpected result type %s: %s", type(result), result)
            return

        status = result.get("status", "unknown")
        if status == "ok":
            response = result.get("response", {})
            order_data = response.get("data", {})
            statuses = order_data.get("statuses", [])
            filled = next(
                (s.get("filled", {}) for s in statuses if "filled" in s),
                None,
            )
            if filled:
                log.info(
                    "✓ Copied %s %s %s | filled px=%s qty=%s (mirroring %s)",
                    action, side, coin,
                    filled.get("avgPx", "?"), filled.get("totalSz", "?"),
                    source[:10],
                )
            else:
                log.info("✓ Order submitted for %s %s (status=ok)", action, coin)
        else:
            error = result.get("response", result)
            log.error("✗ Order failed for %s %s: %s", action, coin, error)
