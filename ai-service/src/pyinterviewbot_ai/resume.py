"""Resume claim seeding for the built-in templates."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ResumeClaim:
    competency: str
    text: str


SEED_CLAIMS: dict[str, ResumeClaim] = {
    "rag_architecture": ResumeClaim(
        competency="rag_architecture",
        text="Designed an enterprise RAG platform using Azure OpenAI, Azure AI Search and AKS.",
    ),
    "distributed_systems": ResumeClaim(
        competency="distributed_systems",
        text="Led a Kafka-based distributed ingestion platform with retries and idempotent writes.",
    ),
    "data_engineering": ResumeClaim(
        competency="data_engineering",
        text="Built an Airflow and dbt data platform with quality checks and schema evolution.",
    ),
}

SEED_CLAIM = SEED_CLAIMS["rag_architecture"]


def seed_claim(competency: str | None = None) -> ResumeClaim:
    if competency and competency in SEED_CLAIMS:
        return SEED_CLAIMS[competency]
    return SEED_CLAIM


MAX_CLAIM_CHARS = 500
_MIN_GENERIC_WORDS = 6


def _clean(text: str) -> str:
    """Single line, no double quotes (the claim is quoted inside prompts)."""
    collapsed = re.sub(r"\s+", " ", text.replace('"', "'")).strip()
    return collapsed[:MAX_CLAIM_CHARS]


def _first_substantive_sentence(resume_text: str) -> str:
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", resume_text):
        cleaned = _clean(sentence.lstrip("-*• \t"))
        if len(cleaned.split()) >= _MIN_GENERIC_WORDS:
            return cleaned
    return ""


def claim_for_session(
    competency: str,
    *,
    resume_claim: str | None = None,
    resume_text: str | None = None,
    allow_demo_seed: bool = True,
) -> tuple[ResumeClaim, str]:
    """Pick the opening claim and say where it came from.

    Order: explicit claim, a resume sentence matching the template
    competency, any other skill sentence or substantive resume line, the
    built-in demo claim (only when allowed), and finally no claim.
    """
    from .documents import detect_skills, extract_resume_claims

    if resume_claim and resume_claim.strip():
        return ResumeClaim(competency, _clean(resume_claim)), "request_claim"
    if resume_text and resume_text.strip():
        matched = extract_resume_claims(resume_text, [competency])
        if matched:
            return ResumeClaim(competency, _clean(matched[0])), "resume_text"
        other = extract_resume_claims(resume_text, detect_skills(resume_text))
        generic = _clean(other[0]) if other else _first_substantive_sentence(resume_text)
        if generic:
            return ResumeClaim(competency, generic), "resume_text_generic"
        return ResumeClaim(competency, ""), "none"
    if allow_demo_seed:
        return seed_claim(competency), "demo_seed"
    return ResumeClaim(competency, ""), "none"


__all__ = [
    "SEED_CLAIM",
    "SEED_CLAIMS",
    "ResumeClaim",
    "claim_for_session",
    "seed_claim",
]
