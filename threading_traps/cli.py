"""Scan Python for threading mistakes that don't error.

The bug report said the export "just never happened". No
exception, no log line, nothing in the thread dump either --
because there was no second thread. ``Thread(target=export())``
called ``export`` right there on the main thread, during
construction, and handed ``Thread`` its return value, ``None``,
as the target. Starting that thread ran nothing at all, very
successfully. The retry worker had the mirror-image problem:
``worker.run()`` instead of ``worker.start()``, so the "background"
job blocked the request handler for forty seconds. And the
shutdown path joined a thread with no timeout, so one stuck
worker turned a deploy into a hang that only ``kill -9`` ended.

That is the family this tool hunts. ``args="report.pdf"`` passes
one argument per character. A plain ``Lock`` acquired twice by
the same thread deadlocks against itself, where an ``RLock``
would have been fine. ``condition.wait()`` outside a predicate
loop wakes up on a spurious notify and reads state that is not
ready yet. ``executor.submit(send_receipt, order)`` as a bare
statement throws the future away, so the exception inside
``send_receipt`` is stored in an object nobody ever looks at.
``executor.map(...)`` that nobody iterates submits nothing
anyone will ever see the result of -- actually it submits
lazily, so the work may not even start. ``time.sleep(0.1)`` in
a polling loop burns wakeups where ``event.wait()`` would have
slept until there was something to do.

threading-traps parses Python source with the standard library
``ast`` module and flags the shapes that produce those bugs,
explaining in plain English what actually happens at runtime
and what to do instead -- pass the callable, not its result;
``with lock:`` instead of acquire/release by hand; a timeout
on ``join``/``result``/``wait`` so a stuck thread is a log line
instead of a hung process; check the future ``submit`` returns.
It never imports or executes the code it scans, and it only
knows what names and literal shapes tell it: a variable assigned
from ``threading.Lock()`` (or called ``lock``) gets lock rules,
a variable called ``x`` mostly does not. Standard library
only, Python 3.9+.
"""

import argparse
import ast
import json
import os
import re
import sys
from typing import Dict, List, NamedTuple, Optional, Set

__version__ = "0.1.0"

SEVERITY_RANK = {"error": 0, "warning": 1, "info": 2}

# Every rule id this tool can emit, in roughly the order a
# reader meets them in the README table.
RULES = (
    "syntax-error",
    "thread-target-called",
    "thread-args-string",
    "thread-args-not-tuple",
    "thread-run-instead-of-start",
    "thread-start-twice",
    "thread-never-started",
    "join-without-timeout",
    "daemon-set-after-start",
    "daemon-thread-no-join",
    "lock-acquire-without-release",
    "lock-reacquire-deadlock",
    "lock-acquire-result-ignored",
    "thread-local-as-dict",
    "thread-local-created-in-function",
    "shared-mutable-state",
    "mutable-default-argument",
    "sleep-polling",
    "event-wait-without-timeout",
    "event-set-then-clear",
    "condition-wait-without-loop",
    "condition-notify-without-lock",
    "barrier-invalid-parties",
    "semaphore-over-release",
    "queue-unbounded",
    "queue-task-done-mismatch",
    "executor-submit-unchecked",
    "executor-map-unconsumed",
    "executor-shutdown-wait-false",
    "executor-never-shutdown",
    "future-result-without-timeout",
    "as-completed-without-timeout",
    "fork-after-threads",
    "signal-handler-in-thread",
    "cpu-bound-thread-pool",
    "timer-never-cancelled",
    "current-thread-name-check",
)


class Finding(NamedTuple):
    file: str
    line: int
    severity: str  # "error", "warning" or "info"
    code: str
    message: str

    def __str__(self):
        return "%s:%d: %s %s: %s" % (self.file, self.line,
                                     self.severity, self.code,
                                     self.message)

    def as_dict(self):
        return {"file": self.file, "line": self.line,
                "severity": self.severity, "code": self.code,
                "message": self.message}


# ------------------------------------------------------------------
# Name classification. Detection is name- and shape-based only:
# the tool has no types and follows no imports into other files,
# so it leans on assignments in the same file (``lock =
# threading.Lock()``) and on the names threading code
# conventionally uses (``lock``, ``done_event``, ``pool``).
# ------------------------------------------------------------------

THREAD_CTORS = {"Thread"}
TIMER_CTORS = {"Timer"}
LOCK_CTORS = {"Lock"}
RLOCK_CTORS = {"RLock"}
EVENT_CTORS = {"Event"}
CONDITION_CTORS = {"Condition"}
SEMAPHORE_CTORS = {"Semaphore", "BoundedSemaphore"}
BARRIER_CTORS = {"Barrier"}
LOCAL_CTORS = {"local"}
EXECUTOR_CTORS = {"ThreadPoolExecutor"}
QUEUE_CTORS = {"Queue", "PriorityQueue", "LifoQueue",
               "SimpleQueue"}
# Constructors whose result is a thread-like object that must be
# started to do anything.
ALL_CTORS = (THREAD_CTORS | TIMER_CTORS | LOCK_CTORS |
             RLOCK_CTORS | EVENT_CTORS | CONDITION_CTORS |
             SEMAPHORE_CTORS | BARRIER_CTORS | LOCAL_CTORS |
             EXECUTOR_CTORS | QUEUE_CTORS)

CPU_TOKENS = {"cpu", "compute", "hash", "encrypt", "decrypt",
              "compress", "decompress", "render", "crunch",
              "fibonacci", "prime", "matrix", "resize",
              "transcode", "checksum", "pbkdf2", "bcrypt",
              "scrypt", "factorial", "simulate"}
MUTATING_METHODS = {"append", "extend", "insert", "add",
                    "update", "pop", "remove", "clear",
                    "setdefault", "discard", "sort",
                    "reverse"}
SKIP_DIRS = {".git", "__pycache__", "venv", ".venv", ".tox",
             "node_modules", ".mypy_cache", ".pytest_cache"}


def _tokens(name):
    parts = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name or "")
    out = []
    for tok in re.split(r"[^A-Za-z]+", parts):
        tok = tok.lower()
        if not tok:
            continue
        if tok.endswith("ies") and len(tok) > 3:
            tok = tok[:-3] + "y"
        elif tok.endswith("s") and len(tok) > 3:
            tok = tok[:-1]
        out.append(tok)
    return out


def _num_literal(node):
    if isinstance(node, ast.Constant) and \
            isinstance(node.value, (int, float)) and \
            not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and \
            isinstance(node.op, ast.USub):
        inner = _num_literal(node.operand)
        if inner is not None:
            return -inner
    return None


def _call_name(node):
    """Dotted name of a call's function, e.g. 'threading.Thread'."""
    parts = []
    cur = node.func if isinstance(node, ast.Call) else node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _short_name(node):
    name = _call_name(node)
    if name:
        return name.rsplit(".", 1)[-1]
    func = node.func if isinstance(node, ast.Call) else node
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _receiver(node):
    """The object a method call is made on, or None."""
    if isinstance(node, ast.Call) and \
            isinstance(node.func, ast.Attribute):
        return node.func.value
    return None


def _expr_name(node):
    """Best-effort name for an expression: 'lock', 'self.pool'."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _expr_name(node.value)
        return (base + "." + node.attr) if base else node.attr
    return None


def _keyword(node, name):
    for kw in node.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_true(node):
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node):
    return isinstance(node, ast.Constant) and node.value is False


class _Scanner(ast.NodeVisitor):
    def __init__(self, text, filename):
        self.text = text
        self.filename = filename
        self.findings = []
        # Import aliases: local name -> what it really is.
        self.threading_modules = {"threading"}
        self.from_threading = {}    # Thread -> "Thread" etc.
        self.futures_modules = {"futures"}
        self.from_futures = {}      # ThreadPoolExecutor -> ...
        self.queue_modules = {"queue"}
        self.from_queue = {}
        self.time_modules = {"time"}
        self.os_modules = {"os"}
        self.signal_modules = {"signal"}
        self.imports_threading = False
        # Variables known to hold each kind of object, by the
        # dotted name they are reached through ('lock',
        # 'self.lock').
        self.thread_vars = set()
        self.timer_vars = set()
        self.lock_vars = set()      # plain Lock only
        self.rlock_vars = set()
        self.event_vars = set()
        self.condition_vars = set()
        self.semaphore_vars = set()
        self.barrier_vars = set()
        self.local_vars = set()
        self.executor_vars = set()
        self.queue_vars = set()
        self.future_vars = set()
        self.current_thread_vars = set()
        # Whole-file facts gathered in the prescan.
        self.target_functions = set()   # names passed as target
        self.module_mutables = {}       # name -> line
        self.escaped = set()   # vars returned / passed / stored
        self.name_loads = {}   # name -> count of Load uses
        self.has_thread_start = False
        # (scope, receiver, method) -> [lines], for whole-file
        # and same-scope pairing checks.
        self.method_calls = {}
        self.assignments = []  # (name, ctor, node, scope)
        self.with_executors = set()
        # Visitor context.
        self.function_stack = []   # names, innermost last
        self.while_depth = 0
        self.with_stack = []       # receiver names of with-items

    def add(self, node, severity, code, message):
        line = getattr(node, "lineno", 1) or 1
        self.findings.append(Finding(self.filename, line,
                                     severity, code, message))

    def add_at(self, line, severity, code, message):
        self.findings.append(Finding(self.filename, line,
                                     severity, code, message))

    def run(self):
        try:
            tree = ast.parse(self.text)
        except SyntaxError as exc:
            self.findings.append(Finding(
                self.filename, exc.lineno or 1, "error",
                "syntax-error",
                "file does not parse (%s), so nothing in it "
                "was scanned; fix the syntax error and run "
                "threading-traps again" % (exc.msg or exc)))
            return self.findings
        self._prescan(tree)
        self.visit(tree)
        self._whole_file_checks(tree)
        self.findings.sort(key=lambda f: (
            f.line, SEVERITY_RANK[f.severity], f.code))
        return self.findings

    # ----------------------------------------------------------
    # Prescan: imports, typed variables, whole-file facts.
    # ----------------------------------------------------------

    def _ctor_kind(self, node):
        """Classify a constructor call: 'Thread', 'Lock', ..."""
        if not isinstance(node, ast.Call):
            return None
        dotted = _call_name(node)
        short = _short_name(node)
        if dotted is None or short is None:
            return None
        root = dotted.split(".")[0]
        if "." not in dotted:
            # Bare name: only counts if from-imported, or if it
            # is a distinctive threading name. Thread/Lock/Event
            # are common enough in threading code that a bare
            # call with no import in sight is still most likely
            # the real thing; queue.Queue-style names need the
            # module or a from-import to avoid matching every
            # project's own Queue class.
            if dotted in self.from_threading:
                return self.from_threading[dotted]
            if dotted in self.from_futures:
                return self.from_futures[dotted]
            if dotted in self.from_queue:
                return self.from_queue[dotted]
            if short in (THREAD_CTORS | TIMER_CTORS | LOCK_CTORS |
                         RLOCK_CTORS | EVENT_CTORS |
                         CONDITION_CTORS | SEMAPHORE_CTORS |
                         BARRIER_CTORS | EXECUTOR_CTORS):
                return short
            return None
        if root in self.threading_modules and \
                short in ALL_CTORS:
            return short
        if root in self.futures_modules and \
                short in EXECUTOR_CTORS:
            return short
        if root in self.queue_modules and short in QUEUE_CTORS:
            return short
        # concurrent.futures.ThreadPoolExecutor and friends.
        if dotted.endswith("futures.ThreadPoolExecutor"):
            return "ThreadPoolExecutor"
        return None

    def _prescan(self, tree):
        # Parents, so checks can ask "is this call a bare
        # statement / a with-item / an assignment value".
        self.parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self.parents[child] = node
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._note_import(alias.name,
                                      alias.asname)
            elif isinstance(node, ast.ImportFrom):
                self._note_from_import(node)
        # Second pass now that aliases are known.
        self._prescan_body(tree, scope="<module>")

    def _note_import(self, name, asname):
        root = name.split(".")[0]
        local = asname or root
        if name == "threading":
            self.imports_threading = True
            self.threading_modules.add(local)
        elif name in ("concurrent.futures", "concurrent"):
            self.imports_threading = True
            if asname:
                self.futures_modules.add(asname)
        elif name == "queue":
            self.queue_modules.add(local)
        elif name == "time":
            self.time_modules.add(local)
        elif name == "os":
            self.os_modules.add(local)
        elif name == "signal":
            self.signal_modules.add(local)

    def _note_from_import(self, node):
        module = node.module or ""
        if module == "threading":
            self.imports_threading = True
            for alias in node.names:
                if alias.name in ALL_CTORS:
                    self.from_threading[alias.asname or
                                        alias.name] = alias.name
        elif module == "concurrent.futures":
            self.imports_threading = True
            for alias in node.names:
                if alias.name in EXECUTOR_CTORS or \
                        alias.name == "as_completed":
                    self.from_futures[alias.asname or
                                      alias.name] = alias.name
        elif module == "queue":
            for alias in node.names:
                if alias.name in QUEUE_CTORS:
                    self.from_queue[alias.asname or
                                    alias.name] = alias.name
        elif module == "time":
            for alias in node.names:
                if alias.name == "sleep":
                    self.from_threading.setdefault(
                        alias.asname or "sleep", "__sleep__")

    _VAR_SETS = None  # filled in _prescan_body via mapping

    def _var_set_for(self, kind):
        return {
            "Thread": self.thread_vars,
            "Timer": self.timer_vars,
            "Lock": self.lock_vars,
            "RLock": self.rlock_vars,
            "Event": self.event_vars,
            "Condition": self.condition_vars,
            "Semaphore": self.semaphore_vars,
            "BoundedSemaphore": self.semaphore_vars,
            "Barrier": self.barrier_vars,
            "local": self.local_vars,
            "ThreadPoolExecutor": self.executor_vars,
            "Queue": self.queue_vars,
            "PriorityQueue": self.queue_vars,
            "LifoQueue": self.queue_vars,
            "SimpleQueue": self.queue_vars,
        }.get(kind)

    def _prescan_body(self, node, scope):
        for child in ast.iter_child_nodes(node):
            child_scope = scope
            if isinstance(child, (ast.FunctionDef,
                                  ast.AsyncFunctionDef)):
                child_scope = child.name
            if isinstance(child, ast.Name) and \
                    isinstance(child.ctx, ast.Load):
                self.name_loads[child.id] = \
                    self.name_loads.get(child.id, 0) + 1
            if isinstance(child, ast.Return) and child.value:
                for sub in ast.walk(child.value):
                    name = _expr_name(sub)
                    if name:
                        self.escaped.add(name)
            if isinstance(child, ast.Call):
                self._prescan_call(child, scope)
            if isinstance(child, (ast.Assign, ast.AnnAssign)):
                self._prescan_assign(child, scope)
            if isinstance(child, ast.With):
                for item in child.items:
                    name = _expr_name(item.context_expr)
                    if name:
                        self.with_executors.add(name)
                    if isinstance(item.context_expr, ast.Call):
                        kind = self._ctor_kind(
                            item.context_expr)
                        if kind == "ThreadPoolExecutor" and \
                                item.optional_vars:
                            name = _expr_name(
                                item.optional_vars)
                            if name:
                                self.executor_vars.add(name)
                                self.with_executors.add(name)
            if isinstance(child, ast.Attribute) and \
                    isinstance(child.ctx, ast.Store):
                pass
            self._prescan_body(child, child_scope)

    def _prescan_assign(self, node, scope):
        value = node.value
        if value is None:
            return
        targets = node.targets if isinstance(node, ast.Assign) \
            else [node.target]
        kind = self._ctor_kind(value)
        for target in targets:
            name = _expr_name(target)
            if scope == "<module>" and name and \
                    "." not in name and \
                    self._is_mutable_literal(value):
                self.module_mutables[name] = node.lineno
            if not name:
                continue
            if kind:
                var_set = self._var_set_for(kind)
                if var_set is not None:
                    var_set.add(name)
                self.assignments.append((name, kind, value,
                                         scope))
            elif isinstance(value, ast.Call) and \
                    _short_name(value) == "submit":
                self.future_vars.add(name)
            elif isinstance(value, ast.Call) and \
                    _short_name(value) == "current_thread":
                self.current_thread_vars.add(name)

    def _is_mutable_literal(self, node):
        if isinstance(node, (ast.List, ast.Dict, ast.Set)):
            return True
        if isinstance(node, ast.Call) and \
                _short_name(node) in ("list", "dict", "set",
                                      "defaultdict",
                                      "OrderedDict",
                                      "Counter"):
            return True
        return False

    def _prescan_call(self, node, scope):
        # Escaped: passed as an argument to some other call.
        for arg in list(node.args) + [kw.value for kw in
                                      node.keywords]:
            name = _expr_name(arg)
            if name and isinstance(arg, (ast.Name,
                                         ast.Attribute)):
                # target=func etc. also lands here; that marks
                # function names escaped, which is harmless.
                self.escaped.add(name)
        short = _short_name(node)
        receiver = _receiver(node)
        recv_name = _expr_name(receiver) if receiver else None
        if recv_name and short:
            key = (scope, recv_name, short)
            self.method_calls.setdefault(key, []).append(
                node.lineno)
            if short == "start":
                self.has_thread_start = True
        # Thread(target=foo) / executor.submit(foo) targets.
        kind = self._ctor_kind(node)
        if kind in ("Thread", "Timer"):
            target = _keyword(node, "target")
            if target is None and len(node.args) >= 2:
                target = node.args[1]
            name = _expr_name(target) if target else None
            if name:
                self.target_functions.add(
                    name.rsplit(".", 1)[-1])
        if short in ("submit", "map") and node.args:
            name = _expr_name(node.args[0])
            if name:
                self.target_functions.add(
                    name.rsplit(".", 1)[-1])

    def _calls(self, receiver, method, scope=None):
        """Lines of receiver.method() calls (any scope or one)."""
        lines = []
        for (sc, recv, meth), found in \
                self.method_calls.items():
            if recv == receiver and meth == method and \
                    (scope is None or sc == scope):
                lines.extend(found)
        return sorted(lines)

    # ----------------------------------------------------------
    # Receiver classification by known assignment or by name.
    # ----------------------------------------------------------

    def _is_thread(self, name):
        if not name:
            return False
        if name in self.thread_vars or name in self.timer_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "thread" in toks or "worker" in toks

    def _is_lock(self, name):
        if not name:
            return False
        if name in self.lock_vars or name in self.rlock_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "lock" in toks or "mutex" in toks

    def _is_event(self, name):
        if not name:
            return False
        if name in self.event_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "event" in toks

    def _is_condition(self, name):
        if not name:
            return False
        if name in self.condition_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "condition" in toks or "cond" in toks

    def _is_semaphore(self, name):
        if not name:
            return False
        if name in self.semaphore_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "semaphore" in toks or "sem" in toks

    def _is_queue(self, name):
        if not name:
            return False
        if name in self.queue_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "queue" in toks

    def _is_executor(self, name):
        if not name:
            return False
        if name in self.executor_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "executor" in toks or "pool" in toks

    def _is_future(self, name):
        if not name:
            return False
        if name in self.future_vars:
            return True
        toks = _tokens(name.rsplit(".", 1)[-1])
        return "future" in toks or "fut" in toks

    def _scope(self):
        return self.function_stack[-1] if self.function_stack \
            else "<module>"

    # ----------------------------------------------------------
    # Visitor.
    # ----------------------------------------------------------

    def visit_FunctionDef(self, node):
        self._check_mutable_defaults(node)
        self.function_stack.append(node.name)
        self.generic_visit(node)
        self.function_stack.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_While(self, node):
        self._check_sleep_polling(node)
        self.while_depth += 1
        self.generic_visit(node)
        self.while_depth -= 1

    def visit_With(self, node):
        names = []
        for item in node.items:
            name = _expr_name(item.context_expr)
            if name:
                names.append(name)
                if name in self.with_stack and \
                        self._is_lock(name) and \
                        name not in self.rlock_vars:
                    self.add(
                        node, "warning",
                        "lock-reacquire-deadlock",
                        "nested 'with %s:' on a plain Lock: "
                        "the same thread already holds it, a "
                        "Lock cannot be acquired twice by one "
                        "thread, so this blocks forever "
                        "against itself with no error. Use "
                        "threading.RLock() if re-entry is "
                        "intended, or restructure so the "
                        "inner block does not take the lock "
                        "again" % name)
        self.with_stack.extend(names)
        self.generic_visit(node)
        for _ in names:
            self.with_stack.pop()

    def visit_Assign(self, node):
        for target in node.targets:
            self._check_daemon_assign(node, target)
            self._check_shared_mutable_store(node, target)
            self._check_local_subscript(target)
        self.generic_visit(node)

    def visit_AugAssign(self, node):
        self._check_shared_mutable_store(node, node.target)
        self.generic_visit(node)

    def visit_Delete(self, node):
        for target in node.targets:
            self._check_shared_mutable_store(node, target)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        self._check_local_subscript(node)
        self.generic_visit(node)

    def visit_Compare(self, node):
        self._check_current_thread_name(node)
        self.generic_visit(node)

    def visit_Call(self, node):
        self._check_call(node)
        self.generic_visit(node)

    # ----------------------------------------------------------
    # Individual checks.
    # ----------------------------------------------------------

    def _check_mutable_defaults(self, node):
        if not (self.imports_threading or
                node.name in self.target_functions):
            return
        defaults = list(node.args.defaults) + \
            [d for d in node.args.kw_defaults if d is not None]
        for default in defaults:
            if self._is_mutable_literal(default):
                self.add(
                    node, "warning", "mutable-default-argument",
                    "mutable default argument in %s(): the "
                    "list/dict/set is created once and shared "
                    "by every call, so threads running this "
                    "function mutate the same object and see "
                    "each other's leftovers -- entries from a "
                    "previous run, half-finished state, races "
                    "that only appear under load. Default to "
                    "None and create a fresh one inside: "
                    "def %s(cache=None): cache = {} if cache "
                    "is None else cache"
                    % (node.name, node.name))

    def _check_sleep_polling(self, node):
        sleeps = []
        checks = False
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                short = _short_name(sub)
                dotted = _call_name(sub) or ""
                if short == "sleep" and (
                        dotted.split(".")[0] in
                        self.time_modules or
                        self.from_threading.get(
                            dotted) == "__sleep__"):
                    sleeps.append(sub)
                if short in ("is_set", "empty", "full",
                             "qsize", "is_alive",
                             "active_count"):
                    checks = True
            if isinstance(sub, ast.If) and sub is not node:
                checks = True
        if not sleeps:
            return
        if isinstance(node.test, ast.Compare):
            checks = True
        if not checks:
            return
        for sleep in sleeps:
            self.add(
                sleep, "warning", "sleep-polling",
                "polling loop with time.sleep(): the thread "
                "wakes up on a timer to check whether "
                "anything changed, so it either reacts late "
                "(long sleep) or burns wakeups and contends "
                "for the GIL (short sleep), and shutdown "
                "has to wait out the current nap. Block on "
                "the thing itself instead: event.wait(), "
                "queue.get(), or condition.wait() return "
                "the moment there is work, and a timeout "
                "argument still lets you check periodically "
                "if you must")

    def _check_daemon_assign(self, node, target):
        if not (isinstance(target, ast.Attribute) and
                target.attr == "daemon"):
            return
        name = _expr_name(target.value)
        if not name or not self._is_thread(name):
            return
        starts = self._calls(name, "start", scope=self._scope())
        if starts and min(starts) < node.lineno:
            self.add(
                node, "error", "daemon-set-after-start",
                "%s.daemon assigned after %s.start(): Python "
                "raises RuntimeError ('cannot set daemon "
                "status of active thread') the moment this "
                "line runs, usually on a shutdown path that "
                "was never tested. Pass daemon=True to the "
                "Thread constructor, or set it before "
                "start()" % (name, name))

    def _is_shared_mutable(self, name):
        return name in self.module_mutables and \
            (self.imports_threading or
             self._scope() in self.target_functions)

    def _check_shared_mutable_store(self, node, target):
        if not self.function_stack:
            return
        base = target
        while isinstance(base, ast.Subscript):
            base = base.value
        if isinstance(target, ast.Subscript):
            name = _expr_name(base)
            if name and self._is_shared_mutable(name):
                self._add_shared_mutable(node, name)

    def _add_shared_mutable(self, node, name):
        key = (name, self._scope())
        seen = getattr(self, "_shared_seen", None)
        if seen is None:
            seen = self._shared_seen = set()
        if key in seen:
            return
        seen.add(key)
        self.add(
            node, "warning", "shared-mutable-state",
            "module-level %s mutated inside %s(): if more "
            "than one thread runs this, the mutations race -- "
            "append-then-check and read-modify-write "
            "sequences interleave, entries are lost or "
            "duplicated, and it works in every single-"
            "threaded test. Guard it with a Lock (held "
            "across the whole check-and-update, not just "
            "the append), hand results back through a "
            "queue.Queue, or give each thread its own "
            "object and merge at join time"
            % (name, self._scope()))

    def _check_local_subscript(self, node):
        if not isinstance(node, ast.Subscript):
            return
        name = _expr_name(node.value)
        if not name:
            return
        toks = _tokens(name.rsplit(".", 1)[-1])
        if name in self.local_vars or "local" in toks or \
                "tls" in toks:
            # One finding per line is enough.
            if any(f.line == node.lineno and
                   f.code == "thread-local-as-dict"
                   for f in self.findings):
                return
            self.add(
                node, "error", "thread-local-as-dict",
                "%s[...] subscripts a threading.local: it is "
                "not a dict, so this raises TypeError "
                "('threading._local' object is not "
                "subscriptable) when the line runs. "
                "threading.local uses attributes, one set "
                "per thread: %s.value = x, and read it back "
                "with getattr(%s, 'value', default) because "
                "a thread that never set it has no such "
                "attribute" % (name, name, name))

    def _check_current_thread_name(self, node):
        operands = [node.left] + list(node.comparators)
        for operand in operands:
            if not (isinstance(operand, ast.Attribute) and
                    operand.attr == "name"):
                continue
            base = operand.value
            is_current = False
            if isinstance(base, ast.Call) and \
                    _short_name(base) == "current_thread":
                is_current = True
            name = _expr_name(base)
            if name in self.current_thread_vars:
                is_current = True
            if not is_current:
                continue
            others = [o for o in operands if o is not operand]
            if any(isinstance(o, ast.Constant) and
                   isinstance(o.value, str) for o in others) or \
                    any(isinstance(o, (ast.Tuple, ast.List,
                                       ast.Set))
                        for o in others):
                self.add(
                    node, "warning",
                    "current-thread-name-check",
                    "comparing current_thread().name to a "
                    "string to decide what thread this is: "
                    "names are labels, not identity -- any "
                    "thread can be created with name="
                    "'MainThread', and a renamed worker "
                    "silently takes the wrong branch. Ask "
                    "the question directly: "
                    "threading.current_thread() is "
                    "threading.main_thread() for the main "
                    "thread, or pass an explicit flag/"
                    "argument to the target instead of "
                    "sniffing the name")
                return

    # -- constructor checks ------------------------------------

    def _check_thread_ctor(self, node, kind):
        target = _keyword(node, "target")
        if target is None and len(node.args) >= 2:
            target = node.args[1]
        if isinstance(target, ast.Call):
            called = _short_name(target)
            if called != "partial":
                self.add(
                    node, "error", "thread-target-called",
                    "target=%s(...) calls the function right "
                    "now, on this thread, and passes its "
                    "return value (usually None) as the "
                    "thread target: the work runs "
                    "synchronously during construction, "
                    "start() then runs nothing, and no "
                    "exception tells you. Pass the callable "
                    "itself, target=%s, and its arguments "
                    "separately: args=(...). If %s is a "
                    "factory that returns a callable, this "
                    "is fine -- but that is rare enough to "
                    "be worth a second look"
                    % (called or "func", called or "func",
                       called or "func"))
        args = _keyword(node, "args")
        if args is None and len(node.args) >= 3:
            args = node.args[2]
        if args is not None:
            if isinstance(args, ast.Constant) and \
                    isinstance(args.value, (str, bytes)):
                self.add(
                    node, "error", "thread-args-string",
                    "args=%r is a string, and Thread unpacks "
                    "args with *args: the target gets one "
                    "argument per character (%s), which "
                    "either raises TypeError about argument "
                    "count or, worse, fits by accident and "
                    "runs on single letters. Wrap it: "
                    "args=(%r,)"
                    % (args.value,
                       ", ".join(repr(c) for c in
                                 str(args.value)[:4]),
                       args.value))
            elif isinstance(args, ast.List):
                self.add(
                    node, "warning", "thread-args-not-tuple",
                    "args=[...] is a list: it happens to "
                    "unpack, but a list is mutable and often "
                    "shared, so another thread (or a later "
                    "loop iteration reusing the same list) "
                    "can change the arguments between "
                    "construction and start(). Use a tuple: "
                    "args=(...)")
            elif isinstance(args, ast.Constant) and \
                    args.value is not None:
                self.add(
                    node, "error", "thread-args-not-tuple",
                    "args=%r is not a tuple: Thread unpacks "
                    "args with *args when the thread starts, "
                    "so a non-iterable raises TypeError "
                    "inside the new thread, where it is "
                    "printed and swallowed rather than "
                    "propagating to the caller. Wrap it: "
                    "args=(%r,)" % (args.value, args.value))
            elif isinstance(args, (ast.Dict, ast.Set)):
                self.add(
                    node, "warning", "thread-args-not-tuple",
                    "args is a %s: unpacking it passes its "
                    "keys/elements in an order nobody "
                    "should rely on. Pass a tuple in "
                    "parameter order: args=(a, b)"
                    % type(args).__name__.lower())
        daemon = _keyword(node, "daemon")
        if _is_true(daemon):
            parent = self.parents.get(node)
            assigned = None
            if isinstance(parent, (ast.Assign, ast.AnnAssign)):
                targets = parent.targets if isinstance(
                    parent, ast.Assign) else [parent.target]
                if targets:
                    assigned = _expr_name(targets[0])
            joined = assigned and self._calls(assigned, "join")
            if not joined:
                self.add(
                    node, "info", "daemon-thread-no-join",
                    "daemon=True thread that is never joined: "
                    "daemon threads are killed abruptly when "
                    "the main thread exits -- mid-write, "
                    "mid-request, finally blocks and "
                    "buffered output included -- and nothing "
                    "waits for this one, so 'it usually "
                    "finishes in time' is the only thing "
                    "protecting its work. If the work "
                    "matters, join() it (with a timeout) "
                    "during shutdown; if it truly does not, "
                    "daemon=True is the right call and this "
                    "is just a note")

    def _check_barrier_ctor(self, node):
        parties = _keyword(node, "parties")
        if parties is None and node.args:
            parties = node.args[0]
        value = _num_literal(parties) if parties else None
        if value is not None and value <= 0:
            self.add(
                node, "error", "barrier-invalid-parties",
                "Barrier(parties=%s): a barrier needs at "
                "least 1 party, so this raises ValueError "
                "at construction. If the count comes from "
                "len(workers) and the list can be empty, "
                "guard that case before building the "
                "barrier -- and remember every party must "
                "actually call wait(), or the rest block "
                "at the barrier forever" % value)

    def _check_queue_ctor(self, node, kind):
        if kind == "SimpleQueue":
            return
        maxsize = _keyword(node, "maxsize")
        if maxsize is None and node.args:
            maxsize = node.args[0]
        value = _num_literal(maxsize) if maxsize else None
        if maxsize is None or value == 0:
            self.add(
                node, "info", "queue-unbounded",
                "%s with no maxsize is unbounded: if "
                "producers outrun consumers, the queue "
                "absorbs the difference in memory until "
                "the process is OOM-killed, and the "
                "backpressure that would have slowed the "
                "producers never happens. Pass maxsize=N "
                "so put() blocks (or raises Full) when "
                "consumers fall behind; unbounded is fine "
                "only when something else bounds the "
                "producer" % kind)

    def _check_local_ctor(self, node):
        if not self.function_stack:
            return
        parent = self.parents.get(node)
        # self.local = threading.local() in __init__ is the
        # normal per-instance pattern.
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = parent.targets if isinstance(
                parent, ast.Assign) else [parent.target]
            if targets and isinstance(targets[0],
                                      ast.Attribute):
                return
        if isinstance(parent, ast.Return):
            return
        self.add(
            node, "warning", "thread-local-created-in-function",
            "threading.local() created inside %s(): every "
            "call builds a brand-new local, so attributes "
            "set on it are invisible to the next call and "
            "to other functions -- each thread gets a fresh, "
            "empty namespace instead of its own persistent "
            "one, and the code reads as if state were being "
            "kept per thread when nothing is kept at all. "
            "Create it once at module level (or on self in "
            "__init__) and share that one object"
            % self._scope())

    # -- call dispatch ------------------------------------------

    def _check_call(self, node):
        kind = self._ctor_kind(node)
        if kind in ("Thread", "Timer"):
            self._check_thread_ctor(node, kind)
        elif kind == "Barrier":
            self._check_barrier_ctor(node)
        elif kind in QUEUE_CTORS:
            self._check_queue_ctor(node, kind)
        elif kind == "local":
            self._check_local_ctor(node)

        dotted = _call_name(node) or ""
        short = _short_name(node)
        receiver = _receiver(node)
        recv = _expr_name(receiver) if receiver else None
        parent = self.parents.get(node)
        bare = isinstance(parent, ast.Expr)

        # as_completed(...) without a timeout.
        if short == "as_completed" and (
                dotted.split(".")[0] in self.futures_modules or
                dotted in self.from_futures or
                "futures" in dotted):
            if _keyword(node, "timeout") is None and \
                    len(node.args) < 2:
                self.add(
                    node, "info", "as-completed-without-timeout",
                    "as_completed() with no timeout: one "
                    "hung future blocks this loop forever "
                    "and the results that did finish sit "
                    "unprocessed behind it. Pass timeout= "
                    "so a stuck task surfaces as a "
                    "TimeoutError you can log and act on, "
                    "instead of a process that simply stops "
                    "making progress")

        # os.fork() in a process that has started threads.
        if short == "fork" and \
                dotted.split(".")[0] in self.os_modules and \
                self.has_thread_start:
            self.add(
                node, "warning", "fork-after-threads",
                "os.fork() in a file that starts threads: "
                "the child process inherits only the "
                "calling thread, so any lock another "
                "thread held at fork time stays locked "
                "forever in the child, queues and events "
                "are left in whatever state they were in, "
                "and the first thing the child touches "
                "can deadlock with no error. Fork before "
                "starting threads, use the 'spawn' start "
                "method, or reinitialise shared state in "
                "the child via os.register_at_fork")

        # signal.signal() from a thread target.
        if short == "signal" and \
                dotted.split(".")[0] in self.signal_modules:
            scope = self._scope()
            toks = _tokens(scope)
            if scope in self.target_functions or \
                    "thread" in toks or "worker" in toks:
                self.add(
                    node, "warning",
                    "signal-handler-in-thread",
                    "signal.signal() inside %s(), which "
                    "runs on a worker thread: Python only "
                    "allows installing signal handlers from "
                    "the main thread, so this raises "
                    "ValueError ('signal only works in main "
                    "thread') when the worker reaches it -- "
                    "and even where it does not raise, "
                    "handlers always execute on the main "
                    "thread. Install handlers at startup on "
                    "the main thread and have them set an "
                    "Event the workers wait on" % scope)

        if receiver is None:
            return

        # Thread(...).run() / Thread(...).start() chains.
        recv_kind = self._ctor_kind(receiver) \
            if isinstance(receiver, ast.Call) else None

        if short == "run" and (recv_kind in ("Thread",
                                             "Timer") or
                               (recv and recv != "self" and
                                self._is_thread(recv))):
            self.add(
                node, "warning",
                "thread-run-instead-of-start",
                "%s.run() runs the target synchronously on "
                "the current thread -- no new thread is "
                "created, the caller blocks for the whole "
                "job, and exceptions propagate as if it "
                "were a plain function call, which is "
                "exactly why this passes tests and then "
                "serialises production. Call start() to "
                "actually spawn the thread; run() is the "
                "method the thread machinery calls for you"
                % (recv or "Thread(...)"))

        if short == "join" and recv and \
                self._is_thread(recv) and \
                not self._is_queue(recv):
            timeout = _keyword(node, "timeout")
            if timeout is None and not node.args:
                self.add(
                    node, "info", "join-without-timeout",
                    "%s.join() with no timeout: if that "
                    "thread deadlocks, waits on an event "
                    "that never gets set, or blocks on I/O "
                    "that never returns, this thread hangs "
                    "with it and shutdown never completes. "
                    "join(timeout=...) plus an is_alive() "
                    "check turns a stuck worker into a log "
                    "line and a decision instead of a "
                    "process only kill -9 can end" % recv)

        if short == "setDaemon" and recv and \
                self._is_thread(recv):
            starts = self._calls(recv, "start",
                                 scope=self._scope())
            if starts and min(starts) < node.lineno:
                self.add(
                    node, "error", "daemon-set-after-start",
                    "%s.setDaemon() after %s.start(): Python "
                    "raises RuntimeError ('cannot set "
                    "daemon status of active thread') when "
                    "this line runs. Pass daemon=True to "
                    "the Thread constructor instead"
                    % (recv, recv))

        # Lock acquire shapes.
        if short == "acquire" and recv and self._is_lock(recv):
            blocking = _keyword(node, "blocking")
            timeout = _keyword(node, "timeout")
            if bare and (_is_false(blocking) or
                         timeout is not None):
                self.add(
                    node, "warning",
                    "lock-acquire-result-ignored",
                    "%s.acquire(...) with blocking=False or "
                    "a timeout, result ignored: when the "
                    "lock is contended this returns False "
                    "and the code below runs without "
                    "holding the lock it thinks it holds, "
                    "racing whatever it was protecting. "
                    "Check the return value -- if not "
                    "%s.acquire(blocking=False): handle "
                    "the contended case -- or drop the "
                    "argument and block" % (recv, recv))

        # Shared mutable mutated through a method call.
        if short in MUTATING_METHODS and recv and \
                self.function_stack and \
                self._is_shared_mutable(recv):
            self._add_shared_mutable(node, recv)

        # Condition wait / notify.
        if recv and self._is_condition(recv):
            if short == "wait" and self.while_depth == 0:
                self.add(
                    node, "warning",
                    "condition-wait-without-loop",
                    "%s.wait() outside a while loop: "
                    "condition variables can wake up "
                    "spuriously, and notify_all wakes "
                    "waiters whose predicate is still "
                    "false, so code after a bare wait() "
                    "reads state that is not ready yet. "
                    "Loop on the predicate: with %s: while "
                    "not ready: %s.wait() -- or pass the "
                    "predicate to wait_for()"
                    % (recv, recv, recv))
            if short in ("notify", "notify_all"):
                held = recv in self.with_stack
                acquired = [ln for ln in
                            self._calls(recv, "acquire",
                                        scope=self._scope())
                            if ln < node.lineno]
                if not held and not acquired:
                    self.add(
                        node, "warning",
                        "condition-notify-without-lock",
                        "%s.%s() without holding the "
                        "condition's lock: the state change "
                        "and the notify are not atomic with "
                        "respect to waiters, so a waiter can "
                        "check the predicate, miss the "
                        "notify, and sleep forever on a "
                        "condition that is already true (and "
                        "with a plain Lock underneath, "
                        "notify without holding it raises "
                        "RuntimeError). Change the state and "
                        "notify inside 'with %s:'"
                        % (recv, short, recv))

        # Event wait without timeout (conditions handled
        # above; barrier waits are a different shape).
        if short == "wait" and recv and \
                self._is_event(recv) and \
                not self._is_condition(recv):
            if _keyword(node, "timeout") is None and \
                    not node.args:
                self.add(
                    node, "info",
                    "event-wait-without-timeout",
                    "%s.wait() with no timeout: if the "
                    "thread that was supposed to set this "
                    "event died, took an early return, or "
                    "is itself waiting on this thread, "
                    "nothing ever wakes this up and there "
                    "is no log line to say so. wait(timeout="
                    "...) in a loop, or at least once with "
                    "a generous timeout and a log on False, "
                    "makes a stuck shutdown visible" % recv)

        # Executor shapes.
        if recv and self._is_executor(recv):
            if short == "submit":
                if bare:
                    self.add(
                        node, "warning",
                        "executor-submit-unchecked",
                        "%s.submit(...) result thrown away: "
                        "the returned Future is the only "
                        "place the task's exception goes, so "
                        "if the task raises, the traceback is "
                        "stored in an object nobody looks at "
                        "and the work silently does not "
                        "happen. Keep the future and call "
                        "result() (or add_done_callback) so "
                        "failures surface where someone can "
                        "see them" % recv)
                self._check_cpu_bound(node)
            elif short == "map":
                if bare:
                    self.add(
                        node, "warning",
                        "executor-map-unconsumed",
                        "%s.map(...) result never consumed: "
                        "map returns an iterator, results "
                        "(and exceptions) are only delivered "
                        "as you iterate, and an unconsumed "
                        "iterator means failures vanish and "
                        "you have no point where the work is "
                        "known to be done. Wrap it in list() "
                        "or iterate it, ideally with "
                        "timeout= so one hung item does not "
                        "block the rest forever" % recv)
                else:
                    self._check_map_assigned(node, parent)
                self._check_cpu_bound(node)
            elif short == "shutdown":
                if _is_false(_keyword(node, "wait")):
                    self.add(
                        node, "warning",
                        "executor-shutdown-wait-false",
                        "%s.shutdown(wait=False): shutdown "
                        "returns immediately while queued "
                        "tasks keep running in the "
                        "background, so the process can exit "
                        "(or the next phase can start) with "
                        "work half-done, and exceptions in "
                        "the abandoned tasks are never seen. "
                        "Use the executor as a context "
                        "manager, or shutdown(wait=True) and "
                        "cancel_futures=True if dropping "
                        "queued work is really intended"
                        % recv)

        # Future result without timeout.
        if short == "result":
            chained = isinstance(receiver, ast.Call) and \
                _short_name(receiver) == "submit"
            if (chained or (recv and self._is_future(recv))) \
                    and _keyword(node, "timeout") is None \
                    and not node.args:
                self.add(
                    node, "info",
                    "future-result-without-timeout",
                    "future.result() with no timeout: this "
                    "blocks until the task finishes, however "
                    "long that is, so one hung task hangs "
                    "the caller with no log line and no way "
                    "to distinguish slow from dead. "
                    "result(timeout=...) raises TimeoutError "
                    "you can log, retry, or abandon on")

    def _check_map_assigned(self, node, parent):
        if not isinstance(parent, (ast.Assign, ast.AnnAssign)):
            return
        targets = parent.targets if isinstance(
            parent, ast.Assign) else [parent.target]
        for target in targets:
            if isinstance(target, ast.Name) and \
                    self.name_loads.get(target.id, 0) == 0:
                self.add(
                    node, "warning",
                    "executor-map-unconsumed",
                    "executor.map(...) assigned to %s, "
                    "which is never read: results and "
                    "exceptions are only delivered when "
                    "the iterator is consumed, so failures "
                    "in the mapped function vanish and "
                    "nothing waits for the work. Iterate "
                    "it or wrap it in list()" % target.id)

    def _check_cpu_bound(self, node):
        if not node.args:
            return
        name = _expr_name(node.args[0])
        if not name:
            return
        toks = set(_tokens(name.rsplit(".", 1)[-1]))
        hit = toks & CPU_TOKENS
        if hit:
            self.add(
                node, "info", "cpu-bound-thread-pool",
                "%s() submitted to a ThreadPoolExecutor "
                "looks CPU-bound (%s): threads share the "
                "GIL, so pure-Python computation does not "
                "run in parallel across cores -- the pool "
                "adds context-switching and can be slower "
                "than a plain loop. Use "
                "ProcessPoolExecutor for CPU work (mind "
                "pickling and startup cost), and keep "
                "threads for I/O-bound waiting"
                % (name, sorted(hit)[0]))

    # ----------------------------------------------------------
    # Whole-file checks.
    # ----------------------------------------------------------

    def _whole_file_checks(self, tree):
        self._check_start_twice()
        self._check_never_started()
        self._check_lock_pairing()
        self._check_event_set_clear()
        self._check_semaphore_pairing()
        self._check_queue_task_done()
        self._check_executor_shutdown()
        self._check_timer_cancel()

    def _check_start_twice(self):
        seen = {}
        for (scope, recv, meth), lines in \
                self.method_calls.items():
            if meth != "start":
                continue
            if not (self._is_thread(recv) or
                    recv in self.thread_vars):
                continue
            for line in sorted(lines)[1:]:
                seen.setdefault((scope, recv), []).append(line)
        for (scope, recv), lines in seen.items():
            for line in lines:
                self.add_at(
                    line, "error", "thread-start-twice",
                    "%s.start() called again in %s: a "
                    "Thread object can only be started once, "
                    "so the second start() raises "
                    "RuntimeError ('threads can only be "
                    "started once') when it runs -- often "
                    "on a retry or restart path. Create a "
                    "fresh Thread for each run; if the two "
                    "calls are in alternative branches, "
                    "this is a false alarm worth a comment"
                    % (recv, "the module" if scope ==
                       "<module>" else scope + "()"))

    def _check_never_started(self):
        for name, kind, node, scope in self.assignments:
            if kind != "Thread":
                continue
            if name in self.escaped:
                continue
            if self._calls(name, "start") or \
                    self._calls(name, "run") or \
                    self._calls(name, "join"):
                continue
            self.add(
                node, "warning", "thread-never-started",
                "Thread assigned to %s is never started: "
                "constructing a Thread does nothing by "
                "itself, so the target simply never runs "
                "and there is no error to notice. Call "
                "%s.start() (and join it later), or delete "
                "the construction if the work moved "
                "elsewhere" % (name, name))

    def _check_lock_pairing(self):
        # Acquire with no release in the same scope.
        scopes = {}
        for (scope, recv, meth), lines in \
                self.method_calls.items():
            if meth in ("acquire", "release") and \
                    self._is_lock(recv):
                scopes.setdefault((scope, recv), {}) \
                    .setdefault(meth, []).extend(lines)
        for (scope, recv), by_meth in scopes.items():
            acquires = sorted(by_meth.get("acquire", []))
            releases = sorted(by_meth.get("release", []))
            if acquires and not releases:
                for line in acquires:
                    self.add_at(
                        line, "warning",
                        "lock-acquire-without-release",
                        "%s.acquire() with no release() in "
                        "%s: if any path out of this code "
                        "skips the release -- an exception, "
                        "an early return -- the lock stays "
                        "held forever and every other thread "
                        "blocks on it with no error. Use "
                        "'with %s:' so release happens on "
                        "every path, or pair acquire with "
                        "try/finally"
                        % (recv,
                           "the module" if scope ==
                           "<module>" else scope + "()",
                           recv))
            # Plain Lock acquired twice with no release
            # between: self-deadlock.
            if recv in self.rlock_vars:
                continue
            if recv not in self.lock_vars and \
                    "rlock" in _tokens(
                        recv.rsplit(".", 1)[-1]):
                continue
            held = False
            events = sorted(
                [(ln, "acquire") for ln in acquires] +
                [(ln, "release") for ln in releases])
            for line, meth in events:
                if meth == "acquire" and held:
                    self.add_at(
                        line, "warning",
                        "lock-reacquire-deadlock",
                        "%s.acquire() while this thread "
                        "already holds it (no release in "
                        "between): a plain Lock cannot be "
                        "acquired twice by the same thread, "
                        "so this deadlocks against itself "
                        "with no error and no timeout. Use "
                        "threading.RLock() if the same code "
                        "path legitimately re-enters, or "
                        "release before calling code that "
                        "takes the lock" % recv)
                held = meth == "acquire"

    def _check_event_set_clear(self):
        by_scope = {}
        for (scope, recv, meth), lines in \
                self.method_calls.items():
            if meth in ("set", "clear") and \
                    self._is_event(recv):
                by_scope.setdefault((scope, recv), {}) \
                    .setdefault(meth, []).extend(lines)
        for (scope, recv), by_meth in by_scope.items():
            sets = sorted(by_meth.get("set", []))
            clears = sorted(by_meth.get("clear", []))
            for clear in clears:
                if any(s < clear for s in sets):
                    self.add_at(
                        clear, "warning",
                        "event-set-then-clear",
                        "%s.clear() after %s.set() in the "
                        "same function: waiters that have not "
                        "been scheduled yet can miss the set "
                        "entirely and go back to waiting for "
                        "a signal that already came and "
                        "went, which looks exactly like a "
                        "random hang. Prefer a fresh Event "
                        "per round, a queue, or a Condition "
                        "with a predicate waiters re-check; "
                        "if clear-then-reuse is intended, "
                        "make sure every waiter has "
                        "acknowledged before clearing"
                        % (recv, recv))

    def _check_semaphore_pairing(self):
        totals = {}
        for (scope, recv, meth), lines in \
                self.method_calls.items():
            if meth in ("acquire", "release") and \
                    self._is_semaphore(recv):
                totals.setdefault(recv, {}) \
                    .setdefault(meth, []).extend(lines)
        for recv, by_meth in totals.items():
            acquires = sorted(by_meth.get("acquire", []))
            releases = sorted(by_meth.get("release", []))
            for line in releases[len(acquires):]:
                self.add_at(
                    line, "warning",
                    "semaphore-over-release",
                    "%s.release() more times than it is "
                    "acquired in this file: a plain "
                    "Semaphore silently inflates its count, "
                    "so the limit it was enforcing quietly "
                    "stops existing (a BoundedSemaphore "
                    "raises ValueError instead, which is "
                    "how you find out). Pair every release "
                    "with an acquire, ideally 'with %s:' "
                    "around the limited section; if "
                    "acquires live in another file, this "
                    "may be a false alarm" % (recv, recv))

    def _check_queue_task_done(self):
        task_done = []
        joins = []
        for (scope, recv, meth), lines in \
                self.method_calls.items():
            if not self._is_queue(recv):
                continue
            if meth == "task_done":
                task_done.extend(lines)
            elif meth == "join":
                joins.extend(lines)
        if task_done and not joins:
            self.add_at(
                min(task_done), "warning",
                "queue-task-done-mismatch",
                "task_done() is called but the queue is "
                "never join()ed in this file: either the "
                "join that was supposed to wait for all "
                "work to finish is missing (so shutdown "
                "races the workers), or the task_done "
                "calls are dead weight left from a design "
                "that changed. Add queue.join() where "
                "completion matters, or drop task_done")
        elif joins and not task_done:
            self.add_at(
                min(joins), "warning",
                "queue-task-done-mismatch",
                "queue.join() with no task_done() anywhere "
                "in this file: join() waits until "
                "task_done() has been called once per "
                "item put, so without it join() blocks "
                "forever even after every item is "
                "processed. Call task_done() in a finally "
                "after each get(), or wait on the worker "
                "threads instead")

    def _check_executor_shutdown(self):
        for name, kind, node, scope in self.assignments:
            if kind != "ThreadPoolExecutor":
                continue
            if name in self.with_executors or \
                    name in self.escaped:
                continue
            if self._calls(name, "shutdown"):
                continue
            self.add(
                node, "warning", "executor-never-shutdown",
                "ThreadPoolExecutor %s is never shut down "
                "and not used as a context manager: its "
                "worker threads are non-daemon, so the "
                "interpreter waits for them at exit, "
                "queued work drains on nobody's schedule, "
                "and repeated creation leaks threads. "
                "Use 'with ThreadPoolExecutor(...) as %s:' "
                "or call %s.shutdown() when the work is "
                "done" % (name, name, name))

    def _check_timer_cancel(self):
        for name, kind, node, scope in self.assignments:
            if kind != "Timer":
                continue
            if name in self.escaped:
                continue
            if self._calls(name, "cancel"):
                continue
            if not self._calls(name, "start"):
                # Never started: the never-started shape,
                # reported here since Timer is a Thread.
                self.add(
                    node, "warning", "thread-never-started",
                    "Timer assigned to %s is never started: "
                    "constructing a Timer schedules "
                    "nothing, so the callback simply never "
                    "fires and there is no error to notice. "
                    "Call %s.start()" % (name, name))
                continue
            self.add(
                node, "info", "timer-never-cancelled",
                "Timer %s is started but never cancelled: "
                "it fires on schedule even if the thing "
                "it was guarding already finished, which "
                "is how 'session expired' fires after "
                "logout. Keep the handle and cancel() it "
                "when the guarded work completes; if it "
                "must always fire, this is just a note"
                % name)


def scan_text(text, filename="<stdin>"):
    """Scan Python source *text* and return a list of Finding.

    A file that does not parse yields one ``syntax-error``
    finding rather than an exception or a silent skip.
    """
    return _Scanner(text, filename).run()


def scan_file(path):
    """Read and scan one file. Raises OSError if unreadable."""
    with open(path, "rb") as fh:
        raw = fh.read()
    return scan_text(raw.decode("utf-8", errors="replace"),
                     filename=path)


def _collect_paths(paths):
    """Expand directories to their *.py files, recursively."""
    files = []
    errors = []
    for path in paths:
        if path == "-":
            files.append(path)
        elif os.path.isdir(path):
            found = []
            for root, dirs, names in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                 if d not in SKIP_DIRS)
                for name in sorted(names):
                    if name.endswith(".py"):
                        found.append(os.path.join(root, name))
            if not found:
                errors.append("threading-traps: no *.py files "
                              "under %s" % path)
            files.extend(found)
        elif os.path.isfile(path):
            files.append(path)
        else:
            errors.append(
                "threading-traps: %s: no such file or "
                "directory" % path)
    return files, errors


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="threading-traps",
        description="Scan Python for threading mistakes that "
                    "deadlock, drop work, or silently run on "
                    "the wrong thread: Thread(target=func()) "
                    "calling immediately, args as a string, "
                    "run() instead of start(), join/result/"
                    "wait with no timeout, a plain Lock "
                    "acquired twice, condition.wait outside "
                    "a predicate loop, executor.submit "
                    "results thrown away, sleep-polling "
                    "instead of Event.wait. Exit code: 0 "
                    "clean (info findings don't count), 1 "
                    "findings, 2 usage problems or "
                    "unreadable files.")
    parser.add_argument("paths", nargs="*", metavar="PATH",
                        help="Python files to scan; a directory "
                             "is scanned recursively for *.py, "
                             "and - reads standard input")
    parser.add_argument("--format", choices=("text", "json"),
                        default="text", help="output format")
    parser.add_argument("--version", action="version",
                        version="threading-traps " + __version__)
    args = parser.parse_args(argv)
    if not args.paths:
        parser.error("give at least one Python file, "
                     "directory, or - for stdin")

    files, errors = _collect_paths(args.paths)
    for message in errors:
        print(message, file=sys.stderr)
    unreadable = bool(errors)

    all_findings = []
    scanned = 0
    for path in files:
        try:
            if path == "-":
                found = scan_text(sys.stdin.read(),
                                  filename="<stdin>")
            else:
                found = scan_file(path)
        except OSError as exc:
            print("threading-traps: %s: %s"
                  % (path, exc.strerror or exc),
                  file=sys.stderr)
            unreadable = True
            continue
        scanned += 1
        all_findings.extend(found)

    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in all_findings:
        counts[finding.severity] += 1

    if args.format == "json":
        print(json.dumps({
            "files": scanned,
            "findings": [f.as_dict() for f in all_findings],
            "summary": counts,
        }, indent=2, ensure_ascii=True))
    else:
        for finding in all_findings:
            print(finding)
        print("threading-traps: %d file(s), %d error(s), %d "
              "warning(s), %d info"
              % (scanned, counts["error"], counts["warning"],
                 counts["info"]))

    if unreadable:
        return 2
    if counts["error"] or counts["warning"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
