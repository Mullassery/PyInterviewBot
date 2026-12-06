"""Provider contract tests for the deterministic mock and local adapters."""

from __future__ import annotations

import pytest
from pyinterviewbot_ai import providers
from pyinterviewbot_ai.providers.base import TurnContext
from pyinterviewbot_ai.providers.mock import (
    MOCK_CLOSING,
    MockLanguageModel,
    MockSpeechToText,
    MockTextToSpeech,
)
from pyinterviewbot_ai.templates import get_template


async def test_mock_speech_contracts() -> None:
    asr = MockSpeechToText(["hello world"])
    result = await asr.transcribe(b"\x00\x00" * 160)
    assert result.text == "hello world"
    assert result.is_final is True
    assert asr.capabilities().kind == "asr"

    tts = MockTextToSpeech()
    chunks = [chunk async for chunk in tts.synthesize("hello")]
    assert chunks
    assert all(len(chunk) % 2 == 0 for chunk in chunks)
    assert len(b"".join(chunks)) > 0


async def test_mock_planner_is_deterministic_and_completes() -> None:
    template = get_template("backend_engineer")
    planner = MockLanguageModel()
    context = TurnContext(
        template_id=template.id,
        competency=template.competency,
        evidence_nodes=template.nodes,
        evidence_statuses={},
        question_bank=template.question_bank,
        turn_number=0,
    )
    opening = await planner.decide("sys", "user", context)
    assert opening.question_text == template.question_bank[0]
    assert opening.is_complete is False

    final_context = TurnContext(
        template_id=template.id,
        competency=template.competency,
        evidence_nodes=template.nodes,
        evidence_statuses={node.id: "confirmed" for node in template.nodes},
        question_bank=template.question_bank,
        turn_number=3,
    )
    final = await planner.decide("sys", "user", final_context)
    assert final.is_complete is True
    assert final.question_text == MOCK_CLOSING


async def test_registry_fails_closed_on_unknown_provider(monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_ASR_PROVIDER", "does-not-exist")
    providers.reset_providers()
    with pytest.raises(ValueError, match="unknown asr provider"):
        providers.get_asr()


async def test_registry_defaults_llm_to_voxora_when_configured(monkeypatch) -> None:
    monkeypatch.delenv("PYINTERVIEWBOT_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("PYINTERVIEWBOT_PROVIDER", raising=False)
    monkeypatch.setenv("VOXORA_BASE_URL", "https://voxora.test")
    monkeypatch.setenv("VOXORA_API_KEY", "voxora-key")
    providers.reset_providers()
    try:
        model = providers.get_language_model()
        assert type(model).__name__ == "VoxoraLanguageModel"
    finally:
        providers.reset_providers()


async def test_registry_falls_back_to_local_llm_without_voxora_env(
    monkeypatch, caplog
) -> None:
    import logging

    for name in (
        "PYINTERVIEWBOT_LLM_PROVIDER",
        "PYINTERVIEWBOT_PROVIDER",
        "VOXORA_BASE_URL",
        "VOXORA_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    providers.reset_providers()
    try:
        with caplog.at_level(logging.WARNING, logger="pyinterviewbot_ai.providers.registry"):
            model = providers.get_language_model()
        assert type(model).__name__ == "LocalLanguageModel"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert warnings and "VOXORA_BASE_URL" in warnings[-1].getMessage()
    finally:
        providers.reset_providers()


async def test_registry_asr_tts_defaults_stay_local(monkeypatch) -> None:
    for name in (
        "PYINTERVIEWBOT_ASR_PROVIDER",
        "PYINTERVIEWBOT_TTS_PROVIDER",
        "PYINTERVIEWBOT_PROVIDER",
        "VOXORA_BASE_URL",
        "VOXORA_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    providers.reset_providers()
    try:
        assert type(providers.get_asr()).__name__ == "LocalSpeechToText"
        assert type(providers.get_tts()).__name__ == "LocalTextToSpeech"
    finally:
        providers.reset_providers()


async def test_explicit_selection_always_wins(monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_LLM_PROVIDER", "mock")
    monkeypatch.setenv("VOXORA_BASE_URL", "https://voxora.test")
    monkeypatch.setenv("VOXORA_API_KEY", "voxora-key")
    providers.reset_providers()
    try:
        assert type(providers.get_language_model()).__name__ == "MockLanguageModel"
    finally:
        providers.reset_providers()
