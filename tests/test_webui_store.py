"""Permanent coverage for the Phase 1 Web UI storage layer.

Every test writes into ``tmp_path``; the real ``web_runs/`` directory is never
touched.  Concurrency tests use genuinely separate operating-system processes
(``subprocess``), not threads, and contain no sleeps: the children are started
first and then joined, so the race is decided by the operating system.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from xauusd_bot.webui import store as store_module
from xauusd_bot.webui.store import (
    META_FILENAME,
    REPORT_FILENAME,
    RUN_ID_PATTERN,
    ArtifactNotFoundError,
    CorruptedRunError,
    InvalidFilenameError,
    InvalidMetadataError,
    InvalidRunIdError,
    RunConflictError,
    RunNotFoundError,
    RunStore,
    StoreWriteError,
)

SRC_DIR = Path(store_module.__file__).resolve().parents[2]


@pytest.fixture()
def store(tmp_path: Path) -> RunStore:
    return RunStore(tmp_path / "web_runs")


def _temp_files(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob(".*.tmp"))


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


CREATE_RUNS_SNIPPET = """
import json, sys
from xauusd_bot.webui.store import RunStore
store = RunStore(sys.argv[1])
print(json.dumps([store.create_run().run_id for _ in range(int(sys.argv[2]))]))
"""

PUBLISH_SNIPPET = """
import sys
from xauusd_bot.webui.store import RunConflictError, RunStore
store, run_id, writer = RunStore(sys.argv[1]), sys.argv[2], int(sys.argv[3])
try:
    store.write_run_json(run_id, "report.json", {"writer": writer})
except RunConflictError:
    print("conflict")
else:
    print("ok")
"""


# -- 1. successful creation ---------------------------------------------------


def test_create_run_writes_metadata(store: RunStore):
    record = store.create_run(request={"stop_loss_pips": None})

    assert RUN_ID_PATTERN.fullmatch(record.run_id)
    assert record.directory.is_dir()
    assert record.directory.name == record.run_id
    assert record.status == "CREATED"
    assert record.error is None
    assert record.has_report is False

    meta = json.loads((record.directory / META_FILENAME).read_text(encoding="utf-8"))
    assert meta["schema_version"] == 1
    assert meta["run_id"] == record.run_id
    assert meta["status"] == "CREATED"
    assert meta["source"] == "manual-ui"
    assert meta["experimental"] is True
    assert meta["request"] == {"stop_loss_pips": None}
    assert meta["effective_settings"] is None
    assert meta["dataset"] is None
    assert meta["date_range"] is None
    assert meta["summary"] is None
    assert meta["artifacts"] == {}
    assert meta["created_at"] == meta["updated_at"]
    assert meta["created_at"].endswith("Z")
    # No placeholder artifact is created for later phases.
    assert sorted(path.name for path in record.directory.iterdir()) == [META_FILENAME]


# -- 2. unique run ids --------------------------------------------------------


def test_run_ids_are_unique_across_repeated_creations(store: RunStore):
    records = [store.create_run() for _ in range(25)]

    ids = [record.run_id for record in records]
    assert len(set(ids)) == 25
    assert len({record.directory for record in records}) == 25
    assert all(record.directory.is_dir() for record in records)
    assert all(RUN_ID_PATTERN.fullmatch(run_id) for run_id in ids)


# -- 3. run id validation -----------------------------------------------------


@pytest.mark.parametrize(
    "run_id",
    [
        "",
        "20261122T150000Z",
        "20261122T150000Z-a1b2c3d",
        "20261122T150000Z-a1b2c3d4e",
        "20261122T150000Z-A1B2C3D4",
        "2026-11-22T15:00:00Z-a1b2c3d4",
        "20261122T150000Z-a1b2c3d4/../x",
        "20261122T150000Z-a1b2c3d4/..",
        "../20261122T150000Z-a1b2c3d4",
        "..",
        ".",
        "C:\\temp\\20261122T150000Z-a1b2c3d4",
        "a" * 64,
    ],
)
def test_invalid_run_ids_are_rejected(store: RunStore, run_id: str):
    with pytest.raises(InvalidRunIdError):
        store.get_run(run_id)
    with pytest.raises(InvalidRunIdError):
        store.read_run_json(run_id, REPORT_FILENAME)
    with pytest.raises(InvalidRunIdError):
        store.write_run_json(run_id, REPORT_FILENAME, {})


@pytest.mark.parametrize("run_id", [None, 42, 3.5, b"bytes", ["list"]])
def test_non_string_run_ids_are_rejected(store: RunStore, run_id: object):
    with pytest.raises(InvalidRunIdError):
        store.get_run(run_id)


# -- 4. path traversal --------------------------------------------------------


@pytest.mark.parametrize(
    "filename",
    [
        "../meta.json",
        "..\\meta.json",
        "../../etc/passwd",
        "/etc/passwd",
        "nested/report.json",
        "nested\\report.json",
        "..",
        ".",
        "",
    ],
)
def test_path_traversal_filenames_are_rejected(store: RunStore, filename: str):
    record = store.create_run()
    with pytest.raises(InvalidFilenameError):
        store.write_run_json(record.run_id, filename, {"x": 1})
    with pytest.raises(InvalidFilenameError):
        store.read_run_json(record.run_id, filename)
    # Nothing escaped into the storage root or its parent.
    assert sorted(path.name for path in record.directory.iterdir()) == [META_FILENAME]


# -- 5. JSON round trip -------------------------------------------------------


def test_json_round_trip_is_utf8_and_deterministic(store: RunStore):
    first = store.create_run()
    second = store.create_run()
    payload = {
        "label": "تست فارسی · ünïcode",
        "nested": {"b": [1, 2.5, None, True], "a": "x"},
        "trades": [],
    }

    first_path = store.write_run_json(first.run_id, REPORT_FILENAME, payload)
    second_path = store.write_run_json(second.run_id, REPORT_FILENAME, payload)

    assert store.read_run_json(first.run_id, REPORT_FILENAME) == payload
    raw = first_path.read_bytes()
    assert raw.decode("utf-8")
    assert raw.endswith(b"\n")
    assert raw == second_path.read_bytes()  # sort_keys -> byte identical
    assert (first_path.parent / REPORT_FILENAME).read_text(encoding="utf-8").startswith("{\n  ")
    assert first_path != first_path.parent / META_FILENAME
    assert _temp_files(first_path.parent) == []


# -- 6. existing files are never overwritten ----------------------------------


def test_existing_report_is_never_overwritten(store: RunStore):
    record = store.create_run()
    store.write_run_json(record.run_id, REPORT_FILENAME, {"run": 1})
    original = (record.directory / REPORT_FILENAME).read_bytes()

    with pytest.raises(RunConflictError):
        store.write_run_json(record.run_id, REPORT_FILENAME, {"run": 2})

    assert (record.directory / REPORT_FILENAME).read_bytes() == original
    assert store.read_run_json(record.run_id, REPORT_FILENAME) == {"run": 1}
    assert _temp_files(record.directory) == []


def test_existing_metadata_is_never_overwritten_by_creation(store: RunStore):
    record = store.create_run()
    original = (record.directory / META_FILENAME).read_bytes()
    with pytest.raises(RunConflictError):
        store_module._write_json_file(  # the same primitive create_run uses
            record.directory / META_FILENAME, {"replacement": True}, replace=False
        )
    assert (record.directory / META_FILENAME).read_bytes() == original


# -- 7. an existing run directory is never reused -----------------------------


def test_existing_run_directory_is_never_reused(store: RunStore, monkeypatch):
    taken = "20261122T150000Z-aaaaaaaa"
    squeezed = "20261122T150000Z-bbbbbbbb"
    foreign = store.root / taken
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("not ours", encoding="utf-8")

    queue = iter([taken, taken, squeezed])
    monkeypatch.setattr(
        store_module, "generate_run_id", lambda now=None: next(queue)
    )

    record = store.create_run()

    assert record.run_id == squeezed
    assert record.directory.is_dir()
    assert (foreign / "keep.txt").read_text(encoding="utf-8") == "not ours"
    assert not (foreign / META_FILENAME).exists()


# -- 8. invalid JSON ----------------------------------------------------------


def test_invalid_json_is_reported(store: RunStore):
    record = store.create_run()
    (record.directory / REPORT_FILENAME).write_text("{not json", encoding="utf-8")

    with pytest.raises(CorruptedRunError) as caught:
        store.read_run_json(record.run_id, REPORT_FILENAME)
    assert caught.value.path == record.directory / REPORT_FILENAME
    assert isinstance(caught.value.original, json.JSONDecodeError)


def test_corrupted_and_incomplete_runs_are_listed_clearly(store: RunStore):
    healthy = store.create_run()
    store.update_run_meta(healthy.run_id, {"status": "COMPLETED"})

    corrupted = store.create_run()
    (corrupted.directory / META_FILENAME).write_text("[]", encoding="utf-8")

    incomplete = store.create_run()
    (incomplete.directory / META_FILENAME).unlink()

    records = {record.run_id: record for record in store.list_runs()}
    assert records[healthy.run_id].status == "COMPLETED"
    assert records[healthy.run_id].meta is not None
    assert records[corrupted.run_id].status == "CORRUPTED"
    assert records[corrupted.run_id].meta is None
    assert "not a JSON object" in (records[corrupted.run_id].error or "")
    assert records[incomplete.run_id].status == "INCOMPLETE"
    assert META_FILENAME in (records[incomplete.run_id].error or "")

    with pytest.raises(CorruptedRunError):
        store.read_run_meta(corrupted.run_id)


# -- 9. missing files ---------------------------------------------------------


def test_missing_artifacts_and_runs_are_reported(store: RunStore):
    record = store.create_run()

    with pytest.raises(ArtifactNotFoundError):
        store.read_run_json(record.run_id, REPORT_FILENAME)
    with pytest.raises(RunNotFoundError):
        store.get_run("20260101T000000Z-deadbeef")
    with pytest.raises(RunNotFoundError):
        store.write_run_json("20260101T000000Z-deadbeef", REPORT_FILENAME, {})


# -- 10. temporary file cleanup after a write failure -------------------------


def test_temporary_file_is_cleaned_up_after_write_failure(store: RunStore, monkeypatch):
    record = store.create_run()

    def failing_write(fd: int, data: bytes, temp_path: Path) -> None:
        raise StoreWriteError("simulated write failure", path=temp_path)

    monkeypatch.setattr(store_module, "_write_and_sync", failing_write)

    with pytest.raises(StoreWriteError):
        store.write_run_json(record.run_id, REPORT_FILENAME, {"x": 1})

    assert not (record.directory / REPORT_FILENAME).exists()
    assert _temp_files(record.directory) == []
    assert not list(record.directory.glob("*.tmp"))


# -- 11. temporary-file creation failure --------------------------------------


def test_temporary_file_creation_failure_is_reported(store: RunStore, monkeypatch):
    record = store.create_run()

    def deny(*_args, **_kwargs):
        raise PermissionError(13, "simulated permission denied")

    monkeypatch.setattr(store_module.os, "open", deny)

    with pytest.raises(StoreWriteError) as caught:
        store.write_run_json(record.run_id, REPORT_FILENAME, {"x": 1})
    assert isinstance(caught.value.original, PermissionError)

    monkeypatch.undo()
    assert not (record.directory / REPORT_FILENAME).exists()
    assert _temp_files(record.directory) == []


# -- 12. fsync failure --------------------------------------------------------


def test_fsync_failure_leaves_no_file(store: RunStore, monkeypatch):
    record = store.create_run()

    def failing_fsync(_fd: int) -> None:
        raise OSError(5, "simulated fsync failure")

    monkeypatch.setattr(store_module.os, "fsync", failing_fsync)

    with pytest.raises(StoreWriteError) as caught:
        store.write_run_json(record.run_id, REPORT_FILENAME, {"x": 1})
    assert "simulated fsync failure" in str(caught.value)

    monkeypatch.undo()
    assert not (record.directory / REPORT_FILENAME).exists()
    assert _temp_files(record.directory) == []


# -- 13. publication failure --------------------------------------------------


def test_publication_failure_leaves_no_file(store: RunStore, monkeypatch):
    record = store.create_run()

    def failing_link(*_args, **_kwargs):
        raise OSError(5, "simulated link failure")

    monkeypatch.setattr(store_module.os, "link", failing_link)

    with pytest.raises(StoreWriteError) as caught:
        store.write_run_json(record.run_id, REPORT_FILENAME, {"x": 1})
    assert "simulated link failure" in str(caught.value)

    monkeypatch.undo()
    assert not (record.directory / REPORT_FILENAME).exists()
    assert _temp_files(record.directory) == []


def test_serialisation_failure_happens_before_any_file_is_created(store: RunStore):
    record = store.create_run()

    with pytest.raises(StoreWriteError):
        store.write_run_json(record.run_id, REPORT_FILENAME, {"nan": float("nan")})

    assert not (record.directory / REPORT_FILENAME).exists()
    assert _temp_files(record.directory) == []


# -- 14. concurrent run-id creation (separate processes) ----------------------


def test_concurrent_run_id_creation_uses_separate_processes(store: RunStore):
    store.root.mkdir(parents=True, exist_ok=True)
    workers, per_worker = 5, 4
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", CREATE_RUNS_SNIPPET, str(store.root), str(per_worker)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_child_env(),
        )
        for _ in range(workers)
    ]
    outputs = [process.communicate(timeout=180) for process in processes]

    created: list[str] = []
    for process, (stdout, stderr) in zip(processes, outputs):
        assert process.returncode == 0, stderr
        created.extend(json.loads(stdout.strip().splitlines()[-1]))

    assert len(created) == workers * per_worker
    assert len(set(created)) == len(created)
    directories = sorted(path.name for path in store.root.iterdir() if path.is_dir())
    assert directories == sorted(created)
    assert all((store.root / run_id / META_FILENAME).is_file() for run_id in created)


# -- 15. concurrent publication of the same destination -----------------------


def test_concurrent_publication_of_one_destination_has_one_winner(store: RunStore):
    record = store.create_run()
    writers = 5
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", PUBLISH_SNIPPET, str(store.root), record.run_id, str(index)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_child_env(),
        )
        for index in range(writers)
    ]
    outputs = [process.communicate(timeout=180) for process in processes]

    results: list[str] = []
    for process, (stdout, stderr) in zip(processes, outputs):
        assert process.returncode == 0, stderr
        results.append(stdout.strip().splitlines()[-1])

    assert results.count("ok") == 1
    assert results.count("conflict") == writers - 1
    document = store.read_run_json(record.run_id, REPORT_FILENAME)
    assert set(document) == {"writer"}
    assert _temp_files(record.directory) == []


# -- 16. metadata updates preserve keys ---------------------------------------


def test_metadata_update_preserves_previous_keys(store: RunStore):
    record = store.create_run(
        request={"stop_loss_pips": 60.0, "take_profit_pips": 60.0},
        dataset={"path": "XAUUSD_15m.csv"},
        date_range={"start": "2024-01-01", "end": "2024-12-31"},
    )
    before = store.read_run_meta(record.run_id)

    after = store.update_run_meta(
        record.run_id,
        {"status": "COMPLETED", "summary": {"trades": 0, "buy_trades": 0, "sell_trades": 0}},
    )

    assert after["status"] == "COMPLETED"
    assert after["summary"]["trades"] == 0
    assert after["request"] == before["request"]
    assert after["dataset"] == before["dataset"]
    assert after["date_range"] == before["date_range"]
    assert after["source"] == before["source"]
    assert after["run_id"] == record.run_id
    assert after["schema_version"] == 1
    assert after["created_at"] == before["created_at"]
    assert after["updated_at"] >= before["updated_at"]
    assert store.read_run_meta(record.run_id) == after
    assert _temp_files(record.directory) == []


def test_metadata_update_with_no_changes_only_touches_updated_at(store: RunStore):
    record = store.create_run()
    before = store.read_run_meta(record.run_id)
    after = store.update_run_meta(record.run_id, {})
    assert set(after) == set(before)
    assert after["created_at"] == before["created_at"]
    assert after["updated_at"] >= before["updated_at"]


# -- 17. a failed metadata update cannot corrupt the old metadata -------------


def test_failed_metadata_update_keeps_previous_metadata(store: RunStore, monkeypatch):
    record = store.create_run(request={"keep": "me"})
    original = (record.directory / META_FILENAME).read_bytes()

    def failing_replace(*_args, **_kwargs):
        raise StoreWriteError("simulated publication failure")

    monkeypatch.setattr(store_module, "_publish_replace", failing_replace)

    with pytest.raises(StoreWriteError):
        store.update_run_meta(record.run_id, {"status": "COMPLETED"})

    monkeypatch.undo()
    assert (record.directory / META_FILENAME).read_bytes() == original
    assert store.read_run_meta(record.run_id)["request"] == {"keep": "me"}
    assert _temp_files(record.directory) == []


# -- 18. invalid metadata input -----------------------------------------------


@pytest.mark.parametrize(
    "updates",
    [
        [],
        "not-a-mapping",
        {"bogus_key": 1},
        {"run_id": "20260101T000000Z-deadbeef"},
        {"created_at": "1999-01-01T00:00:00Z"},
        {"schema_version": 2},
        {"updated_at": "1999-01-01T00:00:00Z"},
        {"status": "DONE"},
        {"status": None},
        {"experimental": "yes"},
        {"artifacts": {"report": 1}},
        {"summary": "text"},
    ],
)
def test_invalid_metadata_updates_are_rejected(store: RunStore, updates: object):
    record = store.create_run()
    before = (record.directory / META_FILENAME).read_bytes()

    with pytest.raises(InvalidMetadataError):
        store.update_run_meta(record.run_id, updates)  # type: ignore[arg-type]

    assert (record.directory / META_FILENAME).read_bytes() == before
    assert _temp_files(record.directory) == []


def test_unserialisable_metadata_is_rejected_without_touching_disk(store: RunStore):
    record = store.create_run()
    before = (record.directory / META_FILENAME).read_bytes()

    with pytest.raises(StoreWriteError):
        store.update_run_meta(record.run_id, {"summary": {"net": float("inf")}})

    assert (record.directory / META_FILENAME).read_bytes() == before
    assert _temp_files(record.directory) == []


# -- 19. unsupported filenames ------------------------------------------------


@pytest.mark.parametrize(
    "filename",
    ["trades.csv", "equity.csv", "stdout.log", "report.txt", "meta.json", "META.JSON"],
)
def test_unsupported_filenames_are_rejected(store: RunStore, filename: str):
    record = store.create_run()
    with pytest.raises(InvalidFilenameError):
        store.write_run_json(record.run_id, filename, {"x": 1})
    assert sorted(path.name for path in record.directory.iterdir()) == [META_FILENAME]


# -- listing ------------------------------------------------------------------


def test_list_runs_returns_records_newest_first_and_skips_non_runs(store: RunStore):
    first = store.create_run()
    second = store.create_run()
    store.update_run_meta(first.run_id, {"status": "COMPLETED"})
    (store.root / ".gitkeep").write_text("", encoding="utf-8")
    (store.root / "not-a-run").mkdir()

    records = store.list_runs()

    # Both runs were created within the same second, so membership and the
    # declared ordering key are asserted instead of a fixed order.
    assert {record.run_id for record in records} == {first.run_id, second.run_id}
    keys = [(record.updated_at or "", record.run_id) for record in records]
    assert keys == sorted(keys, reverse=True)
    by_id = {record.run_id: record for record in records}
    assert by_id[first.run_id].status == "COMPLETED"
    assert by_id[second.run_id].status == "CREATED"
    assert by_id[first.run_id].to_dict(include_meta=False)["has_report"] is False
    assert len(store.list_runs(limit=1)) == 1


def test_list_runs_on_missing_root_returns_empty(tmp_path: Path):
    assert RunStore(tmp_path / "absent").list_runs() == []
