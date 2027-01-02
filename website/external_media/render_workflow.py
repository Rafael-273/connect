"""Dispatch heavyweight video project jobs to Render Workflows.

The Django web process stays on the primary host.  This module is deliberately
lazy about importing the Render SDK so local development and the existing
Celery-only deployment remain usable until the integration is enabled.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone


class RenderWorkflowError(RuntimeError):
    """The remote video worker could not be started safely."""


def enabled():
    return bool(settings.RENDER_WORKFLOW_ENABLED)


VIDEO_OPERATIONS = {
    'take-analysis', 'project-run', 'project-render', 'project-preview', 'broll-preview', 'review-preview',
    'review-render', 'preview-artifact', 'timeline-thumbnail', 'timeline-review-proxy', 'legacy-prepare', 'legacy-render', 'mastering-analyze',
    'mastering-render', 'premiere-export', 'version-reframe', 'stock-import', 'youtube-info', 'youtube-import',
}


def _blocking_runs(operation, primary_id, secondary_id=None):
    from website.models.processing_costs import ProcessingRun
    from website.processing_costs.reconcile import TERMINAL

    runs = ProcessingRun.objects.filter(provider='render', operation=operation, primary_id=str(primary_id))
    if operation in {'review-render', 'stock-import'}:
        runs = runs.filter(secondary_id=str(secondary_id) if secondary_id is not None else '')
    return runs.filter(
        Q(dispatch_status__in=['pending', 'uncertain', 'expired']) |
        (Q(external_id__isnull=False) & ~Q(status__in=TERMINAL))
    ).exclude(
        # An intent withdrawn before attempting to send cannot have a remote run.
        dispatch_status='expired', dispatch_attempts=0,
        dispatch_first_sent_at__isnull=True, external_id__isnull=True,
    ).order_by('-created_at')


def _reconcile_project_operation(project_id, operation):
    if not enabled():
        return
    from website.processing_costs.on_demand import recover_one

    run = _blocking_runs(operation, project_id).filter(
        project_id=project_id, external_id__isnull=False,
    ).exclude(external_id='').first()
    if run:
        recover_one(project_id=project_id, run_id=run.pk)


def reconcile_project_render(project_id):
    _reconcile_project_operation(project_id, 'project-render')


def reconcile_project_run(project_id):
    _reconcile_project_operation(project_id, 'project-run')


def refresh_queued_project_run(project):
    """Recover the current submission or surface a queue entry the provider cannot run."""
    if not enabled():
        return
    from website.models.processing_costs import ProcessingRun
    from website.processing_costs.on_demand import recover_one
    from website.processing_costs.reconcile import TERMINAL

    run = ProcessingRun.objects.filter(
        project=project, provider='render', operation='project-run', primary_id=str(project.pk),
    ).order_by('-created_at').first()
    stage = project.stage_started_at
    queued_at = stage or project.created_at
    is_current = run and (run.created_at >= queued_at or bool(run.external_id and run.external_id == project.celery_task_id))
    # An older confirmed run can be checked safely. Only a current intent can be resent.
    if is_current or (run and run.external_id):
        recover_one(project_id=project.pk, run_id=run.pk)
        run.refresh_from_db()
        project.refresh_from_db()
    if project.status != project.Status.PENDING or project.progress != 2 or project.started_at or project.stage_started_at != stage:
        return

    if run and run.dispatch_status == 'expired' and not run.external_id:
        error = 'O Render não confirmou o envio. Verifique a execução anterior no Render antes de tentar novamente.'
    elif is_current and run.status in TERMINAL:
        error = 'A execução no Render terminou antes de iniciar o projeto. Você pode gerar o vídeo novamente.'
    elif not is_current and (not run or run.status in TERMINAL) and timezone.now() - queued_at >= timedelta(minutes=2):
        error = 'Nenhuma execução foi registrada no Render para este envio. Você pode gerar o vídeo novamente.'
    else:
        return

    type(project).objects.filter(pk=project.pk, status=project.Status.PENDING, progress=2,
        started_at__isnull=True, stage_started_at=stage).update(
        status=project.Status.ERROR, current_step='Processamento não iniciado no Render',
        error_message=error, finished_at=timezone.now(), update_at=timezone.now(),
    )
    project.refresh_from_db()


def enqueue_video_work(operation, primary_id, secondary_id=None, *, require_new=False):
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
    import hashlib

    # Serialize admission for this operation and entity. A lost HTTP response
    # or an expired provider key remains uncertain, never a reason to start a
    # second billable task. No network call occurs under the transaction.
    with transaction.atomic():
        if connection.vendor == 'postgresql':
            raw = f'{operation}:{int(primary_id)}'.encode()
            lock_id = int.from_bytes(hashlib.sha256(raw).digest()[:8], 'big', signed=True)
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(%s)', [lock_id])
        existing = _blocking_runs(operation, primary_id, secondary_id).first()
        if existing:
            if require_new:
                if existing.dispatch_status == 'expired':
                    raise RenderWorkflowError('O envio anterior precisa ser verificado no Render antes de tentar novamente.')
                raise RenderWorkflowError('A execução anterior ainda está ativa ou aguarda confirmação no Render. Tente novamente em instantes.')
            return existing.external_id
        intent = create_intent(operation, primary_id, secondary_id, task_name, payload)
        if connection.in_atomic_block and len(connection.atomic_blocks) > 1:
            transaction.on_commit(lambda: dispatch_intent(intent.pk), robust=True)
            return None
    return dispatch_intent(intent.pk)



def enqueue_project(project_id, operation, *, require_new=False):
    operation_map = {'run': 'project-run', 'render': 'project-render'}
    try:
        return enqueue_video_work(operation_map[operation], project_id, require_new=require_new)
    except KeyError as exc:
        raise ValueError(f'Unsupported project operation: {operation}') from exc
