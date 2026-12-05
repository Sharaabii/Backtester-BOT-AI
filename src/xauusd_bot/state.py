"""Small JSON state store with atomic writes.

Tracks the strategy cycle, level sets, candidates, line usage, pending orders,
open positions and broker tickets. Loading is strict: a corrupt file raises
instead of silently starting empty, which is what prevents duplicate orders.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from .orders import PendingOrder

STATE_VERSION = 2


class StateError(ValueError):
    """Raised when persisted state is unreadable or incompatible."""


@dataclass(frozen=True)
class OpenPosition:
    ticket: str
    order_id: str
    candidate_key: str
    side: str
    entry_price: float
    stop_loss: float
    take_profit: float
    lot_size: float
    opened_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "ticket": self.ticket,
            "order_id": self.order_id,
            "candidate_key": self.candidate_key,
            "side": self.side,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "take_profit": self.take_profit,
            "lot_size": self.lot_size,
            "opened_at": self.opened_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "OpenPosition":
        return cls(
            ticket=str(payload["ticket"]),
            order_id=str(payload["order_id"]),
            candidate_key=str(payload["candidate_key"]),
            side=str(payload["side"]),
            entry_price=float(payload["entry_price"]),
            stop_loss=float(payload["stop_loss"]),
            take_profit=float(payload["take_profit"]),
            lot_size=float(payload["lot_size"]),
            opened_at=str(payload["opened_at"]),
        )


def _composite_key(line_id: str, side: str) -> str:
    return f"{line_id}|{str(side).upper()}"


@dataclass
class BotState:
    version: int = STATE_VERSION
    instrument: str = "XAUUSD"
    cycle_id: str | None = None
    monthly_period: str | None = None
    weekly_period: str | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    used_lines: dict[str, dict[str, Any]] = field(default_factory=dict)
    pending_orders: dict[str, PendingOrder] = field(default_factory=dict)
    open_positions: dict[str, OpenPosition] = field(default_factory=dict)
    broker_orders: dict[str, str] = field(default_factory=dict)
    updated_at: str | None = None

    # -- mutations -------------------------------------------------------
    def add_order(self, order: PendingOrder) -> None:
        self.pending_orders[order.order_id] = order

    def remove_order(self, order_id: str) -> None:
        self.pending_orders.pop(order_id, None)

    def mark_line_used(
        self, line_id: str, order_id: str, cycle_id: str, side: str
    ) -> None:
        key = _composite_key(line_id, side)
        if key in self.used_lines:
            return
        self.used_lines[key] = {
            "line_id": line_id,
            "order_id": order_id,
            "cycle_id": cycle_id,
            "side": str(side).upper(),
        }

    def mark_lines_used(
        self,
        line_ids: Sequence[str],
        order_id: str,
        cycle_id: str,
        side: str,
    ) -> None:
        """Consume several line credits in one coherent state transition."""
        for line_id in line_ids:
            if not line_id:
                continue
            self.mark_line_used(line_id, order_id, cycle_id, side)

    def used_line_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.used_lines))

    def used_line_keys_for(self, side: str) -> tuple[str, ...]:
        suffix = f"|{str(side).upper()}"
        return tuple(
            key for key in self.used_lines if key.endswith(suffix)
        )

    def is_line_used(self, line_id: str, side: str) -> bool:
        return _composite_key(line_id, side) in self.used_lines

    def pending_order_ids(self) -> set[str]:
        return set(self.pending_orders)

    # -- serialisation ---------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "instrument": self.instrument,
            "cycle_id": self.cycle_id,
            "monthly_period": self.monthly_period,
            "weekly_period": self.weekly_period,
            "candidates": self.candidates,
            "used_lines": self.used_lines,
            "pending_orders": [
                order.to_dict() for order in self.pending_orders.values()
            ],
            "open_positions": [
                position.to_dict() for position in self.open_positions.values()
            ],
            "broker_orders": self.broker_orders,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any], instrument: str | None = None) -> "BotState":
        raw_version = payload.get("version", 0)
        try:
            state_version = int(raw_version)
        except (TypeError, ValueError) as exc:
            raise StateError(f"unsupported state version: {raw_version!r}") from exc
        if state_version not in (1, STATE_VERSION):
            raise StateError(f"unsupported state version: {state_version}")
        stored_instrument = str(payload.get("instrument", "XAUUSD"))
        if instrument is not None and stored_instrument != instrument:
            raise StateError(
                f"state instrument {stored_instrument} does not match {instrument}"
            )
        used_lines_raw = payload.get("used_lines") or {}
        used_lines: dict[str, dict[str, Any]] = {}
        for key, value in used_lines_raw.items():
            if not isinstance(value, dict):
                continue
            raw_key = str(key)
            side = str(value.get("side", "")).upper()
            line_id = str(value.get("line_id", raw_key))
            if line_id == raw_key and "|" in raw_key:
                line_id = raw_key.split("|", 1)[0]
            # Resolve the bare line id consistently whether it came from the
            # key or the value.
            base_line = line_id if line_id else raw_key
            if "|" in raw_key:
                base_line = raw_key.split("|", 1)[0]

            def _store(composite: str, entry_side: str) -> None:
                entry = dict(value)
                entry["line_id"] = base_line
                entry["side"] = entry_side
                if composite in used_lines and used_lines[composite] != entry:
                    raise StateError(
                        f"conflicting used_lines migration for {composite!r}"
                    )
                used_lines[composite] = entry

            if "|" in raw_key:
                # Already composite: preserve unchanged.
                composite_side = raw_key.split("|", 1)[1].upper() or side or ""
                if not composite_side:
                    # Composite key without a side: treat as both directions.
                    _store(_composite_key(base_line, "BUY"), "BUY")
                    _store(_composite_key(base_line, "SELL"), "SELL")
                else:
                    _store(raw_key, composite_side)
            elif side:
                # Bare id with a valid side: migrate to that side only.
                _store(_composite_key(base_line, side), side)
            else:
                # Bare id without side: consume for BOTH directions (no silent
                # release of a previously used line).
                _store(_composite_key(base_line, "BUY"), "BUY")
                _store(_composite_key(base_line, "SELL"), "SELL")
        state = cls(
            instrument=stored_instrument,
            cycle_id=payload.get("cycle_id"),
            monthly_period=payload.get("monthly_period"),
            weekly_period=payload.get("weekly_period"),
            candidates=list(payload.get("candidates") or []),
            used_lines=used_lines,
            updated_at=payload.get("updated_at"),
        )
        for raw in payload.get("pending_orders") or []:
            order = PendingOrder.from_dict(raw)
            state.pending_orders[order.order_id] = order
        for raw in payload.get("open_positions") or []:
            position = OpenPosition.from_dict(raw)
            state.open_positions[position.ticket] = position
        state.broker_orders = {
            str(k): str(v) for k, v in (payload.get("broker_orders") or {}).items()
        }
        return state

    # -- persistence -----------------------------------------------------
    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.updated_at = datetime.now().isoformat(timespec="seconds")
        temp = target.with_name(target.name + ".tmp")
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True)
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        return target

    @classmethod
    def load(
        cls, path: str | Path, instrument: str | None = None
    ) -> "BotState":
        target = Path(path)
        if not target.exists():
            return cls(instrument=instrument or "XAUUSD")
        try:
            with target.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except json.JSONDecodeError as exc:
            raise StateError(f"state file is not valid JSON: {target}") from exc
        return cls.from_dict(payload, instrument=instrument)