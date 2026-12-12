"""Best-effort registration of dispatcher-created runs.

A successful remote start must never be treated as a failed dispatch because
accounting storage is temporarily unavailable. Historical recovery is still
required if the process dies between remote acceptance and this database write.
"""
import logging
from django.db import transaction
from django.conf import settings

from website.processing_costs.operations import OPERATIONS

logger = logging.getLogger(__name__)


def register_render_run(external_id, operation, primary_id, secondary_id, requested_at, **intent_fields):
    from website.models.external_media import (
        ExternalMediaJob, ExternalMediaProject, ExternalMediaProjectExport, ProjectBlockMedia,
        ProjectBrollAsset, ProjectPreviewArtifact, ProjectSourceProxy, StockImport, SubtitleReviewSession, YouTubeAudioImport,
    )
    from website.models.processing_costs import ProcessingRun

    spec = OPERATIONS.get(operation)
    if not spec:
        return None
    mappings = {
        'project': ExternalMediaProject,
        'project_block_media': ProjectBlockMedia,
        'broll_asset': ProjectBrollAsset,
        'stock_import': StockImport,
        'youtube_audio_import': YouTubeAudioImport,
        'source_proxy': ProjectSourceProxy,
        'preview_artifact': ProjectPreviewArtifact,
        'subtitle_review_session': SubtitleReviewSession,
        'project_export': ExternalMediaProjectExport,
        'external_media_job': ExternalMediaJob,
    }
    # A savepoint keeps an accounting failure from poisoning the caller's transaction.
    with transaction.atomic():
        model = mappings.get(spec.primary)
        entity = model.objects.filter(pk=primary_id).first() if model else None
        project_id = entity.pk if spec.primary == 'project' and entity else getattr(entity, 'project_id', None)
        if spec.primary == 'external_media_job' and entity:
            project_id = entity.processing_project_id or ExternalMediaProject.objects.filter(
                render_job_id=entity.pk,
            ).values_list('pk', flat=True).first()
        defaults = {
            'operation': operation, 'stage': spec.stage, 'requested_at': requested_at,
            'primary_id': str(primary_id), 'secondary_id': str(secondary_id) if secondary_id is not None and spec.secondary != 'lease' else '',
            'project_id': project_id,
            # Only configured explicitly for the currently deployed task.
            'compute_plan': getattr(settings, 'RENDER_WORKFLOW_COMPUTE_PLAN', ''),
            'code_version': getattr(settings, 'RENDER_WORKFLOW_CODE_VERSION', ''),
        }
        if spec.primary == 'project_block_media' and entity:
            defaults['media_id'] = entity.pk
        if spec.secondary == 'timeline_revision' and secondary_id and project_id:
            from website.models.external_media import TimelineRevision
            revision = TimelineRevision.objects.filter(pk=secondary_id, project_id=project_id).first()
            if revision:
                defaults['revision_id'] = revision.pk
        if external_id is None:
            return ProcessingRun.objects.create(provider='render', external_id=None, **defaults, **intent_fields)
        run, _ = ProcessingRun.objects.get_or_create(provider='render', external_id=str(external_id), defaults=defaults)
        return run


def safe_register_render_run(*args):
    try:
        return register_render_run(*args)
    except Exception:
        logger.exception('processing_cost_run_registration_failed')
        return None
