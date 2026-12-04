"""Pure pricing calculations; rates and measurements must be supplied by the caller.

No default tariff is inferred for historical runs. Monetary values are USD and
remain unrounded so aggregation does not accumulate per-attempt rounding error.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Rate:
    provider: str
    plan: str
    effective_from: datetime
    effective_until: datetime | None = None
    hourly_usd: Decimal | None = None
    cpu_hour_usd: Decimal | None = None
    memory_gb_hour_usd: Decimal | None = None
    minimum_usd: Decimal | None = None

    def applies(self, provider, plan, at):
        return (self.provider == provider and self.plan == plan
                and self.effective_from <= at
                and (self.effective_until is None or at < self.effective_until))


@dataclass(frozen=True)
class Estimate:
    usd: Decimal
    method: str


def _quantity(value):
    if value is None or isinstance(value, float):
        return None
    try:
        result = Decimal(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return result if result.is_finite() and result >= 0 else None


def estimate_attempt(rate, *, elapsed_seconds=None, cpu_seconds=None, memory_gb_seconds=None):
    """Estimate one billable attempt, or return None if required data is absent.

    Fixed plans use wall-clock execution time, not accumulated CPU time.
    Flex needs integrated memory usage (GB-seconds), not peak memory.
    """
    if rate.hourly_usd is not None:
        elapsed, price = _quantity(elapsed_seconds), _quantity(rate.hourly_usd)
        if elapsed is None or price is None:
            return None
        return Estimate(elapsed * price / Decimal(3600), 'fixed_wall_seconds')
    cpu, memory = _quantity(cpu_seconds), _quantity(memory_gb_seconds)
    cpu_price, memory_price = _quantity(rate.cpu_hour_usd), _quantity(rate.memory_gb_hour_usd)
    if any(value is None for value in (cpu, memory, cpu_price, memory_price)):
        return None
    amount = (cpu * cpu_price + memory * memory_price) / Decimal(3600)
    if rate.minimum_usd is not None:
        minimum = _quantity(rate.minimum_usd)
        if minimum is None:
            return None
        amount = max(amount, minimum)
    return Estimate(amount, 'consumption_cpu_and_memory')


def select_rate(rates, provider, plan, at):
    """Reject overlapping tariffs instead of silently choosing a price."""
    applicable = [rate for rate in rates if rate.applies(provider, plan, at)]
    if len(applicable) > 1:
        raise ValueError('Overlapping tariffs for the same provider and plan')
    return applicable[0] if applicable else None
