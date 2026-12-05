Trading Bot V1 — updated source archive
Created (UTC): 2026-11-24

This archive contains the complete historical-simulation and local-research
project, including source, tests, config, documentation, M15 Bid/Ask and 4H
datasets, legacy M5/H1 data, preserved historical reports and prior Web UI runs.

Current validation in this build: 462 tests passed, 0 failed, 0 skipped.
Python 3.11+ is required. Recreate an environment with:
  python -m venv .venv
  .venv/Scripts/python.exe -m pip install -e .[dev]
Run tests with:
  .venv/Scripts/python.exe -m pytest -q

The 2026-11-24 remediation validation completed with 452 passed tests.
See CHANGELOG_REMEDIATION_2026-11-24.md for changes and remaining external inputs.

The Web UI is launched with:
  .venv/Scripts/python.exe -m xauusd_bot.webui
It binds to 127.0.0.1 only.

The Broker Simulation profile is explicitly hypothetical and separate from
config/default.yaml. It does not connect to a broker or enable MT5/Live trading.
See docs/BROKER_SIMULATION.md, docs/STRATEGY_SPEC.md and
docs/RELEASE_NOTES_2026-11-24.md for current limitations and open inputs.

Not included: .venv/, .git/, .pytest_cache/, __pycache__/, *.pyc, and .env.
The .env.example file is included. User-specific environment secrets must be
recreated locally and must never be shared in project archives.

Historical reports and historical Web UI runs are preserved. Reports/README.md
identifies legacy artifacts that must not be treated as performance evidence
for the current strategy/execution version.
