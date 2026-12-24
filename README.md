# threading-traps

The bug report said the export "just never happened". No
exception, no log line, nothing in the thread dump either,
because there was no second thread. `Thread(target=export())`
called `export` right there on the main thread, during
construction, and handed `Thread` its return value, usually
`None`, as the target. Starting that thread ran nothing at
all, very successfully. The retry worker had the mirror-image
problem: `worker.run()` instead of `worker.start()`, so the
"background" job blocked the request handler for forty
seconds. And the shutdown path joined a thread with no
timeout, so one stuck worker turned a deploy into a hang that
only `kill -9` ended.

The quieter versions are worse, because nothing raises where
you can see it. `args="report.pdf"` passes one argument per
character. A plain `Lock` acquired twice by the same thread
deadlocks against itself, where an `RLock` would have been
fine. `condition.wait()` outside a predicate loop wakes up on
a spurious notify and reads state that is not ready yet.
`executor.submit(send_receipt, order)` as a bare statement
throws the future away, so the exception inside
`send_receipt` is stored in an object nobody ever looks at.
`executor.map(...)` that nobody iterates delivers neither
results nor exceptions. A `time.sleep(0.1)` polling loop wakes
up ten times a second to check a flag that an `Event` would
have announced the moment it changed. A daemon thread that
nobody joins gets killed mid-write when the main thread
exits, and "it usually finishes in time" is the only thing
protecting its work.

threading-traps parses Python source with the standard
library `ast` module and flags the shapes that produce those
bugs, explaining in plain English what actually happens at
runtime and what to do instead -- pass the callable, not its
result; `with lock:` instead of acquire/release by hand; a
timeout on `join`/`result`/`wait` so a stuck thread is a log
line instead of a hung process; keep the future `submit`
returns. Point it at files, a directory, or stdin.
Standard-library Python 3.9+, no dependencies, and it never
imports or executes the code it scans.

It is a focused trap-finder, not a type checker or a linter.
It does not know your types or where your values came from;
it knows names and literal shapes. A variable assigned from
`threading.Lock()` (or called `lock`, or `self.lock`) gets
lock rules, a variable called `x` mostly does not, and
`Thread(target=export, args=("q3.pdf",))`,
`target=partial(export, path)`, `with lock:`, and
`future.result(timeout=5)` are left alone because all of
those are fine.

It's not on PyPI. Install it from GitHub:

```bash
pip install git+https://github.com/Doooo4love/threading-traps
threading-traps worker_pool.py
```

Or clone it and run from the checkout:

```bash
git clone https://github.com/Doooo4love/threading-traps
cd threading-traps
python3 -m threading_traps worker_pool.py
```

## What it looks like

There's a deliberately trap-laden worker script in
`examples/`. Checking it (output trimmed) gives:

```console
$ threading-traps examples/worker_pool.py
...
examples/worker_pool.py:80: error thread-target-called: target=export_report(...) calls the function right now, on this thread, and passes its return value (usually None) as the thread target: the work runs synchronously during construction, start() then runs nothing, and no exception tells you. Pass the callable itself, target=export_report, and its arguments separately: args=(...)
...
examples/worker_pool.py:84: error thread-args-string: args='q3.pdf' is a string, and Thread unpacks args with *args: the target gets one argument per character ('q', '3', '.', 'p'), which either raises TypeError about argument count or, worse, fits by accident and runs on single letters. Wrap it: args=('q3.pdf',)
...
examples/worker_pool.py:89: warning thread-run-instead-of-start: listed.run() runs the target synchronously on the current thread -- no new thread is created, the caller blocks for the whole job, and exceptions propagate as if it were a plain function call, which is exactly why this passes tests and then serialises production. Call start() to actually spawn the thread; run() is the method the thread machinery calls for you
...
examples/worker_pool.py:113: warning executor-map-unconsumed: pool.map(...) result never consumed: map returns an iterator, results (and exceptions) are only delivered as you iterate, and an unconsumed iterator means failures vanish and you have no point where the work is known to be done. Wrap it in list() or iterate it, ideally with timeout= so one hung item does not block the rest forever
...
threading-traps: 1 file(s), 6 error(s), 26 warning(s), 8 info
```

## Usage

```bash
threading-traps worker_pool.py            # one file
threading-traps a.py b.py                 # several
threading-traps src/                      # a directory: *.py, recursively
threading-traps - < worker_pool.py        # stdin
threading-traps --format json worker_pool.py  # machine-readable findings
```

Findings print as `file:line: severity rule-id: explanation`,
followed by a one-line summary. Exit codes: 0 if everything
is clean (info findings don't count), 1 if any warning or
error trap was found, 2 for usage problems and unreadable
files. That makes it easy to drop into CI or a pre-commit
hook. A file that does not parse is reported as a
`syntax-error` finding rather than silently skipped.
Directory scans skip `.git`, `__pycache__`, `venv`/`.venv`
and friends.

## What it checks

| Rule | Severity | What it catches |
| --- | --- | --- |
| `syntax-error` | error | The file does not parse, so nothing in it was scanned; reported instead of skipped |
| `thread-target-called` | error | `Thread(target=export())`: the function runs immediately on the current thread and its return value (usually `None`) becomes the target, so `start()` runs nothing. `target=partial(...)` and lambdas are fine |
| `thread-args-string` | error | `args="report.pdf"`: Thread unpacks with `*args`, so the target gets one argument per character. `args=("report.pdf",)` |
| `thread-args-not-tuple` | warning/error | `args=[...]` (mutable, possibly shared), `args=5` (TypeError inside the new thread, printed and swallowed), or a dict/set unpacked in key order. Pass a tuple |
| `thread-run-instead-of-start` | warning | `worker.run()` or `Thread(...).run()`: runs synchronously on the caller, no new thread, which is why it passes tests and serialises production. `start()` is the call you want |
| `thread-start-twice` | error | The same thread variable `start()`ed twice in one scope: the second call raises `RuntimeError: threads can only be started once`, usually on a retry path. Make a fresh Thread per run |
| `thread-never-started` | warning | A `Thread`/`Timer` assigned to a variable that is never started, returned, or handed off: constructing it does nothing, so the work silently never happens |
| `join-without-timeout` | info | `thread.join()` with no timeout: one deadlocked or I/O-stuck worker hangs shutdown forever. `join(timeout=...)` plus `is_alive()` turns it into a log line |
| `daemon-set-after-start` | error | `t.daemon = True` or `t.setDaemon(...)` after `t.start()`: raises `RuntimeError: cannot set daemon status of active thread`. Pass `daemon=True` to the constructor |
| `daemon-thread-no-join` | info | `daemon=True` thread nobody joins: killed abruptly at interpreter exit, mid-write, `finally` blocks included. Join it during shutdown if the work matters |
| `lock-acquire-without-release` | warning | `lock.acquire()` with no `release()` in the same function: an exception or early return leaves the lock held forever and every other thread blocks with no error. `with lock:` releases on every path |
| `lock-reacquire-deadlock` | warning | A plain `Lock` acquired twice by the same thread (two `acquire()`s with no release between, or nested `with lock:`): self-deadlock, no error, no timeout. `RLock` is the re-entrant one |
| `lock-acquire-result-ignored` | warning | Bare `lock.acquire(blocking=False)` or with a timeout, result ignored: when contended it returns `False` and the code below runs without the lock it thinks it holds |
| `thread-local-as-dict` | error | `tls["user"] = ...`: `threading.local` is not a dict and raises `TypeError` when subscripted. It uses attributes, one set per thread: `tls.user = ...` |
| `thread-local-created-in-function` | warning | `threading.local()` built inside a function and kept in a local variable: every call gets a fresh, empty namespace, so no per-thread state is actually kept. Create it once at module level or on `self` |
| `shared-mutable-state` | warning | A module-level list/dict/set mutated inside a function in a file that uses threading: append-then-check and read-modify-write sequences race across threads. Guard the whole sequence with a lock, hand results back through a queue, or merge per-thread objects at join time |
| `mutable-default-argument` | warning | `def worker(cache={})` in threading code: the default is created once and shared by every call and every thread running it. Default to `None` and build a fresh one inside |
| `sleep-polling` | warning | A `while` loop that checks a flag/queue and `time.sleep()`s: reacts late or burns wakeups, and shutdown waits out the nap. Block on `event.wait()`, `queue.get()`, or `condition.wait()` instead |
| `event-wait-without-timeout` | info | `event.wait()` with no timeout: if the setter died or took an early return, nothing ever wakes this up and nothing logs why |
| `event-set-then-clear` | warning | `event.set()` then `event.clear()` in the same function: waiters not yet scheduled can miss the signal entirely and wait for one that already came and went. Prefer a fresh Event per round, a queue, or a Condition predicate |
| `condition-wait-without-loop` | warning | `condition.wait()` outside a `while` predicate loop: spurious wakeups and `notify_all` wake waiters whose predicate is still false, so they read unready state. Loop on the predicate or use `wait_for()` |
| `condition-notify-without-lock` | warning | `condition.notify()`/`notify_all()` without holding the condition's lock: the state change and notify are not atomic, so a waiter can check, miss the notify, and sleep on a condition that is already true |
| `barrier-invalid-parties` | error | `Barrier(0)` or a negative party count: raises `ValueError` at construction. Guard the empty-workers case before building it |
| `semaphore-over-release` | warning | `release()` called more times than `acquire()` in the file: a plain `Semaphore` silently inflates its count and the limit stops existing; `BoundedSemaphore` at least raises |
| `queue-unbounded` | info | `queue.Queue()` with no `maxsize` (or `maxsize=0`): producers that outrun consumers fill memory until the OOM killer arrives, and backpressure never happens |
| `queue-task-done-mismatch` | warning | `task_done()` with no `queue.join()` anywhere (completion never waited on), or `queue.join()` with no `task_done()` (join blocks forever even after every item is processed) |
| `executor-submit-unchecked` | warning | Bare `pool.submit(...)`: the discarded Future is the only place the task's exception goes, so failures vanish. Keep it and call `result()` or `add_done_callback` |
| `executor-map-unconsumed` | warning | `pool.map(...)` never iterated (bare statement, or assigned and never read): results and exceptions are only delivered on iteration |
| `executor-shutdown-wait-false` | warning | `pool.shutdown(wait=False)`: returns while queued work keeps running, so the process can exit with work half-done and its exceptions unseen |
| `executor-never-shutdown` | warning | A `ThreadPoolExecutor` neither used as a context manager nor shut down: non-daemon workers hold the interpreter open at exit and repeated creation leaks threads |
| `future-result-without-timeout` | info | `future.result()` with no timeout: one hung task hangs the caller with no way to tell slow from dead |
| `as-completed-without-timeout` | info | `as_completed(...)` with no timeout: one hung future blocks the loop and finished results sit unprocessed behind it |
| `fork-after-threads` | warning | `os.fork()` in a file that starts threads: the child inherits only the calling thread, so locks held by other threads stay locked forever in the child. Fork first, use `spawn`, or reinitialise via `os.register_at_fork` |
| `signal-handler-in-thread` | warning | `signal.signal()` inside a thread target (or a `*worker*`/`*thread*` function): handlers can only be installed from the main thread and always run there. Install at startup and set an Event workers wait on |
| `cpu-bound-thread-pool` | info | A CPU-flavoured name (`hash_passwords`, `compress_*`, `render_*`) submitted to a `ThreadPoolExecutor`: threads share the GIL, so pure-Python computation does not parallelise. `ProcessPoolExecutor` is the CPU tool |
| `timer-never-cancelled` | info | A started `Timer` with no `cancel()` anywhere: it fires even if the thing it guarded already finished, which is how "session expired" fires after logout |
| `current-thread-name-check` | warning | `current_thread().name == "MainThread"`: names are labels, not identity, and any thread can be created with that name. Compare identity with `threading.main_thread()`, or pass an explicit flag |

## What it is not

It is not a concurrency framework, a deadlock detector, or a
substitute for reading the `threading` and
`concurrent.futures` docs. It will not tell you whether your
lock ordering is consistent, whether your queue sizes are
right, or whether threads were the right tool in the first
place. It finds the places where the code silently runs on
the wrong thread, drops the work, swallows the exception, or
blocks forever with no error, and explains what each one
costs.

## Limitations

Honest ones, so you know where the edges are:

- Detection is name- and shape-based only. It never imports
  or executes scanned code, has no types and no dataflow,
  and follows no imports into other files. Variables
  assigned from `threading.Thread`/`Lock`/`Event`/
  `Condition`/`Semaphore`/`Barrier`/`local`,
  `ThreadPoolExecutor`, or `queue.Queue` in the same file
  (including `import threading as th` and from-imports, and
  `self.lock`-style attributes) get the matching rules, as
  do conventionally named receivers like `lock`,
  `done_event`, `pool`, and `jobs_queue`. A lock hiding
  behind a name like `x`, or built by a factory in another
  module, is mostly invisible, and a non-lock object that
  happens to be called `lock` can draw a finding you have
  to dismiss by eye.
- Whole-file, order-by-line reasoning, no scopes beyond the
  enclosing function and no branch analysis.
  `thread-start-twice` counts textual `start()` calls in one
  function, so two calls in alternative branches are
  flagged even though only one runs, and a `start()` inside
  a loop is not. `lock-acquire-without-release` pairs by
  function, so acquire-in-one-method/release-in-another
  (a legitimate, if fragile, pattern) is flagged.
  `semaphore-over-release` and `queue-task-done-mismatch`
  count across the whole file, so pairing split across
  files can produce false alarms or hide real ones.
- Only literal shapes are second-guessed. A target, args
  tuple, timeout, party count, or maxsize that arrives
  through a variable or `**kwargs` is accepted as
  deliberate (`args=payload`, `Barrier(len(workers))`,
  `join(timeout)`) even if the value is wrong in another
  file. `thread-target-called` cannot tell a factory that
  returns a callable from the classic bug, so
  `target=make_worker()` is flagged with that caveat in the
  message; `functools.partial` is recognised and left
  alone.
- Heuristics are labelled as such by severity. The info
  rules (`join-without-timeout`, `queue-unbounded`,
  `daemon-thread-no-join`, `cpu-bound-thread-pool`,
  `timer-never-cancelled`, and friends) describe shapes
  that are often fine and sometimes the whole bug; they do
  not affect the exit code. `cpu-bound-thread-pool` judges
  by function name only, so `hash_passwords` that shells
  out to a C library releasing the GIL is a false alarm,
  and a CPU-bound function called `process` is missed.
  `shared-mutable-state` fires once per variable per
  function and cannot see the lock you hold around the
  mutation; treat it as a prompt to show the guarding,
  not a verdict.
- Some traps are not reliably detectable by shape and are
  not attempted: lock-ordering deadlocks between two locks,
  a worker that never checks its stop event, exceptions in
  a `Thread` target (they print to stderr and the thread
  dies; nothing in the shape says whether anyone reads
  stderr), `Thread` subclasses that forget
  `super().__init__()`, or a `Barrier` whose parties never
  all arrive. `signal-handler-in-thread` only fires for
  functions passed as a target in the same file or named
  like workers.
- `asyncio`, `multiprocessing` (beyond the fork shape), and
  third-party executors are not covered; the rules are
  built around `threading`, `queue`, and
  `concurrent.futures.ThreadPoolExecutor`.
- Only `*.py` files are picked up when scanning a
  directory. Notebooks and templates have to be extracted
  first -- or piped in through stdin.

## Contributing

Issues and pull requests are welcome. A new rule needs a
positive and a negative test, a stable rule id, and a
message that explains the actual runtime behavior -- what
happens, on which thread, and when -- plus the fix. Rules
that would fire on ordinary code that merely mentions a
thread will be asked to narrow themselves by name or shape
first; keeping false positives low is the whole point.

## Development

```bash
python3 -m unittest discover -s tests -v
# or, if you have pytest:
python3 -m pytest tests/
```

MIT licensed.
