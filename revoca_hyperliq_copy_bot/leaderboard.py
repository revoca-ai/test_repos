"""
leaderboard.py — Fetch and filter top traders from the Hyperliquid leaderboard.

The public endpoint is:
  POST https://api.hyperliquid.xyz/info
  {"type": "leaderboard"}

Response shape (simplified):
  {
    "leaderboardRows": [
      {
        "ethAddress": "0x...",
        "accountValue": "123456.78",
        "pnl": "45000.00",          # all-time PnL
        "returnPct": "36.58",
        "vlm": "9000000.00",
        "windowPnls": [             # [day, week, month, allTime]
          {"pnl": "200", "vlm": "..."},
          {"pnl": "5000", "vlm": "..."},
          ...
        ]
      },
      ...
    ]
  }
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

import requests

log = logging.getLogger(__name__)

_LEADERBOARD_WINDOW_WEEK = 1  # index into windowPnls for 7-day PnL


@dataclass
class TraderProfile:
    address: str
    account_value: float
    pnl_alltime: float
    pnl_7d: float
    volume: float
    return_pct: float

    def __str__(self) -> str:
        return (
            f"{self.address[:10]}… | "
            f"acct=${self.account_value:,.0f} | "
            f"7d PnL=${self.pnl_7d:,.0f} | "
            f"all PnL=${self.pnl_alltime:,.0f} | "
            f"ret={self.return_pct:.1f}%"
        )


class LeaderboardFetcher:
    def __init__(self, base_url: str) -> None:
        # Hyperliquid uses a single /info endpoint for all queries
        self._url = base_url.rstrip("/") + "/info"
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})

    # ── Public ────────────────────────────────────────────────────────────────

    def fetch(
        self,
        top_n: int,
        min_pnl_7d: float = 0,
        min_account_value: float = 0,
    ) -> list[TraderProfile]:
        """
        Return the top *top_n* traders that pass the minimum filters.
        Raises on network / API errors so the caller can decide what to do.
        """
        rows = self._get_leaderboard_rows()
        profiles = [self._parse_row(r) for r in rows if r.get("ethAddress")]

        # Filter
        filtered = [
            p for p in profiles
            if p.pnl_7d >= min_pnl_7d and p.account_value >= min_account_value
        ]

        # Sort descending by 7-day PnL then all-time PnL
        filtered.sort(key=lambda p: (p.pnl_7d, p.pnl_alltime), reverse=True)

        selected = filtered[:top_n]
        log.info(
            "Leaderboard: %d traders found, %d pass filters, selected top %d",
            len(profiles), len(filtered), len(selected),
        )
        for p in selected:
            log.info("  ↳ %s", p)

        return selected

    # ── Internal ──────────────────────────────────────────────────────────────

    def _get_leaderboard_rows(self) -> list[dict]:
        payload = {"type": "leaderboard"}
        try:
            resp = self._session.post(self._url, json=payload, timeout=15)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"Failed to fetch leaderboard: {exc}") from exc

        if isinstance(data, dict):
            rows = data.get("leaderboardRows", [])
        elif isinstance(data, list):
            rows = data
        else:
            raise RuntimeError(f"Unexpected leaderboard response type: {type(data)}")

        if not rows:
            log.warning("Leaderboard returned 0 rows — check API availability")

        return rows

    @staticmethod
    def _parse_row(row: dict) -> TraderProfile:
        def _float(val: Optional[str | float], default: float = 0.0) -> float:
            try:
                return float(val or 0)
            except (ValueError, TypeError):
                return default

        window_pnls = row.get("windowPnls", [])
        pnl_7d = 0.0
        if len(window_pnls) > _LEADERBOARD_WINDOW_WEEK:
            pnl_7d = _float(window_pnls[_LEADERBOARD_WINDOW_WEEK].get("pnl"))

        return TraderProfile(
            address=row["ethAddress"].lower(),
            account_value=_float(row.get("accountValue")),
            pnl_alltime=_float(row.get("pnl")),
            pnl_7d=pnl_7d,
            volume=_float(row.get("vlm")),
            return_pct=_float(row.get("returnPct")),
        )
