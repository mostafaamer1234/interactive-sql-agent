"""LLM client configuration. The only module that knows which provider is used.

Environment variables:
  LLM_MODEL     model id (default below)
  LLM_API_KEY   API key; if unset, the SDK's own credential lookup is used
"""
from __future__ import annotations

import os

DEFAULT_MODEL = "claude-opus-5-5"


def model() -> str:
    return os.environ.get("LLM_MODEL", DEFAULT_MODEL)


def make_client():
    import anthropic  # imported lazily so tests run without the SDK

    key = os.environ.get("LLM_API_KEY")
    return anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()


def request_options() -> dict:
    """Provider-specific request settings added to every call."""
    return {
        "thinking": {"type": "adaptive"},
        "cache_control": {"type": "ephemeral"},
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",  # retry on a fallback model if the request is declined
    }
