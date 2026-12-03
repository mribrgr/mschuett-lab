from __future__ import annotations

import os
from dataclasses import dataclass

from .lake import Lake
from .settings import Settings
from .state import State


@dataclass
class Context:
    settings: Settings
    lake: Lake
    state: State

    @classmethod
    def open(cls, settings: Settings | None = None) -> "Context":
        settings = settings or Settings.from_env()
        os.makedirs(settings.data_dir, exist_ok=True)
        return cls(
            settings=settings,
            lake=Lake(settings.data_dir, settings.duckdb_memory),
            state=State(os.path.join(settings.data_dir, "state.db")),
        )
