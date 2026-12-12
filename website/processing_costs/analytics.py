"""Financial and performance calculations; absent observations stay absent."""
from bisect import bisect_right
from decimal import Decimal
from statistics import median

from django.db.models import Count, Exists, OuterRef, Q, Sum
from website.models.processing_costs import ProcessingAttempt, ProcessingExchangeRate


def run_cost_coverage(runs):
    attempts = ProcessingAttempt.objects.filter(run_id=OuterRef('pk'))
    return runs.annotate(
        has_estimate=Exists(attempts.filter(estimated_usd__isnull=False)),
        has_confirmation=Exists(attempts.filter(confirmed_usd__isnull=False)),
    ).aggregate(
        estimated=Count('pk', filter=Q(has_estimate=True)),
        without_estimate=Count('pk', filter=Q(has_estimate=False)),
        confirmed=Count('pk', filter=Q(has_confirmation=True)),
        without_confirmation=Count('pk', filter=Q(has_confirmation=False)),
    )


def conversion_total(attempts, amount_field='estimated_usd'):
    rates = list(ProcessingExchangeRate.objects.order_by('effective_from').values_list('effective_from', 'brl_per_usd'))
    dates = [row[0] for row in rates]
    total, covered = Decimal(0), 0
    for amount, at, snapshot in attempts.values_list(amount_field, 'started_at', 'exchange_rate_brl').iterator():
        if amount is None:
            continue
        if snapshot is not None:
            total += amount * snapshot
            covered += 1
            continue
        if at is None:
            continue
        index = bisect_right(dates, at) - 1
        if index >= 0:
            total += amount * rates[index][1]
            covered += 1
    return (total if covered else None), covered


def comparable_samples(attempts, limit=5000):
    """Compare only equal, explicitly observed workload context and compute plan."""
    required = ('source_duration_ms', 'width', 'height', 'file_count', 'cut_count', 'timeline_complexity', 'cache')
    buckets = {}
    entries = attempts.filter(status__in=['completed', 'succeeded'], started_at__isnull=False,
                              finished_at__isnull=False).select_related('run').order_by('-pk')[:limit]
    for attempt in entries:
        run = attempt.run
        context = run.comparison_context or {}
        if not run.code_version or not run.compute_plan or any(k not in context or context[k] is None for k in required):
            continue
        dimensions = tuple(str(context[k]) for k in required)
        key = (run.operation, run.compute_plan, dimensions, run.code_version)
        seconds = (attempt.finished_at - attempt.started_at).total_seconds()
        if seconds < 0:
            continue
        bucket = buckets.setdefault(key, {'durations': [], 'costs': []})
        bucket['durations'].append(seconds)
        if attempt.estimated_usd is not None:
            bucket['costs'].append(attempt.estimated_usd)
    output = []
    for (operation, plan, dimensions, version), data in sorted(buckets.items()):
        samples = sorted(data['durations'])
        output.append({'operation': operation, 'plan': plan, 'dimensions': dimensions, 'version': version,
                       'count': len(samples), 'median': median(samples),
                       'p90': samples[(9 * (len(samples)-1))//10] if len(samples) >= 20 else None,
                       'cost': sum(data['costs'], Decimal(0))/len(data['costs']) if data['costs'] else None,
                       'priced': len(data['costs'])})
    return output
