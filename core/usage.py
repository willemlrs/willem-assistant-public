"""Consommation de l'API Anthropic, pour rester sous 1 $ par jour."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from core import settings, state

USAGE_FILE = "usage.json"
DAILY_BUDGET_USD = 1.0
KEEP_DAYS = 21

# USD par million de tokens : préfixe, entrée, sortie, puis tarif long contexte
# (prompt > 100 000 tokens) s'il diffère. Le préfixe le plus long l'emporte.
# Haiku 5.5 : 0,10 / 0,50 $ jusqu'à 100 000 tokens de prompt, 0,50 / 2,50 au-delà.
_LONG_PROMPT_TOKENS = 100_000
_RATES = (
    ("claude-haiku-5-5", 0.10, 0.50, 0.50, 2.50),
    ("claude-haiku-4-5", 1.0, 5.0, None, None),
    ("claude-sonnet-5-5", 3.0, 15.0, None, None),
    ("claude-sonnet-5", 3.0, 15.0, None, None),
    ("claude-sonnet-4-6", 3.0, 15.0, None, None),
    ("claude-sonnet-4-5", 3.0, 15.0, None, None),
)
_DEFAULT_RATE = (3.0, 15.0)


def _rate(model: str, prompt_tokens: int) -> tuple[float, float]:
    matches = [row for row in _RATES if model.startswith(row[0])]
    if not matches:
        return _DEFAULT_RATE
    _prefix, inp, out, long_in, long_out = max(matches, key=lambda row: len(row[0]))
    if long_in is not None and prompt_tokens > _LONG_PROMPT_TOKENS:
        return long_in, long_out
    return inp, out


def estimate_usd(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Coût liste. L'écriture de cache vaut 1,25× l'entrée, la lecture 0,1×.

    Pour Haiku 5.5, le prompt (entrée + lectures et écritures de cache) au-delà
    de 100 000 tokens passe au tarif long contexte.
    """
    prompt_tokens = input_tokens + cache_read_tokens + cache_write_tokens
    rate_in, rate_out = _rate(model, prompt_tokens)
    tokens_in = input_tokens + cache_write_tokens * 1.25 + cache_read_tokens * 0.1
    return (tokens_in * rate_in + output_tokens * rate_out) / 1_000_000


def _today() -> str:
    return datetime.now(settings.timezone()).date().isoformat()


def _load() -> Dict[str, Any]:
    data = state.load_json(USAGE_FILE)
    days = data.get("days")
    if not isinstance(days, dict):
        data = {"days": {}}
    return data


def record(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    """Ajoute un appel au jour courant. Renvoie le coût de cet appel."""
    cost = estimate_usd(
        model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
    )
    data = _load()
    days: Dict[str, Any] = data["days"]
    bucket = days.setdefault(
        _today(),
        {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "usd": 0.0, "calls": 0},
    )
    bucket["input_tokens"] = int(bucket.get("input_tokens", 0)) + input_tokens
    bucket["output_tokens"] = int(bucket.get("output_tokens", 0)) + output_tokens
    bucket["cache_read_tokens"] = int(bucket.get("cache_read_tokens", 0)) + cache_read_tokens
    bucket["cache_write_tokens"] = int(bucket.get("cache_write_tokens", 0)) + cache_write_tokens
    bucket["usd"] = round(float(bucket.get("usd", 0.0)) + cost, 6)
    bucket["calls"] = int(bucket.get("calls", 0)) + 1
    if len(days) > KEEP_DAYS:
        for key in sorted(days)[: len(days) - KEEP_DAYS]:
            days.pop(key, None)
    state.save_json(USAGE_FILE, data)
    return cost


def spent_today() -> float:
    bucket = _load()["days"].get(_today()) or {}
    return float(bucket.get("usd", 0.0))


def over_budget() -> bool:
    return spent_today() >= DAILY_BUDGET_USD


def summary_line() -> str:
    spent = spent_today()
    amount = f"{spent:.4f}" if 0 < spent < 0.01 else f"{spent:.2f}"
    return f"aujourd'hui : {amount} $ (plafond {DAILY_BUDGET_USD:.0f} $)"
