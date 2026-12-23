"""Run candidate code against a task's tests.

Python backends (``PYINTERVIEWBOT_CODE_RUNNER``):

- ``disabled`` (default): Python submissions are refused.
- ``docker``: one throwaway container per submission with no network, a
  read-only root filesystem, a small tmpfs, memory/CPU/PID limits, all
  capabilities dropped, ``no-new-privileges`` and an unprivileged user. This
  is the backend to use for real candidates.
- ``subprocess``: a local interpreter with rlimits and a wall-clock timeout.
  It is **not** a security boundary (no network or filesystem isolation), so
  it also requires ``PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER=1``. Development
  and CI only.

The child process never receives expected values: it returns what the
candidate's function produced for each input, and the comparison happens
here. Forging output therefore cannot reveal hidden answers.

SQL runs in-process against an in-memory SQLite database seeded from the
task. An authorizer allows reads only (no ATTACH, PRAGMA, writes or schema
changes), a progress handler enforces the time limit, and length limits
bound memory.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .coding_tasks import CodingTask

MAX_CODE_CHARS = 20_000
MAX_OUTPUT_BYTES = 256_000
MAX_SQL_ROWS = 1_000
RESULT_MARKER = "__PIB_RESULT__"
DEFAULT_DOCKER_IMAGE = "python:3.12-slim"
DOCKER_START_ALLOWANCE_S = 10.0


class RunnerUnavailableError(RuntimeError):
    """The configured backend cannot run this language right now."""


@dataclass(frozen=True)
class TestOutcome:
    name: str
    hidden: bool
    passed: bool
    error: str | None = None
    actual: Any = None


@dataclass
class RunResult:
    language: str
    backend: str
    tests: list[TestOutcome] = field(default_factory=list)
    compile_error: str | None = None
    timed_out: bool = False
    duration_ms: int = 0
    stdout: str = ""

    @property
    def passed(self) -> int:
        return sum(1 for test in self.tests if test.passed)

    @property
    def total(self) -> int:
        return len(self.tests)


def python_backend() -> str:
    backend = os.environ.get("PYINTERVIEWBOT_CODE_RUNNER", "disabled").strip().lower()
    if backend not in {"disabled", "docker", "subprocess"}:
        raise RunnerUnavailableError(f"unknown PYINTERVIEWBOT_CODE_RUNNER '{backend}'")
    if backend == "subprocess" and os.environ.get(
        "PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER", ""
    ).strip() not in {"1", "true", "yes"}:
        raise RunnerUnavailableError(
            "the subprocess runner is not isolated; set "
            "PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER=1 only for development"
        )
    return backend


def language_available(language: str) -> bool:
    if language == "sql":
        return True
    try:
        return python_backend() != "disabled"
    except RunnerUnavailableError:
        return False


def _equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, float) or isinstance(actual, float):
        try:
            return math.isclose(float(actual), float(expected), rel_tol=1e-6, abs_tol=1e-9)
        except (TypeError, ValueError):
            return False
    if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
        return len(actual) == len(expected) and all(
            _equal(a, e) for a, e in zip(actual, expected, strict=True)
        )
    if isinstance(expected, dict) and isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            _equal(actual[k], expected[k]) for k in expected
        )
    return actual == expected


# ---------------------------------------------------------------- python

HARNESS = r"""
import io, json, os, sys, time, traceback
MARKER = "__MARKER__"
real_out = os.fdopen(os.dup(1), "w")
spec = json.loads(sys.stdin.read())
captured = io.StringIO()
sys.stdout = captured
results = []
namespace = {"__name__": "candidate"}
try:
    with open(os.path.join(os.path.dirname(__file__), "candidate.py"), encoding="utf-8") as fh:
        source = fh.read()
    exec(compile(source, "candidate.py", "exec"), namespace)
    func = namespace.get(spec["entrypoint"])
    if not callable(func):
        raise NameError("function %r is not defined" % spec["entrypoint"])
except BaseException as exc:
    sys.stdout = sys.__stdout__
    real_out.write(MARKER + json.dumps({"compile_error": "".join(
        traceback.format_exception_only(type(exc), exc)).strip()[:2000]}) + "\n")
    real_out.flush()
    raise SystemExit(0)
for args in spec["cases"]:
    try:
        value = func(*args)
        json.dumps(value)
        results.append({"ok": True, "value": value})
    except BaseException as exc:
        results.append({"ok": False, "error": "".join(
            traceback.format_exception_only(type(exc), exc)).strip()[:500]})
sys.stdout = sys.__stdout__
real_out.write(MARKER + json.dumps({"results": results,
    "stdout": captured.getvalue()[-4000:]}) + "\n")
real_out.flush()
""".replace("__MARKER__", RESULT_MARKER)


def _limit_child() -> None:  # pragma: no cover - runs in the child process
    import resource

    limits = [
        (resource.RLIMIT_CPU, 10),
        (resource.RLIMIT_FSIZE, 1_000_000),
        (resource.RLIMIT_NOFILE, 64),
        (getattr(resource, "RLIMIT_AS", resource.RLIMIT_DATA), 512 * 1024 * 1024),
    ]
    for kind, value in limits:
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError):
            pass
    os.setsid()


def _docker_bin() -> str:
    return os.environ.get("PYINTERVIEWBOT_DOCKER_BIN", "docker")


def _docker_command(workdir: Path, name: str) -> list[str]:
    image = os.environ.get("PYINTERVIEWBOT_CODE_RUNNER_IMAGE", DEFAULT_DOCKER_IMAGE)
    return [
        _docker_bin(),
        "run",
        "--rm",
        "-i",
        f"--name={name}",
        "--network=none",
        "--read-only",
        "--tmpfs=/tmp:rw,noexec,nosuid,size=16m",
        "--memory=256m",
        "--memory-swap=256m",
        "--cpus=1",
        "--pids-limit=64",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--workdir=/work",
        f"--volume={workdir}:/work:ro",
        image,
        "python",
        "-I",
        "-S",
        "/work/harness.py",
    ]


async def _run_process(
    command: list[str],
    stdin: bytes,
    timeout: float,
    *,
    local: bool,
    container: str | None = None,
) -> tuple[bytes, bool]:
    """Run ``command``, returning at most ``MAX_OUTPUT_BYTES`` of its stdout.

    Output is read as it arrives and the run is stopped once the cap is
    passed, so a candidate cannot make the service buffer unbounded output.
    On a timeout everything the run started is stopped: the local child's
    whole process group, or the named container (killing only the
    ``docker run`` client would leave the container running).
    """
    process = await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONHASHSEED": "0"},
        preexec_fn=_limit_child if local else None,
    )

    async def exchange() -> bytes:
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(stdin)
            await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
        output = bytearray()
        while chunk := await process.stdout.read(65536):
            output += chunk
            if len(output) > MAX_OUTPUT_BYTES:
                await _stop(process, local=local, container=container)
                break
        await process.wait()
        return bytes(output[:MAX_OUTPUT_BYTES])

    try:
        return await asyncio.wait_for(exchange(), timeout), False
    except TimeoutError:
        await _stop(process, local=local, container=container)
        return b"", True


async def _stop(
    process: asyncio.subprocess.Process, *, local: bool, container: str | None
) -> None:
    if container is not None:
        try:
            killer = await asyncio.create_subprocess_exec(
                _docker_bin(),
                "kill",
                container,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), 15)
        except (OSError, TimeoutError):
            pass
    if process.returncode is None:
        try:
            if local:
                # The child called setsid(), so its pid is its process group:
                # this also stops anything the candidate's code spawned.
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def run_python(task: CodingTask, code: str) -> RunResult:
    backend = python_backend()
    if backend == "disabled":
        raise RunnerUnavailableError(
            "Python execution is disabled; set PYINTERVIEWBOT_CODE_RUNNER=docker"
        )
    if backend == "docker" and shutil.which(
        os.environ.get("PYINTERVIEWBOT_DOCKER_BIN", "docker")
    ) is None:
        raise RunnerUnavailableError("docker runner selected but docker is not installed")
    result = RunResult(language="python", backend=backend)
    spec = json.dumps(
        {"entrypoint": task.entrypoint, "cases": [list(case.args) for case in task.tests]}
    ).encode()
    workdir = Path(tempfile.mkdtemp(prefix="pib-code-"))
    try:
        (workdir / "harness.py").write_text(HARNESS, encoding="utf-8")
        (workdir / "candidate.py").write_text(code, encoding="utf-8")
        os.chmod(workdir, 0o755)
        for name in ("harness.py", "candidate.py"):
            os.chmod(workdir / name, 0o644)
        container = None
        if backend == "docker":
            container = f"pib-code-{uuid.uuid4().hex[:16]}"
            command = _docker_command(workdir, container)
        else:
            command = [sys.executable, "-I", "-S", str(workdir / "harness.py")]
        started = time.perf_counter()
        # Container start-up gets a fixed allowance on top of the task limit.
        allowance = DOCKER_START_ALLOWANCE_S if backend == "docker" else 0.0
        output, timed_out = await _run_process(
            command,
            spec,
            task.time_limit_s + allowance,
            local=backend == "subprocess",
            container=container,
        )
        result.duration_ms = int((time.perf_counter() - started) * 1000)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if timed_out:
        result.timed_out = True
        result.tests = [
            TestOutcome(case.name, case.hidden, False, "timed out") for case in task.tests
        ]
        return result
    return _collect(task, result, output)


def _collect(task: CodingTask, result: RunResult, output: bytes) -> RunResult:
    """Compare the child's reported values with the expected ones, here."""
    payload = _parse_marker(output.decode("utf-8", errors="replace"))
    if payload is None:
        result.compile_error = "the program exited without producing results"
    elif "compile_error" in payload:
        result.compile_error = str(payload["compile_error"])
    if payload is None or "compile_error" in payload:
        result.tests = [
            TestOutcome(case.name, case.hidden, False, "did not run") for case in task.tests
        ]
        return result
    result.stdout = str(payload.get("stdout", ""))[:4000]
    outcomes = payload.get("results", [])
    for index, case in enumerate(task.tests):
        item = outcomes[index] if index < len(outcomes) else {"ok": False, "error": "missing"}
        if item.get("ok"):
            value = item.get("value")
            passed = _equal(value, case.expected)
            result.tests.append(
                TestOutcome(case.name, case.hidden, passed, None, None if case.hidden else value)
            )
        else:
            result.tests.append(
                TestOutcome(case.name, case.hidden, False, str(item.get("error", ""))[:500])
            )
    return result


def _parse_marker(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                parsed = json.loads(line[len(RESULT_MARKER) :])
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


# ------------------------------------------------------------------- sql

_SQL_ALLOWED = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
}


def _sql_authorizer(action: int, *_: object) -> int:
    return sqlite3.SQLITE_OK if action in _SQL_ALLOWED else sqlite3.SQLITE_DENY


def _normalize_row(row: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(round(v, 6) if isinstance(v, float) else v for v in row)


def _run_sql_sync(task: CodingTask, query: str) -> RunResult:
    result = RunResult(language="sql", backend="sqlite-memory")
    conn = sqlite3.connect(":memory:", isolation_level=None)
    started = time.perf_counter()
    try:
        conn.executescript(task.schema_sql)
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_000_000)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_CODE_CHARS)
        conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        deadline = started + task.time_limit_s
        conn.set_progress_handler(lambda: int(time.perf_counter() > deadline), 10_000)
        conn.set_authorizer(_sql_authorizer)
        statement = query.strip().rstrip(";").strip()
        try:
            cursor = conn.execute(statement)
            rows = [_normalize_row(tuple(r)) for r in cursor.fetchmany(MAX_SQL_ROWS + 1)]
        except sqlite3.OperationalError as exc:
            timed_out = "interrupted" in str(exc).lower()
            result.timed_out = timed_out
            result.compile_error = "query timed out" if timed_out else str(exc)[:500]
            result.tests = [TestOutcome("expected result", False, False, result.compile_error)]
            return result
        except (sqlite3.DatabaseError, sqlite3.ProgrammingError, sqlite3.Warning) as exc:
            result.compile_error = str(exc)[:500]
            result.tests = [TestOutcome("expected result", False, False, result.compile_error)]
            return result
    finally:
        result.duration_ms = int((time.perf_counter() - started) * 1000)
        conn.close()

    expected = [_normalize_row(tuple(r)) for r in task.expected_rows]
    if len(rows) > MAX_SQL_ROWS:
        result.tests = [TestOutcome("expected result", False, False, "too many rows")]
        return result
    columns_ok = len(rows) == len(expected) and all(
        len(a) == len(e) for a, e in zip(rows, expected, strict=False)
    )
    if task.order_matters:
        same = columns_ok and all(_equal(list(a), list(e)) for a, e in zip(rows, expected, strict=False))
        order_ok = same
        content_ok = columns_ok and sorted(map(repr, rows)) == sorted(map(repr, expected))
    else:
        content_ok = columns_ok and sorted(map(repr, rows)) == sorted(map(repr, expected))
        order_ok = content_ok
    result.tests = [
        TestOutcome("expected rows", False, content_ok, None if content_ok else "rows differ",
                    [list(r) for r in rows[:20]]),
    ]
    if task.order_matters:
        result.tests.append(
            TestOutcome("expected order", False, order_ok, None if order_ok else "order differs")
        )
    return result


async def run_sql(task: CodingTask, query: str) -> RunResult:
    return await asyncio.to_thread(_run_sql_sync, task, query)


async def run_submission(task: CodingTask, code: str) -> RunResult:
    if len(code) > MAX_CODE_CHARS:
        raise ValueError(f"submission exceeds {MAX_CODE_CHARS} characters")
    if task.language == "sql":
        return await run_sql(task, code)
    return await run_python(task, code)


__all__ = [
    "MAX_CODE_CHARS",
    "RunResult",
    "RunnerUnavailableError",
    "TestOutcome",
    "language_available",
    "python_backend",
    "run_submission",
]
