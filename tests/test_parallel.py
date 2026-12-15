import threading
import time
from pathlib import Path

import httpx
import pytest

from pipeline.common import RepoCache
from pipeline.common.parallel import run_parallel
from pipeline.common.token_bucket import TokenBucket, TokenBucketThrottler
from tests import test_e2e_offline as e2e


def test_results_are_handled_on_the_calling_thread():
    main, seen = threading.current_thread(), []
    run_parallel(range(20), lambda x: (x * 2, threading.current_thread()), 4,
                 lambda item, res: seen.append((item, res[0], threading.current_thread() is main, res[1] is main)))
    assert sorted(s[0] for s in seen) == list(range(20))
    assert all(s[1] == s[0] * 2 and s[2] and not s[3] for s in seen)  # work off-thread, bookkeeping on-thread


def test_single_worker_runs_inline_in_order():
    order = []
    run_parallel([3, 1, 2], lambda x: order.append(("f", x, threading.current_thread().name)) or x, 1,
                 lambda item, res: order.append(("r", item)))
    assert [o[:2] for o in order] == [("f", 3), ("r", 3), ("f", 1), ("r", 1), ("f", 2), ("r", 2)]
    assert order[0][2] == threading.current_thread().name


def test_work_actually_overlaps():
    start = time.monotonic()
    run_parallel(range(8), lambda x: time.sleep(0.2), 8, lambda i, r: None)
    assert time.monotonic() - start < 0.8  # sequential would take 1.6s


def test_exception_propagates_and_stops_new_work():
    started = []

    def fn(x):
        started.append(x)
        if x == 0:
            raise RuntimeError("boom")
        time.sleep(0.05)

    with pytest.raises(RuntimeError, match="boom"):
        run_parallel(range(200), fn, 2, lambda i, r: None)
    assert len(started) < 200  # at most `workers` tasks in flight, so the queue is not drained after a failure


def test_repo_cache_is_safe_under_concurrent_use(cfg):
    cache = RepoCache(cfg)

    def work(i):
        for j in range(20):
            cache.put("stage2", f"o/r{i}-{j}", {"n": j})
            assert cache.get("stage2", f"o/r{i}-{j}") == {"n": j}

    run_parallel(range(8), work, 8, lambda i, r: None)
    assert cache.stats("stage2") == {"cache_hits": 160, "fresh_fetches": 160}
    assert len(RepoCache(cfg)._entries) == 160  # every append landed intact on disk


def test_throttler_caps_concurrent_requests():
    th = TokenBucketThrottler(TokenBucket(1000, 1000), active=False, max_concurrency=3)
    now = peak = 0
    lock = threading.Lock()
    req = httpx.Request("GET", "https://api.github.com/x")

    def work(_):
        nonlocal now, peak
        with th.acquire(req):
            with lock:
                now += 1
                peak = max(peak, now)
            time.sleep(0.02)
            with lock:
                now -= 1

    run_parallel(range(24), work, 12, lambda i, r: None)
    assert peak == 3


def _outputs(cfg):
    interim = Path(cfg["paths"]["interim_dir"])
    return {n: (interim / n).read_text() for n in ("repos.jsonl", "repos_excluded.jsonl", "candidates.jsonl",
                                                    "bugs_filtered.jsonl", "classified.jsonl")}


def test_parallel_and_sequential_runs_produce_identical_outputs(cfg, tmp_path):
    import copy

    def run(workers, sub):
        c = copy.deepcopy(cfg)
        for k in ("raw", "interim", "final"):
            c["paths"][f"{k}_dir"] = str(tmp_path / sub / k)
        c["cache"]["path"] = str(tmp_path / sub / "interim" / "repo_cache.jsonl")
        c["parallel"]["workers"] = {"stage1": workers, "stage2": workers, "stage4": workers}
        e2e.run_all(c)
        return _outputs(c)

    one, many = run(1, "seq"), run(6, "par")
    for name in one:
        # timestamps differ between runs; compare the rows with volatile fields removed
        strip = lambda text: [{k: v for k, v in __import__("json").loads(l).items()
                               if k not in ("date_mined", "cached_at", "classified_at")} for l in text.splitlines()]
        assert strip(one[name]) == strip(many[name]), name
