"""Single source of truth for engine / specification version labels.

These strings are recorded in run provenance so a stored report can be tied to
the exact execution semantics that produced it.  Bump a version only when the
corresponding behaviour changes; they are deliberately independent of the
package version (``xauusd_bot.__version__``).
"""

from __future__ import annotations

#: Replay/execution engine semantics.
ENGINE_VERSION = "1.0.0"
#: Canonical strategy specification (docs/STRATEGY_SPEC.md).
STRATEGY_SPEC_VERSION = "1.0.0"
#: Order execution + session-flat policy semantics.
EXECUTION_POLICY_VERSION = "eod-session-flat-2"
#: Cost model semantics (spread/commission/slippage/swap).
COST_MODEL_VERSION = "bidask-embedded-spread-2"

#: Recorded in every new run's provenance block.
VERSIONS = {
    "engine_version": ENGINE_VERSION,
    "strategy_spec_version": STRATEGY_SPEC_VERSION,
    "execution_policy_version": EXECUTION_POLICY_VERSION,
    "cost_model_version": COST_MODEL_VERSION,
}
