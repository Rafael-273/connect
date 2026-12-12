"""Best effort monotonic measurements: do not infer bytes or subprocess CPU."""
import contextvars
import logging
import time
from contextlib import contextmanager
from functools import wraps

from django.db import transaction

logger = logging.getLogger(__name__)
_context = contextvars.ContextVar('processing_metrics_context', default={})


@contextmanager
def metric_context(**values):
    token = _context.set({**_context.get(), **values})
    try:
        yield
    finally:
        _context.reset(token)


def record(phase, *, duration_ms=None, status='ok', scope='wall', **values):
    try:
        from website.models.processing_costs import ProcessingMetric
        attrs = {**_context.get(), **values}
        # A savepoint prevents metrics errors from poisoning the caller's transaction.
        with transaction.atomic():
            ProcessingMetric.objects.create(phase=phase, duration_ms=duration_ms, status=status,
                                            measurement_scope=scope, **attrs)
    except Exception:
        logger.warning('processing_metric_unavailable', exc_info=False)


@contextmanager
def measure(phase, **values):
    start = time.monotonic_ns()
    status = 'ok'
    try:
        yield
    except BaseException:
        status = 'error'
        raise
    finally:
        record(phase, duration_ms=max(0, (time.monotonic_ns()-start)//1_000_000), status=status, **values)


def workflow_instrumented(func, *, compute_plan=''):
    @wraps(func)
    def wrapper(operation, primary_id, secondary_id=None, intent_id=None):
        project_id, run_id = None, None
        if intent_id:
            try:
                from website.models.processing_costs import ProcessingRun
                run = ProcessingRun.objects.filter(
                    provider='render', intent_id=intent_id, operation=operation, primary_id=str(primary_id),
                ).only('pk', 'project_id', 'compute_plan').first()
                if run:
                    run_id, project_id = run.pk, run.project_id
                    if compute_plan and run.compute_plan != compute_plan:
                        from website.processing_costs.sync import price_attempts, TERMINAL
                        with transaction.atomic():
                            current = ProcessingRun.objects.select_for_update().get(pk=run_id)
                            if current.compute_plan != compute_plan:
                                current.compute_plan = compute_plan
                                current.save(update_fields=['compute_plan'])
                                if current.last_synced_at and current.status in TERMINAL:
                                    price_attempts(current)
            except Exception:
                logger.warning('processing_workflow_plan_unavailable', exc_info=False)
        try:
            from website.processing_costs.operations import OPERATIONS
            from website.models import external_media as models
            primary = OPERATIONS[operation].primary
            names = {'project': 'ExternalMediaProject', 'project_block_media': 'ProjectBlockMedia',
                     'broll_asset': 'ProjectBrollAsset', 'stock_import': 'StockImport', 'youtube_audio_import': 'YouTubeAudioImport', 'preview_artifact': 'ProjectPreviewArtifact',
                     'source_proxy': 'ProjectSourceProxy', 'subtitle_review_session': 'SubtitleReviewSession',
                     'project_export': 'ExternalMediaProjectExport'}
            model = getattr(models, names[primary])
            entity = model.objects.filter(pk=primary_id).first()
            project_id = (entity.pk if primary == 'project' and entity else getattr(entity, 'project_id', None)) or project_id
        except Exception:
            pass
        with metric_context(operation=operation, project_id=project_id, run_id=run_id):
            phases = {'take-analysis': 'take_analysis', 'timeline-thumbnail': 'thumbnail',
                      'project-render': 'final_render', 'review-render': 'final_render',
                      'legacy-render': 'final_render', 'premiere-export': 'export',
                      'project-run': 'project_preparation', 'legacy-prepare': 'project_preparation'}
            with measure_python_process(), measure(phases.get(operation, 'workflow_local')):
                return func(operation, primary_id, secondary_id, intent_id)
    return wrapper


def update_comparison_context(**values):
    """Record observed facts only for a safely correlated run."""
    context = _context.get()
    if not context.get('run_id') or context.get('operation') not in {'project-preview', 'broll-preview'}:
        return
    try:
        from website.models.processing_costs import ProcessingRun
        with transaction.atomic():
            run = ProcessingRun.objects.select_for_update().get(pk=context['run_id'])
            run.comparison_context = {**(run.comparison_context or {}), **values}
            run.save(update_fields=['comparison_context', 'updated_at'])
    except Exception:
        logger.warning('processing_comparison_context_unavailable', exc_info=False)


def record_workflow_revision(revision):
    """Capture the revision selected by the running pipeline."""
    run_id = _context.get().get('run_id')
    if not run_id or revision is None:
        return
    try:
        from website.models.processing_costs import ProcessingRun
        with transaction.atomic():
            ProcessingRun.objects.filter(pk=run_id, project_id=revision.project_id,
                                         revision__isnull=True).update(revision_id=revision.pk)
    except Exception:
        logger.warning('processing_workflow_revision_unavailable', exc_info=False)


@contextmanager
def measure_python_process():
    """CPU is process-wide, excludes children; peak is lifetime, not task peak."""
    try:
        import resource
        import sys
        from decimal import Decimal
        start_cpu = time.process_time_ns()
    except Exception:
        yield
        return
    try:
        yield
    finally:
        try:
            usage = resource.getrusage(resource.RUSAGE_SELF)
            peak = int(usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024))
            cpu = Decimal(time.process_time_ns()-start_cpu) / Decimal(1_000_000_000)
            record('python_process_resources', scope='python_process_lifetime_peak', cpu_seconds=cpu, peak_memory_bytes=peak)
        except Exception:
            logger.warning('processing_resource_metric_unavailable', exc_info=False)



def profiled(phase):
    """Measure an existing operation without changing its return or errors."""
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with measure(phase):
                return func(*args, **kwargs)
        return wrapped
    return decorate
