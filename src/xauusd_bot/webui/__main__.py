"""``python -m xauusd_bot.webui`` launches the local control panel."""

from __future__ import annotations

from .server import main

if __name__ == "__main__":  # pragma: no cover - module entry
    raise SystemExit(main())
