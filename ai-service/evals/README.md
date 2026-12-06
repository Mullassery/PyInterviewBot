# Scoring evaluation

`scoring_golden.jsonl` drives the independent-grader evaluation harness
(`python -m pyinterviewbot_ai.evaluation`).

**The labels in this file are synthetic reference labels** (`label_source:
"synthetic_reference"`), written to exercise the harness. They are not human
reviewer judgements, so agreement numbers measured against them are not
evidence of scoring quality. Replace or extend them with labels from at least
two human reviewers (`label_source: "human"`) before you quote agreement figures.

Each line:

```json
{"id": "...", "template_id": "backend_engineer", "question": "...", "answer": "...",
 "earlier_answers": ["..."], "labels": {"node_id": {"status": "confirmed", "score": 4}},
 "label_source": "human"}
```

Nodes missing from `labels` are expected to receive no score. Scores use the
anchored 0-4 scale in `pyinterviewbot_ai/scoring.py`.

Run against the local model (needs Ollama), three repeats, failing below target:

```bash
uv run python -m pyinterviewbot_ai.evaluation --provider local --runs 3 --enforce
```
