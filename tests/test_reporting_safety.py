from __future__ import annotations

import json
from pathlib import Path

import pytest

from xauusd_bot.main import _new_report_path, build_parser
from xauusd_bot.backtest import write_equity_csv, write_trades_csv
from xauusd_bot.reporting import write_json_report


def test_json_report_never_overwrites_an_existing_historical_artifact(tmp_path: Path):
    target = tmp_path / "reports" / "backtest.json"
    original = {"run": "historical", "net_pnl": 21.29}
    write_json_report(original, target)

    with pytest.raises(FileExistsError):
        write_json_report({"run": "new", "net_pnl": -100.0}, target)

    assert json.loads(target.read_text(encoding="utf-8")) == original


def test_default_cli_report_paths_are_unique_and_do_not_target_legacy_names(tmp_path: Path):
    first = _new_report_path(tmp_path, "backtest")
    second = _new_report_path(tmp_path, "backtest")
    experiments = _new_report_path(tmp_path, "experiments")

    assert first != second
    assert first.name.startswith("backtest_")
    assert experiments.name.startswith("experiments_")
    assert first.name != "backtest.json"
    assert experiments.name != "experiments.json"


def test_backtest_cli_defaults_to_a_new_report_path():
    args = build_parser().parse_args(["backtest"])
    assert args.report is None


def test_csv_report_writers_refuse_to_overwrite_existing_artifacts(tmp_path: Path):
    trades = tmp_path / "trades.csv"
    equity = tmp_path / "equity.csv"
    trades.write_text("legacy trade report\n", encoding="utf-8")
    equity.write_text("legacy equity report\n", encoding="utf-8")

    with pytest.raises(FileExistsError):
        write_trades_csv([], trades)
    with pytest.raises(FileExistsError):
        write_equity_csv([], equity)

    assert trades.read_text(encoding="utf-8") == "legacy trade report\n"
    assert equity.read_text(encoding="utf-8") == "legacy equity report\n"
