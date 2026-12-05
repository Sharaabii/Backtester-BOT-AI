from __future__ import annotations

import pytest

from xauusd_bot.risk import (
    PIP_SIZE,
    RiskError,
    Side,
    assert_positive,
    gross_pnl,
    limit_price,
    modelled_costs,
    money_at_risk,
    pips_to_price,
    price_to_pips,
    round_price,
    stop_loss_price,
    take_profit_price,
)


def test_pip_convention_is_ten_cents():
    assert PIP_SIZE == 0.10
    assert pips_to_price(1) == pytest.approx(0.10)
    assert pips_to_price(10) == pytest.approx(1.00)
    assert pips_to_price(60) == pytest.approx(6.00)
    assert price_to_pips(6.00) == pytest.approx(60)
    assert price_to_pips(0.50) == pytest.approx(5)


def test_buy_and_sell_offsets_from_reference():
    assert limit_price(4932.40, Side.BUY, 0.50, 0.50, 2) == pytest.approx(4932.90)
    assert limit_price(4932.40, Side.SELL, 0.50, 0.50, 2) == pytest.approx(4931.90)


def test_bracket_distances_are_six_dollars_for_sixty_pips():
    assert stop_loss_price(100.0, Side.BUY, 60, 2) == pytest.approx(94.0)
    assert take_profit_price(100.0, Side.BUY, 60, 2) == pytest.approx(106.0)
    assert stop_loss_price(100.0, Side.SELL, 60, 2) == pytest.approx(106.0)
    assert take_profit_price(100.0, Side.SELL, 60, 2) == pytest.approx(94.0)


def test_money_at_risk_matches_contract_size_assumption():
    # 6.00 price distance * 0.01 lot * 100 oz = $6.00
    assert money_at_risk(60, 0.01, 100) == pytest.approx(6.0)


def test_gross_pnl_direction():
    assert gross_pnl(100.5, 106.5, Side.BUY, 0.01, 100) == pytest.approx(6.0)
    assert gross_pnl(100.5, 94.5, Side.BUY, 0.01, 100) == pytest.approx(-6.0)
    assert gross_pnl(100.0, 94.0, Side.SELL, 0.01, 100) == pytest.approx(6.0)
    assert gross_pnl(100.0, 106.0, Side.SELL, 0.01, 100) == pytest.approx(-6.0)


def test_unset_costs_are_zero_but_can_be_modelled():
    assert modelled_costs(0.01, 100, None, None) == 0.0
    # spread 0.50 * 0.01 * 100 = 0.50, commission 2.0 * 0.01 = 0.02
    assert modelled_costs(0.01, 100, 0.5, 2.0) == pytest.approx(0.52)


def test_price_rounding_and_validation():
    assert round_price(4932.1234, 2) == 4932.12
    with pytest.raises(RiskError):
        assert_positive("lot_size", 0)
