"""Persist last_run timestamp between briefing invocations."""
from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path


class State:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._data: dict = {}
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text())
            except json.JSONDecodeError:
                self._data = {}

    @property
    def last_run(self) -> datetime | None:
        ts = self._data.get("last_run")
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts)
        except ValueError:
            return None

    @last_run.setter
    def last_run(self, dt: datetime) -> None:
        self._data["last_run"] = dt.isoformat()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2))
