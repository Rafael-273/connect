"""Render Workflow entry point for heavyweight external-media project jobs."""

from __future__ import annotations

import os
from functools import partial

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'connect.settings')

import django

django.setup()

from asgiref.sync import sync_to_async
from django.conf import settings
from render_sdk import Retry, Workflows

from website.external_media.services import ExternalMediaProjectPipeline
from website.external_media.tasks import (
    _project_execution_lock,
    analyze_video_mastering,
    analyze_source_take,
    create_project_preview,
    create_project_broll_preview,
    create_preview_artifact,
    create_subtitle_review_preview,
    create_timeline_thumbnail,
    create_timeline_review_proxy,
    export_premiere_project,
    import_stock_media,
    youtube_audio,
    master_video,
    prepare_external_media,
    render_external_media,
    render_reviewed_subtitles,
)
from website.models.external_media import ExternalMediaProject
from website.external_media.ffmpeg_versions import local_ffmpeg_versions
import logging

logging.getLogger(__name__).info('workflow_media_binaries %s', local_ffmpeg_versions())


app = Workflows()
VIDEO_COMPUTE_PLAN = '4c-8g'


@app.task(plan=VIDEO_COMPUTE_PLAN, timeout_seconds=21600, retry=Retry(max_retries=0, wait_duration_ms=1000))
async def process_video_work(operation: str, primary_id: int, secondary_id: int | str | None = None, intent_id: str | None = None):
    """Run the synchronous Django pipeline outside Render's async event loop."""
    return await sync_to_async(_process_video_work, thread_sensitive=True)(
        operation, primary_id, secondary_id, intent_id,
    )


@app.task(plan=VIDEO_COMPUTE_PLAN, timeout_seconds=6900, retry=Retry(max_retries=2, wait_duration_ms=60000))
async def process_take_analysis(operation: str, primary_id: int, secondary_id: int | None = None, intent_id: str | None = None):
    """Independent retry/timeout budget for optional source analysis."""
    if operation != 'take-analysis':
        raise ValueError('Unsupported source-analysis operation')
    return await sync_to_async(_process_video_work, thread_sensitive=True)(operation, primary_id, secondary_id, intent_id)


@app.task(plan=VIDEO_COMPUTE_PLAN, timeout_seconds=300, retry=Retry(max_retries=0, wait_duration_ms=1000))
async def process_person_segmentation(operation: str, primary_id: int, secondary_id: int | None = None, intent_id: str | None = None):
    if operation != 'person-segmentation' or not intent_id:
        raise ValueError('Invalid segmentation intent')
    return await sync_to_async(_process_video_work, thread_sensitive=True)(operation, primary_id, secondary_id, intent_id)


from website.processing_costs.instrumentation import workflow_instrumented

@partial(workflow_instrumented, compute_plan=VIDEO_COMPUTE_PLAN)
def _process_video_work(operation: str, primary_id: int, secondary_id: int | str | None = None, intent_id: str | None = None):
    """Execute every external-media task without requiring a Celery worker."""
    primary_id = int(primary_id)
    if not settings.USE_S3:
        raise RuntimeError(
            'USE_S3=TRUE é obrigatório no Render Workflow para acessar a mídia da hospedagem principal.'
        )

    if operation == 'version-reframe':
        from website.external_media.version_reframe import run
        return run(primary_id, int(secondary_id))

    if operation == 'person-segmentation':
        from website.external_media.segmentation_worker import run_segmentation
        return run_segmentation(primary_id, intent_id)

    if operation in {'project-run', 'project-render'}:
        with _project_execution_lock(primary_id) as acquired:
            if not acquired:
                return {'skipped': True, 'reason': 'project-already-processing'}
            project = ExternalMediaProject.objects.only('status').get(pk=primary_id)
            if project.status in {
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.CANCELLED,
            }:
                return {'skipped': True, 'reason': 'project-is-terminal'}
            pipeline = ExternalMediaProjectPipeline()
            if operation == 'project-run':
                pipeline.run(primary_id)
            else:
                pipeline.render(primary_id)
        project.refresh_from_db(fields=['status', 'progress'])
        return {'project_id': primary_id, 'operation': operation, 'status': project.status, 'progress': project.progress}

    # These are the same task bodies used by Celery. Calling ``run`` keeps the
    # state transitions and error handling in one place while Render provides
    # the queue, compute and scale-to-zero behaviour.
    tasks = {
        'stock-import': (import_stock_media, [primary_id, secondary_id or 1]),
        'youtube-info': (youtube_audio, [primary_id, 'info']),
        'youtube-import': (youtube_audio, [primary_id, 'import']),
        'take-analysis': (analyze_source_take, [primary_id]),
        'project-preview': (create_project_preview, [primary_id]),
        'preview-artifact': (create_preview_artifact, [primary_id, secondary_id]),
        'timeline-thumbnail': (create_timeline_thumbnail, [primary_id, secondary_id]),
        'timeline-review-proxy': (create_timeline_review_proxy, [primary_id, secondary_id]),
        'broll-preview': (create_project_broll_preview, [primary_id]),
        'review-preview': (create_subtitle_review_preview, [primary_id]),
        'review-render': (render_reviewed_subtitles, [primary_id, secondary_id]),
        'legacy-prepare': (prepare_external_media, [primary_id]),
        'legacy-render': (render_external_media, [primary_id]),
        'mastering-analyze': (analyze_video_mastering, [primary_id]),
        'mastering-render': (master_video, [primary_id]),
        'premiere-export': (export_premiere_project, [primary_id]),
    }
    try:
        task, arguments = tasks[operation]
    except KeyError as exc:
        raise ValueError(f'Unsupported video operation: {operation}') from exc
    result = task.run(*arguments)
    return {'operation': operation, 'id': primary_id, 'result': result}


if __name__ == '__main__':
    app.start()
