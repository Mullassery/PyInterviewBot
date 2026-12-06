"""LLM provider (spec §31: interchangeable behind a narrow interface).
Only implementation right now is local Ollama; ASR/TTS have their own
similarly narrow wrappers in asr.py/tts.py. Nothing outside this module
imports `ollama` directly.
"""

from __future__ import annotations

import json
import os

import ollama

from .models import AgentTurnDecision

MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:7b-instruct")
# Reasoning models (qwen3, deepseek-r1, ...) can put everything in a separate
# "thinking" field and leave the JSON content empty. Thinking is off unless
# OLLAMA_THINK=true; models without thinking support ignore the flag.
THINK = os.environ.get("OLLAMA_THINK", "false").strip().lower() in {"1", "true", "yes"}

_client = ollama.AsyncClient()


async def decide_turn(
    system_prompt: str, user_prompt: str, *, temperature: float = 0.4
) -> AgentTurnDecision:
    response = await _client.chat(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        format=AgentTurnDecision.model_json_schema(),
        options={"temperature": temperature},
        think=THINK,
    )
    content = (response.message.content or "").strip()
    if not content:
        raise ValueError(
            f"model '{MODEL}' returned no JSON content; if it is a reasoning model, "
            "keep OLLAMA_THINK=false"
        )
    return AgentTurnDecision.model_validate(json.loads(content))
