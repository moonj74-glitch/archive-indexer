"""Spend tracking and caps for Claude API calls.

Every call is written to usage.jsonl before the program moves on, so the
monthly total survives crashes and restarts. Caps are checked twice: an
estimate before a call (so one call can't blow past the cap) and the real
cost after it.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# US dollars per million tokens: (input, output, cache_read). Cache writes are
# billed at 1.25x input. Source: Anthropic price list in the claude-api skill,
# cached 2026-11-03. Unknown models are priced at the most expensive row so a
# cap is never undercounted.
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
_WORST = (10.00, 50.00, 1.00)


def price_for(model: str) -> tuple[float, float, float]:
    return PRICES.get(model, _WORST)


def cost_of_usage(model: str, usage) -> float:
    """Dollar cost of one response, from its usage block."""
    p_in, p_out, p_read = price_for(model)
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    return (inp * p_in + out * p_out + cw * p_in * 1.25 + cr * p_read) / 1_000_000


def estimate_cost(model: str, input_chars: int, output_tokens: int = 4000) -> float:
    """Rough upper estimate before a call (about 3.5 characters per token)."""
    p_in, p_out, _ = price_for(model)
    in_tokens = input_chars / 3.5 + 2000
    return (in_tokens * p_in + output_tokens * p_out) / 1_000_000


class CapReached(Exception):
    pass


@dataclass
class Budget:
    log_path: Path
    monthly_cap_usd: float
    per_run_cap_usd: float
    run_spent: float = 0.0
    _month_spent: float | None = field(default=None, repr=False)

    @staticmethod
    def _month_key(dt: datetime | None = None) -> str:
        return (dt or datetime.now()).strftime("%Y-%m")

    def records(self) -> list[dict]:
        """All logged rows (JSON lines), oldest first; unreadable lines skipped."""
        out = []
        if self.log_path.exists():
            with open(self.log_path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        return out

    def month_spent(self) -> float:
        if self._month_spent is None:
            total = 0.0
            key = self._month_key()
            if self.log_path.exists():
                with open(self.log_path, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if str(row.get("time", "")).startswith(key):
                            total += float(row.get("cost_usd", 0) or 0)
            self._month_spent = total
        return self._month_spent

    def check(self, estimate: float) -> None:
        """Raise CapReached if this call could push either total past its cap."""
        if self.run_spent + estimate > self.per_run_cap_usd:
            raise CapReached(
                f"per-run cap ${self.per_run_cap_usd:.2f} would be passed "
                f"(spent ${self.run_spent:.2f} this run, next call up to ${estimate:.2f})"
            )
        if self.month_spent() + estimate > self.monthly_cap_usd:
            raise CapReached(
                f"monthly cap ${self.monthly_cap_usd:.2f} would be passed "
                f"(spent ${self.month_spent():.2f} this month, next call up to ${estimate:.2f})"
            )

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
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
