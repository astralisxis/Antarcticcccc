"""Read-only Market API adapter used by infrastructure monitoring.

Reference: https://lzt-market.readme.io/reference/profileget
No purchasing or other mutating endpoint belongs in this adapter.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

import httpx


class MarketBalanceError(RuntimeError):
    """A safe diagnostic which never contains a token or response body."""


class MarketBalanceClient:
    def __init__(self, token: str, client: httpx.AsyncClient) -> None:
        self._token = token
        self._client = client

    async def get_balance_rub(self) -> Decimal:
        try:
            response = await self._client.get(
                "https://api.lzt.market/me",
                headers={"Authorization": f"Bearer {self._token}"},
                follow_redirects=False,
                timeout=15,
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise MarketBalanceError("LZT profile request failed") from None

        try:
            payload = json.loads(response.content, parse_float=Decimal)
            user = payload["user"]
            currency = user["currency"]
            raw_balance = user["balance"]
            if not isinstance(currency, str) or currency.casefold() != "rub":
                raise MarketBalanceError("LZT profile currency must be RUB for balance monitoring")
            if isinstance(raw_balance, bool) or not isinstance(raw_balance, (str, int, Decimal)):
                raise ValueError("Invalid balance type")
            balance = Decimal(raw_balance)
            if not balance.is_finite() or balance < 0:
                raise ValueError("Invalid balance value")
            return balance
        except MarketBalanceError:
            raise
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise MarketBalanceError("LZT profile returned an unsupported balance response") from None
