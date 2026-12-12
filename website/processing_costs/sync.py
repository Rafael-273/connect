"""Read-only Render reconciliation and pricing outside the editor request path."""
import logging
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import quote

import requests
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from website.models.processing_costs import ProcessingAttempt, ProcessingRate, ProcessingRun, ProcessingSyncState
from .pricing import Rate, estimate_attempt, select_rate
from .reconcile import TERMINAL, apply_render_details

logger = logging.getLogger(__name__)
TASK_RUNS_URL = 'https://api.render.com/v1/task-runs'
REMOTE_MISSING = 'Render HTTP 404'
SYNC_LOCK_ID = 170047320


def render_read_key():
    return settings.RENDER_WORKFLOW_READ_API_KEY or settings.RENDER_API_KEY


@contextmanager
def render_sync_lock():
    # Identical to the session-lock strategy used by the existing paid-traffic runner.
    if connection.vendor != 'postgresql':
        yield True
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [SYNC_LOCK_ID])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [SYNC_LOCK_ID])


def price_attempts(run):
    """Price eligible attempts together, without consulting the provider."""
    rates = {}
    for tariff in ProcessingRate.objects.filter(provider=run.provider, plan=run.compute_plan):
        rates[tariff.effective_from] = (
            tariff.pk, Rate(tariff.provider, tariff.plan, tariff.effective_from, tariff.effective_until,
                            tariff.fixed_hour_usd, tariff.cpu_hour_usd,
                            tariff.memory_gb_hour_usd, tariff.minimum_usd))
    rules = [rule for _, rule in rates.values()]
    changed = []
    for attempt in run.attempts.all():
        previous = (attempt.estimated_usd, attempt.calculation_method, attempt.rate_id)
        attempt.estimated_usd, attempt.calculation_method, attempt.rate_id = None, '', None
        if attempt.status in TERMINAL and attempt.started_at and attempt.finished_at:
            elapsed = attempt.finished_at - attempt.started_at
            seconds = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds).scaleb(-6)
            try:
                rule = select_rate(rules, run.provider, run.compute_plan, attempt.started_at)
            except ValueError:
                rule = None
            if rule and seconds > 0:
                estimate = estimate_attempt(rule, elapsed_seconds=seconds, cpu_seconds=attempt.cpu_seconds,
                                            memory_gb_seconds=attempt.memory_gb_seconds)
                if estimate:
                    attempt.estimated_usd = estimate.usd.quantize(Decimal('0.0000000001'))
                    attempt.calculation_method = estimate.method
                    attempt.rate_id = rates[rule.effective_from][0]
        if previous != (attempt.estimated_usd, attempt.calculation_method, attempt.rate_id):
            changed.append(attempt)
    if changed:
        ProcessingAttempt.objects.bulk_update(changed, ['estimated_usd', 'calculation_method', 'rate'])


def retry_deadline(headers, now, minimum):
    candidates = [now + timedelta(seconds=minimum)]
    after = headers.get('Retry-After', '')
    if after.isdigit():
        candidates.append(now + timedelta(seconds=min(int(after), 31536000)))
    elif after:
        try:
            candidates.append(parsedate_to_datetime(after))
        except (ValueError, TypeError, OverflowError):
            pass
    reset = headers.get('RateLimit-Reset', '')
    if reset.isdigit():
        seconds = int(reset)
        # The reference calls this an epoch, but its example is a relative value.
        if seconds >= 1_000_000_000:
            seconds -= int(now.timestamp())
        candidates.append(now + timedelta(seconds=min(max(0, seconds), 31536000)))
    return max(value for value in candidates if timezone.is_aware(value))


def observe_provider_limit(response):
    """Persist the shared cooldown so a new runner also honors it."""
    status, headers = response.status_code, response.headers
    exhausted = headers.get('RateLimit-Remaining') == '0'
    if status not in (401, 403, 429, 503) and not exhausted:
        return False
    now = timezone.now()
    minimum = 300 if status in (401, 403) else 60
    ProcessingSyncState.objects.update_or_create(provider='render', defaults={
        'next_allowed_at': retry_deadline(headers, now, minimum),
        'last_error': f'Render HTTP {status}' if status != 200 else 'Limite de consultas do Render atingido.',
    })
    return True


@transaction.atomic
def reconcile_snapshot(run_id, payload):
    run = apply_render_details(run_id, payload, reject_stale=True)
    price_attempts(run)
    now = timezone.now()
    next_sync = None
    if run.status not in TERMINAL:
        next_sync = now + timedelta(minutes=2 if run.status in {'pending', 'running'} else 10)
    elif (run.finished_at or run.requested_at or run.created_at) > now - timedelta(minutes=30):
        # Allow a bounded follow-up if a newly finished snapshot lacks attempts or timings.
        attempts = run.attempts.all()
        if not attempts.exists() or attempts.filter(
            Q(status__in=['pending', 'running']) | Q(started_at__isnull=False, finished_at__isnull=True)
        ).exists():
            next_sync = now + timedelta(minutes=5)
    ProcessingRun.objects.filter(pk=run.pk).update(sync_error='', sync_failures=0, next_sync_at=next_sync)


def _sync_one(run, session):
    now = timezone.now()
    fallback = min(3600, 60 * 2**min(run.sync_failures, 6))
    stop = False
    try:
        response = session.get(
            TASK_RUNS_URL + '/' + quote(run.external_id, safe=''),
            headers={'Authorization': 'Bearer ' + render_read_key(), 'Accept': 'application/json'},
            timeout=(3, 8), allow_redirects=False,
        )
        stop = observe_provider_limit(response)
        if response.status_code == 200:
            reconcile_snapshot(run.pk, response.json())
            return 'ok', stop
        message = f'Render HTTP {response.status_code}'
        retry_at = retry_deadline(response.headers, now, fallback)
        if response.status_code == 404:
            recent = (run.dispatch_confirmed_at or run.requested_at or run.created_at) > now - timedelta(hours=1)
            if not recent or run.sync_failures >= 2:
                retry_at = None
    except ProcessingRun.DoesNotExist:
        # A concurrent dispatch confirmation can merge an imported placeholder.
        return 'skipped', stop
    except requests.exceptions.JSONDecodeError:
        message, retry_at = 'Resposta de Task Run inválida.', now + timedelta(seconds=fallback)
    except requests.Timeout:
        message, retry_at = 'Tempo limite ao consultar o Render.', now + timedelta(seconds=fallback)
    except requests.RequestException:
        message, retry_at = 'Falha de comunicação com o Render.', now + timedelta(seconds=fallback)
    except (ValueError, TypeError, KeyError):
        message, retry_at = 'Resposta de Task Run inválida.', now + timedelta(seconds=fallback)

    ProcessingRun.objects.filter(pk=run.pk).update(
        sync_failures=F('sync_failures') + 1, sync_error=message, next_sync_at=retry_at,
    )
    logger.warning('render_task_run_sync_failed run=%s reason=%s', run.pk, message)
    return ('remote_missing' if retry_at is None else 'error'), stop


def sync_one(run, *, session=None, force=False):
    """Explicit reconciliation of one row, with the same provider lock as a batch."""
    if not render_read_key() or run.provider != 'render' or not run.external_id:
        return 'unavailable'
    with render_sync_lock() as acquired, requests.Session() as default_session:
        if not acquired or _cooling_down():
            return 'deferred'
        try:
            run.refresh_from_db()
        except ProcessingRun.DoesNotExist:
            return 'skipped'
        if not force and run.status in TERMINAL and run.last_synced_at and not run.next_sync_at:
            return 'terminal'
        status, _ = _sync_one(run, session or default_session)
        return status


def _cooling_down():
    return ProcessingSyncState.objects.filter(provider='render', next_allowed_at__gt=timezone.now()).exists()


def sync_pending(limit=50, *, session=None):
    result = dict.fromkeys(('ok', 'error', 'remote_missing', 'unavailable', 'deferred', 'skipped'), 0)
    if not render_read_key():
        result['unavailable'] = 1
        return result

    with render_sync_lock() as acquired, requests.Session() as default_session:
        if not acquired or _cooling_down():
            result['deferred'] = 1
            return result
        now = timezone.now()
        deadline = monotonic() + 45
        rows = ProcessingRun.objects.filter(provider='render', external_id__isnull=False).exclude(external_id='').filter(
            Q(next_sync_at__isnull=True) | Q(next_sync_at__lte=now),
            ~Q(status__in=TERMINAL) | Q(last_synced_at__isnull=True) | Q(next_sync_at__isnull=False),
        ).exclude(sync_error=REMOTE_MISSING, next_sync_at__isnull=True).order_by(
            F('next_sync_at').asc(nulls_first=True), 'requested_at', 'pk',
        )[:max(1, min(limit, 100))]
        ProcessingSyncState.objects.update_or_create(provider='render', defaults={
            'last_checked_at': now, 'last_error': '', 'next_allowed_at': None,
        })
        for run in rows:
            status, stop = _sync_one(run, session or default_session)
            result[status] += 1
            if stop or monotonic() >= deadline:
                break
    logger.info('render_ledger_sync %s', result)
    return result


@transaction.atomic
def request_missing_recheck():
    state, _ = ProcessingSyncState.objects.select_for_update().get_or_create(provider='render')
    now = timezone.now()
    if state.last_recheck_requested_at and state.last_recheck_requested_at > now - timedelta(minutes=15):
        return None
    count = ProcessingRun.objects.filter(provider='render', sync_error=REMOTE_MISSING,
                                         next_sync_at__isnull=True).update(next_sync_at=now)
    if count:
        state.last_recheck_requested_at = now
        state.save(update_fields=['last_recheck_requested_at'])
    return count


def reprice_runs(*, task_id=None, verified_plan=None):
    """Recalculate locally, optionally assigning a verified immutable task's plan."""
    rows = ProcessingRun.objects.filter(provider='render').annotate(
        has_attempts=Exists(ProcessingAttempt.objects.filter(run_id=OuterRef('pk'))),
    )
    if task_id:
        rows = rows.filter(provider_task_id=task_id)
    else:
        rows = rows.filter(has_attempts=True).exclude(compute_plan='')
    count = conflicts = 0
    for pk in rows.order_by('pk').values_list('pk', flat=True).iterator():
        with transaction.atomic():
            run = ProcessingRun.objects.select_for_update().filter(pk=pk).first()
            if run is None:
                continue
            if verified_plan and run.compute_plan and run.compute_plan != verified_plan:
                conflicts += 1
                continue
            if verified_plan and not run.compute_plan:
                run.compute_plan = verified_plan
                run.save(update_fields=['compute_plan'])
            price_attempts(run)
            count += 1
    return count, conflicts
