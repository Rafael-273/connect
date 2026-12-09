"""Copy an editable project revision while referencing the same stored media."""
import re

from django.db.models import Q
from django.urls import reverse

from ..models.external_media import (
    ExternalMediaJob, ProjectBlockMedia, ProjectBrollAsset, ProjectNarration, ProjectOverlay,
    ProjectSourceProxy, TimelineRevision,
)
from ..models.media_segmentation import MediaSegmentationRequest


def _copy_row(row, **changes):
    fields = {
        field.attname: getattr(row, field.attname)
        for field in row._meta.concrete_fields
        if not field.primary_key and field.name not in {'public_id', 'created_at', 'update_at', 'deleted'}
    }
    for field in row._meta.concrete_fields:
        if field.name in changes:
            fields.pop(field.attname, None)
    return type(row).objects.create(**{**fields, **changes})


def duplicate_revision(source, target, revision, member):
    """Seed the copy with its own baseline revision and project-scoped IDs."""
    custom = {
        item.pk: _copy_row(item, project=target).pk
        for item in source.custom_blocks.all()
    }
    media = {
        item.pk: _copy_row(item, project=target, custom_block_id=custom.get(item.custom_block_id)).pk
        for item in source.block_media.all()
    }
    broll = {
        str(item.public_id): str(_copy_row(item, project=target, custom_block_id=custom.get(item.custom_block_id)).public_id)
        for item in source.broll_assets.all()
    }
    narrations = {
        str(item.public_id): str(_copy_row(
            item, project=target, created_by=member, reserved_credits=0, actual_credits=None,
        ).public_id)
        for item in source.narrations.filter(status=ProjectNarration.Status.READY)
    }
    for item in source.overlays.all():
        _copy_row(item, project=target)

    ids = {f'project-media-{key}': f'project-media-{value}' for key, value in media.items()}
    ids.update({f'custom-{key}': f'custom-{value}' for key, value in custom.items()})
    ids.update({f'c-{key}': f'c-{value}' for key, value in custom.items()})
    ids.update(broll)
    ids.update(narrations)
    token = re.compile(r'(?<![a-zA-Z0-9])(?:' + '|'.join(map(re.escape, ids)) + r')(?![a-zA-Z0-9])') if ids else None

    def remap_id(value):
        return token.sub(lambda match: ids[match[0]], value) if token else value

    requests = {}
    for item in MediaSegmentationRequest.objects.filter(project=source, cancelled_at__isnull=True):
        copied = _copy_row(item, project=target, member=member, source_id=remap_id(item.source_id))
        copied.masks.set(item.masks.all())
        requests[item.pk] = copied.pk

    tracks, cues = {}, {}
    if source.render_job_id:
        job = source.render_job
        target.render_job = ExternalMediaJob.objects.create(
            name=target.name, processing_project=target, created_by=member,
            preset_id=job.preset_id, subtitle_style_id=job.subtitle_style_id,
            translated_subtitle_style_id=job.translated_subtitle_style_id,
            original_language=job.original_language, output_languages=job.output_languages,
            translation_model=job.translation_model, status=ExternalMediaJob.Status.AWAITING_REVIEW,
        )
        for track in job.subtitle_tracks.all():
            saved = _copy_row(track, job=target.render_job)
            tracks[track.pk] = saved.pk
            for cue in track.cues.all():
                cues[cue.pk] = _copy_row(cue, track=saved).pk

    media_urls = {
        reverse('external_media_project_media_preview', args=[source.public_id, key]):
        reverse('external_media_project_media_preview', args=[target.public_id, value])
        for key, value in media.items()
    }

    def remap(value, key=None):
        if isinstance(value, dict):
            result = {remap_id(field): remap(item, field) for field, item in value.items()}
            if value.get('block_type') == 'custom' and value.get('block_id') in custom:
                result['block_id'] = custom[value['block_id']]
            if str(value.get('key') or '').startswith('custom-') and value.get('id') in custom:
                result['id'] = custom[value['id']]
            if 'track_id' in value and 'language' in value:
                if value.get('id') in cues:
                    result['id'] = cues[value['id']]
                if value['track_id'] in tracks:
                    result['track_id'] = tracks[value['track_id']]
            if value.get('kind') in {'upload', 'custom_upload', 'project_upload'}:
                reference = int(value['source_reference'])
                result['source_reference'] = str(media[reference])
            return result
        if isinstance(value, list):
            return [remap(item, key) for item in value]
        if key == 'hidden_caption_track_ids' and value in tracks:
            return tracks[value]
        if key == 'request_id' and value in requests:
            return requests[value]
        if isinstance(value, str):
            if key == 'url' or str(key).endswith('_url'):
                prefix, separator, query = value.partition('?')
                return media_urls.get(prefix, remap_id(prefix).replace(str(source.public_id), str(target.public_id))) + separator + query
            if key in {
                'id', 'editor_key', 'asset_id', 'source_id', 'related_source_id', 'reference_source_id',
                'source_ids', 'reference_source_ids', 'proxy_source_id', 'camera_source_id',
                'link_group_id', 'narration_id', 'block_key', 'key', 'block_order',
            }:
                return remap_id(value)
        return value

    for proxy in source.source_proxies.exclude(source_id__startswith='__timeline-review-'):
        _copy_row(proxy, project=target, source_id=remap_id(proxy.source_id))
    timeline = remap(revision.timeline)
    timeline['project'] = {**timeline.get('project', {}), 'id': str(target.public_id), 'name': target.name}
    timeline['timeline_revision'] = 1
    timeline.pop('review_video_revision_id', None)
    timeline['review_master_url'] = None
    manifest = remap(revision.source_manifest)
    job_id = str(target.render_job_id) if target.render_job_id else None
    manifest.update(project_id=str(target.public_id), processing_job_id=job_id)
    decisions = remap(revision.edit_decision_set)
    decisions.update(project_id=str(target.public_id), processing_job_id=job_id)
    target.current_timeline_revision = TimelineRevision.objects.create(
        project=target, revision=1, timeline=timeline, source_manifest=manifest,
        edit_decision_set=decisions, reason='Revisão copiada', created_by=member,
    )
    target.status = target.Status.AWAITING_REVIEW
    target.current_step = 'Em edição'
    target.configuration = remap(source.configuration or {})
    target.configuration.update(source_manifest=manifest, edit_decision_set=decisions)
    if target.configuration.get('caption_timing_review'):
        target.configuration['caption_timing_review']['job_id'] = target.render_job_id
    target.save(update_fields=['current_timeline_revision', 'render_job', 'status', 'current_step', 'configuration'])


def referenced_project_files(names, prefix=None):
    """Keep a project file alive while another project's media uses it."""
    protected = set()
    for model, fields in (
        (ProjectBlockMedia, ('file', 'preview_file', 'thumbnail')),
        (ProjectBrollAsset, ('file', 'preview_file')),
        (ProjectOverlay, ('image_file',)),
        (ProjectSourceProxy, ('proxy_file',)),
        (ProjectNarration, ('audio_file',)),
    ):
        for field in fields:
            condition = Q(**{f'{field}__in': names})
            if prefix:
                condition |= Q(**{f'{field}__startswith': f'{prefix}/'})
            protected.update(model.objects.filter(condition).values_list(field, flat=True))
    if prefix:
        protected.update(ProjectSourceProxy.objects.filter(
            metadata__timeline_thumbnail__name__startswith=f'{prefix}/',
        ).values_list('metadata__timeline_thumbnail__name', flat=True))
    return protected
