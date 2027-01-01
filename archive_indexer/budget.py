"""Spend tracking and caps for Claude API calls.

Every call is written to usage.jsonl before the program moves on, so the
monthly total survives crashes and restarts. Caps are checked twice: an
estimate before a call (so one call can't blow past the cap) and the real
cost after it.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .util import atomic_write_json

log = logging.getLogger("app")

# US dollars per million tokens: (input, output, cache_read). Cache writes are
# billed at 1.25x input. Source: Anthropic price list in the claude-api skill,
# cached 2026-11-03. A model that isn't listed is refused.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-opus-4-7": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-fable-5-1": (10.00, 50.00, 1.00),
}
# A prompt over this many tokens is billed at every price above times this factor.
# (platform.claude.com, "Pricing", read 2026-12-24)
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5)}
# Which model may answer when the requested one declines. Named here, not left to the API's "default",
# because the most a call can cost is only known when every model that might run is known and priced.
FALLBACK_FOR = {
    "claude-fable-5-2": "claude-opus-5",
    "claude-fable-5-1": "claude-opus-5",
    "claude-opus-5-5": "claude-opus-5",
    "claude-opus-5": "claude-opus-4-8",
    "claude-sonnet-5-5": "claude-sonnet-5",
}
MAX_TOKENS = 16000       # longest answer asked for
HIDDEN_TOKENS = 2000     # allowance for what the API adds to a structured-output request


class PriceUnknown(Exception):
    """No price is listed for a model, so what a call could cost can't be bounded."""


def _plain(model: str) -> str:
    return re.sub(r"-20\d{6}$", "", model or "")  # claude-opus-5-5-20260922 -> claude-opus-5-5


def price_for(model: str) -> tuple[float, float, float]:
    if _plain(model) not in PRICES:
        raise PriceUnknown(f"No price is listed for the model {model!r}, so its calls can't be kept inside your caps. "
                           f"Use one of: {', '.join(PRICES)}.")
    return PRICES[_plain(model)]


def _long_prompt_factor(model: str, prompt_tokens: int) -> int:
    limit, factor = LONG_PROMPT.get(_plain(model), (float("inf"), 1))
    return factor if prompt_tokens > limit else 1


def attempts(model: str, use_fallbacks: bool = True) -> list[str]:
    """Every model that may run for one call, in order."""
    second = FALLBACK_FOR.get(_plain(model)) if use_fallbacks else None
    return [model] + ([second] if second else [])


def cost_of_usage(model: str, usage) -> float:
    """Dollar cost of one response, counting every attempt. The top-level numbers cover only the attempt that
    answered; usage.iterations also has a declined first try, which is billed too."""
    total = 0.0
    for part in getattr(usage, "iterations", None) or [usage]:
        name = getattr(part, "model", None) or model
        p_in, p_out, p_read = price_for(name)
        inp = getattr(part, "input_tokens", 0) or 0
        out = getattr(part, "output_tokens", 0) or 0
        cw = getattr(part, "cache_creation_input_tokens", 0) or 0
        cr = getattr(part, "cache_read_input_tokens", 0) or 0
        total += (inp * p_in + out * p_out + cw * p_in * 1.25 + cr * p_read) * _long_prompt_factor(name, inp + cw + cr)
    return total / 1_000_000


def estimate_cost(model: str, text: str, output_tokens: int = MAX_TOKENS, use_fallbacks: bool = True) -> float:
    """The most one call can cost: a token is at least one byte, the answer may run to its limit, and each model
    that may run is billed separately."""
    in_tokens = len(text.encode("utf-8", errors="replace")) + HIDDEN_TOKENS
    total = 0.0
    for m in attempts(model, use_fallbacks):
        p_in, p_out, _ = price_for(m)
        total += (in_tokens * p_in * 1.25 + output_tokens * p_out) * _long_prompt_factor(m, in_tokens)
    return total / 1_000_000


class CapReached(Exception):
    pass


@dataclass
class Budget:
    log_path: Path
    monthly_cap_usd: float
    per_run_cap_usd: float
    run_spent: float = 0.0
    _month_spent: float | None = field(default=None, repr=False)
    unreadable: int = 0
    _call_id: str | None = field(default=None, init=False, repr=False)

    @staticmethod
    def _month_key(dt: datetime | None = None) -> str:
        return (dt or datetime.now()).strftime("%Y-%m")

    def records(self) -> list[dict]:
        """All logged rows (JSON lines), oldest first. Damaged lines are counted in self.unreadable."""
        out, self.unreadable = [], 0
        if self.log_path.exists():
            with open(self.log_path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        datetime.fromisoformat(row["time"])
                        row["cost_usd"] = float(row["cost_usd"])
                        if not math.isfinite(row["cost_usd"]) or row["cost_usd"] < 0:
                            raise ValueError("cost")
                        out.append(row)
                    except (ValueError, TypeError, KeyError):
                        self.unreadable += 1
        return out

    def month_spent(self) -> float:
        if self._month_spent is None:
            key = self._month_key()
            self._month_spent = sum(r["cost_usd"] for r in self.records() if str(r.get("time", "")).startswith(key))
            if self.unreadable:
                log.warning("%d line(s) in the usage log can't be read, so this month's real spend may be higher than shown: %s",
                            self.unreadable, self.log_path)
        return self._month_spent

    def check(self, estimate: float) -> None:
        """Raise CapReached if this call could push either total past its cap."""
        if not self.run_spent + estimate <= self.per_run_cap_usd:  # also when a cap is not a number
            raise CapReached(
                f"per-run cap ${self.per_run_cap_usd:.2f} would be passed "
                f"(spent ${self.run_spent:.2f} this run, next call up to ${estimate:.2f})"
            )
        spent = self.month_spent()
        if self.unreadable:
            raise CapReached("monthly spend cannot be verified; check damaged rows in usage.jsonl")
        if not spent + estimate <= self.monthly_cap_usd:
            raise CapReached(
                f"monthly cap ${self.monthly_cap_usd:.2f} would be passed "
                f"(spent ${self.month_spent():.2f} this month, next call up to ${estimate:.2f})"
            )

    # A call is noted before it is made, so one that never came back (a crash, a power cut) is still counted.

    @property
    def pending_path(self) -> Path:
        return self.log_path.with_name(self.log_path.name + ".pending.json")

    def begin(self, estimate: float, *, program: str, item: str, model: str) -> None:
        """Check the caps and note the most this call could cost."""
        self.check(estimate)
        self._call_id = uuid.uuid4().hex
        atomic_write_json(self.pending_path, {"program": program, "item": item, "model": model,
                                             "usd": estimate, "call_id": self._call_id})

    def cancel(self) -> None:
        """The call was turned away before any work, so it cost nothing."""
        self.pending_path.unlink(missing_ok=True)
        self._call_id = None

    def assume_spent(self, why: str) -> float:
        """The call's cost never came back: count the most it could be."""
        try:
            p = json.loads(self.pending_path.read_text(encoding="utf-8"))
            program, item, model, usd = p["program"], p["item"], p["model"], float(p["usd"])
        except FileNotFoundError:
            return 0.0
        # A stop after fsync but before cancel leaves both records on disk.
        self._call_id = p.get("call_id")
        if self._call_id and any(r.get("call_id") == self._call_id for r in self.records()):
            self.cancel()
            return 0.0
        self.record(program=program, item=item, model=model, usage=None, cost=usd,
                    note=f"cost unknown ({why}); the most it could be is counted")
        return usd

    def record(self, *, program: str, item: str, model: str, usage, cost: float, note: str = "") -> None:
        self.run_spent += cost
        self._month_spent = self.month_spent() + cost
        row = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "program": program,
            "item": item,
            "model": model,
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
            "cache_write_tokens": getattr(usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "cost_usd": round(cost, 6),
            "note": note,
        }
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self._call_id:
            row["call_id"] = self._call_id
        with open(self.log_path, "a+b") as fh:
            lead = b""
            if fh.seek(0, os.SEEK_END):  # after a line that was cut short, start a fresh one
                fh.seek(-1, os.SEEK_END)
                lead = b"" if fh.read(1) == b"\n" else b"\n"
            fh.write(lead + json.dumps(row).encode("utf-8") + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.cancel()
