# SPDX-License-Identifier: AGPL-3.0-only
# SkyShards local solver. See LICENSE.

import argparse
import json
import math
import os
import platform
import signal
import sys
import threading
import time
import traceback
import types

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

NAME = "skyshards-local-solver"

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_CODES = {"invalid_request": 2, "no_solution": 3, "cancelled": 4, "internal": EXIT_INTERNAL}

PROGRESS_INTERVAL = 2.0


def _claim_stdout() -> int:
    """Keep a private copy of stdout for the result and point fd 1 (and, on
    Windows, the process's standard output handle) at stderr, so nothing the
    engine, config or the native CP-SAT library prints can reach stdout."""
    try:
        sys.stdout.flush()
        out_fd = os.dup(1)
    except OSError:
        return -1
    try:
        os.dup2(2, 1)
        if os.name == "nt":
            import ctypes
            import msvcrt
            ctypes.windll.kernel32.SetStdHandle(-11, msvcrt.get_osfhandle(2))  # STD_OUTPUT_HANDLE
    except Exception:
        pass
    sys.stdout = sys.stderr
    return out_fd


RESULT_FD = _claim_stdout()


def _install_fastapi_stand_in() -> None:
    """engine.py raises fastapi.HTTPException for its user-facing errors."""
    if "fastapi" in sys.modules:
        return

    class HTTPException(Exception):
        def __init__(self, status_code: int, detail=None, headers=None):
            super().__init__(status_code, detail)
            self.status_code = status_code
            self.detail = detail
            self.headers = headers

        def __str__(self):
            return f"{self.status_code}: {self.detail}"

    stub = types.ModuleType("fastapi")
    stub.HTTPException = HTTPException
    stub.__skyshards_stand_in__ = True
    sys.modules["fastapi"] = stub


_install_fastapi_stand_in()


def read_version() -> str:
    try:
        with open(os.path.join(HERE, "VERSION"), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return "dev"


VERSION = read_version()


class Output:
    def __init__(self, quiet: bool, out_path: str = None):
        self.quiet = quiet
        self.out_path = out_path
        self._lock = threading.RLock()

    def event(self, payload: dict, always: bool = False) -> None:
        """One JSON line on stderr (suppressed by --quiet unless always)."""
        if self.quiet and not always:
            return
        line = json.dumps(payload, default=str)
        with self._lock:
            try:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            except Exception:
                pass

    def result(self, doc: dict) -> None:
        """The one stdout document (and --out FILE)."""
        text = json.dumps(doc, default=str)
        if self.out_path:
            try:
                with open(self.out_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text + "\n")
            except OSError as e:
                self.event({"event": "warning", "message": f"could not write --out file: {e}"}, always=True)
        data = (text + "\n").encode("utf-8")
        if RESULT_FD >= 0:
            while data:
                n = os.write(RESULT_FD, data)
                data = data[n:]
        else:
            sys.stderr.write(text + "\n")


class Failure(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


class CliJobManager:
    """The two JobManager methods the engine's progress path calls
    (update_progress, is_cancellation_requested), in memory."""

    def __init__(self, out: Output, started: float):
        self.out = out
        self.started = started
        self.cancel = threading.Event()
        self._lock = threading.Lock()
        self._last_emit = 0.0
        self._last_phase = None
        self._last_objective = None
        self.time_limit = None

    def is_cancellation_requested(self, job_id: str) -> bool:
        return self.cancel.is_set()

    def update_progress(self, job_id: str, progress) -> bool:
        with self._lock:
            now = time.time()
            phase = (progress.phase or "").lower()
            improved = (progress.best_objective is not None
                        and progress.best_objective != self._last_objective)
            if progress.time_limit_seconds is not None:
                self.time_limit = progress.time_limit_seconds
            due = now - self._last_emit >= PROGRESS_INTERVAL
            if phase == self._last_phase and not improved and not due:
                return True
            self._last_emit = now
            self._last_phase = phase
            if progress.best_objective is not None:
                self._last_objective = progress.best_objective
        line = {
            "event": "progress",
            "phase": phase,
            "elapsed": round(now - self.started, 1),
            "time_limit": progress.time_limit_seconds if progress.time_limit_seconds is not None else self.time_limit,
            "solutions": progress.solutions_found,
            "best_score": progress.best_score,
            "score_bound": progress.score_bound,
            "stage": progress.stage,
            "best_mutations": progress.best_mutations,
            "best_cells": progress.best_cells if progress.best_cells is not None else progress.preview_cells_used,
            "best_priority": progress.best_priority,
        }
        self.out.event(line)
        return True


REQUEST_KEYS = {"cells", "targets", "priorities", "locks", "effect_weights", "buff_crops",
                "unique_crops", "time_limit", "remove_unused_crops"}


def read_request(source: str) -> object:
    try:
        if source in (None, "-"):
            raw = sys.stdin.buffer.read()
        else:
            with open(source, "rb") as f:
                raw = f.read()
    except OSError as e:
        raise Failure("invalid_request", f"could not read the request: {e}")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise Failure("invalid_request", f"the request is not UTF-8: {e}")
    if not text.strip():
        raise Failure("invalid_request", "the request is empty (pass a JSON file, or JSON on stdin)")
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise Failure("invalid_request", f"the request is not valid JSON: {e}")


def unwrap_request(doc: object) -> dict:
    """The flat params from any of the three accepted shapes."""
    if not isinstance(doc, dict):
        raise Failure("invalid_request", "the request must be a JSON object")
    if "cells" not in doc:
        if isinstance(doc.get("params"), dict):
            kind = doc.get("type", "greenhouse")
            if kind != "greenhouse":
                raise Failure("invalid_request",
                              f"job type {kind!r} is not available in the local solver; only 'greenhouse' is")
            return dict(doc["params"])
        if isinstance(doc.get("req"), dict):
            return dict(doc["req"])
    return dict(doc)


def validation_message(e) -> str:
    try:
        parts = []
        for err in e.errors()[:5]:
            loc = ".".join(str(p) for p in err.get("loc", ()))
            parts.append(f"{loc + ': ' if loc else ''}{err.get('msg', 'invalid value')}")
        more = len(e.errors()) - 5
        if more > 0:
            parts.append(f"(+{more} more)")
        return "invalid solve request: " + "; ".join(parts)
    except Exception:
        return f"invalid solve request: {e}"


def parse_args(argv):
    ap = argparse.ArgumentParser(
        prog="solve.py",
        description="Run one SkyShards greenhouse solve and print the result as JSON on stdout.",
    )
    ap.add_argument("request", nargs="?", default="-",
                    help="solve request JSON file; '-' or omitted reads stdin")
    ap.add_argument("--time-limit", type=float, metavar="SECONDS",
                    help="solve time budget; overrides time_limit in the request")
    ap.add_argument("--threads", type=int, metavar="N",
                    help="CP-SAT search threads (1-256); overrides solver_threads in config.json")
    ap.add_argument("--no-contribute", action="store_true",
                    help="do not offer the layout to the public server")
    ap.add_argument("--out", metavar="FILE", help="also write the result JSON to FILE")
    ap.add_argument("--quiet", action="store_true", help="no progress lines on stderr")
    ap.add_argument("--solver-log", action="store_true",
                    help="print CP-SAT's own search log on stderr (debugging)")
    ap.add_argument("--version", action="store_true", help="print version info as JSON and exit")
    return ap.parse_args(argv)


def ortools_version() -> str:
    import ortools
    return getattr(ortools, "__version__", "unknown")


def main(argv=None) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as e:
        if e.code in (0, None):
            Output(True).result({"name": NAME, "version": VERSION, "help": "see stderr"})
            return EXIT_OK
        Output(True).result({"error": "invalid command line (see stderr)", "kind": "invalid_request"})
        return EXIT_CODES["invalid_request"]

    out = Output(args.quiet, args.out)

    if args.version:
        try:
            import engine  # noqa: F401  (proves the solver and its data load)
            out.result({"name": NAME, "version": VERSION, "ortools": ortools_version(),
                        "python": platform.python_version()})
            return EXIT_OK
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            out.result({"error": f"the solver could not be loaded: {e}", "kind": "internal"})
            return EXIT_INTERNAL

    started = time.time()
    try:
        return run(args, out, started)
    except KeyboardInterrupt:
        out.event({"event": "done", "status": "ERROR", "kind": "cancelled",
                   "seconds": round(time.time() - started, 2)}, always=True)
        out.result({"error": "cancelled before any layout was found", "kind": "cancelled"})
        return EXIT_CODES["cancelled"]
    except Failure as f:
        out.event({"event": "done", "status": "ERROR", "kind": f.kind, "error": f.message,
                   "seconds": round(time.time() - started, 2)}, always=True)
        out.result({"error": f.message, "kind": f.kind})
        return EXIT_CODES[f.kind]
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        out.event({"event": "done", "status": "ERROR", "kind": "internal",
                   "seconds": round(time.time() - started, 2)}, always=True)
        out.result({"error": f"internal error: {type(e).__name__}: {e}", "kind": "internal"})
        return EXIT_INTERNAL


def run(args, out: Output, started: float) -> int:
    if args.time_limit is not None and (not math.isfinite(args.time_limit) or args.time_limit <= 0):
        raise Failure("invalid_request", "--time-limit must be a positive number of seconds")
    if args.threads is not None and not 1 <= args.threads <= 256:
        raise Failure("invalid_request", "--threads must be between 1 and 256")

    params = unwrap_request(read_request(args.request))

    import config
    import contribute
    import engine
    from fastapi import HTTPException
    from models import GenericSolveRequest
    from pydantic import ValidationError

    if args.no_contribute:
        contribute.ENABLED = False
    threads = args.threads if args.threads is not None else config.SOLVER_THREADS
    engine.SOLVER_THREADS = threads

    unknown = sorted(k for k in params if k not in REQUEST_KEYS and not k.startswith("_"))
    if unknown:
        out.event({"event": "warning", "message": f"unknown request fields ignored: {', '.join(unknown)}"},
                  always=True)

    params = {k: v for k, v in params.items() if not k.startswith("_")}
    if args.time_limit is not None:
        params["time_limit"] = args.time_limit
    params = engine.with_default_effect_weights(params)
    try:
        GenericSolveRequest(**{k: v for k, v in params.items() if k != "time_limit"})
    except ValidationError as e:
        raise Failure("invalid_request", validation_message(e))
    except TypeError as e:
        raise Failure("invalid_request", f"invalid solve request: {e}")
    requested_limit = engine.clamp_client_time_limit(params.get("time_limit"))

    make_solver = engine._make_solver

    def _make_solver(time_budget):
        solver = make_solver(time_budget)
        solver.parameters.catch_sigint_signal = False
        if args.solver_log:
            solver.parameters.log_search_progress = True
        return solver

    engine._make_solver = _make_solver

    manager = CliJobManager(out, started)
    manager.time_limit = requested_limit
    contribute_enabled = bool(contribute.ENABLED)
    out.event({"event": "start", "name": NAME, "version": VERSION, "threads": threads,
               "time_limit": requested_limit, "cells": len(params.get("cells") or []),
               "targets": len(params.get("targets") or []), "contribute": contribute_enabled})

    state = {"result": None, "error": None, "signals": 0}

    def on_signal(signum, frame):
        state["signals"] += 1
        if state["signals"] == 1:
            manager.cancel.set()
            out.event({"event": "cancelling", "signal": signal.Signals(signum).name,
                       "message": "stopping the search; the best layout so far will be printed"},
                      always=True)
        else:
            out.event({"event": "cancelling", "signal": signal.Signals(signum).name,
                       "message": "second stop: not waiting any longer"}, always=True)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, on_signal)
            except (OSError, ValueError):
                pass

    def solve():
        try:
            state["result"] = engine.run_job(params, "cli", manager, allow_client_time_limit=True)
        except BaseException as e:  # reported by the main thread
            state["error"] = e
            state["traceback"] = traceback.format_exc()

    t0 = time.time()
    worker = threading.Thread(target=solve, name="skyshards-solve", daemon=True)
    worker.start()
    while worker.is_alive():
        worker.join(0.2)
        if state["signals"] >= 2:
            break
    seconds = round(time.time() - t0, 2)
    cancelled = manager.cancel.is_set()

    if worker.is_alive():
        raise Failure("cancelled", "stopped twice; the solver did not finish winding down")

    error = state["error"]
    if error is not None:
        if isinstance(error, HTTPException):
            detail = str(error.detail)
            if cancelled and error.status_code == 503:
                raise Failure("cancelled", "cancelled before any layout was found")
            if error.status_code == 503 or detail.startswith(("No layout fits", "Not enough free cells")):
                raise Failure("no_solution", f"no layout satisfies the targets ({detail})"
                              if detail != "No solution found" else "no layout satisfies the targets")
            raise Failure("invalid_request", detail)
        if isinstance(error, ValidationError):
            raise Failure("invalid_request", validation_message(error))
        sys.stderr.write(state.get("traceback", ""))
        raise Failure("internal", f"internal error: {type(error).__name__}: {error}")

    result = state["result"]
    if not isinstance(result, dict):
        raise Failure("internal", "the solver returned no result")

    offer = {"offered": False, "accepted": None, "detail": None}
    if contribute_enabled and state["signals"] < 2:
        holder = {}
        sender = threading.Thread(target=lambda: holder.update(contribute.offer_now(params, result)),
                                  name="skyshards-contribute", daemon=True)
        sender.start()
        while sender.is_alive() and state["signals"] < 2:
            sender.join(0.2)
        if holder:
            offer = holder
        elif sender.is_alive():
            offer = {"offered": True, "accepted": None, "detail": "upload abandoned (stopped)"}
        if offer.get("offered"):
            out.event({"event": "contribute", **offer})

    if cancelled:
        if result.get("placements"):
            result["status"] = "CANCELLED"
        else:
            raise Failure("cancelled", "cancelled before any layout was found")

    result["solver"] = {
        "name": NAME,
        "version": VERSION,
        "ortools": ortools_version(),
        "threads": threads,
        "seconds": seconds,
        "time_limit": result.get("time_limit"),
        "contribute": {"enabled": contribute_enabled, **offer},
    }
    out.event({"event": "done", "status": result.get("status"), "seconds": seconds})
    out.result(result)
    return EXIT_OK


if __name__ == "__main__":
    code = main()
    try:
        sys.stderr.flush()
    except Exception:
        pass
    # Daemon threads (an abandoned upload) must not hold the exit.
    os._exit(code)
