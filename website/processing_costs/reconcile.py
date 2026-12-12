"""Apply a documented Render task-run response without guessing missing metrics."""
import re

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from website.models.processing_costs import ProcessingAttempt, ProcessingRun

TERMINAL = {'completed', 'succeeded', 'failed', 'canceled'}
SUCCEEDED = {'completed', 'succeeded'}
STATUSES = TERMINAL | {'pending', 'running', 'paused', 'suspended', 'sleeping'}


def redact_render_error(message):
    # Provider errors can echo signed asset URLs or credentials from subprocesses.
    message = re.sub(r'https?://[^\s\x27\x22]+', '[URL removida]', message)
    message = re.sub(r'(?i)\bBearer\s+[^\s,;]+', 'Bearer [removido]', message)
    for secret in (settings.RENDER_API_KEY, settings.RENDER_WORKFLOW_READ_API_KEY):
        if secret:
            message = message.replace(secret, '[removido]')
    return message[:4000]


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        result = parse_datetime(value)
    except ValueError:
        return None
    if result is not None and timezone.is_naive(result):
        return None
    return result


def _stale_status(current, incoming):
    return current in TERMINAL and incoming != current and not {current, incoming} <= SUCCEEDED


def _timestamps(record, payload, fields):
    for local, remote in fields:
        if value := _time(payload.get(remote)):
            setattr(record, local, value)


@transaction.atomic
def apply_render_details(run_id, payload, *, reject_stale=False):
    """Persist run/attempts idempotently; unknown billing data remains unknown."""
    run = ProcessingRun.objects.select_for_update().get(pk=run_id, provider='render')
    if not isinstance(payload, dict) or not run.external_id or payload.get('id') != run.external_id:
        raise ValueError('Render task-run ID does not match the ledger record')
    status = payload.get('status')
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError('Invalid Render task-run status')
    task_id = payload.get('taskId')
    if task_id and (not isinstance(task_id, str) or len(task_id) > 160
                    or (run.provider_task_id and run.provider_task_id != task_id)):
        raise ValueError('Invalid or changed Render task ID')
    attempts = payload.get('attempts')
    if not isinstance(attempts, list):
        raise ValueError('Render response does not contain an attempts list')
    if _stale_status(run.status, status):
        if reject_stale:
            raise ValueError('Render response conflicts with a terminal snapshot')
        return run
    existing = {attempt.number: attempt for attempt in run.attempts.all()}
    seen = set()
    for item in attempts:
        if not isinstance(item, dict) or type(item.get('attempt')) is not int or not 0 <= item['attempt'] <= 2147483647:
            raise ValueError('Invalid Render attempt number')
        number, attempt_status = item['attempt'], item.get('status')
        if (number in seen or item.get('taskRunId') not in (None, run.external_id)
                or not isinstance(attempt_status, str) or attempt_status not in STATUSES):
            raise ValueError('Invalid Render attempt details')
        seen.add(number)
        attempt = existing.get(number) or ProcessingAttempt(run=run, number=number)
        if _stale_status(attempt.status, attempt_status):
            continue
        attempt.status = attempt_status
        _timestamps(attempt, item, [('enqueued_at', 'enqueuedAt'), ('started_at', 'startedAt'),
                                    ('finished_at', 'completedAt')])
        if isinstance(item.get('error'), str):
            attempt.error_message = redact_render_error(item['error'])
        if attempt.pk:
            attempt.save(update_fields=['status', 'enqueued_at', 'started_at', 'finished_at', 'error_message'])
        else:
            attempt.save(force_insert=True)
    run.status = status
    _timestamps(run, payload, [('started_at', 'startedAt'), ('finished_at', 'completedAt')])
    for local, remote in [('parent_external_id', 'parentTaskRunId'), ('root_external_id', 'rootTaskRunId')]:
        if isinstance(payload.get(remote), str) and payload[remote]:
            setattr(run, local, payload[remote][:160])
    if isinstance(payload.get('error'), str):
        run.error_message = redact_render_error(payload['error'])
    run.provider_task_id = task_id or run.provider_task_id
    run.last_synced_at = timezone.now()
    run.save(update_fields=['status', 'started_at', 'finished_at', 'provider_task_id', 'parent_external_id',
                            'root_external_id', 'error_message', 'last_synced_at', 'updated_at'])
    return run
