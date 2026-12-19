"""The scheduler: `jobs` jobs, at most `parallel` at a time, and never two starts less than
`start_delay` seconds apart, so a run ramps up one job at a time instead of all at once.

That is all it does. It does not know what a job is: `run_job(number)` does the work and
returns a dict with an "ok" key. Jobs wait in a queue (see queues.py) and are numbered
from 1 in the order they were queued.

A job that ends is collected at once; only starts wait. Ctrl-C starts no new job and lets
the running ones end; a second Ctrl-C calls `on_abort`, which must make them end now.
`max_failures` failed jobs in a row also stop new starts, so a broken setup does not burn
through the whole queue.
"""
from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable

from swarm.queues import MemoryQueue, Queue


class Scheduler:
    def __init__(self, run_job: Callable[[int], dict], jobs: int = 10, parallel: int = 5,
                 start_delay: float = 60, queue: Queue | None = None, max_failures: int = 3,
                 on_result: Callable[[list[dict]], None] | None = None,
                 on_abort: Callable[[], None] | None = None) -> None:
        self.run_job = run_job
        self.jobs = jobs
        self.parallel = max(1, parallel)
        self.start_delay = max(0.0, start_delay)
        self.queue = queue if queue is not None else MemoryQueue()
        self.max_failures = max_failures
        self.on_result = on_result  # called with every result so far, each time a job ends
        self.on_abort = on_abort    # called on a second interrupt: stop the running jobs

    def run(self) -> list[dict]:
        """Run every job and return their results, in the order the jobs ended."""
        for number in range(1, self.jobs + 1):
            self.queue.put(number)
        running: dict = {}  # future -> job number
        results: list[dict] = []
        failed_in_a_row = 0
        stopping = False
        next_start = 0.0  # time.monotonic() before which no job starts

        def collect(future) -> None:
            nonlocal failed_in_a_row, stopping
            number = running[future]
            try:
                result = future.result()  # an interrupt here leaves the job in `running`
            except Exception as e:  # the job itself broke
                result = {"job": number, "ok": False, "error": repr(e)}
                print(f"[{number}] could not run: {e!r}", flush=True)
            del running[future]
            self.queue.done(number)
            results.append(result)
            if self.on_result:
                self.on_result(results)
            failed_in_a_row = 0 if result.get("ok") else failed_in_a_row + 1
            if failed_in_a_row >= self.max_failures and not stopping:
                stopping = True
                print(f"{failed_in_a_row} jobs failed in a row: no new job starts.", flush=True)

        with ThreadPoolExecutor(max_workers=self.parallel) as pool:
            try:
                while True:
                    while (not stopping and len(running) < self.parallel
                           and time.monotonic() >= next_start):
                        number = self.queue.get()
                        if number is None:
                            break
                        running[pool.submit(self.run_job, number)] = number
                        next_start = time.monotonic() + self.start_delay
                    more = not stopping and len(self.queue) > 0
                    if not running and not more:
                        break
                    # Sleep until a job ends or, if a slot is free, the next start is due.
                    due = (max(0.0, next_start - time.monotonic())
                           if more and len(running) < self.parallel else None)
                    if running:
                        finished, _ = wait(running, timeout=due, return_when=FIRST_COMPLETED)
                        for future in finished:
                            collect(future)
                    else:
                        time.sleep(due)
            except KeyboardInterrupt:
                print("Interrupted: no new job starts; waiting for the running ones to end "
                      "(interrupt again to stop them now).", flush=True)
                try:
                    for future in list(running):
                        collect(future)
                except KeyboardInterrupt:
                    print("Interrupted again: stopping the running jobs.", flush=True)
                    if self.on_abort:
                        self.on_abort()
                    for future in list(running):
                        collect(future)
        return results
