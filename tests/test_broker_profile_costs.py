"""Broker simulation profile: cost bases, lot constraints and margin honesty.

All values here are illustrative test inputs, never broker specifications.
"""

from __future__ import annotations

import pytest

from xauusd_bot.webui.broker_profile import (
    DEFAULT_BROKER_PROFILE,
    validate_broker_profile,
)


def profile(**cost_overrides):
    raw = {
        "schema_version": 2,
        "profile_name": "unit test profile",
        "account": {
            "currency": "USD",
            "initial_balance": 10_000.0,
            "contract_size_oz_per_lot": 100.0,
            "leverage": 100.0,
        },
        "session": {
            "enabled": True,
            "timezone": "America/New_York",
            "open_time": "18:00",
            "close_time": "17:00",
            "flat_buffer_minutes": 15,
            "close_days": [0, 1, 2, 3, 4],
            "cancel_pending_before_close": True,
            "max_quote_age_seconds": 0,
            "stale_quote_policy": "abort",
            "calendar": {
                "use_us_market_rules": False,
                "holidays": [],
                "early_closes": [],
            },
        },
        "costs": {
            "spread_fallback_price": 0.30,
            "rollover_time": "17:00",
            "rollover_timezone": "America/New_York",
            "rollover_days": [0, 1, 2, 3, 4],
            "triple_swap_weekday": 2,
            "triple_swap_multiplier": 3.0,
        },
    }
    raw["costs"].update(cost_overrides)
    return raw


def test_blank_commission_is_explicitly_not_modelled():
    saved = validate_broker_profile(profile())
    assert saved["costs"]["commission_basis"] == "not_modelled"
    assert saved["costs"]["commission_round_turn_per_lot"] is None


def test_per_side_commission_is_converted_to_a_single_round_turn():
    saved = validate_broker_profile(
        profile(commission_basis="per_lot_per_side", commission_value=3.5)
    )
    assert saved["costs"]["commission_value"] == pytest.approx(3.5)
    assert saved["costs"]["commission_round_turn_per_lot"] == pytest.approx(7.0)


def test_round_turn_commission_is_not_doubled():
    saved = validate_broker_profile(
        profile(commission_basis="per_lot_round_turn", commission_value=7.0)
    )
    assert saved["costs"]["commission_round_turn_per_lot"] == pytest.approx(7.0)


def test_two_commission_bases_cannot_be_charged_together():
    with pytest.raises(ValueError, match="not_modelled"):
        validate_broker_profile(
            profile(commission_basis="not_modelled", commission_value=1.0)
        )


def test_legacy_round_turn_field_still_loads_as_round_turn():
    saved = validate_broker_profile(profile(commission_round_turn_per_lot=4.0))
    assert saved["costs"]["commission_basis"] == "per_lot_round_turn"
    assert saved["costs"]["commission_round_turn_per_lot"] == pytest.approx(4.0)


def test_commission_minimum_requires_a_modelled_commission():
    with pytest.raises(ValueError, match="commission basis"):
        validate_broker_profile(profile(commission_minimum_per_order=2.0))
    saved = validate_broker_profile(
        profile(
            commission_basis="per_lot_round_turn",
            commission_value=0.5,
            commission_minimum_per_order=2.0,
        )
    )
    assert saved["costs"]["commission_minimum_per_order"] == pytest.approx(2.0)


def test_a_different_pip_size_is_refused():
    raw = profile()
    raw["instrument"] = {"pip_size": 0.01}
    with pytest.raises(ValueError, match="pip_size"):
        validate_broker_profile(raw)


def test_margin_enforcement_cannot_be_claimed():
    raw = profile()
    raw["margin"] = {"mode": "stop_out"}
    with pytest.raises(ValueError, match="not_modelled"):
        validate_broker_profile(raw)
    saved = validate_broker_profile(profile())
    assert saved["margin"]["mode"] == "not_modelled"


def test_slippage_basis_is_explicit():
    with pytest.raises(ValueError, match="not_modelled"):
        validate_broker_profile(
            profile(slippage_basis="not_modelled", slippage_price_per_market_exit=0.2)
        )
    saved = validate_broker_profile(profile(slippage_price_per_market_exit=0.2))
    assert saved["costs"]["slippage_basis"] == "per_exit_price"


def test_the_shipped_default_profile_validates_cleanly():
    saved = validate_broker_profile(DEFAULT_BROKER_PROFILE)
    assert saved["profile_status"] == "HYPOTHETICAL_NOT_BROKER_VERIFIED"
    assert saved["margin"]["enforcement"].startswith("NOT_MODELLED")
