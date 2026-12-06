"""Coding-task definitions attached to interview templates.

A task informs one rubric node. Python tasks call an entrypoint with JSON
arguments; SQL tasks run one read-only query against a seeded in-memory
SQLite database. Expected values never leave the server: candidates see the
prompt, starter code and visible test inputs only.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CodingLanguage = Literal["python", "sql"]


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CodingTestCase(_Frozen):
    name: str = Field(min_length=1, max_length=120)
    args: tuple[Any, ...] = ()
    expected: Any = None
    hidden: bool = False


class CodingTask(_Frozen):
    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_]+$")
    node: str = Field(min_length=1, max_length=120)
    language: CodingLanguage
    title: str = Field(min_length=1, max_length=160)
    prompt: str = Field(min_length=1, max_length=4_000)
    starter_code: str = Field(default="", max_length=8_000)
    # python
    entrypoint: str = Field(default="solve", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tests: tuple[CodingTestCase, ...] = ()
    # sql
    schema_sql: str = Field(default="", max_length=20_000)
    expected_rows: tuple[tuple[Any, ...], ...] = ()
    order_matters: bool = False
    time_limit_s: float = Field(default=5.0, gt=0, le=30)

    def candidate_view(self) -> dict[str, Any]:
        """Return what a candidate may see: never expected values or hidden inputs."""
        view: dict[str, Any] = {
            "id": self.id,
            "language": self.language,
            "title": self.title,
            "prompt": self.prompt,
            "starter_code": self.starter_code,
            "time_limit_s": self.time_limit_s,
        }
        if self.language == "python":
            view["entrypoint"] = self.entrypoint
            view["visible_tests"] = [
                {"name": case.name, "args": list(case.args)}
                for case in self.tests
                if not case.hidden
            ]
            view["hidden_test_count"] = sum(1 for case in self.tests if case.hidden)
        else:
            view["schema_sql"] = self.schema_sql
        return view


BACKEND_RETRY_TASK = CodingTask(
    id="dedupe_events",
    node="failure_handling",
    language="python",
    title="Idempotent event processing",
    prompt=(
        "A consumer may receive the same event more than once after retries. Write "
        "`solve(events)` that takes a list of events, each a dict with 'id' and 'amount', "
        "and returns the total amount, counting each event id only once (the first "
        "occurrence wins)."
    ),
    starter_code="def solve(events):\n    # events: list of {'id': str, 'amount': int}\n    return 0\n",
    tests=(
        CodingTestCase(
            name="no duplicates",
            args=([{"id": "a", "amount": 5}, {"id": "b", "amount": 7}],),
            expected=12,
        ),
        CodingTestCase(
            name="retried event",
            args=([{"id": "a", "amount": 5}, {"id": "a", "amount": 5}],),
            expected=5,
        ),
        CodingTestCase(name="empty", args=([],), expected=0, hidden=True),
        CodingTestCase(
            name="first occurrence wins",
            args=(
                [
                    {"id": "x", "amount": 1},
                    {"id": "y", "amount": 2},
                    {"id": "x", "amount": 99},
                ],
            ),
            expected=3,
            hidden=True,
        ),
    ),
)

DATA_QUALITY_SQL_TASK = CodingTask(
    id="late_orders",
    node="data_quality",
    language="sql",
    title="Find orders that broke the freshness SLA",
    prompt=(
        "The `orders` table has one row per order with `created_at` and `loaded_at` as "
        "ISO timestamps. Return `order_id` and the load delay rounded to the nearest whole "
        "minute (`delay_minutes`) for orders loaded more than 60 minutes after creation, "
        "longest delay first."
    ),
    starter_code="SELECT order_id\nFROM orders;\n",
    schema_sql=(
        "CREATE TABLE orders (order_id INTEGER PRIMARY KEY, created_at TEXT, loaded_at TEXT);\n"
        "INSERT INTO orders VALUES\n"
        " (1, '2026-01-01T10:00:00', '2026-01-01T10:20:00'),\n"
        " (2, '2026-01-01T10:00:00', '2026-01-01T12:30:00'),\n"
        " (3, '2026-01-01T11:00:00', '2026-01-01T12:15:00'),\n"
        " (4, '2026-01-01T11:00:00', '2026-01-01T12:00:00');\n"
    ),
    expected_rows=((2, 150), (3, 75)),
    order_matters=True,
)

__all__ = [
    "BACKEND_RETRY_TASK",
    "DATA_QUALITY_SQL_TASK",
    "CodingLanguage",
    "CodingTask",
    "CodingTestCase",
]
