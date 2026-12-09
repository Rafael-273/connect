"""Dispatch heavyweight video project jobs to Render Workflows.

The Django web process stays on the primary host.  This module is deliberately
lazy about importing the Render SDK so local development and the existing
Celery-only deployment remain usable until the integration is enabled.
"""

from __future__ import annotations

from django.conf import settings
from django.utils import timezone


class RenderWorkflowError(RuntimeError):
    """The remote video worker could not be started safely."""


def enabled():
    return bool(settings.RENDER_WORKFLOW_ENABLED)


VIDEO_OPERATIONS = {
    'take-analysis', 'project-run', 'project-render', 'project-preview', 'broll-preview', 'review-preview',
    'review-render', 'preview-artifact', 'timeline-thumbnail', 'timeline-review-proxy', 'legacy-prepare', 'legacy-render', 'mastering-analyze',
    'mastering-render', 'premiere-export', 'stock-import', 'youtube-info', 'youtube-import',
}


def enqueue_video_work(operation, primary_id, secondary_id=None):
    """Start any media task on Render and return its run ID without waiting."""
    if operation not in VIDEO_OPERATIONS:
        raise ValueError(f'Unsupported Render video operation: {operation}')
    # Old web processes may still attempt this dispatch during rollout.
    if operation == 'timeline-review-proxy':
        return None
    token_operation = operation in {'preview-artifact', 'timeline-thumbnail'}
    if token_operation and (not isinstance(secondary_id, str) or not secondary_id):
        raise ValueError('A preview operation requires its lease token.')
    if not enabled():
        raise RenderWorkflowError('O processamento de vídeo requer Render Workflows habilitado.')
    if not settings.USE_S3:
        raise RenderWorkflowError(
            'O worker remoto exige USE_S3=TRUE para compartilhar os vídeos com a hospedagem principal.'
        )
    if not settings.RENDER_API_KEY or not settings.RENDER_WORKFLOW_TASK:
        raise RenderWorkflowError(
            'Defina RENDER_API_KEY e RENDER_WORKFLOW_TASK na hospedagem principal.'
        )
    from django.db import connection, transaction
    from website.processing_costs.dispatch import create_intent, dispatch_intent

    task_name = settings.RENDER_WORKFLOW_TASK
    if operation == 'take-analysis':
        prefix, separator, _ = task_name.rpartition('/')
        task_name = (prefix + separator if separator else '') + 'process_take_analysis'
    payload = [operation, int(primary_id), secondary_id if token_operation else int(secondary_id) if secondary_id is not None else None]
    from django.db.models import Q
    from website.models.processing_costs import ProcessingRun
    import hashlib
    from website.processing_costs.sync import TERMINAL

    # Serialize admission for this operation and entity. A lost HTTP response
    # or an expired provider key remains uncertain, never a reason to start a
    # second billable task. No network call occurs under the transaction.
    with transaction.atomic():
        if connection.vendor == 'postgresql':
            raw = f'{operation}:{int(primary_id)}'.encode()
            lock_id = int.from_bytes(hashlib.sha256(raw).digest()[:8], 'big', signed=True)
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(%s)', [lock_id])
        existing_runs = ProcessingRun.objects.filter(provider='render', operation=operation,
            primary_id=str(primary_id))
        # A different subtitle review is a different payload and must never
        # be silently represented by the task for an older review.
        if operation in {'review-render', 'stock-import'}:
            existing_runs = existing_runs.filter(secondary_id=str(secondary_id) if secondary_id is not None else '')
        existing = existing_runs.filter(
            Q(dispatch_status__in=['pending', 'uncertain', 'expired']) |
            (Q(external_id__isnull=False) & ~Q(status__in=TERMINAL))
        ).exclude(
            # A manually withdrawn intent that never attempted an HTTP
            # request cannot have a remote execution to reconcile.
            dispatch_status='expired', dispatch_attempts=0,
            dispatch_first_sent_at__isnull=True, external_id__isnull=True,
        ).order_by('-created_at').first()
        if existing:
            return existing.external_id
        intent = create_intent(operation, primary_id, secondary_id, task_name, payload)
        if connection.in_atomic_block and len(connection.atomic_blocks) > 1:
            transaction.on_commit(lambda: dispatch_intent(intent.pk), robust=True)
            return None
    return dispatch_intent(intent.pk)



def enqueue_project(project_id, operation):
    operation_map = {'run': 'project-run', 'render': 'project-render'}
    try:
        return enqueue_video_work(operation_map[operation], project_id)
    except KeyError as exc:
        raise ValueError(f'Unsupported project operation: {operation}') from exc
