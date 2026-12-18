import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from opt_reconciler.models import IssueKind, OptionChain, OptionQuote, OptionType

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
CLEAN = ["chain_xyz_clean.json", "chain_qrs_clean.json"]


def raw(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def load(name: str) -> OptionChain:
    return OptionChain.model_validate_json((FIXTURES / name).read_text())


# ---- clean fixtures ----------------------------------------------------------


@pytest.mark.parametrize("name", CLEAN)
def test_clean_fixture_loads_with_no_issues(name):
    chain = load(name)
    assert len(chain.quotes) == 10
    assert len(chain.strikes) == 5
    assert chain.issues() == []


@pytest.mark.parametrize("name", CLEAN)
def test_clean_fixture_parity_gap_within_half_spread(name):
    chain = load(name)
    for k in chain.strikes:
        gap = chain.parity_forward_gap(k)
        c, p = chain.quote(k, OptionType.CALL), chain.quote(k, OptionType.PUT)
        assert abs(gap) <= float(c.spread + p.spread) / 2


def test_prices_are_exact_decimals():
    q = load("chain_xyz_clean.json").quote(90, OptionType.CALL)
    assert q.bid == Decimal("10.3") and q.ask == Decimal("10.52")
    assert q.mid == Decimal("10.41")
    assert q.spread == Decimal("0.22")


def test_round_trip_json():
    chain = load("chain_qrs_clean.json")
    again = OptionChain.model_validate_json(chain.model_dump_json())
    assert again == chain


def test_time_to_expiry():
    assert load("chain_xyz_clean.json").time_to_expiry == pytest.approx(30 / 365)


def test_models_are_frozen():
    chain = load("chain_xyz_clean.json")
    with pytest.raises(ValidationError):
        chain.spot = Decimal("1")


# ---- corrupted fixture ---------------------------------------------------------


def test_corrupted_fixture_loads_structurally():
    load("chain_xyz_corrupted.json")  # integrity problems are reported, not raised


def test_corrupted_fixture_reports_exactly_three_issues():
    issues = load("chain_xyz_corrupted.json").issues()
    assert [(i.kind, i.strike, i.option_type) for i in issues] == [
        (IssueKind.CROSSED, Decimal(95), OptionType.PUT),
        (IssueKind.PARITY, Decimal(100), None),
        (IssueKind.STALE, Decimal(110), OptionType.CALL),
    ]


def test_crossed_quote_flagged():
    q = load("chain_xyz_corrupted.json").quote(95, OptionType.PUT)
    assert q.is_crossed and q.spread < 0


def test_locked_market_is_not_crossed():
    q = OptionQuote(
        strike=100, option_type="call", bid=1.0, ask=1.0, quote_time="2026-12-16T20:00:00Z"
    )
    assert not q.is_crossed


def test_crossed_leg_skips_parity_check():
    issues = load("chain_xyz_corrupted.json").issues()
    assert not any(i.kind == IssueKind.PARITY and i.strike == 95 for i in issues)


def test_staleness_threshold_is_configurable():
    chain = load("chain_xyz_corrupted.json")
    stale = [i for i in chain.issues(max_staleness=timedelta(minutes=20)) if i.kind == IssueKind.STALE]
    assert stale == []
    # Every quote in the clean chain is at most 8s old.
    tight = load("chain_xyz_clean.json").issues(max_staleness=timedelta(seconds=1))
    assert len(tight) == 10 and {i.kind for i in tight} == {IssueKind.STALE}


def test_parity_tolerance_is_configurable():
    chain = load("chain_xyz_corrupted.json")
    loose = chain.issues(parity_tolerance=2.0)
    assert not any(i.kind == IssueKind.PARITY for i in loose)


# ---- structural validation ------------------------------------------------------


def _mutate_quote(data: dict, **changes) -> dict:
    data["quotes"][0].update(changes)
    return data


@pytest.mark.parametrize(
    "changes",
    [
        {"bid": -0.01},
        {"ask": -1},
        {"strike": 0},
        {"option_type": "straddle"},
        {"quote_time": "2026-12-16T19:59:58"},  # naive timestamp
        {"quote_time": "2026-12-16T20:00:01+00:00"},  # after as_of
        {"volume": -1},
        {"bid": 1.00001},  # more than 4 decimal places
        {"unexpected": 1},
    ],
)
def test_invalid_quote_rejected(changes):
    with pytest.raises(ValidationError):
        OptionChain.model_validate(_mutate_quote(raw("chain_xyz_clean.json"), **changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"expiry": "2026-12-16"},  # same day as as_of
        {"spot": 0},
        {"underlying": "xyz"},
        {"underlying": ""},
        {"as_of": "2026-12-16T20:00:00"},
        {"quotes": []},
        {"rate": 3.0},
    ],
)
def test_invalid_chain_rejected(changes):
    data = raw("chain_xyz_clean.json") | changes
    with pytest.raises(ValidationError):
        OptionChain.model_validate(data)


def test_duplicate_contract_rejected():
    data = raw("chain_xyz_clean.json")
    data["quotes"].append(dict(data["quotes"][0]))
    with pytest.raises(ValidationError, match="duplicate"):
        OptionChain.model_validate(data)
