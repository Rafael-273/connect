import logging
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone
from openai import APIConnectionError, APIStatusError

from website.models import PaidAccountState, PaidCampaign, PaidOperation, PaidRecommendation, PaidResearch

from .campaigns import PERMISSIONS, audit, deliver_campaign, preventive_pause, release_failed_budget_reservation
from .meta import MetaClient, MetaError
from .metrics import summarize, sync_delivery, sync_insights
from .research import run_research

logger = logging.getLogger(__name__)


@contextmanager
def runner_lock():
    if connection.vendor != 'postgresql':
        yield True
        return
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s)', [170047319])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s)', [170047319])


def recover_interrupted(research_only=False):
    interrupted = PaidOperation.objects.filter(state='running')
    if research_only:
        interrupted = interrupted.filter(kind='research')
    interrupted.filter(kind__in=PERMISSIONS).update(state='uncertain', error='Execução interrompida. Confira a Meta.')
    PaidResearch.objects.filter(pk__in=interrupted.values('research_id'), status='running').update(status='queued')
    interrupted.exclude(kind__in=PERMISSIONS).update(state='queued')


def claim(research_only=False):
    with transaction.atomic():
        available = PaidOperation.objects.select_for_update().filter(state='queued', next_attempt__lte=timezone.now())
        if research_only:
            available = available.filter(kind='research')
        operation = available.order_by('next_attempt', 'pk').first()
        if operation:
            operation.state = 'running'
            operation.attempts += 1
            operation.claimed_at = timezone.now()
            operation.save(update_fields=['state', 'attempts', 'claimed_at'])
        return operation


def execute(operation):
    if operation.kind in PERMISSIONS:
        deliver_campaign(operation)
    elif operation.kind == 'research':
        if not PaidResearch.objects.filter(pk=operation.research_id, status='queued').update(status='running'):
            return
        run_research(operation.research)
    else:
        raise ValidationError('Tipo de operação indisponível.')


def process_jobs(limit, research_only=False):
    recover_interrupted(research_only)
    count = 0
    for _ in range(limit):
        operation = claim(research_only)
        if operation is None:
            break
        process_operation(operation)
        count += 1
    return count


def process_operation(operation):
    retry = 0
    message = ''
    state = 'done'
    try:
        execute(operation)
    except MetaError as exc:
        state, message = ('uncertain' if exc.uncertain else 'failed'), str(exc)
        if exc.retryable and not exc.uncertain:
            retry = max(exc.retry_after, 60 * 2 ** operation.attempts)
    except ValidationError as exc:
        state, message = 'failed', ' '.join(exc.messages)
    except APIConnectionError:
        state, message, retry = 'failed', 'Conexão com o provedor de IA indisponível.', 60 * 2 ** operation.attempts
    except APIStatusError as exc:
        state, message = 'failed', f'O provedor de IA retornou HTTP {exc.status_code}.'
        if exc.status_code in {429, 500, 502, 503, 504}:
            retry = 60 * 2 ** operation.attempts
    except Exception as exc:
        state = 'uncertain' if operation.kind in PERMISSIONS else 'failed'
        message = 'Falha no processamento. Consulte o histórico ou tente novamente.'
        logger.warning('paid_operation_failed kind=%s id=%s error=%s', operation.kind, operation.pk, type(exc).__name__)
    if retry and operation.attempts < 4:
        state = 'queued'
        operation.next_attempt = timezone.now() + timedelta(seconds=retry)
    with transaction.atomic():
        operation.refresh_from_db(fields=['state'])
        if operation.state == 'cancelled':
            return
        operation.state = state
        operation.error = message
        operation.finished_at = None if state == 'queued' else timezone.now()
        operation.save(update_fields=['state', 'error', 'next_attempt', 'finished_at'])
        if operation.research_id and state != 'done':
            PaidResearch.objects.filter(pk=operation.research_id).exclude(status='cancelled').update(
                status=state, error=message,
            )
        if operation.kind == 'pause_ad' and state == 'failed':
            PaidRecommendation.objects.filter(pk=operation.payload.get('recommendation'), status='queued').update(status='pending')
        if operation.kind == 'budget' and state == 'failed':
            release_failed_budget_reservation(operation)
        if operation.campaign_id and state in {'failed', 'uncertain'}:
            audit(operation.campaign, operation.user, operation.kind, origin='worker',
                  result={'operation': str(operation.key), 'status': state, 'error': message})


def run_sync(force=False, days=30):
    if not settings.PAID_META_ACCOUNT_ID:
        return False
    state, _ = PaidAccountState.objects.get_or_create(account_id=settings.PAID_META_ACCOUNT_ID)
    now = timezone.now()
    operational = force or not state.last_operational_sync or now - state.last_operational_sync >= timedelta(
        minutes=settings.PAID_OPERATIONS_INTERVAL_MINUTES,
    )
    metrics = force or not state.last_sync or now - state.last_sync >= timedelta(minutes=settings.PAID_METRICS_INTERVAL_MINUTES)
    if not operational and not metrics:
        return False
    try:
        client = MetaClient()
        if operational:
            sync_delivery(client, state)
        if metrics:
            sync_insights(client, state, days)
        if settings.PAID_META_WRITES_ENABLED and settings.PAID_PREVENTIVE_PAUSE_PERCENT:
            for campaign in PaidCampaign.objects.filter(
                external=False, meta_account_id=state.account_id, meta_configured_status='ACTIVE',
            ).exclude(meta_id=None):
                spend = summarize(campaign.insights.filter(level='campaign', breakdown=''))['spend']
                preventive_pause(client, campaign, spend)
    except MetaError as exc:
        state.error = str(exc)
        state.save(update_fields=['error'])
        raise
    return True
