import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from threading_traps import main, scan_file, scan_text  # noqa: E402
from threading_traps.cli import RULES  # noqa: E402


def codes(source):
    return [f.code for f in scan_text(source)]


def run_cli(argv, stdin_text=None):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        if stdin_text is None:
            rc = main(argv)
        else:
            with mock.patch.object(sys, "stdin",
                                   io.StringIO(stdin_text)):
                rc = main(argv)
    return rc, out.getvalue(), err.getvalue()


class SyntaxErrorRule(unittest.TestCase):
    def test_unparseable(self):
        self.assertIn("syntax-error", codes("def broken(:\n"))

    def test_parseable_clean(self):
        self.assertEqual([], codes("x = 1\n"))

    def test_syntax_error_is_error(self):
        findings = scan_text("def broken(:\n")
        self.assertEqual("error", findings[0].severity)

    def test_empty_source_clean(self):
        self.assertEqual([], codes(""))


class TargetCalled(unittest.TestCase):
    def test_target_called(self):
        src = ("import threading\n"
               "t = threading.Thread(target=export())\n"
               "t.start()\n")
        self.assertIn("thread-target-called", codes(src))

    def test_target_called_with_args(self):
        src = "t = Thread(target=export('q3.pdf'))\nt.start()\n"
        self.assertIn("thread-target-called", codes(src))

    def test_target_plain_ok(self):
        src = ("import threading\n"
               "t = threading.Thread(target=export, "
               "args=('q3.pdf',))\nt.start()\nt.join(5)\n")
        self.assertNotIn("thread-target-called", codes(src))

    def test_target_lambda_ok(self):
        src = "t = Thread(target=lambda: export())\nt.start()\n"
        self.assertNotIn("thread-target-called", codes(src))

    def test_target_partial_ok(self):
        src = ("from functools import partial\n"
               "t = Thread(target=partial(export, 'x'))\n"
               "t.start()\n")
        self.assertNotIn("thread-target-called", codes(src))

    def test_target_method_ok(self):
        src = "t = Thread(target=self.export)\nt.start()\n"
        self.assertNotIn("thread-target-called", codes(src))

    def test_target_positional_called(self):
        src = "t = Thread(None, export())\nt.start()\n"
        self.assertIn("thread-target-called", codes(src))

    def test_timer_target_called(self):
        src = "t = Timer(5, export())\nt.start()\nt.cancel()\n"
        self.assertIn("thread-target-called", codes(src))

    def test_from_import_thread(self):
        src = ("from threading import Thread\n"
               "t = Thread(target=export())\nt.start()\n")
        self.assertIn("thread-target-called", codes(src))

    def test_aliased_module(self):
        src = ("import threading as th\n"
               "t = th.Thread(target=export())\nt.start()\n")
        self.assertIn("thread-target-called", codes(src))


class ThreadArgs(unittest.TestCase):
    def test_args_string(self):
        src = "t = Thread(target=export, args='q3.pdf')\n" \
              "t.start()\n"
        self.assertIn("thread-args-string", codes(src))

    def test_args_bytes(self):
        src = "t = Thread(target=export, args=b'q3')\nt.start()\n"
        self.assertIn("thread-args-string", codes(src))

    def test_args_tuple_ok(self):
        src = "t = Thread(target=export, args=('q3',))\n" \
              "t.start()\n"
        self.assertNotIn("thread-args-string", codes(src))
        self.assertNotIn("thread-args-not-tuple", codes(src))

    def test_args_list(self):
        src = "t = Thread(target=export, args=['q3'])\n" \
              "t.start()\n"
        self.assertIn("thread-args-not-tuple", codes(src))

    def test_args_scalar(self):
        src = "t = Thread(target=export, args=5)\nt.start()\n"
        self.assertIn("thread-args-not-tuple", codes(src))

    def test_args_dict(self):
        src = "t = Thread(target=export, args={'a': 1})\n" \
              "t.start()\n"
        self.assertIn("thread-args-not-tuple", codes(src))

    def test_args_variable_ok(self):
        src = "t = Thread(target=export, args=payload)\n" \
              "t.start()\n"
        self.assertNotIn("thread-args-not-tuple", codes(src))
        self.assertNotIn("thread-args-string", codes(src))

    def test_args_positional_string(self):
        src = "t = Thread(None, export, 'q3')\nt.start()\n"
        self.assertIn("thread-args-string", codes(src))

    def test_no_args_ok(self):
        src = "t = Thread(target=export)\nt.start()\n"
        self.assertNotIn("thread-args-not-tuple", codes(src))


class RunInsteadOfStart(unittest.TestCase):
    def test_run_on_thread_var(self):
        src = ("import threading\n"
               "t = threading.Thread(target=export)\n"
               "t.run()\n")
        self.assertIn("thread-run-instead-of-start", codes(src))

    def test_run_chained(self):
        src = "Thread(target=export).run()\n"
        self.assertIn("thread-run-instead-of-start", codes(src))

    def test_start_ok(self):
        src = "t = Thread(target=export)\nt.start()\n"
        self.assertNotIn("thread-run-instead-of-start",
                         codes(src))

    def test_run_on_unknown_ok(self):
        self.assertNotIn("thread-run-instead-of-start",
                         codes("job.run()\n"))

    def test_self_run_ok(self):
        src = ("class W:\n"
               "    def go(self):\n"
               "        self.run()\n")
        self.assertNotIn("thread-run-instead-of-start",
                         codes(src))


class StartTwiceAndNeverStarted(unittest.TestCase):
    def test_start_twice(self):
        src = "t = Thread(target=export)\nt.start()\nt.start()\n"
        self.assertIn("thread-start-twice", codes(src))

    def test_start_once_ok(self):
        src = "t = Thread(target=export)\nt.start()\n"
        self.assertNotIn("thread-start-twice", codes(src))

    def test_two_threads_each_start_ok(self):
        src = ("a = Thread(target=export)\n"
               "b = Thread(target=export)\n"
               "a.start()\nb.start()\n")
        self.assertNotIn("thread-start-twice", codes(src))

    def test_never_started(self):
        src = "t = Thread(target=export)\nprint('hi')\n"
        self.assertIn("thread-never-started", codes(src))

    def test_started_ok(self):
        src = "t = Thread(target=export)\nt.start()\n"
        self.assertNotIn("thread-never-started", codes(src))

    def test_returned_thread_ok(self):
        src = ("def make():\n"
               "    t = Thread(target=export)\n"
               "    return t\n")
        self.assertNotIn("thread-never-started", codes(src))

    def test_passed_thread_ok(self):
        src = ("t = Thread(target=export)\n"
               "register(t)\n")
        self.assertNotIn("thread-never-started", codes(src))

    def test_timer_never_started(self):
        src = "t = Timer(5, export)\nprint('hi')\n"
        self.assertIn("thread-never-started", codes(src))


class JoinTimeout(unittest.TestCase):
    def test_join_no_timeout(self):
        src = "t = Thread(target=export)\nt.start()\nt.join()\n"
        self.assertIn("join-without-timeout", codes(src))

    def test_join_timeout_kw_ok(self):
        src = ("t = Thread(target=export)\nt.start()\n"
               "t.join(timeout=5)\n")
        self.assertNotIn("join-without-timeout", codes(src))

    def test_join_timeout_positional_ok(self):
        src = "t = Thread(target=export)\nt.start()\nt.join(5)\n"
        self.assertNotIn("join-without-timeout", codes(src))

    def test_join_is_info(self):
        src = "t = Thread(target=export)\nt.start()\nt.join()\n"
        sev = [f.severity for f in scan_text(src)
               if f.code == "join-without-timeout"]
        self.assertEqual(["info"], sev)

    def test_path_join_ok(self):
        self.assertNotIn("join-without-timeout",
                         codes("import os\nos.path.join(a, b)\n"))

    def test_queue_join_not_thread_join(self):
        src = ("import queue\n"
               "jobs = queue.Queue(maxsize=10)\n"
               "jobs.join()\n")
        self.assertNotIn("join-without-timeout", codes(src))


class DaemonRules(unittest.TestCase):
    def test_daemon_after_start(self):
        src = ("t = Thread(target=export)\nt.start()\n"
               "t.daemon = True\n")
        self.assertIn("daemon-set-after-start", codes(src))

    def test_daemon_before_start_ok(self):
        src = ("t = Thread(target=export)\nt.daemon = True\n"
               "t.start()\n")
        self.assertNotIn("daemon-set-after-start", codes(src))

    def test_setdaemon_after_start(self):
        src = ("t = Thread(target=export)\nt.start()\n"
               "t.setDaemon(True)\n")
        self.assertIn("daemon-set-after-start", codes(src))

    def test_daemon_ctor_no_join(self):
        src = ("t = Thread(target=export, daemon=True)\n"
               "t.start()\n")
        self.assertIn("daemon-thread-no-join", codes(src))

    def test_daemon_ctor_joined_ok(self):
        src = ("t = Thread(target=export, daemon=True)\n"
               "t.start()\nt.join(5)\n")
        self.assertNotIn("daemon-thread-no-join", codes(src))

    def test_non_daemon_no_finding(self):
        src = "t = Thread(target=export)\nt.start()\n"
        self.assertNotIn("daemon-thread-no-join", codes(src))


class LockRules(unittest.TestCase):
    def test_acquire_without_release(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    lock.acquire()\n    work()\n")
        self.assertIn("lock-acquire-without-release", codes(src))

    def test_acquire_with_release_ok(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    lock.acquire()\n"
               "    try:\n        work()\n"
               "    finally:\n        lock.release()\n")
        self.assertNotIn("lock-acquire-without-release",
                         codes(src))

    def test_with_lock_ok(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    with lock:\n        work()\n")
        self.assertEqual([], codes(src))

    def test_reacquire_plain_lock(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    lock.acquire()\n"
               "    lock.acquire()\n    lock.release()\n")
        self.assertIn("lock-reacquire-deadlock", codes(src))

    def test_reacquire_rlock_ok(self):
        src = ("import threading\nlock = threading.RLock()\n"
               "def f():\n    lock.acquire()\n"
               "    lock.acquire()\n    lock.release()\n"
               "    lock.release()\n")
        self.assertNotIn("lock-reacquire-deadlock", codes(src))

    def test_nested_with_plain_lock(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    with lock:\n"
               "        with lock:\n            work()\n")
        self.assertIn("lock-reacquire-deadlock", codes(src))

    def test_nested_with_rlock_ok(self):
        src = ("import threading\nlock = threading.RLock()\n"
               "def f():\n    with lock:\n"
               "        with lock:\n            work()\n")
        self.assertNotIn("lock-reacquire-deadlock", codes(src))

    def test_nested_with_different_locks_ok(self):
        src = ("import threading\n"
               "a_lock = threading.Lock()\n"
               "b_lock = threading.Lock()\n"
               "def f():\n    with a_lock:\n"
               "        with b_lock:\n            work()\n")
        self.assertNotIn("lock-reacquire-deadlock", codes(src))

    def test_acquire_blocking_false_ignored(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n    lock.acquire(blocking=False)\n"
               "    work()\n    lock.release()\n")
        self.assertIn("lock-acquire-result-ignored", codes(src))

    def test_acquire_timeout_ignored(self):
        src = ("lock = Lock()\n"
               "lock.acquire(timeout=1)\nlock.release()\n")
        self.assertIn("lock-acquire-result-ignored", codes(src))

    def test_acquire_result_checked_ok(self):
        src = ("import threading\nlock = threading.Lock()\n"
               "def f():\n"
               "    if lock.acquire(blocking=False):\n"
               "        work()\n        lock.release()\n")
        self.assertNotIn("lock-acquire-result-ignored",
                         codes(src))

    def test_plain_acquire_bare_ok(self):
        src = ("lock = Lock()\nlock.acquire()\n"
               "work()\nlock.release()\n")
        self.assertNotIn("lock-acquire-result-ignored",
                         codes(src))


class ThreadLocalRules(unittest.TestCase):
    def test_local_as_dict(self):
        src = ("import threading\ntls = threading.local()\n"
               "tls['user'] = 'rex'\n")
        self.assertIn("thread-local-as-dict", codes(src))

    def test_local_attribute_ok(self):
        src = ("import threading\ntls = threading.local()\n"
               "tls.user = 'rex'\nprint(tls.user)\n")
        self.assertNotIn("thread-local-as-dict", codes(src))

    def test_dict_subscript_ok(self):
        src = "cache = {}\ncache['user'] = 'rex'\n"
        self.assertNotIn("thread-local-as-dict", codes(src))

    def test_local_created_in_function(self):
        src = ("import threading\n"
               "def f():\n"
               "    state = threading.local()\n"
               "    state.count = 0\n"
               "    return state.count\n")
        self.assertIn("thread-local-created-in-function",
                      codes(src))

    def test_local_at_module_ok(self):
        src = ("import threading\nstate = threading.local()\n"
               "def f():\n    state.count = 0\n")
        self.assertNotIn("thread-local-created-in-function",
                         codes(src))

    def test_local_on_self_ok(self):
        src = ("import threading\n"
               "class C:\n"
               "    def __init__(self):\n"
               "        self.state = threading.local()\n")
        self.assertNotIn("thread-local-created-in-function",
                         codes(src))


class SharedStateRules(unittest.TestCase):
    def test_shared_list_mutated(self):
        src = ("import threading\nresults = []\n"
               "def worker():\n    results.append(1)\n"
               "t = threading.Thread(target=worker)\n"
               "t.start()\n")
        self.assertIn("shared-mutable-state", codes(src))

    def test_shared_dict_subscript(self):
        src = ("import threading\ncache = {}\n"
               "def worker():\n    cache['k'] = 1\n")
        self.assertIn("shared-mutable-state", codes(src))

    def test_local_list_ok(self):
        src = ("import threading\n"
               "def worker():\n    results = []\n"
               "    results.append(1)\n"
               "    return results\n")
        self.assertNotIn("shared-mutable-state", codes(src))

    def test_module_mutation_at_module_ok(self):
        src = "import threading\nresults = []\nresults.append(1)\n"
        self.assertNotIn("shared-mutable-state", codes(src))

    def test_no_threading_no_shared_finding(self):
        src = ("results = []\n"
               "def f():\n    results.append(1)\n")
        self.assertNotIn("shared-mutable-state", codes(src))

    def test_mutable_default(self):
        src = ("import threading\n"
               "def worker(cache={}):\n    return cache\n")
        self.assertIn("mutable-default-argument", codes(src))

    def test_mutable_default_list(self):
        src = ("import threading\n"
               "def worker(items=[]):\n    return items\n")
        self.assertIn("mutable-default-argument", codes(src))

    def test_none_default_ok(self):
        src = ("import threading\n"
               "def worker(cache=None):\n"
               "    cache = {} if cache is None else cache\n"
               "    return cache\n")
        self.assertNotIn("mutable-default-argument", codes(src))

    def test_mutable_default_without_threading_ok(self):
        src = "def f(cache={}):\n    return cache\n"
        self.assertNotIn("mutable-default-argument", codes(src))


class SleepPolling(unittest.TestCase):
    def test_poll_event(self):
        src = ("import time, threading\n"
               "done_event = threading.Event()\n"
               "while not done_event.is_set():\n"
               "    time.sleep(0.1)\n")
        self.assertIn("sleep-polling", codes(src))

    def test_poll_queue_empty(self):
        src = ("import time\n"
               "while jobs_queue.empty():\n"
               "    time.sleep(0.5)\n")
        self.assertIn("sleep-polling", codes(src))

    def test_heartbeat_sleep_ok(self):
        src = ("import time\n"
               "while True:\n    time.sleep(60)\n"
               "    heartbeat()\n")
        # No condition check / if: a plain periodic loop.
        self.assertNotIn("sleep-polling", codes(src))

    def test_sleep_outside_loop_ok(self):
        src = "import time\ntime.sleep(1)\n"
        self.assertNotIn("sleep-polling", codes(src))

    def test_event_wait_ok(self):
        src = ("import threading\n"
               "done_event = threading.Event()\n"
               "done_event.wait(timeout=30)\n")
        self.assertNotIn("sleep-polling", codes(src))


class EventRules(unittest.TestCase):
    def test_event_wait_no_timeout(self):
        src = ("import threading\n"
               "done_event = threading.Event()\n"
               "done_event.wait()\n")
        self.assertIn("event-wait-without-timeout", codes(src))

    def test_event_wait_timeout_ok(self):
        src = ("import threading\n"
               "done_event = threading.Event()\n"
               "done_event.wait(timeout=5)\n")
        self.assertNotIn("event-wait-without-timeout",
                         codes(src))

    def test_event_set_then_clear(self):
        src = ("import threading\n"
               "done_event = threading.Event()\n"
               "def f():\n    done_event.set()\n"
               "    done_event.clear()\n")
        self.assertIn("event-set-then-clear", codes(src))

    def test_event_clear_then_set_ok(self):
        src = ("import threading\n"
               "done_event = threading.Event()\n"
               "def f():\n    done_event.clear()\n"
               "    done_event.set()\n")
        self.assertNotIn("event-set-then-clear", codes(src))

    def test_condition_wait_not_event_wait(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "with cond:\n"
               "    while not ready:\n"
               "        cond.wait()\n")
        self.assertNotIn("event-wait-without-timeout",
                         codes(src))


class ConditionRules(unittest.TestCase):
    def test_wait_without_loop(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "with cond:\n    cond.wait()\n")
        self.assertIn("condition-wait-without-loop", codes(src))

    def test_wait_in_while_ok(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "with cond:\n"
               "    while not ready:\n"
               "        cond.wait()\n")
        self.assertNotIn("condition-wait-without-loop",
                         codes(src))

    def test_wait_in_if_flagged(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "with cond:\n"
               "    if not ready:\n        cond.wait()\n")
        self.assertIn("condition-wait-without-loop", codes(src))

    def test_notify_without_lock(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "def f():\n    cond.notify_all()\n")
        self.assertIn("condition-notify-without-lock",
                      codes(src))

    def test_notify_with_lock_ok(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "def f():\n    with cond:\n"
               "        cond.notify_all()\n")
        self.assertNotIn("condition-notify-without-lock",
                         codes(src))

    def test_notify_after_acquire_ok(self):
        src = ("import threading\n"
               "cond = threading.Condition()\n"
               "def f():\n    cond.acquire()\n"
               "    cond.notify()\n    cond.release()\n")
        self.assertNotIn("condition-notify-without-lock",
                         codes(src))


class BarrierSemaphoreQueue(unittest.TestCase):
    def test_barrier_zero(self):
        src = "import threading\nb = threading.Barrier(0)\n"
        self.assertIn("barrier-invalid-parties", codes(src))

    def test_barrier_negative(self):
        src = "b = Barrier(parties=-2)\n"
        self.assertIn("barrier-invalid-parties", codes(src))

    def test_barrier_positive_ok(self):
        src = "import threading\nb = threading.Barrier(4)\n"
        self.assertNotIn("barrier-invalid-parties", codes(src))

    def test_barrier_variable_ok(self):
        src = "b = Barrier(len(workers))\n"
        self.assertNotIn("barrier-invalid-parties", codes(src))

    def test_semaphore_over_release(self):
        src = ("import threading\n"
               "slots = threading.Semaphore(4)\n"
               "slots.release()\nslots.release()\n")
        self.assertIn("semaphore-over-release", codes(src))

    def test_semaphore_paired_ok(self):
        src = ("import threading\n"
               "slots = threading.Semaphore(4)\n"
               "slots.acquire()\nwork()\nslots.release()\n")
        self.assertNotIn("semaphore-over-release", codes(src))

    def test_semaphore_with_ok(self):
        src = ("import threading\n"
               "slots = threading.BoundedSemaphore(4)\n"
               "with slots:\n    work()\n")
        self.assertNotIn("semaphore-over-release", codes(src))

    def test_queue_unbounded(self):
        src = "import queue\njobs = queue.Queue()\n"
        self.assertIn("queue-unbounded", codes(src))

    def test_queue_maxsize_zero_unbounded(self):
        src = "import queue\njobs = queue.Queue(maxsize=0)\n"
        self.assertIn("queue-unbounded", codes(src))

    def test_queue_bounded_ok(self):
        src = "import queue\njobs = queue.Queue(maxsize=100)\n"
        self.assertNotIn("queue-unbounded", codes(src))

    def test_queue_positional_maxsize_ok(self):
        src = "import queue\njobs = queue.Queue(100)\n"
        self.assertNotIn("queue-unbounded", codes(src))

    def test_task_done_without_join(self):
        src = ("import queue\njobs = queue.Queue(maxsize=10)\n"
               "item = jobs.get()\njobs.task_done()\n")
        self.assertIn("queue-task-done-mismatch", codes(src))

    def test_join_without_task_done(self):
        src = ("import queue\njobs = queue.Queue(maxsize=10)\n"
               "jobs.put(1)\njobs.join()\n")
        self.assertIn("queue-task-done-mismatch", codes(src))

    def test_task_done_and_join_ok(self):
        src = ("import queue\njobs = queue.Queue(maxsize=10)\n"
               "def worker():\n    item = jobs.get()\n"
               "    jobs.task_done()\n"
               "jobs.join()\n")
        self.assertNotIn("queue-task-done-mismatch", codes(src))


class ExecutorRules(unittest.TestCase):
    def test_submit_unchecked(self):
        src = ("from concurrent.futures import "
               "ThreadPoolExecutor\n"
               "with ThreadPoolExecutor() as pool:\n"
               "    pool.submit(send_receipt, order)\n")
        self.assertIn("executor-submit-unchecked", codes(src))

    def test_submit_assigned_ok(self):
        src = ("from concurrent.futures import "
               "ThreadPoolExecutor\n"
               "with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(send_receipt, order)\n"
               "    future.result(timeout=5)\n")
        self.assertNotIn("executor-submit-unchecked",
                         codes(src))

    def test_submit_callback_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    pool.submit(send).add_done_callback(log)\n")
        self.assertNotIn("executor-submit-unchecked",
                         codes(src))

    def test_map_unconsumed_bare(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    pool.map(send, orders)\n")
        self.assertIn("executor-map-unconsumed", codes(src))

    def test_map_assigned_never_read(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    results = pool.map(send, orders)\n"
               "    print('done')\n")
        self.assertIn("executor-map-unconsumed", codes(src))

    def test_map_list_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    results = list(pool.map(send, orders))\n"
               "    print(results)\n")
        self.assertNotIn("executor-map-unconsumed", codes(src))

    def test_map_iterated_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    for result in pool.map(send, orders):\n"
               "        print(result)\n")
        self.assertNotIn("executor-map-unconsumed", codes(src))

    def test_shutdown_wait_false(self):
        src = ("pool = ThreadPoolExecutor()\n"
               "pool.shutdown(wait=False)\n")
        self.assertIn("executor-shutdown-wait-false",
                      codes(src))

    def test_shutdown_wait_true_ok(self):
        src = ("pool = ThreadPoolExecutor()\n"
               "pool.shutdown(wait=True)\n")
        self.assertNotIn("executor-shutdown-wait-false",
                         codes(src))
        self.assertNotIn("executor-never-shutdown", codes(src))

    def test_executor_never_shutdown(self):
        src = ("pool = ThreadPoolExecutor()\n"
               "future = pool.submit(send)\n"
               "future.result(timeout=5)\n")
        self.assertIn("executor-never-shutdown", codes(src))

    def test_executor_with_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(send)\n"
               "    future.result(timeout=5)\n")
        self.assertNotIn("executor-never-shutdown", codes(src))

    def test_executor_returned_ok(self):
        src = ("def make():\n"
               "    pool = ThreadPoolExecutor()\n"
               "    return pool\n")
        self.assertNotIn("executor-never-shutdown", codes(src))

    def test_result_no_timeout(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(send)\n"
               "    future.result()\n")
        self.assertIn("future-result-without-timeout",
                      codes(src))

    def test_result_timeout_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(send)\n"
               "    future.result(timeout=5)\n")
        self.assertNotIn("future-result-without-timeout",
                         codes(src))

    def test_result_chained_no_timeout(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    pool.submit(send).result()\n")
        self.assertIn("future-result-without-timeout",
                      codes(src))

    def test_as_completed_no_timeout(self):
        src = ("from concurrent.futures import as_completed\n"
               "for f in as_completed(futures):\n"
               "    print(f)\n")
        self.assertIn("as-completed-without-timeout",
                      codes(src))

    def test_as_completed_timeout_ok(self):
        src = ("from concurrent.futures import as_completed\n"
               "for f in as_completed(futures, timeout=30):\n"
               "    print(f)\n")
        self.assertNotIn("as-completed-without-timeout",
                         codes(src))

    def test_cpu_bound_pool(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(hash_passwords, users)\n"
               "    future.result(timeout=5)\n")
        self.assertIn("cpu-bound-thread-pool", codes(src))

    def test_io_bound_pool_ok(self):
        src = ("with ThreadPoolExecutor() as pool:\n"
               "    future = pool.submit(fetch_url, url)\n"
               "    future.result(timeout=5)\n")
        self.assertNotIn("cpu-bound-thread-pool", codes(src))


class ForkSignalTimerName(unittest.TestCase):
    def test_fork_after_threads(self):
        src = ("import os, threading\n"
               "t = threading.Thread(target=work)\n"
               "t.start()\nos.fork()\n")
        self.assertIn("fork-after-threads", codes(src))

    def test_fork_without_threads_ok(self):
        src = "import os\npid = os.fork()\n"
        self.assertNotIn("fork-after-threads", codes(src))

    def test_signal_in_target(self):
        src = ("import signal, threading\n"
               "def worker():\n"
               "    signal.signal(signal.SIGTERM, handler)\n"
               "t = threading.Thread(target=worker)\n"
               "t.start()\n")
        self.assertIn("signal-handler-in-thread", codes(src))

    def test_signal_at_module_ok(self):
        src = ("import signal\n"
               "signal.signal(signal.SIGTERM, handler)\n")
        self.assertNotIn("signal-handler-in-thread", codes(src))

    def test_signal_in_main_ok(self):
        src = ("import signal\n"
               "def main():\n"
               "    signal.signal(signal.SIGTERM, handler)\n")
        self.assertNotIn("signal-handler-in-thread", codes(src))

    def test_timer_never_cancelled(self):
        src = ("import threading\n"
               "expiry = threading.Timer(30, expire)\n"
               "expiry.start()\n")
        self.assertIn("timer-never-cancelled", codes(src))

    def test_timer_cancelled_ok(self):
        src = ("import threading\n"
               "expiry = threading.Timer(30, expire)\n"
               "expiry.start()\nexpiry.cancel()\n")
        self.assertNotIn("timer-never-cancelled", codes(src))

    def test_current_thread_name_check(self):
        src = ("import threading\n"
               "if threading.current_thread().name == "
               "'MainThread':\n    print('main')\n")
        self.assertIn("current-thread-name-check", codes(src))

    def test_current_thread_identity_ok(self):
        src = ("import threading\n"
               "if threading.current_thread() is "
               "threading.main_thread():\n"
               "    print('main')\n")
        self.assertNotIn("current-thread-name-check", codes(src))

    def test_thread_name_logging_ok(self):
        src = ("import threading\n"
               "name = threading.current_thread().name\n"
               "print(name)\n")
        self.assertNotIn("current-thread-name-check", codes(src))


class CleanCode(unittest.TestCase):
    def test_clean_threading_module(self):
        src = (
            "import queue\n"
            "import threading\n"
            "from concurrent.futures import "
            "ThreadPoolExecutor\n"
            "\n"
            "jobs = queue.Queue(maxsize=100)\n"
            "lock = threading.Lock()\n"
            "done_event = threading.Event()\n"
            "state = threading.local()\n"
            "\n"
            "def worker(item):\n"
            "    state.item = item\n"
            "    with lock:\n"
            "        print(item)\n"
            "    jobs.task_done()\n"
            "\n"
            "def main():\n"
            "    t = threading.Thread(target=worker, "
            "args=(1,))\n"
            "    t.start()\n"
            "    t.join(timeout=10)\n"
            "    done_event.wait(timeout=10)\n"
            "    jobs.join()\n"
            "    with ThreadPoolExecutor() as pool:\n"
            "        future = pool.submit(worker, 2)\n"
            "        future.result(timeout=10)\n")
        self.assertEqual([], codes(src))


class Cli(unittest.TestCase):
    def test_cli_clean_file_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ok.py")
            with open(path, "w") as fh:
                fh.write("x = 1\n")
            rc, out, err = run_cli([path])
        self.assertEqual(0, rc)
        self.assertIn("0 error(s)", out)

    def test_cli_warning_exit_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.py")
            with open(path, "w") as fh:
                fh.write("t = Thread(target=export())\n"
                         "t.start()\n")
            rc, out, err = run_cli([path])
        self.assertEqual(1, rc)
        self.assertIn("thread-target-called", out)

    def test_cli_info_only_exit_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "info.py")
            with open(path, "w") as fh:
                fh.write("import queue\njobs = queue.Queue()\n")
            rc, out, err = run_cli([path])
        self.assertEqual(0, rc)
        self.assertIn("queue-unbounded", out)

    def test_cli_missing_file_exit_2(self):
        rc, out, err = run_cli(["/nonexistent/nope.py"])
        self.assertEqual(2, rc)
        self.assertIn("no such file", err)

    def test_cli_stdin(self):
        rc, out, err = run_cli(
            ["-"], stdin_text="t = Thread(target=export())\n"
                              "t.start()\n")
        self.assertEqual(1, rc)
        self.assertIn("<stdin>:1:", out)

    def test_cli_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.py")
            with open(path, "w") as fh:
                fh.write("t = Thread(target=export())\n"
                         "t.start()\n")
            rc, out, err = run_cli(["--format", "json", path])
        self.assertEqual(1, rc)
        payload = json.loads(out)
        self.assertEqual(1, payload["files"])
        self.assertEqual("thread-target-called",
                         payload["findings"][0]["code"])
        self.assertEqual(1, payload["summary"]["error"])

    def test_cli_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "a.py"), "w") as fh:
                fh.write("x = 1\n")
            with open(os.path.join(tmp, "b.py"), "w") as fh:
                fh.write("t = Thread(target=export())\n"
                         "t.start()\n")
            with open(os.path.join(tmp, "c.txt"), "w") as fh:
                fh.write("t = Thread(target=export())\n")
            rc, out, err = run_cli([tmp])
        self.assertEqual(1, rc)
        self.assertIn("2 file(s)", out)

    def test_cli_no_paths_exit_2(self):
        with self.assertRaises(SystemExit) as ctx:
            run_cli([])
        self.assertEqual(2, ctx.exception.code)

    def test_scan_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bad.py")
            with open(path, "w") as fh:
                fh.write("def broken(:\n")
            findings = scan_file(path)
        self.assertEqual("syntax-error", findings[0].code)
        self.assertEqual(path, findings[0].file)

    def test_findings_sorted_by_line(self):
        src = ("t = Thread(target=export, args='x')\n"
               "t.start()\nt.start()\n")
        lines = [f.line for f in scan_text(src)]
        self.assertEqual(sorted(lines), lines)

    def test_all_rules_documented_ids_unique(self):
        self.assertEqual(len(RULES), len(set(RULES)))
        self.assertGreaterEqual(len(RULES), 28)

    def test_example_file_triggers_many_rules(self):
        path = os.path.join(os.path.dirname(__file__), "..",
                            "examples", "worker_pool.py")
        findings = scan_file(path)
        found = {f.code for f in findings}
        self.assertGreaterEqual(len(found), 30)
        self.assertNotIn("syntax-error", found)


if __name__ == "__main__":
    unittest.main()
