"""Bounded Render polling, with no credentials or raw API payload in logs."""
from datetime import timedelta
from decimal import Decimal
from urllib.parse import quote

import requests
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from website.models.processing_costs import ProcessingRate, ProcessingRun
from .pricing import Rate, estimate_attempt, select_rate
from .reconcile import apply_render_details

TERMINAL = {'completed', 'succeeded', 'failed', 'canceled'}


def price_attempts(run):
    """Only price complete attempts with a uniquely applicable stored tariff."""
    for attempt in run.attempts.all():
        # Discard stale estimates if timestamps or the tariff become unavailable.
        attempt.estimated_usd = None
        attempt.calculation_method = ''
        attempt.rate = None
        attempt.save(update_fields=['estimated_usd', 'calculation_method', 'rate'])
        if not run.compute_plan or not attempt.started_at or not attempt.finished_at:
            continue
        seconds = Decimal(str((attempt.finished_at - attempt.started_at).total_seconds()))
        tariffs = ProcessingRate.objects.filter(provider=run.provider, plan=run.compute_plan,
                                                effective_from__lte=attempt.started_at).filter(
            Q(effective_until__isnull=True) | Q(effective_until__gt=attempt.started_at))
        rates = [Rate(t.provider, t.plan, t.effective_from, t.effective_until,
                      t.fixed_hour_usd, t.cpu_hour_usd, t.memory_gb_hour_usd, t.minimum_usd) for t in tariffs]
        try:
            rate = select_rate(rates, run.provider, run.compute_plan, attempt.started_at)
        except ValueError:
            continue
        if not rate:
            continue
        estimate = estimate_attempt(rate, elapsed_seconds=seconds, cpu_seconds=attempt.cpu_seconds,
                                    memory_gb_seconds=attempt.memory_gb_seconds)
        if estimate:
            attempt.estimated_usd = estimate.usd
            attempt.calculation_method = estimate.method
            attempt.rate = next(t for t in tariffs if t.effective_from == rate.effective_from)
            attempt.save(update_fields=['estimated_usd', 'calculation_method', 'rate'])


def sync_one(run, *, session=None, force=False):
    if not force and run.status in TERMINAL and run.last_synced_at:
        return 'terminal'
    if not settings.RENDER_API_KEY or not run.external_id:
        return 'unavailable'
    session = session or requests.Session()
    try:
        response = session.get('https://api.render.com/v1/task-runs/' + quote(run.external_id, safe=''),
                               headers={'Authorization': 'Bearer ' + settings.RENDER_API_KEY}, timeout=(5, 20))
        if response.status_code != 200:
            retry = response.headers.get('Retry-After', '')
            seconds = min(3600, max(60, int(retry))) if retry.isdigit() else min(3600, 60 * 2**min(run.sync_failures, 6))
            raise SyncFailure(f'Render HTTP {response.status_code}', seconds)
        payload = response.json()
        run = apply_render_details(run.pk, payload)
        price_attempts(run)
        now = timezone.now()
        ProcessingRun.objects.filter(pk=run.pk).update(sync_error='', sync_failures=0,
            next_sync_at=None if run.status in TERMINAL else now + timedelta(minutes=2))
        return 'ok'
    except SyncFailure as exc:
        delay, message = exc.seconds, str(exc)
    except (requests.RequestException, ValueError, TypeError, KeyError):
        delay, message = min(3600, 60 * 2**min(run.sync_failures, 6)), 'Falha ao consultar ou interpretar resposta do Render.'
    ProcessingRun.objects.filter(pk=run.pk).update(sync_failures=run.sync_failures+1,
        sync_error=message, next_sync_at=timezone.now()+timedelta(seconds=delay))
    return 'error'


class SyncFailure(Exception):
    def __init__(self, message, seconds):
        super().__init__(message)
        self.seconds = seconds


def sync_pending(limit=50):
    now = timezone.now()
    rows = ProcessingRun.objects.filter(provider='render', external_id__isnull=False).filter(
        Q(next_sync_at__isnull=True) | Q(next_sync_at__lte=now)).filter(
        ~Q(status__in=TERMINAL) | Q(last_synced_at__isnull=True)).order_by('last_synced_at', 'pk')[:limit]
    result = {'ok': 0, 'error': 0, 'unavailable': 0, 'terminal': 0}
    for run in rows:
        # Claim the poll with a short database update; concurrent tabs or
        # administrators reuse the next permitted time rather than fan out.
        now = timezone.now()
        claimed = ProcessingRun.objects.filter(pk=run.pk).filter(
            Q(next_sync_at__isnull=True) | Q(next_sync_at__lte=now)).update(
            next_sync_at=now + timedelta(minutes=2))
        if not claimed:
            continue
        state = sync_one(run)
        result[state] += 1
        # Respect provider backoff globally instead of hammering subsequent runs.
        if state == 'error':
            break
    return result
