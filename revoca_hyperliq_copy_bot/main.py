"""
main.py — Entry point for the Hyperliquid copy-trading bot.

Usage
─────
  cp .env.example .env          # fill in your keys and settings
  pip install -r requirements.txt
  python main.py

The bot will:
  1. Load config from .env
  2. Fetch top traders from the Hyperliquid leaderboard (+ any manual wallets)
  3. Subscribe to each trader's fills via WebSocket
  4. Mirror each qualifying fill on your own account with full risk controls
  5. Periodically refresh the leaderboard and your account snapshot
"""

from __future__ import annotations

import logging
import signal
import sys
import time
import threading

from eth_account import Account

from hyperliquid.exchange import Exchange
from hyperliquid.info import Info

from config import Config, load_config, setup_logging
from copy_trader import CopyTrader
from leaderboard import LeaderboardFetcher
from risk_manager import RiskManager

log = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _build_clients(cfg: Config) -> tuple[Info, Exchange]:
    """Instantiate the SDK Info and Exchange clients."""
    # Info with WebSocket enabled (skip_ws=False)
    info = Info(cfg.base_url, skip_ws=False)

    # Build wallet from private key
    private_key = cfg.private_key
    if not private_key.startswith("0x"):
        private_key = "0x" + private_key

    wallet = Account.from_key(private_key)
    log.info("Loaded wallet: %s", wallet.address)

    exchange = Exchange(
        wallet,
        cfg.base_url,
        vault_address=cfg.vault_address,
    )
    return info, exchange


def _build_risk_manager(cfg: Config) -> RiskManager:
    return RiskManager(
        max_position_pct=cfg.max_position_pct,
        max_trade_usd=cfg.max_trade_usd,
        min_trade_usd=cfg.min_trade_usd,
        copy_scale_factor=cfg.copy_scale_factor,
        max_slippage=cfg.max_slippage,
        max_open_positions=cfg.max_open_positions,
        max_drawdown=cfg.max_drawdown,
    )


def _resolve_targets(cfg: Config, fetcher: LeaderboardFetcher) -> list[str]:
    """
    Combine manual wallets with leaderboard selections.
    Always deduplicate and normalise to lowercase.
    """
    addresses: list[str] = [w.lower() for w in cfg.manual_wallets]

    if cfg.leaderboard_top_n > 0:
        try:
            profiles = fetcher.fetch(
                top_n=cfg.leaderboard_top_n,
                min_pnl_7d=cfg.leaderboard_min_pnl,
                min_account_value=cfg.leaderboard_min_account_value,
            )
            leaderboard_addrs = [p.address for p in profiles]
            addresses.extend(leaderboard_addrs)
        except RuntimeError as exc:
            log.error("Leaderboard fetch failed: %s", exc)
            if not addresses:
                log.critical("No target wallets — add MANUAL_WALLETS or fix leaderboard access")
                sys.exit(1)

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique = []
    for addr in addresses:
        if addr not in seen:
            seen.add(addr)
            unique.append(addr)

    return unique


# ── Background threads ────────────────────────────────────────────────────────


def _snapshot_refresh_loop(trader: CopyTrader, interval: float, stop: threading.Event) -> None:
    """Periodically refresh our own account snapshot for drawdown tracking."""
    while not stop.is_set():
        try:
            snap = trader.refresh_snapshot()
            log.info(
                "Snapshot: equity=$%.2f | positions=%d | drawdown=%.2f%%",
                snap.equity, snap.open_positions, snap.drawdown * 100,
            )
        except Exception as exc:
            log.error("Snapshot refresh failed: %s", exc)
        stop.wait(interval)


def _leaderboard_refresh_loop(
    cfg: Config,
    fetcher: LeaderboardFetcher,
    trader: CopyTrader,
    stop: threading.Event,
) -> None:
    """Periodically re-fetch the leaderboard and update tracked wallets."""
    interval = cfg.leaderboard_refresh_interval
    if interval <= 0:
        return  # one-time setup only

    while not stop.is_set():
        stop.wait(interval)
        if stop.is_set():
            break
        log.info("Refreshing leaderboard…")
        targets = _resolve_targets(cfg, fetcher)
        trader.set_target_wallets(targets)


# ── Main ──────────────────────────────────────────────────────────────────────


def main() -> None:
    # ── Config ────────────────────────────────────────────────────────────────
    cfg = load_config()
    setup_logging(cfg.log_level)

    log.info("=" * 60)
    log.info("Hyperliquid Copy Trading Bot starting")
    log.info("Network : %s (%s)", cfg.network.upper(), cfg.base_url)
    log.info("Max slippage  : %.1f%%", cfg.max_slippage * 100)
    log.info("Max position  : %.1f%% of portfolio / $%.0f hard cap", cfg.max_position_pct * 100, cfg.max_trade_usd)
    log.info("Max drawdown  : %.1f%%", cfg.max_drawdown * 100)
    log.info("Max positions : %d", cfg.max_open_positions)
    log.info("Scale factor  : %.3f", cfg.copy_scale_factor)
    log.info("=" * 60)

    # ── SDK clients ───────────────────────────────────────────────────────────
    info, exchange = _build_clients(cfg)

    # ── Risk manager ──────────────────────────────────────────────────────────
    risk = _build_risk_manager(cfg)

    # ── Copy trader ───────────────────────────────────────────────────────────
    trader = CopyTrader(cfg=cfg, info=info, exchange=exchange, risk=risk)

    # Initial snapshot so risk manager has a baseline
    try:
        snap = trader.refresh_snapshot()
        log.info("Initial equity: $%.2f | open positions: %d", snap.equity, snap.open_positions)
    except Exception as exc:
        log.critical("Cannot fetch initial account state: %s", exc)
        sys.exit(1)

    # ── Leaderboard ───────────────────────────────────────────────────────────
    fetcher = LeaderboardFetcher(cfg.base_url)
    targets = _resolve_targets(cfg, fetcher)

    if not targets:
        log.critical("No target wallets to copy. Set MANUAL_WALLETS or allow leaderboard access.")
        sys.exit(1)

    trader.set_target_wallets(targets)

    # ── Background threads ────────────────────────────────────────────────────
    stop_event = threading.Event()

    snapshot_thread = threading.Thread(
        target=_snapshot_refresh_loop,
        args=(trader, 30.0, stop_event),   # refresh every 30 s
        daemon=True,
        name="snapshot-refresher",
    )

    leaderboard_thread = threading.Thread(
        target=_leaderboard_refresh_loop,
        args=(cfg, fetcher, trader, stop_event),
        daemon=True,
        name="leaderboard-refresher",
    )

    snapshot_thread.start()
    leaderboard_thread.start()

    # ── Graceful shutdown ─────────────────────────────────────────────────────
    def _handle_signal(sig, frame):  # noqa: ANN001
        log.info("Signal %s received — shutting down", sig)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    log.info("Bot is running. Press Ctrl+C to stop.")

    # Keep main thread alive; background threads and WebSocket callbacks drive work
    try:
        while not stop_event.is_set():
            time.sleep(1)
    finally:
        trader.shutdown()
        log.info("Bot stopped cleanly.")


if __name__ == "__main__":
    main()
