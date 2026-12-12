"""Хранение списка репозиториев в JSON-файле."""
from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from config import DATA_FILE


@dataclass
class TrackedRepo:
    """Один отслеживаемый репозиторий."""

    full_name: str  # "owner/repo"
    last_release_id: int | None = None  # id последнего *уже показанного* релиза
    added_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class Storage:
    """Простое JSON-хранилище со списком репозиториев."""

    def __init__(self, path: str = DATA_FILE) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._repos: dict[str, TrackedRepo] = {}
        self._load()

    # ---------------------------------------------------------------- IO
    def _load(self) -> None:
        if not os.path.exists(self.path):
            self._repos = {}
            self._save_sync()
            return

        with open(self.path, "r", encoding="utf-8") as f:
            raw: dict[str, Any] = json.load(f)

        self._repos = {
            item["full_name"].lower(): TrackedRepo(**item)
            for item in raw.get("repos", [])
        }

    def _save_sync(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        payload = {"repos": [asdict(r) for r in self._repos.values()]}
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)  # атомарная запись, чтобы не потерять данные

    async def _save(self) -> None:
        async with self._lock:
            self._save_sync()

    # ------------------------------------------------------------- API
    def get(self, full_name: str) -> TrackedRepo | None:
        return self._repos.get(full_name.lower())

    def all(self) -> list[TrackedRepo]:
        return sorted(self._repos.values(), key=lambda r: r.full_name.lower())

    def __len__(self) -> int:
        return len(self._repos)

    async def add(self, full_name: str, last_release_id: int | None = None) -> bool:
        """Добавить репозиторий. Возвращает False, если уже отслеживается."""
        key = full_name.lower()
        async with self._lock:
            if key in self._repos:
                return False
            self._repos[key] = TrackedRepo(
                full_name=full_name, last_release_id=last_release_id
            )
            self._save_sync()
            return True

    async def remove(self, full_name: str) -> bool:
        key = full_name.lower()
        async with self._lock:
            if key not in self._repos:
                return False
            del self._repos[key]
            self._save_sync()
            return True

    async def set_last_release_id(self, full_name: str, release_id: int | None) -> None:
        key = full_name.lower()
        async with self._lock:
            repo = self._repos.get(key)
            if repo is None:
                return
            repo.last_release_id = release_id
            self._save_sync()
