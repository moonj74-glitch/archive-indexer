"""One structured-output call to Claude, with refusal handling."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class AIResult:
    data: dict | None
    stop_reason: str
    model: str
    usage: Any
    note: str = ""


KEY_ENV = "BACKGROUND_ANTHROPIC_API_KEY"


def make_client(key_env: str = KEY_ENV):
    """Real client. The key is read from BACKGROUND_ANTHROPIC_API_KEY first, so
    it can be kept apart from ANTHROPIC_API_KEY (which Claude Code would also
    pick up). If that is unset, the SDK's usual lookup applies:
    ANTHROPIC_API_KEY, then an `ant auth login` profile."""
    import os

    import anthropic

    key = os.environ.get(key_env, "").strip()
    if key:
        return anthropic.Anthropic(api_key=key, max_retries=4, timeout=900.0)
    return anthropic.Anthropic(max_retries=4, timeout=900.0)


def is_fatal(e: Exception) -> bool:
    """Errors that would hit every file the same way: stop the run instead."""
    name = type(e).__name__
    return name in ("AuthenticationError", "PermissionDeniedError") or \
        "resolve authentication" in str(e) or "credit balance" in str(e).lower()


def call_json(
    client,
    *,
    model: str,
    effort: str,
    system: str,
    user_text: str,
    schema: dict,
    max_tokens: int = 16000,
    use_fallbacks: bool = True,
) -> AIResult:
    """Ask Claude for JSON matching `schema`. Never raises on a refusal."""
    kwargs: dict[str, Any] = dict(
        model=model,
        max_tokens=max_tokens,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_text}],
        output_config={
            "effort": effort,
            "format": {"type": "json_schema", "schema": schema},
        },
    )
    if use_fallbacks:
        # If a safety classifier declines, the API retries on a fallback
        # model inside the same call instead of returning nothing.
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = "default"
        response = client.beta.messages.create(**kwargs)
    else:
        response = client.messages.create(**kwargs)

    served = getattr(response, "model", model) or model
    stop = getattr(response, "stop_reason", "") or ""
    if stop == "refusal":
        details = getattr(response, "stop_details", None)
        cat = getattr(details, "category", None) if details else None
        return AIResult(None, stop, served, response.usage, f"declined ({cat or 'no category'})")
    if stop == "max_tokens":
        return AIResult(None, stop, served, response.usage, "answer cut off at max_tokens")
    text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return AIResult(None, stop, served, response.usage, "answer was not valid JSON")
    if not isinstance(data, dict):
        return AIResult(None, stop, served, response.usage, "answer was not a JSON object")
    return AIResult(data, stop, served, response.usage)
