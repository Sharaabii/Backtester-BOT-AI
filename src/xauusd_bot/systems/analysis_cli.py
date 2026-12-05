"""Command-line re-analysis of a previously stored Web UI run.

The command reads immutable run artifacts and never changes the run directory.
When an output path is supplied, the report is created exclusively; existing
files are never replaced.

Exit-code contract (deterministic, and independent of whether a report file was
written -- a written report is never presented as a successful analysis):

===  ============  =========================================================
0    success       the Event Ledger is valid (``VALID_COMPLETED`` or
                   ``VALID_ABORTED`` ...) and the report was produced
2    invalid input bad arguments, missing run directory, unreadable report,
                   unknown display timezone, or the output file already exists
3    ledger        the report was produced but the Event Ledger is empty,
     integrity     incomplete (no terminal event) or corrupted
4    source        the report was produced but provenance-backed execution
     verification  source verification failed: SHA-256 mismatch, the source
                   changed during analysis, or the recorded dataset is missing
5    analysis      the analysis failed unexpectedly, or a contained analysis
     failure       error (e.g. an unparseable dataset) left measurements out
===  ============  =========================================================

When several conditions apply the lowest applicable code wins, so a caller can
rely on ``3`` meaning "the ledger is not trustworthy" regardless of anything it
found in the price data.

A degraded **verification** is not a process failure. An analysis whose M15 grid
or trade-lifetime coverage could not be verified still writes its report and
exits ``0``: the limitation is printed to stderr as a notice, and the report
carries ``excursion_analysis.verification_outcome = "UNVERIFIED"`` with explicit
warnings. Exit codes are unchanged by that status on purpose, so existing
automation keeps its contract while the artifact states the truth.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .advanced_analysis import AdvancedAnalysisError, AdvancedTradeAnalysisSystem

EXIT_OK = 0
EXIT_INVALID_INPUT = 2
EXIT_LEDGER_INTEGRITY = 3
EXIT_SOURCE_VERIFICATION = 4
EXIT_ANALYSIS_FAILURE = 5


def _exit_code_for(report: dict[str, object]) -> int:
    """Map a finished report onto the documented exit-code contract."""
    integrity = report.get("event_ledger_integrity")
    integrity = integrity if isinstance(integrity, dict) else {}
    if not integrity.get("valid"):
        return EXIT_LEDGER_INTEGRITY
    excursion = report.get("excursion_analysis")
    excursion = excursion if isinstance(excursion, dict) else {}
    outcome = str(excursion.get("verification_outcome") or "")
    if outcome == "FAILED":
        return EXIT_SOURCE_VERIFICATION
    if outcome == "ERROR":
        return EXIT_ANALYSIS_FAILURE
    return EXIT_OK


def _degradation_notices(report: dict[str, object]) -> list[str]:
    """Sentences for an unverified-but-written analysis (exit code stays ``0``)."""
    excursion = report.get("excursion_analysis")
    excursion = excursion if isinstance(excursion, dict) else {}
    if str(excursion.get("verification_outcome") or "") != "UNVERIFIED":
        return []
    notices = [str(item) for item in (excursion.get("verification_warnings") or ())]
    if notices:
        return notices
    return [
        "verification outcome is UNVERIFIED "
        f"({excursion.get('verification_reason_code') or excursion.get('status') or 'no detail'})"
    ]


def _exit_reason(code: int, report: dict[str, object]) -> str:
    integrity = report.get("event_ledger_integrity")
    integrity = integrity if isinstance(integrity, dict) else {}
    if code == EXIT_LEDGER_INTEGRITY:
        status = integrity.get("integrity_status") or "INVALID"
        errors = "; ".join(str(item) for item in (integrity.get("errors") or []))
        return f"event ledger is not valid ({status}): {errors or 'no detail'}"
    excursion = report.get("excursion_analysis")
    excursion = excursion if isinstance(excursion, dict) else {}
    if code == EXIT_SOURCE_VERIFICATION:
        return (
            "execution source verification failed: "
            f"{excursion.get('source_hash_match_status') or excursion.get('status')}"
            f" ({excursion.get('reason') or 'no detail'})"
        )
    if code == EXIT_ANALYSIS_FAILURE:
        return f"analysis error: {excursion.get('reason') or 'no detail'}"
    return ""


def _write_new_json(path: Path, document: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o644)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xauusd-analyze-run",
        description=(
            "Rebuild a read-only Advanced Trade Analysis report from an existing "
            "Web UI run's report.json, events.jsonl and execution dataset."
        ),
    )
    parser.add_argument("run_directory", type=Path, help="existing web_runs/<RUN_ID> directory")
    parser.add_argument("--execution-data", type=Path, help="override the execution CSV path recorded in report.json")
    parser.add_argument("--timezone", default="Asia/Tehran", help="display timezone (default: Asia/Tehran)")
    parser.add_argument("--expected-execution-sha256", help="optional explicit execution dataset SHA-256")
    parser.add_argument("--output", type=Path, help="create a new JSON report at this path; refuses to overwrite")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        analyzer = AdvancedTradeAnalysisSystem(display_timezone=args.timezone)
        report = analyzer.analyze_saved_run(
            args.run_directory,
            execution_data_path=args.execution_data,
            expected_execution_sha256=args.expected_execution_sha256,
        )
    except (AdvancedAnalysisError, OSError, ValueError, TypeError) as exc:
        print(f"analysis failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except Exception as exc:  # noqa: BLE001 - an unexpected failure must never read as success
        print(f"analysis failed unexpectedly: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ANALYSIS_FAILURE

    try:
        if args.output is None:
            json.dump(report, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
            sys.stdout.write("\n")
        else:
            _write_new_json(args.output, report)
            print(f"Analysis report created: {args.output}")
    except (OSError, ValueError, TypeError) as exc:
        # Includes the exclusive-create refusal for an existing report.
        print(f"could not write the report: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT

    code = _exit_code_for(report)
    if code != EXIT_OK:
        print(f"analysis incomplete: {_exit_reason(code, report)}", file=sys.stderr)
    else:
        # A written report with unverified coverage is a degraded result, not a
        # process failure: exit ``0`` is preserved and the limitation is stated.
        for notice in _degradation_notices(report):
            print(f"analysis not fully verified: {notice}", file=sys.stderr)
    return code


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())
