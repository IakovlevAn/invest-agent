"""End-to-end read-only portfolio refresh."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from invest_agent.brokers.bcs import BcsAccessToken, BcsReadClient
from invest_agent.domain import PortfolioSnapshot
from invest_agent.local_state import state_lock
from invest_agent.portfolio import BcsPortfolioNormalizer
from invest_agent.secrets import RefreshTokenStore


@dataclass(frozen=True, slots=True, repr=False)
class PortfolioReadSession:
    snapshot: PortfolioSnapshot
    access_token: BcsAccessToken
    cash_by_settlement_term_rub: tuple[tuple[str, Decimal], ...]
    bond_income_summary: dict[str, Any]

    def __repr__(self) -> str:
        return (
            "PortfolioReadSession(snapshot="
            f"{self.snapshot.account_ref!r}, access_token=<redacted>, "
            "cash_by_settlement_term_rub=<redacted>, "
            "bond_income_summary=<redacted>)"
        )


class PortfolioReader:
    def __init__(
        self,
        *,
        client: BcsReadClient,
        token_store: RefreshTokenStore,
        normalizer: BcsPortfolioNormalizer,
        is_iis: bool = True,
    ) -> None:
        self._client = client
        self._token_store = token_store
        self._normalizer = normalizer
        self._is_iis = is_iis

    def refresh(self) -> PortfolioSnapshot:
        return self.refresh_session().snapshot

    def refresh_session(self) -> PortfolioReadSession:
        """Refresh once and retain the short-lived read token for broker market checks."""
        path = getattr(self._token_store, "path", None)
        lock = state_lock(path.with_suffix(".refresh.lock")) if path is not None else nullcontext()
        with lock:
            return self._refresh_locked()

    def _refresh_locked(self) -> PortfolioReadSession:
        refresh_token = self._token_store.get()
        token_pair = self._client.exchange_read_only_refresh_token(refresh_token)
        # BCS returns a new refresh token. Persist it before the next API call so
        # a crash cannot silently leave the user with a stale credential.
        self._token_store.set(token_pair.refresh_token)
        raw_portfolio = self._client.fetch_raw_portfolio(token_pair.access_token)
        snapshot = self._normalizer.normalize(raw_portfolio, is_iis=self._is_iis)
        cash_by_term = self._normalizer.cash_by_settlement_term(raw_portfolio)
        bond_income = self._normalizer.bond_income_summary(raw_portfolio)
        return PortfolioReadSession(
            snapshot=snapshot,
            access_token=token_pair.access_token,
            cash_by_settlement_term_rub=tuple(cash_by_term.items()),
            bond_income_summary=bond_income,
        )
