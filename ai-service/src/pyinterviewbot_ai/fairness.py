"""Fairness monitoring: voluntary self-identification and adverse-impact checks.

How the data is kept apart:

- A candidate may voluntarily self-identify after the interview. Answers are
  stored in their own table, are never shown to the interviewer, the grader
  or a reviewer, and never appear in a candidate's report or webhook payload.
- Only aggregates leave this module, and any group smaller than
  ``MIN_GROUP_SIZE`` is suppressed so individuals cannot be singled out.

What is measured, per group, for one self-ID dimension (e.g. ``gender``):

- ``selection_rate``: share of interviewed candidates a person moved to
  ``advanced`` or ``hired``.
- ``impact_ratio``: the group's selection rate divided by the highest
  group's. Below 0.8 is the conventional "four-fifths" warning level: a
  prompt to investigate, not proof of bias, and with small samples it is noisy.
- ``mean_score``: the mean of the latest per-node rubric scores, a check that
  the grader itself does not score groups differently.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from typing import Any

from . import db

DIMENSIONS = ("gender", "ethnicity", "age_band", "disability", "veteran_status")
DECLINED = "prefer_not_to_say"
MIN_GROUP_SIZE = 5
FOUR_FIFTHS = 0.8
SELECTED_STAGES = frozenset({"advanced", "hired"})
DECIDED_STAGES = SELECTED_STAGES | {"rejected"}
_VALUE = re.compile(r"^[a-z0-9][a-z0-9 _\-]{0,39}$")


class FairnessError(ValueError):
    pass


def clean_responses(responses: dict[str, str]) -> dict[str, str]:
    unknown = sorted(set(responses) - set(DIMENSIONS))
    if unknown:
        raise FairnessError(
            f"unknown self-identification fields {unknown}; use {list(DIMENSIONS)}"
        )
    cleaned: dict[str, str] = {}
    for key, value in responses.items():
        normalized = value.strip().lower()
        if not _VALUE.match(normalized):
            raise FairnessError(
                f"'{key}' must be 1-40 lowercase letters, digits, spaces, '_' or '-'"
            )
        cleaned[key] = normalized
    return cleaned


async def record_self_id(session_id: Any, responses: dict[str, str]) -> None:
    cleaned = clean_responses(responses)
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO candidate_self_id (session_id, responses_json, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
            "responses_json = excluded.responses_json, created_at = excluded.created_at",
            (str(session_id), json.dumps(cleaned), db._now()),
        )
        await conn.commit()


async def _rows(tenant_subject: str, template_id: str | None) -> list[dict[str, Any]]:
    query = (
        "SELECT s.id, s.pipeline_stage, c.responses_json, "
        "(SELECT AVG(e.score) FROM evidence e WHERE e.session_id = s.id "
        "  AND e.score IS NOT NULL AND e.id IN (SELECT MAX(id) FROM evidence "
        "  WHERE session_id = s.id AND score IS NOT NULL GROUP BY node)) AS mean_score "
        "FROM sessions s LEFT JOIN candidate_self_id c ON c.session_id = s.id "
        "WHERE s.owner_subject = ? AND s.is_complete = 1"
    )
    params: list[Any] = [tenant_subject]
    if template_id:
        query += " AND s.template_id = ?"
        params.append(template_id)
    async with db.connect() as conn:
        cursor = await conn.execute(query, params)
        return [
            {
                "stage": r[1],
                "self_id": json.loads(r[2]) if r[2] else {},
                "mean_score": r[3],
            }
            for r in await cursor.fetchall()
        ]


def summarize(rows: list[dict[str, Any]], dimension: str) -> dict[str, Any]:
    if dimension not in DIMENSIONS:
        raise FairnessError(
            f"unknown dimension '{dimension}'; use one of {list(DIMENSIONS)}"
        )
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    undisclosed = 0
    for row in rows:
        value = row["self_id"].get(dimension)
        if not value or value == DECLINED:
            undisclosed += 1
            continue
        groups[value].append(row)

    reported: list[dict[str, Any]] = []
    suppressed_groups = 0
    for value, members in sorted(groups.items()):
        if len(members) < MIN_GROUP_SIZE:
            suppressed_groups += 1
            continue
        decided = [m for m in members if m["stage"] in DECIDED_STAGES]
        selected = sum(1 for m in members if m["stage"] in SELECTED_STAGES)
        scores = [
            float(m["mean_score"]) for m in members if m["mean_score"] is not None
        ]
        reported.append(
            {
                "group": value,
                "candidates": len(members),
                "decided": len(decided),
                "selected": selected,
                "selection_rate": round(selected / len(members), 3),
                "mean_score": round(statistics.fmean(scores), 2) if scores else None,
            }
        )

    best_rate = max((g["selection_rate"] for g in reported), default=0.0)
    best_score = max(
        (g["mean_score"] for g in reported if g["mean_score"] is not None), default=None
    )
    warnings: list[str] = []
    for group in reported:
        group["impact_ratio"] = (
            round(group["selection_rate"] / best_rate, 3) if best_rate else None
        )
        group["score_gap"] = (
            round(best_score - group["mean_score"], 2)
            if best_score is not None and group["mean_score"] is not None
            else None
        )
        if group["impact_ratio"] is not None and group["impact_ratio"] < FOUR_FIFTHS:
            warnings.append(
                f"'{group['group']}' selection rate is {group['impact_ratio']:.0%} of the "
                "highest group's (below the four-fifths level); review how these candidates "
                "were assessed."
            )
    if len(reported) < 2:
        warnings.append(
            f"Fewer than two groups have {MIN_GROUP_SIZE}+ candidates; no comparison is possible."
        )
    return {
        "dimension": dimension,
        "candidates": len(rows),
        "undisclosed": undisclosed,
        "min_group_size": MIN_GROUP_SIZE,
        "suppressed_groups": suppressed_groups,
        "groups": reported,
        "warnings": warnings,
        "note": (
            "Aggregate monitoring only. An impact ratio below 0.8 is a prompt to investigate, "
            "not a finding of discrimination; small groups make these numbers noisy."
        ),
    }


async def report(
    tenant_subject: str, dimension: str, template_id: str | None = None
) -> dict[str, Any]:
    if dimension not in DIMENSIONS:
        raise FairnessError(
            f"unknown dimension '{dimension}'; use one of {list(DIMENSIONS)}"
        )
    return summarize(await _rows(tenant_subject, template_id), dimension) | {
        "template_id": template_id
    }


__all__ = [
    "DIMENSIONS",
    "MIN_GROUP_SIZE",
    "FairnessError",
    "clean_responses",
    "record_self_id",
    "report",
    "summarize",
]
