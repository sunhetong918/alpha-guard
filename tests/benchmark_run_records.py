"""Run with python -m ... or PYTHONPATH=. python tests/benchmark_run_records.py."""

import json
import statistics
import tempfile
import time
import tracemalloc
from datetime import timedelta
from pathlib import Path

from test_state import StateStore, T0, _valid_stock_run_detail


def benchmark(size: int = 50_000) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "benchmark.db"
        with StateStore(path) as store:
            detail = json.dumps(_valid_stock_run_detail())
            with store.connection as connection:
                connection.executemany(
                    """INSERT INTO run_log(job,status,started_at,finished_at,detail)
                       VALUES ('stock-scan:US','success',?,?,?)""",
                    (
                        (moment.isoformat(), moment.isoformat(), detail)
                        for moment in (T0 + timedelta(seconds=i) for i in range(size))
                    ),
                )
        with StateStore(path) as store:

            def measure() -> float:
                start = time.perf_counter()
                assert store.run_records(limit=1)[0]["id"] == size
                return (time.perf_counter() - start) * 1000

            cold = measure()
            samples = [measure() for _ in range(30)]
            tracemalloc.start()
            measure()
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            print(
                f"{size} rows, cold {cold:.2f} ms, median {statistics.median(samples):.2f} ms, "
                f"p95 {sorted(samples)[28]:.2f} ms, peak traced {peak / 1024:.1f} KiB"
            )


if __name__ == "__main__":
    benchmark()
