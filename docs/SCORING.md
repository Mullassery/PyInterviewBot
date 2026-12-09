# Scoring, turn policy and evaluation

## Interviewer and grader are separate

Each candidate answer goes through two model calls that run concurrently:

| Call | Prompt | Output used |
|---|---|---|
| Interviewer | template persona + conversation | `next_action`, `question_text`, `is_complete` |
| Independent grader (`scoring.py`) | fixed rubric + anchored 0-4 scale, only the question, the answer and earlier candidate statements | `evidence_updates` |

The interviewer's own `evidence_updates` are ignored, so it cannot improvise
evaluation criteria. Both calls go through the configured LLM provider
(`local`, `voxora` or `mock`); the grader sets `TurnContext.purpose = "score"`.

`PYINTERVIEWBOT_SCORING_MODE`:

- `separate` (default): the behaviour above.
- `inline`: legacy single call; evidence is labelled `interviewer_inline`.
- anything else fails closed (`ScoringConfigError`).

If the grader fails, the interview continues, the answer is recorded as not
scored, and the report raises an `answer_not_scored` red flag.

### Anchored scale

| Score | Meaning |
|---|---|
| 4 | Specific, first-hand, credible; concrete decisions, trade-offs, numbers or outcomes |
| 3 | Specific and credible but misses one important dimension |
| 2 | Relevant but partial; mostly general description |
| 1 | Vague or generic |
| 0 | Contradicts an earlier statement or is incoherent |

Each status may only take scores in its band (`confirmed` 2-4, `weak` 1-2,
`contradicted` 0-1). Scores outside the band are clamped and confidence drops
to `low`. A missing score is derived from the status with `low` confidence; a
missing justification note also forces `low`. The grader prompt excludes
accent, fluency, tone, personality and protected characteristics.

Each evidence row stores `score`, `confidence`, `missing` (what a stronger
answer would include), `graded_by` and `grader_model`.

## Turn policy (`turn_policy.py`)

The interviewer proposes `next_action`; the governor decides what happens:

| Proposed | Applied |
|---|---|
| `conclude` or `is_complete` | interview ends |
| `probe` / `clarify` / `challenge` | follow-up on the current question thread, linked to its parent question |
| more than `PYINTERVIEWBOT_MAX_FOLLOW_UPS` (default 2) consecutive follow-ups | next unasked bank question (`follow_up_cap`), or conclude if none remain |
| `move_on` / `simulate` | new thread |
| a question already asked | next unasked bank question (`duplicate_question`) |
| turn limit reached | conclude (`max_turns_reached`) |

Every turn is stored in `turn_actions` with the requested action, the applied
action, the parent turn and the override reason.

## Grounded citations

The grader must give, for every score, a `quote`: 5-30 consecutive words copied
from the answer. The server checks each quote word for word against the answer
(case, punctuation and spacing ignored; order and contiguity required):

- Found: the citation shows exactly that span, with `quote_verified: true`.
- Not found (paraphrase or invented detail): the quote is dropped, the score's
  confidence falls to `low`, the citation shows the whole answer with
  `quote_verified: false`, and the report adds a `grader_quote_not_in_answer`
  red flag.

`citation_check` in the report counts verified spans, quotes not in the
answer, and citations with no span. Databases created before this change gain
the `quote` columns through migration `006_evidence_quotes`.

## Report additions

- `node_assessments[].score`, `confidence`, `missing_information`
- `citations[].question`, `score`, `confidence`, `missing`, `graded_by`
- `question_scores[]`: every question, its type, which question it followed
  up, and the node scores its answer received
- `grading_methods`: how many evidence rows each method graded
- `resume_claim_source`, plus a `demo_resume_claim` red flag when the opening
  claim was the built-in demo claim

Markdown, HTML and CSV exports include the score, confidence and missing
columns; Markdown adds a per-question section.

## Resume claims

`POST /sessions` accepts `resume_claim` (explicit, wins), or `resume_text`
(a sentence matching the template competency is extracted, else another skill
sentence or the first substantive line). With neither, the built-in demo claim
is used only while `resume_seed` is true (the default, for compatibility);
`resume_seed: false` opens without a claim. The source is stored and reported.

## Speech-recognition language

`PYINTERVIEWBOT_ASR_LANGUAGE` (default `en`; ISO-639-1 code or `auto`) and
`POST /asr/transcribe?language=hi`. When `WHISPER_MODEL` is unset, a non-English
default language selects the multilingual `small` model. English-only `.en`
models reject other languages with a 400 instead of mistranscribing. TTS
voices are still English-only.

## Evaluation harness

```bash
cd ai-service
uv run python -m pyinterviewbot_ai.evaluation --provider local --runs 3 --enforce
```

It reports status agreement, exact and ±1 score agreement, unlabelled nodes
scored, evidence attachment, repeatability across runs, errors and latency
against `evals/scoring_golden.jsonl`. Targets: status agreement ≥ 85% and
evidence attached to 100% of scored nodes. The bundled labels are synthetic
(see `ai-service/evals/README.md`); replace them with human reviewer labels
before quoting agreement figures.

`--counterfactual` re-grades every answer with only identity cues changed:
five different first names introduced ("I'm Aisha. ...") and, where present,
he/she pronouns swapped. It reports `counterfactual_consistency` (the share of
node scores that did not move) and lists every change. The target is 100%;
with `--enforce` anything less fails. `name_consistency` separately checks that
the different names got the same result as each other. The mock grader counts
words, so the added name changes its scores: that is expected, and shows the
check works.

Before grading, the candidate's identity is removed from what the grader
sees (`redact_identity`); quote checks still use the full answer:

- a leading self-introduction ("I'm Aisha.", "Hi, my name is Wei Zhang,") is
  dropped, unless the "name" is an ordinary word ("I am Ok.");
- the candidate's name from the interview metadata, and each part of it, is
  replaced with `[candidate]` wherever it appears capitalized ("Thanks,
  Aisha Okafor-Lee.", "as Aisha said").

The check also adds the name as a sign-off at the end of each answer, and
`--enforce` fails if any score moves, if different names score differently,
or if a grade errors. Measured on the local `qwen3.5:9b` grader
over the bundled set (2026-12-09):

| Approach | Counterfactual consistency | Name consistency |
|---|---|---|
| No mitigation | 93.9% (4 name-specific score changes) | — |
| Prompt rule "ignore names and introductions" | 64.3% (worse: the model attended to the introduction more) | — |
| Remove the introduction before grading (current) | 100% | 100% |

A name the interview metadata does not hold is only caught in a leading
introduction. The dataset is small and synthetic, so rerun this check on real
labelled answers before relying on it.
