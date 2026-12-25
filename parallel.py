# SPDX-License-Identifier: GPL-3.0-only
import os
from concurrent.futures import ProcessPoolExecutor, as_completed

# A worker can hold about 1.5 GB.
MAX_WORKERS = 4


def run(calls, workers=None):
    """Results of calls, a list of (function, *args), in the order given; functions and arguments must be picklable."""
    calls = list(calls)
    if workers is None:
        workers = min(len(calls), os.cpu_count() or 1, MAX_WORKERS)
    if len(calls) <= 1 or workers <= 1:
        return [function(*args) for function, *args in calls]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(*call) for call in calls]
        try:
            for future in as_completed(futures):
                future.result()
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise
        return [future.result() for future in futures]
