"""Evaluation harness for the independent answer grader.

Runs ``scoring.score_answer`` over a labelled dataset and reports agreement,
repeatability, evidence attachment and latency, so changes to prompts or
models can be measured instead of eyeballed.

    uv run python -m pyinterviewbot_ai.evaluation --provider local --runs 3

Targets mirror the product acceptance targets: status agreement >= 85% and
evidence attached to 100% of scored nodes. ``--enforce`` exits non-zero when a
target is missed. Agreement measured against synthetic labels says nothing
about real scoring quality; the report states the label sources it used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .evidence import EvidenceGraphState
from .scoring import score_answer
from .templates import get_template

DEFAULT_DATASET = Path(__file__).resolve().parents[2] / "evals" / "scoring_golden.jsonl"
TARGETS = {"status_agreement": 0.85, "evidence_attached": 1.0}


@dataclass(frozen=True)
class GoldenItem:
    id: str
    template_id: str
    question: str
    answer: str
    labels: dict[str, dict[str, object]]
    earlier_answers: tuple[str, ...] = ()
    label_source: str = "unknown"


@dataclass
class EvaluationReport:
    items: int
    runs: int
    labelled_pairs: int
    status_agreement: float
    exact_score_agreement: float
    score_within_one: float
    unlabelled_nodes_scored: int
    evidence_attached: float
    repeatability: float | None
    errors: int
    latency_ms_p50: float | None
    latency_ms_p95: float | None
    label_sources: dict[str, int]
    targets: dict[str, float] = field(default_factory=lambda: dict(TARGETS))
    targets_met: dict[str, bool] = field(default_factory=dict)
    disagreements: list[dict[str, object]] = field(default_factory=list)


def load_dataset(path: str | Path = DEFAULT_DATASET) -> list[GoldenItem]:
    items: list[GoldenItem] = []
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        raw = json.loads(line)
        template = get_template(raw["template_id"])
        valid = {node.id for node in template.nodes}
        unknown = set(raw["labels"]) - valid
        if unknown:
            raise ValueError(f"line {line_no}: labels for unknown nodes {sorted(unknown)}")
        items.append(
            GoldenItem(
                id=raw["id"],
                template_id=raw["template_id"],
                question=raw["question"],
                answer=raw["answer"],
                labels=raw["labels"],
                earlier_answers=tuple(raw.get("earlier_answers", [])),
                label_source=raw.get("label_source", "unknown"),
            )
        )
    return items


async def _grade(item: GoldenItem) -> tuple[dict[str, tuple[str, int | None, str]], float, bool]:
    template = get_template(item.template_id)
    graph = EvidenceGraphState(node_specs={n.id: n.description for n in template.nodes})
    started = time.perf_counter()
    outcome = await score_answer(
        template,
        graph,
        question=item.question,
        answer=item.answer,
        earlier_answers=list(item.earlier_answers),
        turn_number=1,
    )
    elapsed = (time.perf_counter() - started) * 1000
    predicted = {
        scored.update.node: (scored.update.status, scored.update.score, scored.update.note)
        for scored in outcome.updates
    }
    return predicted, elapsed, outcome.error is not None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct * (len(ordered) - 1))))
    return round(ordered[index], 1)


Prediction = dict[str, tuple[str, int | None, str]]
_ABSENT = ("not_addressed", None, "")


def _ratio(hits: int, total: int) -> float:
    return round(hits / total, 3) if total else 0.0


def _agreement(items: list[GoldenItem], predictions: list[Prediction]) -> dict[str, object]:
    pairs = status_hits = exact_hits = within_hits = unlabelled = 0
    disagreements: list[dict[str, object]] = []
    for item, predicted in zip(items, predictions, strict=True):
        unlabelled += sum(1 for node in predicted if node not in item.labels)
        for node, label in item.labels.items():
            pairs += 1
            status, score, _ = predicted.get(node, _ABSENT)
            close = score is not None and abs(score - int(label["score"])) <= 1
            status_hits += int(status == label["status"])
            exact_hits += int(score is not None and score == label["score"])
            within_hits += int(close)
            if status != label["status"]:
                disagreements.append(
                    {
                        "id": item.id,
                        "node": node,
                        "expected": label,
                        "predicted": {"status": status, "score": score},
                    }
                )
    return {
        "labelled_pairs": pairs,
        "status_agreement": _ratio(status_hits, pairs),
        "exact_score_agreement": _ratio(exact_hits, pairs),
        "score_within_one": _ratio(within_hits, pairs),
        "unlabelled_nodes_scored": unlabelled,
        "disagreements": disagreements,
    }


def _evidence_attached(all_runs: list[list[Prediction]]) -> float:
    notes = [note for run in all_runs for pred in run for _, _, note in pred.values()]
    return _ratio(sum(1 for note in notes if note.strip()), len(notes)) if notes else 1.0


def _repeatability(items: list[GoldenItem], all_runs: list[list[Prediction]]) -> float | None:
    if len(all_runs) < 2:
        return None
    stable = total = 0
    for index, item in enumerate(items):
        nodes = set(item.labels) | {node for run in all_runs for node in run[index]}
        for node in nodes:
            total += 1
            observed = {run[index].get(node, _ABSENT)[:2] for run in all_runs}
            stable += int(len(observed) == 1)
    return _ratio(stable, total) if total else None


async def evaluate(items: list[GoldenItem], runs: int = 1) -> EvaluationReport:
    runs = max(1, runs)
    all_runs: list[list[Prediction]] = []
    latencies: list[float] = []
    errors = 0
    for _ in range(runs):
        run_preds: list[Prediction] = []
        for item in items:
            predicted, elapsed, failed = await _grade(item)
            run_preds.append(predicted)
            latencies.append(elapsed)
            errors += int(failed)
        all_runs.append(run_preds)

    report = EvaluationReport(
        items=len(items),
        runs=runs,
        **_agreement(items, all_runs[0]),
        evidence_attached=_evidence_attached(all_runs),
        repeatability=_repeatability(items, all_runs),
        errors=errors,
        latency_ms_p50=round(statistics.median(latencies), 1) if latencies else None,
        latency_ms_p95=_percentile(latencies, 0.95),
        label_sources=dict(Counter(item.label_source for item in items)),
    )
    report.targets_met = {
        name: getattr(report, name) >= target for name, target in report.targets.items()
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate the independent answer grader.")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET))
    parser.add_argument("--runs", type=int, default=1, help="repeats, for repeatability")
    parser.add_argument("--provider", choices=["local", "mock", "voxora"], default=None)
    parser.add_argument("--enforce", action="store_true", help="exit 1 if a target is missed")
    args = parser.parse_args(argv)
    if args.provider:
        os.environ["PYINTERVIEWBOT_LLM_PROVIDER"] = args.provider
    report = asyncio.run(evaluate(load_dataset(args.dataset), runs=args.runs))
    sys.stdout.write(json.dumps(asdict(report), indent=2) + "\n")
    if any(source != "human" for source in report.label_sources):
        sys.stderr.write(
            "note: dataset includes non-human labels; agreement is not evidence of "
            "scoring quality\n"
        )
    if args.enforce and not all(report.targets_met.values()):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["EvaluationReport", "GoldenItem", "evaluate", "load_dataset", "main"]
