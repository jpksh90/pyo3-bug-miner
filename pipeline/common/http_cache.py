"""Persistent HTTP cache for the GitHub SDK: conditional requests (ETag / If-None-Match).

githubkit sends `Cache-Control: no-cache`, so every request is revalidated with the server; an unchanged resource
answers `304 Not Modified`, which GitHub does not count against the rate limit, and the body comes from this cache.
Storage is a SQLite file (hishel), safe to share between the stage worker threads and between runs.
"""
from __future__ import annotations

from pathlib import Path
from typing import NoReturn

from githubkit.cache import MemCacheStrategy
from githubkit.exception import CacheUnsupportedError
from hishel import SqliteStorage


class _KeepOpenSqliteStorage(SqliteStorage):
    """githubkit closes the HTTP client (and with it the storage) after every request; the cache must outlive that."""

    def close(self) -> None:  # noqa: D102
        return None

    def force_close(self) -> None:
        super().close()


class DiskCacheStrategy(MemCacheStrategy):
    """githubkit cache strategy whose HTTP response cache lives in a file instead of memory."""

    def __init__(self, path: str | Path, max_size_bytes: int | None = None):
        super().__init__()
        self.path = Path(path)
        self.max_size_bytes = max_size_bytes
        self._disk: _KeepOpenSqliteStorage | None = None

    def get_hishel_storage(self) -> _KeepOpenSqliteStorage:
        if self._disk is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._disk = _KeepOpenSqliteStorage(database_path=self.path, max_size=self.max_size_bytes)
        return self._disk

    async def get_async_hishel_storage(self) -> NoReturn:
        raise CacheUnsupportedError("the disk cache strategy is sync only")
