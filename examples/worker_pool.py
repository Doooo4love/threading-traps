"""Nightly report workers -- deliberately trap-laden, do not copy.

Every function here threads in a way that looks fine in testing
and bites later: the export that ran on the main thread during
construction, the future nobody checked, the shutdown that
hangs. Run threading-traps on this file to see each one
explained.
"""

import os
import queue
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

results = []
cache = {}
lock = threading.Lock()
done_event = threading.Event()
ready_condition = threading.Condition()
slots = threading.Semaphore(4)
barrier = threading.Barrier(0)
jobs = queue.Queue()
tls = threading.local()


def export_report(path):
    results.append(path)


def hash_passwords(users):
    return [hash(u) for u in users]


def worker(cache={}):
    # Shared module-level state, mutated from worker threads.
    results.append("done")
    cache["last"] = time.time()
    tls["user"] = "nobody"
    # Polling instead of blocking on the event.
    while not done_event.is_set():
        time.sleep(0.1)
    # Bare wait: spurious wakeups read unready state.
    with ready_condition:
        ready_condition.wait()
    # Notify without holding the condition's lock.
    ready_condition.notify_all()
    # Result ignored: may run without the lock.
    lock.acquire(blocking=False)
    lock.release()
    # Plain Lock taken twice by the same thread.
    lock.acquire()
    lock.acquire()
    lock.release()
    # Semaphore released more often than acquired.
    slots.release()
    slots.release()
    # Signal handler installed from a worker thread.
    signal.signal(signal.SIGTERM, lambda *a: None)
    # Queue bookkeeping with no join anywhere.
    item = jobs.get()
    jobs.task_done()
    return item


def hold_forever():
    # Acquired, never released: everyone else blocks forever.
    lock.acquire()


def make_local():
    local_state = threading.local()
    local_state.count = 0
    return local_state.count


def main():
    # target called immediately; args unpacks per character.
    exporter = threading.Thread(target=export_report("q3.pdf"))
    exporter.start()
    exporter.start()
    exporter.daemon = True
    named = threading.Thread(target=export_report,
                             args="q3.pdf")
    named.start()
    listed = threading.Thread(target=export_report,
                              args=["q3.pdf"])
    listed.run()
    # Constructed, never started, work silently never happens.
    forgotten = threading.Thread(target=worker)
    # Daemon thread nobody joins; killed mid-write at exit.
    background = threading.Thread(target=worker, daemon=True)
    background.start()
    # No timeout: one stuck worker hangs shutdown forever.
    exporter.join()
    done_event.wait()
    done_event.set()
    done_event.clear()
    if threading.current_thread().name == "MainThread":
        print("main")
    # Timer that fires even after the session ends.
    expiry = threading.Timer(30.0, export_report,
                             args=("expired",))
    expiry.start()
    # Fork after threads have started.
    os.fork()

    pool = ThreadPoolExecutor(max_workers=8)
    # Future thrown away: exceptions vanish.
    pool.submit(export_report, "receipt.pdf")
    # CPU-bound work on a thread pool; iterator never consumed.
    pool.map(hash_passwords, [["a"], ["b"]])
    future = pool.submit(export_report, "invoice.pdf")
    future.result()
    futures = [pool.submit(export_report, str(i))
               for i in range(3)]
    for done in as_completed(futures):
        print(done)
    # Returns immediately; queued work may be abandoned.
    pool.shutdown(wait=False)

    orphan_pool = ThreadPoolExecutor(max_workers=2)
    orphan_pool.submit(export_report, "orphan.pdf")


if __name__ == "__main__":
    main()
