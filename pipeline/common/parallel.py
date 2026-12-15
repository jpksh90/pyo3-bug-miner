"""Run independent units of work on a thread pool; results are handled one at a time on the calling thread.

Workers only do I/O-bound fetching (GitHub, LLM). Everything that writes shared state (JSONL outputs, checkpoints)
runs in `on_result` on the caller's thread, so those files are never written concurrently and a crash leaves them
exactly as consistent as the sequential run did. `workers <= 1` runs inline with no threads at all.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")
R = TypeVar("R")


def run_parallel(items: Iterable[T], fn: Callable[[T], R], workers: int, on_result: Callable[[T, R], None]) -> None:
    """Call fn(item) for every item and on_result(item, result) as each finishes (completion order).

    An exception from `fn` is raised from here (after pending, not-yet-started work is cancelled)."""
    items = list(items)
    if workers <= 1 or len(items) <= 1:
        for it in items:
            on_result(it, fn(it))
        return
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pyo3miner") as pool:
        pending: dict[Any, T] = {}
        it = iter(items)

        def submit_next() -> bool:
            try:
                item = next(it)
            except StopIteration:
                return False
            pending[pool.submit(fn, item)] = item
            return True

        for _ in range(workers):  # keep at most `workers` tasks in flight so a failure cancels cheaply
            if not submit_next():
                break
        try:
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for f in done:
                    item = pending.pop(f)
                    on_result(item, f.result())
                    submit_next()
        except BaseException:
            for f in pending:
                f.cancel()
            raise
