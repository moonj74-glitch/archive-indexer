"""One structured-output call to Claude, with refusal handling."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .budget import MAX_TOKENS, attempts

FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class AIResult:
    data: dict | None
    stop_reason: str
    model: str
    usage: Any
    note: str = ""


KEY_ENV = "BACKGROUND_ANTHROPIC_API_KEY"


class MissingKeyError(Exception):
    pass


def make_client():
    """Real client. The key comes only from BACKGROUND_ANTHROPIC_API_KEY. When that is not set nothing is sent:
    the SDK is never left to find another key (ANTHROPIC_API_KEY, or a sign-in on this PC)."""
    import os

    import anthropic

    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        raise MissingKeyError(f'{KEY_ENV} is not set. Run:  setx {KEY_ENV} "your-key"  in your own terminal, '
                              "then open a new one.")
    # No retries inside the library: each try could cost money, so a failed file waits for the next run.
    return anthropic.Anthropic(api_key=key, max_retries=0, timeout=900.0)


def is_fatal(e: Exception) -> bool:
    """Errors that would hit every file the same way: stop the run instead."""
    name = type(e).__name__
    return name in ("MissingKeyError", "AuthenticationError", "PermissionDeniedError") or \
        "resolve authentication" in str(e) or "credit balance" in str(e).lower()


def cost_nothing(e: Exception) -> bool:
    """Was the call surely turned away before any work (too many requests, overloaded, bad request, no connection)?"""
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and status >= 400:
        return status < 500 or status in (503, 529)
    return is_fatal(e) or type(getattr(e, "__cause__", None)).__name__ in ("ConnectError", "ConnectTimeout")


def worth_waiting(e: Exception) -> bool:
    """No connection, too many requests or overloaded: nothing is wrong with the file, so this isn't one of its tries."""
    status = getattr(e, "status_code", None)
    return status in (429, 503, 529) or (not isinstance(status, int) and cost_nothing(e))


def call_json(
    client,
    *,
    model: str,
    effort: str,
    system: str,
    user_text: str,
    schema: dict,
    max_tokens: int = MAX_TOKENS,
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
    others = attempts(model, use_fallbacks)[1:]
    if others:
        # If a safety classifier declines, the API retries on this model
        # inside the same call instead of returning nothing.
        kwargs["betas"] = [FALLBACK_BETA]
        kwargs["fallbacks"] = [{"model": m, "max_tokens": max_tokens} for m in others]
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
