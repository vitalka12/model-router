"""Synthetic load profile runner.

Callers supply a local workload callable; no network, provider or finance code
is used. Results are integer counters and nanosecond timings only.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import time

MAX_WORKERS = 64
MAX_REQUESTS = 100000


class LoadProfileError(ValueError):
    pass


def _integer(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise LoadProfileError("invalid " + name)
    return value


def run(workload, *, workers=1, limit=100):
    if not callable(workload):
        raise LoadProfileError("callable workload required")
    workers = _integer(workers, "workers", MAX_WORKERS)
    limit = _integer(limit, "request limit", MAX_REQUESTS)

    def invoke(index):
        begin = time.monotonic_ns()
        try:
            value = workload(index)
        except Exception:
            return "error", time.monotonic_ns() - begin
        duration = time.monotonic_ns() - begin
        if value is True:
            return "success", duration
        if value is False:
            return "refusal", duration
        return "error", duration

    started = time.monotonic_ns()
    durations = []
    successes = refusals = errors = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(invoke, index) for index in range(limit)]
        for future in as_completed(futures):
            kind, duration = future.result()
            durations.append(duration)
            if kind == "success":
                successes += 1
            elif kind == "refusal":
                refusals += 1
            else:
                errors += 1
    elapsed = time.monotonic_ns() - started
    durations.sort()
    count = len(durations)
    p95_index = min(count - 1, (95 * count + 99) // 100 - 1)
    return {
        "requests": limit,
        "workers": workers,
        "successes": successes,
        "refusals": refusals,
        "errors": errors,
        "elapsed_ns": elapsed,
        "min_ns": durations[0],
        "max_ns": durations[-1],
        "mean_ns": sum(durations) // count,
        "p95_ns": durations[p95_index],
        "execution_allowed": False,
    }
