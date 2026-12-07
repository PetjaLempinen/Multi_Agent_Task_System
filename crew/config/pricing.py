"""API-equivalent price table (USD per 1M tokens), used only for live estimates.

On a Pro/Max subscription nothing is billed per token; these numbers measure how much of your
plan a run consumed, and drive the budget guard. The authoritative per-run figure is the SDK's
`total_cost_usd`, which replaces the live estimate when a run ends.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write: float


PRICES: dict[str, Price] = {
    "opus": Price(4.00, 20.00, 0.20, 5.00),
    "sonnet": Price(2.00, 10.00, 0.10, 2.50),
    "haiku": Price(0.10, 0.50, 0.01, 0.125),
}


def family(model: str | None) -> str:
    m = (model or "").lower()
    for fam in PRICES:
        if fam in m:
            return fam
    return "sonnet"


def estimate_usd(
    model: str | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    p = PRICES[family(model)]
    return (
        input_tokens * p.input
        + output_tokens * p.output
        + cache_read_tokens * p.cache_read
        + cache_write_tokens * p.cache_write
    ) / 1_000_000
