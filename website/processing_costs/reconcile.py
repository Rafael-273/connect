"""Apply a documented Render task-run response without guessing missing metrics."""
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from website.models.processing_costs import ProcessingAttempt, ProcessingRun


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


@transaction.atomic
def apply_render_details(run_id, payload):
    """Persist run/attempts idempotently; unknown billing data remains unknown."""
    run = ProcessingRun.objects.select_for_update().get(pk=run_id, provider='render')
    if not run.external_id or payload.get('id') != run.external_id:
        raise ValueError('Render task-run ID does not match the ledger record')
    terminal = {'completed', 'succeeded', 'failed', 'canceled'}
    # An older poll must not revert a terminal snapshot to a running state.
    if run.status in terminal and payload.get('status') not in terminal:
        return run
    attempts = payload.get('attempts')
    if not isinstance(attempts, list):
        raise ValueError('Render response does not contain an attempts list')
    for item in attempts:
        if not isinstance(item, dict) or type(item.get('attempt')) is not int or item['attempt'] < 0:
            raise ValueError('Invalid Render attempt number')
        attempt, _ = ProcessingAttempt.objects.get_or_create(run=run, number=item['attempt'])
        attempt.status = str(item.get('status') or 'pending')[:32]
        attempt.enqueued_at = _time(item.get('enqueuedAt'))
        attempt.started_at = _time(item.get('startedAt'))
        attempt.finished_at = _time(item.get('completedAt'))
        attempt.error_message = str(item.get('error') or '')
        attempt.save(update_fields=['status', 'enqueued_at', 'started_at', 'finished_at', 'error_message'])
    run.status = str(payload.get('status') or 'pending')[:32]
    run.started_at = _time(payload.get('startedAt'))
    run.finished_at = _time(payload.get('completedAt'))
    run.parent_external_id = str(payload.get('parentTaskRunId') or '')[:160]
    run.root_external_id = str(payload.get('rootTaskRunId') or '')[:160]
    run.error_message = str(payload.get('error') or '')
    run.last_synced_at = timezone.now()
    run.save(update_fields=['status', 'started_at', 'finished_at', 'parent_external_id',
                            'root_external_id', 'error_message', 'last_synced_at', 'updated_at'])
    return run
