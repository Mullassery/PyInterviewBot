"""Speech-recognition language configuration, free of model imports.

``PYINTERVIEWBOT_ASR_LANGUAGE`` sets the default (``en``). Use an ISO-639-1
code such as ``hi`` or ``ta``, or ``auto`` to let Whisper detect it. English-only
Whisper checkpoints (names ending in ``.en``) refuse other languages with a
clear error instead of silently mistranscribing.
"""

from __future__ import annotations

import os

DEFAULT_ASR_LANGUAGE = "en"


class AsrLanguageError(ValueError):
    """The configured speech model cannot transcribe the requested language."""


def asr_language() -> str:
    value = os.environ.get("PYINTERVIEWBOT_ASR_LANGUAGE", DEFAULT_ASR_LANGUAGE)
    return value.strip().lower() or DEFAULT_ASR_LANGUAGE


def default_whisper_model() -> str:
    """``small.en`` for English, the multilingual ``small`` otherwise."""
    explicit = os.environ.get("WHISPER_MODEL", "").strip()
    if explicit:
        return explicit
    return "small.en" if asr_language() == "en" else "small"


def whisper_language(language: str | None, model_name: str) -> str | None:
    """Map a requested language to faster-whisper's ``language`` argument."""
    lang = (language or asr_language()).strip().lower()
    english_only = model_name.endswith(".en")
    if lang == "auto":
        return "en" if english_only else None
    if english_only and lang != "en":
        raise AsrLanguageError(
            f"speech model '{model_name}' is English-only; set WHISPER_MODEL to a "
            f"multilingual model (for example 'small') to transcribe '{lang}'"
        )
    return lang


__all__ = [
    "DEFAULT_ASR_LANGUAGE",
    "AsrLanguageError",
    "asr_language",
    "default_whisper_model",
    "whisper_language",
]
