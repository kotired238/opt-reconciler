"""Pydantic v2 models for a single-expiry options chain snapshot.

Two layers of checking:

* **Structural validation** (raises ``pydantic.ValidationError``): data that
  cannot describe a real chain at all, such as negative prices, a naive timestamp,
  an expiry before the snapshot, or duplicate contracts.
* **Integrity checks** (:meth:`OptionChain.issues`): data that is well formed
  but wrong as a market, such as crossed quotes, stale ticks, or put-call
  parity breaks. These are reported rather than raised so a reconciler can load
  a bad feed and say exactly what is wrong with it.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)

Price = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=4)]
PositivePrice = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=4)]

DAYS_PER_YEAR = 365.0


class OptionType(StrEnum):
    CALL = "call"
    PUT = "put"


class IssueKind(StrEnum):
    CROSSED = "crossed"
    STALE = "stale"
    PARITY = "parity"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class OptionQuote(_Frozen):
    """One contract's top-of-book quote."""

    strike: PositivePrice
    option_type: OptionType
    bid: Price
    ask: Price
    quote_time: AwareDatetime
    volume: int = Field(default=0, ge=0)
    open_interest: int = Field(default=0, ge=0)

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid

    @property
    def is_crossed(self) -> bool:
        """Bid strictly above ask. A locked market (bid == ask) is not crossed."""
        return self.bid > self.ask


class ChainIssue(_Frozen):
    """An integrity problem found in a structurally valid chain."""

    kind: IssueKind
    strike: Decimal
    option_type: OptionType | None = None  # None for pair-level issues (parity)
    detail: str


class OptionChain(_Frozen):
    """All quotes for one underlying and one expiry at a snapshot time."""

    underlying: str = Field(min_length=1, max_length=12, pattern=r"^[A-Z][A-Z0-9.]*$")
    as_of: AwareDatetime
    expiry: date
    spot: PositivePrice
    rate: float = Field(ge=-0.05, le=0.5, description="Continuously compounded, annual")
    dividend_yield: float = Field(default=0.0, ge=0, le=0.5)
    quotes: list[OptionQuote] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_structure(self) -> Self:
        if self.expiry <= self.as_of.date():
            raise ValueError(f"expiry {self.expiry} is not after as_of {self.as_of.date()}")
        seen: set[tuple[Decimal, OptionType]] = set()
        for q in self.quotes:
            key = (q.strike, q.option_type)
            if key in seen:
                raise ValueError(f"duplicate quote for {q.option_type} {q.strike}")
            seen.add(key)
            if q.quote_time > self.as_of:
                raise ValueError(
                    f"{q.option_type} {q.strike} quote_time {q.quote_time} is after as_of"
                )
        return self

    # ---- derived -----------------------------------------------------------

    @property
    def time_to_expiry(self) -> float:
        """Years from the snapshot date to expiry (ACT/365)."""
        return (self.expiry - self.as_of.date()).days / DAYS_PER_YEAR

    @property
    def strikes(self) -> list[Decimal]:
        return sorted({q.strike for q in self.quotes})

    def quote(self, strike: Decimal | float | str, option_type: OptionType) -> OptionQuote | None:
        k = Decimal(str(strike))
        for q in self.quotes:
            if q.strike == k and q.option_type == option_type:
                return q
        return None

    def parity_forward_gap(self, strike: Decimal) -> float | None:
        """(C_mid - P_mid) - (S·e^{-qT} - K·e^{-rT}), or None if a leg is missing.

        European put-call parity; for American-style options this is only a bound.
        """
        call = self.quote(strike, OptionType.CALL)
        put = self.quote(strike, OptionType.PUT)
        if call is None or put is None:
            return None
        t = self.time_to_expiry
        rhs = float(self.spot) * math.exp(-self.dividend_yield * t) - float(strike) * math.exp(
            -self.rate * t
        )
        return float(call.mid - put.mid) - rhs

    # ---- integrity ---------------------------------------------------------

    def issues(
        self,
        *,
        max_staleness: timedelta = timedelta(seconds=60),
        parity_tolerance: float = 0.05,
    ) -> list[ChainIssue]:
        """Return every crossed quote, stale tick and parity break, sorted by strike.

        A parity gap is a break when it exceeds ``parity_tolerance`` plus half the
        combined bid/ask spread of the two legs (each mid is uncertain by half its
        spread). Pairs with a crossed leg are not parity-checked, because their mid
        is meaningless and the crossed quote is already reported.
        """
        found: list[ChainIssue] = []
        for q in self.quotes:
            if q.is_crossed:
                found.append(
                    ChainIssue(
                        kind=IssueKind.CROSSED,
                        strike=q.strike,
                        option_type=q.option_type,
                        detail=f"bid {q.bid} > ask {q.ask}",
                    )
                )
            age = self.as_of - q.quote_time
            if age > max_staleness:
                found.append(
                    ChainIssue(
                        kind=IssueKind.STALE,
                        strike=q.strike,
                        option_type=q.option_type,
                        detail=f"quote is {age.total_seconds():.0f}s old (limit {max_staleness.total_seconds():.0f}s)",
                    )
                )
        for k in self.strikes:
            call = self.quote(k, OptionType.CALL)
            put = self.quote(k, OptionType.PUT)
            if call is None or put is None or call.is_crossed or put.is_crossed:
                continue
            gap = self.parity_forward_gap(k)
            assert gap is not None
            allowed = parity_tolerance + float(call.spread + put.spread) / 2
            if abs(gap) > allowed:
                found.append(
                    ChainIssue(
                        kind=IssueKind.PARITY,
                        strike=k,
                        detail=f"C-P gap {gap:+.4f} exceeds allowed {allowed:.4f}",
                    )
                )
        found.sort(key=lambda i: (i.strike, i.kind, i.option_type or ""))
        return found
