"""
config.py — Load and validate all bot settings from environment / .env file.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from dotenv import load_dotenv

load_dotenv()


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _env_float(key: str, default: float) -> float:
    val = _env(key)
    return float(val) if val else default


def _env_int(key: str, default: int) -> int:
    val = _env(key)
    return int(val) if val else default


def _env_list(key: str) -> list[str]:
    raw = _env(key)
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Config:
    # ── Wallet ────────────────────────────────────────────────────────────────
    private_key: str
    vault_address: Optional[str]
    network: str  # "mainnet" | "testnet"

    # ── Leaderboard ───────────────────────────────────────────────────────────
    leaderboard_top_n: int
    leaderboard_min_pnl: float
    leaderboard_min_account_value: float
    manual_wallets: list[str]
    leaderboard_refresh_interval: int  # seconds; 0 = once only

    # ── Risk ──────────────────────────────────────────────────────────────────
    max_position_pct: float    # 0.05 → 5 % of portfolio per position
    max_trade_usd: float       # hard cap per trade
    min_trade_usd: float       # minimum size to bother copying
    copy_scale_factor: float   # 0 → use max_position_pct; >0 → proportional
    max_slippage: float        # e.g. 0.02 = 2 %
    max_open_positions: int
    max_drawdown: float        # e.g. 0.15 = 15 % portfolio loss before pause

    # ── Filtering ─────────────────────────────────────────────────────────────
    coin_whitelist: list[str]
    coin_blacklist: list[str]

    # ── Misc ──────────────────────────────────────────────────────────────────
    log_level: str = "INFO"

    # Derived at runtime
    base_url: str = field(init=False)

    def __post_init__(self) -> None:
        if not self.private_key:
            raise ValueError("PRIVATE_KEY must be set in .env")

        if self.network not in ("mainnet", "testnet"):
            raise ValueError(f"NETWORK must be 'mainnet' or 'testnet', got '{self.network}'")

        if not (0.0 < self.max_position_pct <= 1.0):
            raise ValueError("MAX_POSITION_PCT must be between 0 and 1")

        if not (0.0 <= self.max_slippage <= 0.5):
            raise ValueError("MAX_SLIPPAGE must be between 0 and 0.5")

        if not (0.0 < self.max_drawdown <= 1.0):
            raise ValueError("MAX_DRAWDOWN must be between 0 and 1")

        from hyperliquid.utils import constants
        self.base_url = (
            constants.MAINNET_API_URL
            if self.network == "mainnet"
            else constants.TESTNET_API_URL
        )

    # Convenience -----------------------------------------------------------------

    def coin_allowed(self, coin: str) -> bool:
        """Return True when a coin passes whitelist / blacklist filters."""
        coin_upper = coin.upper()
        if self.coin_whitelist and coin_upper not in self.coin_whitelist:
            return False
        if coin_upper in self.coin_blacklist:
            return False
        return True


def load_config() -> Config:
    cfg = Config(
        private_key=_env("PRIVATE_KEY"),
        vault_address=_env("VAULT_ADDRESS") or None,
        network=_env("NETWORK", "testnet"),

        leaderboard_top_n=_env_int("LEADERBOARD_TOP_N", 5),
        leaderboard_min_pnl=_env_float("LEADERBOARD_MIN_PNL", 10_000),
        leaderboard_min_account_value=_env_float("LEADERBOARD_MIN_ACCOUNT_VALUE", 5_000),
        manual_wallets=_env_list("MANUAL_WALLETS"),
        leaderboard_refresh_interval=_env_int("LEADERBOARD_REFRESH_INTERVAL", 3600),

        max_position_pct=_env_float("MAX_POSITION_PCT", 0.05),
        max_trade_usd=_env_float("MAX_TRADE_USD", 500),
        min_trade_usd=_env_float("MIN_TRADE_USD", 10),
        copy_scale_factor=_env_float("COPY_SCALE_FACTOR", 0.1),
        max_slippage=_env_float("MAX_SLIPPAGE", 0.02),
        max_open_positions=_env_int("MAX_OPEN_POSITIONS", 10),
        max_drawdown=_env_float("MAX_DRAWDOWN", 0.15),

        coin_whitelist=[c.upper() for c in _env_list("COIN_WHITELIST")],
        coin_blacklist=[c.upper() for c in _env_list("COIN_BLACKLIST")],

        log_level=_env("LOG_LEVEL", "INFO"),
    )
    return cfg


def setup_logging(level: str) -> None:
    numeric = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric,
        format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
