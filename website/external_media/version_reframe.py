"""Optional subject detection using the existing Render video worker."""
from copy import deepcopy
import logging

from django.db import transaction
from django.db.models import F

from ..models.external_media import ExternalMediaProject, ProjectSourceProxy, TimelineRevision
from .auto_reframe import AutoReframeService
from .canonical import SourceManifestBuilder
from .media_input import media_input_factory
from .services import VideoAssemblyService

logger = logging.getLogger(__name__)


def analyze_take(field, width, height):
    source = media_input_factory(field).get_ffmpeg_input()
    analysis_width, analysis_height = VideoAssemblyService()._video_dimensions(source)
    plan = AutoReframeService(priority='body').analyze(source, width, height)
    if plan and plan.keyframes:
        return {'plan': plan.as_dict(), 'analysis_width': analysis_width, 'analysis_height': analysis_height}
    return None


@transaction.atomic
def mark_fallback(project_id):
    project = ExternalMediaProject.objects.select_for_update().filter(pk=project_id).first()
    if project and project.configuration.get('smart_reframe_status') == 'pending':
        project.configuration['smart_reframe_status'] = 'fallback'
        project.save(update_fields=['configuration', 'update_at'])


def run(project_id, revision_id):
    project = ExternalMediaProject.objects.filter(
        pk=project_id, current_timeline_revision_id=revision_id,
        status=ExternalMediaProject.Status.AWAITING_REVIEW,
    ).select_related('current_timeline_revision').first()
    if not project:
        # A member may already have saved or submitted this edition.
        mark_fallback(project_id)
        return {'applied': 0}
    if project.configuration.get('smart_reframe_status') != 'pending':
        return {'applied': 0}
    revision = project.current_timeline_revision
    sequence = revision.timeline['sequence']
    decisions = deepcopy(revision.edit_decision_set)
    operations = decisions.setdefault('operations', [])
    used_sources = {clip['asset_id'] for clip in revision.timeline.get('clips', [])}
    proxies = {
        proxy.source_id: proxy.proxy_file
        for proxy in project.source_proxies.filter(status=ProjectSourceProxy.Status.READY).exclude(proxy_file='')
    }
    found = 0
    for source in revision.source_manifest.get('sources', []):
        source_id = source['id']
        if source_id not in used_sources or (source.get('metadata') or {}).get('skip_extra_processing'):
            continue
        matching = [item for item in operations if item.get('type') == 'reframe' and item.get('source_id') == source_id]
        global_decision = next((item for item in reversed(matching)
                                if 'segment_start_ms' not in (item.get('metadata') or {})), None)
        if global_decision and (
            not global_decision.get('enabled', True) or (global_decision.get('metadata') or {}).get('manual_transform')
        ):
            continue
        try:
            field = proxies.get(source_id) or SourceManifestBuilder.resolve_field(project, source)
            reference = analyze_take(field, sequence['width'], sequence['height'])
        except Exception as exc:
            logger.warning('version_reframe_source_unavailable project=%s error_type=%s', project_id, type(exc).__name__)
            continue
        if not reference:
            continue
        if global_decision is None:
            global_decision = {'id': f'reframe-source-{source_id}', 'type': 'reframe', 'enabled': True,
                               'source_id': source_id, 'origin': 'AUTO', 'metadata': {}}
            operations.append(global_decision)
        global_decision['plan_reference'] = reference
        found += 1

    with transaction.atomic():
        locked = ExternalMediaProject.objects.select_for_update().filter(pk=project_id).first()
        if not locked or locked.configuration.get('smart_reframe_status') != 'pending':
            return {'applied': 0}
        unchanged = (
            locked.current_timeline_revision_id == revision_id
            and locked.status == ExternalMediaProject.Status.AWAITING_REVIEW
        )
        locked.configuration['smart_reframe_status'] = 'ready' if unchanged and found else 'fallback'
        if unchanged and found:
            timeline = deepcopy(revision.timeline)
            timeline['decisions'] = operations
            timeline['timeline_revision'] = revision.revision + 1
            locked.current_timeline_revision = TimelineRevision.objects.create(
                project=locked, revision=revision.revision + 1, parent=revision, timeline=timeline,
                source_manifest=revision.source_manifest, edit_decision_set=decisions,
                reason='Reenquadramento inteligente', created_by=revision.created_by,
            )
            locked.editorial_version = F('editorial_version') + 1
        locked.save(update_fields=['current_timeline_revision', 'editorial_version', 'configuration', 'update_at'])
    return {'applied': found if unchanged else 0}
