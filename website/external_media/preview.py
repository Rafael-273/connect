import re
from copy import deepcopy
from datetime import timedelta
import logging
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from django.core.files import File
from django.conf import settings
from django.db import transaction
from django.db.models import F, Max
from django.urls import reverse
from django.utils import timezone

from ..models.external_media import (
    project_editor_settings,
    ExternalMediaProject,
    MediaTemplatePlugin,
    PreviewSession,
    ProxyProfile,
    ProjectBrollAsset,
    ProjectBlockMedia,
    ProjectSourceProxy,
    SubtitleCue, SubtitleStyle, SubtitleTrack,
    TimelineMutation,
    TimelineRevision,
)
from .canonical import EditDecisionSetBuilder, ProjectProcessingState, SourceManifestBuilder
from .exceptions import ExternalMediaError
from .services import ExternalMediaProjectPipeline, MusicService, StorageService, SubtitleService, VideoAssemblyService
from .quality_control import MediaQualityService
from .overlays import OverlayTimelineService
from .transitions import normalize_transitions
from .broll import BrollTimelineService
from .blend_modes import blend_patch
from .caption_design import CAPTION_GLOW_DEFAULTS, SUBTITLE_FONT_CHOICES, caption_font_face, resolve_caption_style
from .caption_segmentation import caption_part_windows, split_caption_text
from .caption_visibility import editorial_captions_enabled
from . import audio_effects, broll_keyframes, source_audio
from .workspace import JobWorkspace
from .video_order import clip_range, order_clips, timeline_mapping, relocate_item

logger = logging.getLogger(__name__)


# The final interactive-review assembly is 30 fps. A manual cut may be as
# short as one rendered frame, which is important for trimming a take's tail.
MIN_MANUAL_CUT_MS = 33

# Before this version, a phone video carrying a 90°/270° display rotation
# could have its proxy calculated from its encoded (landscape) dimensions.
# FFmpeg then rotated the frame and scaled it into that landscape geometry,
# permanently stretching the people in the browser preview.  Keep this value
# with the proxy rather than trusting an old READY status, so projects opened
# after the fix transparently get one correctly shaped source proxy.
# Version 3 also rebuilds phone MOV proxies with their audio timestamps rebased
# to the video clock. Older cached proxies can retain a delayed AAC start PTS.
# Version 5 preserves the last video frame and audio tail through AAC proxy
# encodes; v4 proxies can accumulate per-take timing drift.
SOURCE_PROXY_GEOMETRY_VERSION = 5
REVIEW_MASTER_PROXY_ID = '__review-master__'
TIMELINE_REVIEW_PROXY_PREFIX = '__timeline-review-r'
TIMELINE_REVIEW_TIMING_VERSION = 3
TIMELINE_REVIEW_PROXY_LEASE = timedelta(minutes=15)


class ProjectProxyService:
    @staticmethod
    def original_review_master(project):
        proxy = project.source_proxies.filter(
            source_id=REVIEW_MASTER_PROXY_ID, status=ProjectSourceProxy.Status.READY,
        ).exclude(proxy_file='').first()
        if proxy:
            return proxy.proxy_file
        job = project.render_job
        # Delivery replaces this field with the edited assembly. Its clock
        # cannot be used to seek original source ranges after delivery.
        if job and not job.rendered_from_timeline_revision:
            return job.original_video
        return None

    @staticmethod
    def timeline_review_proxy_id(revision):
        video_revision_id = (revision.timeline or {}).get('review_video_revision_id') or revision.pk
        return f'{TIMELINE_REVIEW_PROXY_PREFIX}{video_revision_id}__'

    @classmethod
    def has_usable_timeline_review_proxy(cls, proxy, revision):
        metadata = (proxy.metadata or {}) if proxy else {}
        return bool(
            proxy
            and proxy.status == ProjectSourceProxy.Status.READY
            and proxy.proxy_file
            and metadata.get('timing_version') == TIMELINE_REVIEW_TIMING_VERSION
            and metadata.get('timeline_revision_id') == ((revision.timeline or {}).get('review_video_revision_id') or revision.pk)
        )

    @classmethod
    def _claim_timeline_review_proxy(cls, project, revision, profile):
        """Claim one revision proxy render without holding a DB lock for FFmpeg.

        The lease is persisted with the proxy so separate Celery workers (and
        not just separate HTTP requests) agree on the single active render.
        A stale lease is safely recovered after a worker crash.
        """
        with transaction.atomic():
            proxy, _ = ProjectSourceProxy.objects.get_or_create(
                project=project,
                source_id=cls.timeline_review_proxy_id(revision),
                profile=profile,
                defaults={'source_storage_name': project.render_job.original_video.name},
            )
            proxy = ProjectSourceProxy.objects.select_for_update().get(pk=proxy.pk)
            if cls.has_usable_timeline_review_proxy(proxy, revision):
                return proxy, None
            metadata = dict(proxy.metadata or {})
            active_lease = metadata.get('generation_lease')
            if (
                proxy.status == ProjectSourceProxy.Status.PENDING
                and active_lease
                and timezone.now() - proxy.update_at < TIMELINE_REVIEW_PROXY_LEASE
            ):
                return proxy, None
            lease = uuid.uuid4().hex
            metadata['generation_lease'] = lease
            proxy.status = ProjectSourceProxy.Status.PENDING
            proxy.error_message = ''
            proxy.source_storage_name = project.render_job.original_video.name
            proxy.metadata = metadata
            proxy.save(update_fields=[
                'status', 'error_message', 'source_storage_name', 'metadata', 'update_at',
            ])
            return proxy, lease

    @classmethod
    def _profile(cls, project):
        # Preview quality is a system-wide setting.  Keeping it independent
        # from each template prevents templates from producing different
        # review proxies while there is only one supported profile.
        profile = ProxyProfile.objects.filter(is_active=True, is_default=True).first()
        if not profile:
            profile, created = ProxyProfile.objects.get_or_create(
                code='community-1',
                defaults={
                    'name': 'Community 1',
                    'max_width': 960,
                    'fps': 30,
                    'video_crf': 27,
                    'is_default': True,
                    'is_active': True,
                },
            )
            if not created and (not profile.is_active or not profile.is_default):
                profile.is_active = True
                profile.is_default = True
                profile.save(update_fields=['is_active', 'is_default', 'update_at'])
        return profile

    @staticmethod
    def _needs_legacy_review_master(project, state):
        """Keep the baked fallback for incomplete or unverifiable framing plans.

        This mirrors the conservative checks in sourcePlan in the browser. A
        valid plan is rendered against each shared source proxy, so transcoding
        the full assembled review master again cannot improve that playback.
        """
        revision = project.current_timeline_revision if project.current_timeline_revision_id else None
        timeline = (revision.timeline or {}) if revision else {}
        decisions = (revision.edit_decision_set or {}) if revision else (state.get_edit_decision_set() or {})
        if not isinstance(timeline, dict) or not isinstance(decisions, dict):
            return True
        all_operations = decisions.get('operations') or []
        if not isinstance(all_operations, list) or any(not isinstance(op, dict) for op in all_operations):
            return True
        if any(not isinstance(op.get('metadata') or {}, dict) for op in all_operations):
            return True
        operations = [op for op in all_operations
                      if op.get('type') == 'reframe' and op.get('enabled', True)
                      and not (op.get('metadata') or {}).get('manual_transform')]
        references = [op.get('plan_reference') for op in operations]
        if not revision and not operations:
            plans = state.get_auto_reframe_plans()
            if not isinstance(plans, list) or any(item is not None and not isinstance(item, dict) for item in plans):
                return True
            references = [item for item in plans if item and item.get('plan')]
        if not references:
            return bool(operations)
        sequence = timeline.get('sequence') or {}
        preset = project_editor_settings(project).preset
        try:
            output_width = float(sequence.get('width') or preset.width or 0)
            output_height = float(sequence.get('height') or preset.height or 0)
            if not all(math.isfinite(x) and x > 0 for x in (output_width, output_height)):
                return True
            ratio = output_width / output_height
            for reference in references:
                if not isinstance(reference, dict):
                    return True
                plan = reference.get('plan') or {}
                width, height = float(reference.get('analysis_width') or 0), float(reference.get('analysis_height') or 0)
                crop_width, crop_height = float(plan.get('crop_width') or 0), float(plan.get('crop_height') or 0)
                if not all(math.isfinite(x) and x > 0 for x in (width, height, crop_width, crop_height)):
                    return True
                if crop_width > width or crop_height > height or abs(crop_width / crop_height - ratio) > .02 * ratio:
                    return True
                frames = plan.get('keyframes')
                if not isinstance(frames, list) or not frames:
                    return True
                previous = None
                for frame in frames:
                    values = [float(frame[key]) for key in ('time_seconds', 'x', 'y')]
                    if not all(math.isfinite(value) for value in values) or (previous is not None and values[0] <= previous):
                        return True
                    previous = values[0]
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return True
        return False

    @classmethod
    def prepare(cls, project):
        state = ProjectProcessingState(project)
        manifest = state.get_source_manifest() or SourceManifestBuilder.build(project, project.render_job_id)
        profile = cls._profile(project)
        storage = StorageService()
        assembly = VideoAssemblyService(storage=storage)
        quality = MediaQualityService(assembly.runner)
        errors = []
        for source in manifest.get('sources') or []:
            field = SourceManifestBuilder.resolve_field(project, source)
            proxy, _ = ProjectSourceProxy.objects.get_or_create(
                project=project,
                source_id=source['id'],
                profile=profile,
                defaults={'source_storage_name': field.name},
            )
            try:
                from .source_proxies import SharedSourceProxyService
                shared = SharedSourceProxyService.resolve(field, profile, project.public_id, project_id=project.pk, operation='project-run')
                unchanged = (proxy.status == ProjectSourceProxy.Status.READY
                             and proxy.source_storage_name == field.name
                             and proxy.proxy_file.name == shared.file.name
                             and (proxy.metadata or {}).get('shared_key') == shared.key)
                if not unchanged:
                    proxy.source_storage_name = field.name
                    proxy.proxy_file.name = shared.file.name
                    proxy.duration_ms = shared.duration_ms
                    proxy.metadata = {'geometry_version': SOURCE_PROXY_GEOMETRY_VERSION,
                                      'shared_key': shared.key, 'profile': profile.code}
                    proxy.status = ProjectSourceProxy.Status.READY
                    proxy.error_message = ''
                    proxy.save()
                if source.get('kind') in {'upload', 'custom_upload', 'project_upload'}:
                    ProjectBlockMedia.objects.filter(
                        project=project, pk=source.get('source_reference'), file=field.name,
                    ).exclude(preview_file=shared.file.name,
                              preview_status=ProjectBlockMedia.PreviewStatus.READY).update(
                        preview_file=shared.file.name, preview_status=ProjectBlockMedia.PreviewStatus.READY,
                        preview_error='', update_at=timezone.now(),
                    )
                try:
                    from .thumbnails import TimelineThumbnailService
                    if not unchanged:
                        TimelineThumbnailService.request(proxy)
                except Exception:
                    logger.warning('Não foi possível agendar miniatura do take %s.', proxy.pk, exc_info=True)
            except Exception as exc:
                proxy.status = ProjectSourceProxy.Status.ERROR
                proxy.error_message = str(exc)[:255]
                proxy.save(update_fields=['status', 'error_message', 'source_storage_name', 'update_at'])
                errors.append(source.get('filename') or source['id'])
        # Only old/incomplete framing plans need the baked master fallback.
        # Existing proxy records stay intact for projects that already have one.
        job = project.render_job
        if (job and job.original_video and not job.rendered_from_timeline_revision
                and cls._needs_legacy_review_master(project, state)):
            master_proxy, _ = ProjectSourceProxy.objects.get_or_create(
                project=project,
                source_id=REVIEW_MASTER_PROXY_ID,
                profile=profile,
                defaults={'source_storage_name': job.original_video.name},
            )
            if not (
                master_proxy.status == ProjectSourceProxy.Status.READY
                and master_proxy.proxy_file
                and master_proxy.source_storage_name == job.original_video.name
                and (master_proxy.metadata or {}).get('geometry_version') == SOURCE_PROXY_GEOMETRY_VERSION
            ):
                master_proxy.source_storage_name = job.original_video.name
                try:
                    media_input = storage.input(job.original_video)
                    with JobWorkspace(
                        project.public_id,
                        'continuous-review-preview',
                        estimated_bytes=media_input.workspace_estimate(needs_proxy=True),
                    ) as workspace:
                        output = workspace.file('proxy', 'review-master.mp4')
                        input_source = media_input.get_ffmpeg_input()
                        assembly.create_proxy(input_source, output, profile=profile)
                        if assembly._has_audio(input_source):
                            quality.validate_preview_proxy(
                                output, expected_duration_ms=assembly._duration_ms(input_source),
                            ).require_ok()
                        master_proxy.duration_ms = assembly._duration_ms(output)
                        with output.open('rb') as handle:
                            master_proxy.proxy_file.save('review-master.mp4', File(handle), save=False)
                    master_proxy.metadata = {
                        'geometry_version': SOURCE_PROXY_GEOMETRY_VERSION,
                        'profile': profile.code,
                        'kind': 'continuous_review_master',
                        'temporal_parity': 'verified_by_duration',
                    }
                    master_proxy.status = ProjectSourceProxy.Status.READY
                    master_proxy.error_message = ''
                    master_proxy.save()
                except Exception as exc:
                    # A missing convenience proxy must never block an editor
                    # that can still fall back to the assembled master.
                    master_proxy.status = ProjectSourceProxy.Status.ERROR
                    master_proxy.error_message = str(exc)[:255]
                    master_proxy.save(update_fields=['status', 'error_message', 'source_storage_name', 'update_at'])
        if errors:
            raise ExternalMediaError(
                'Não foi possível preparar o preview de: ' + ', '.join(errors[:3]) + '.'
            )
        return manifest

    @staticmethod
    def review_video_is_needed(project, revision):
        def video_id(item):
            return (item.timeline or {}).get('review_video_revision_id') or item.pk
        requested_id = video_id(revision)
        return any(
            candidate is not None and video_id(candidate) == requested_id
            for candidate in (project.current_timeline_revision, project.approved_timeline_revision)
        )

    @classmethod
    def build_timeline_review_proxy(cls, project_id, revision_id):
        """Render one lightweight, continuous source for a timeline revision.

        This is a delivery-preview, not merely a transport proxy: its main
        video, B-roll, overlays and ASS subtitles are rendered server-side
        from the immutable revision. The browser must not draw those layers a
        second time once this asset is ready.
        """
        project = ExternalMediaProject.objects.select_related(
            'template_version__preset', 'template_version__preview_proxy_profile', 'render_job',
            'current_timeline_revision', 'approved_timeline_revision',
        ).get(pk=project_id)
        revision = TimelineRevision.objects.get(pk=revision_id, project=project)
        # Slider/cut edits may queue many immutable snapshots before the worker
        # reaches them. Only the active or approved picture is useful. Resolve
        # the shared video identity so an audio-only child does not discard its
        # parent's still-needed preview. Undo makes an older revision active
        # again and must remain eligible for generation.
        if not cls.review_video_is_needed(project, revision):
            logger.info('Ignorando preview substituído: projeto %s, revisão %s.', project_id, revision_id)
            return None
        video_revision_id = (revision.timeline or {}).get('review_video_revision_id')
        if video_revision_id:
            revision = TimelineRevision.objects.get(pk=video_revision_id, project=project)
        job = project.render_job
        if not job or not job.original_video:
            return None
        profile = cls._profile(project)
        proxy, lease = cls._claim_timeline_review_proxy(project, revision, profile)
        if lease is None:
            return proxy
        pipeline = ExternalMediaProjectPipeline()
        storage, assembly, quality = pipeline.storage, pipeline.assembly, pipeline.quality
        try:
            preset = project_editor_settings(project).preset
            with JobWorkspace(
                project.public_id, f'timeline-review-r{revision.revision}',
                estimated_bytes=pipeline._project_workspace_estimate(project, needs_proxy=True),
            ) as workspace:
                main_output, _, intervals, _ = pipeline._assemble_revision_base(
                    project, workspace.path, revision, preview=True,
                )
                expected_duration_ms = sum(item['end_ms'] - item['start_ms'] for item in intervals)
                proxy_width, proxy_height = assembly._video_dimensions(main_output)
                rendered_layers = []
                output = main_output
                duration_ms = expected_duration_ms
                if (revision.timeline or {}).get('camera_segments'):
                    from .multicam import MulticamRenderService
                    output = MulticamRenderService(assembly.runner, storage).apply(
                        project, revision, output, workspace.file('output', 'timeline-review-multicam.mp4'),
                        proxy_width, proxy_height, duration_ms=duration_ms,
                    )
                    rendered_layers.append('MULTICAM')
                brolls = list((revision.timeline or {}).get('brolls') or [])
                if brolls:
                    from .broll import BrollRenderService

                    broll_output = workspace.file('output', 'timeline-review-broll.mp4')
                    output = BrollRenderService(assembly.runner, storage).apply(
                        project, output, broll_output, brolls, proxy_width, proxy_height,
                        duration_ms=duration_ms,
                    )
                    output = BrollRenderService(assembly.runner, storage).mix_audio(
                        project, output, workspace.file('output', 'timeline-review-broll-audio.mp4'), brolls, duration_ms,
                    )
                    rendered_layers.append('BROLL')
                overlays = list((revision.timeline or {}).get('overlays') or [])
                if overlays:
                    from .overlays import OverlayRenderService

                    overlay_output = workspace.file('output', 'timeline-review-overlays.mp4')
                    output = OverlayRenderService(assembly.runner).apply(
                        output, overlay_output, overlays, proxy_width, proxy_height, workspace.path,
                        sequence=revision.timeline['sequence'],
                    )
                    rendered_layers.append('OVERLAYS')
                from .caption_visibility import visible_caption_tracks
                tracks = visible_caption_tracks(job.subtitle_tracks.all().order_by('language', 'pk'), revision)
                if tracks and editorial_captions_enabled(project_editor_settings(project), revision.timeline):
                    from .services import RenderService

                    subtitle_output = workspace.file('output', 'timeline-review-subtitles.mp4')
                    source_style = resolve_caption_style(job, revision, 'source')
                    translated_style = resolve_caption_style(job, revision, 'translated')
                    RenderService(assembly.runner).render_tracks(
                        output, tracks, subtitle_output, preset,
                        translated_style if len(tracks) == 1 and not tracks[0].is_source else source_style,
                        workspace.path, source_language=job.original_language,
                        translated_style=translated_style,
                    )
                    output = subtitle_output
                    rendered_layers.append('CAPTIONS')
                # Do not mark a continuous review proxy as ready solely
                # because FFmpeg exited successfully.  An AAC stream can
                # still begin seconds after the picture, which recreates the
                # silent-take/caption drift bug this proxy is meant to avoid.
                quality.validate_preview_proxy(
                    output,
                    expected_duration_ms=expected_duration_ms,
                    expected_width=proxy_width,
                    expected_height=proxy_height,
                ).require_ok()
                proxy.duration_ms = assembly._duration_ms(output)
                with output.open('rb') as handle:
                    proxy.proxy_file.save('timeline-review.mp4', File(handle), save=False)
            with transaction.atomic():
                locked_proxy = ProjectSourceProxy.objects.select_for_update().get(pk=proxy.pk)
                # A replacement worker may have recovered an expired lease
                # while this long FFmpeg process was still ending. Its result
                # is authoritative; do not publish this older one over it.
                if (locked_proxy.metadata or {}).get('generation_lease') != lease:
                    return locked_proxy
                locked_proxy.proxy_file = proxy.proxy_file
                locked_proxy.duration_ms = proxy.duration_ms
                locked_proxy.status = ProjectSourceProxy.Status.READY
                locked_proxy.error_message = ''
                locked_proxy.metadata = {
                    'kind': 'timeline_review', 'timeline_revision_id': revision.pk,
                    'timeline_revision': revision.revision, 'continuous': True,
                    'timing_version': TIMELINE_REVIEW_TIMING_VERSION,
                    'temporal_parity': 'verified_audio_timing_duration_and_geometry',
                    'geometry': {'width': proxy_width, 'height': proxy_height},
                    'rendered_layers': rendered_layers,
                }
                locked_proxy.save()
                logger.info(
                    'Preview contínuo pronto para projeto %s, revisão %s.',
                    project.public_id, revision.revision,
                )
                return locked_proxy
        except Exception as exc:
            # Do not let an expired worker overwrite a newer lease's result.
            with transaction.atomic():
                locked_proxy = ProjectSourceProxy.objects.select_for_update().get(pk=proxy.pk)
                metadata = dict(locked_proxy.metadata or {})
                if metadata.get('generation_lease') == lease:
                    metadata.pop('generation_lease', None)
                    locked_proxy.status = ProjectSourceProxy.Status.ERROR
                    locked_proxy.error_message = str(exc)[:255]
                    locked_proxy.metadata = metadata
                    locked_proxy.save(update_fields=[
                        'status', 'error_message', 'source_storage_name', 'metadata', 'update_at',
                    ])
            logger.exception(
                'Falha ao gerar preview contínuo do projeto %s, revisão %s.',
                project.public_id, revision.revision,
            )
            raise


class PreviewCapabilityRegistry:
    CUTS = 'CUTS'
    SUBTITLES = 'SUBTITLES'
    TRANSFORMS = 'TRANSFORMS'
    CAMERA_SWITCHES = 'CAMERA_SWITCHES'
    LAYOUTS = 'LAYOUTS'
    GRAPHICS = 'GRAPHICS'
    BROLL = 'BROLL'
    AUDIO_AUTOMATION = 'AUDIO_AUTOMATION'
    AUDIO_NOISE_CLEANUP = 'AUDIO_NOISE_CLEANUP'
    COLOR = 'COLOR'
    ALL = {
        CUTS, SUBTITLES, TRANSFORMS, CAMERA_SWITCHES, LAYOUTS,
        GRAPHICS, BROLL, AUDIO_AUTOMATION, AUDIO_NOISE_CLEANUP, COLOR,
    }

    @classmethod
    def resolve(cls, project, *, manual_captions=False):
        configured = project_editor_settings(project).preview_editable_capabilities or []
        captions_enabled = project_editor_settings(project).subtitles_enabled or manual_captions
        declared = set(configured) & cls.ALL
        if not captions_enabled:
            declared.discard(cls.SUBTITLES)
            configured = [item for item in configured if item != cls.SUBTITLES]
        plugin_codes = set(project_editor_settings(project).plugins.filter(is_enabled=True).values_list('code', flat=True))
        available = {cls.CUTS}
        if captions_enabled:
            available.add(cls.SUBTITLES)
        if MediaTemplatePlugin.Code.AUTO_TRACKING in plugin_codes:
            available.add(cls.TRANSFORMS)
        if MediaTemplatePlugin.Code.MUSIC in plugin_codes:
            available.add(cls.AUDIO_AUTOMATION)
        if MediaTemplatePlugin.Code.BROLL in plugin_codes or project.broll_assets.exists():
            available.add(cls.BROLL)
        if project_editor_settings(project).audio_noise_cleanup_enabled:
            available.add(cls.AUDIO_NOISE_CLEANUP)
        if MediaTemplatePlugin.Code.LUT in plugin_codes:
            available.add(cls.COLOR)
        has_cameras = project.block_media.filter(camera_role='SECONDARY').exists()
        if has_cameras:
            available.add(cls.CAMERA_SWITCHES)
        available.update(declared)
        if project_editor_settings(project).blocks.exclude(overlay_definitions=[]).exists() or project.overlays.exists():
            available.add(cls.GRAPHICS)
        implemented_editable = {cls.CUTS, cls.SUBTITLES, cls.TRANSFORMS, cls.GRAPHICS, cls.BROLL, cls.CAMERA_SWITCHES}
        editable = [item for item in configured if item in available and item in implemented_editable]
        if manual_captions and cls.SUBTITLES not in editable:
            editable.append(cls.SUBTITLES)
        if cls.GRAPHICS in available and cls.GRAPHICS not in editable:
            editable.append(cls.GRAPHICS)
        if cls.BROLL in available and cls.BROLL not in editable:
            editable.append(cls.BROLL)
        if has_cameras and cls.CAMERA_SWITCHES not in editable:
            editable.append(cls.CAMERA_SWITCHES)
        return {
            'available': sorted(available),
            'editable': editable,
            'read_only': sorted(available - set(editable)),
        }


class PreviewCompositionService:
    """Composes browser playback data without introducing editorial decisions."""

    FIDELITY = {
        'CUTS': 'EXACT',
        # Timing is mapped to the same edited clock, but browser typography
        # and libass do not share one rasterizer. Do not promise pixel parity
        # for wrapping, glyph metrics or ASS-only background/shadow behavior.
        'SUBTITLES': 'APPROXIMATE',
        'TRANSFORMS': 'APPROXIMATE',
        'CAMERA_SWITCHES': 'APPROXIMATE',
        'LAYOUTS': 'NOT_AVAILABLE',
        'GRAPHICS': 'APPROXIMATE',
        'BROLL': 'APPROXIMATE',
        'AUDIO_AUTOMATION': 'APPROXIMATE',
        'AUDIO_NOISE_CLEANUP': 'APPROXIMATE',
        'COLOR': 'APPROXIMATE',
    }

    @staticmethod
    def subtitle_style_payload(style):
        if not style:
            return {}
        return {
            'style_id': style.pk, 'font': style.font_name, 'font_weight': style.font_weight,
            'font_em_scale': SubtitleService.preview_font_em_scale(style.font_name, style.font_weight),
            'font_size': style.font_size, 'color': style.primary_color,
            'primary_opacity': style.primary_opacity, 'alignment': style.alignment,
            'margin_bottom': style.margin_bottom, 'background_enabled': style.background_enabled,
            'background_color': style.background_color, 'background_opacity': style.background_opacity,
            'background_padding_x': style.background_padding_x, 'background_padding_y': style.background_padding_y,
            'background_height_percent': style.background_height_percent,
            'background_radius': style.background_radius, 'outline_color': style.outline_color,
            'outline_width': style.outline_width, 'shadow': style.shadow,
            'shadow_angle': style.shadow_angle, 'shadow_size': style.shadow_size,
            'shadow_blur': style.shadow_blur, 'shadow_opacity': style.shadow_opacity,
            'max_lines': style.max_lines, 'max_characters': style.max_characters,
            'uppercase': style.uppercase,
            **CAPTION_GLOW_DEFAULTS,
        }

    @classmethod
    def caption_styles(cls, project, timeline=None):
        job = project.render_job if project.render_job_id else None
        editor_settings = project_editor_settings(project)
        source = job.subtitle_style if job else editor_settings.subtitle_style
        translated = job.translated_subtitle_style if job else editor_settings.translated_subtitle_style
        return {
            'source': cls.subtitle_style_payload(source),
            'translated': cls.subtitle_style_payload(translated or source),
            **((timeline or {}).get('caption_design') or {}),
            'source_language': job.original_language if job else editor_settings.original_language,
        }

    @classmethod
    def hydrate_legacy_caption_clock(cls, project, timeline):
        """Expose legacy revision captions on their authoritative edited clock."""
        if not editorial_captions_enabled(project_editor_settings(project), timeline):
            timeline['captions'] = []
            return timeline
        if not project.render_job_id:
            return timeline
        if timeline.get('caption_clock') == 'edited':
            captions = timeline.get('captions') or []
            if any('cue_index' not in cue for cue in captions):
                indexes = dict(SubtitleCue.objects.filter(track__job_id=project.render_job_id)
                               .values_list('pk', 'cue_index'))
                for cue in captions:
                    if cue['id'] in indexes:
                        cue.setdefault('cue_index', indexes[cue['id']])
            return timeline
        captions = []
        for cue in SubtitleCue.objects.filter(track__job_id=project.render_job_id).select_related('track').order_by(
            'track__language', 'start_ms', 'pk',
        ):
            start_ms = max(0, int(cue.start_ms or 0))
            end_ms = max(0, int(cue.end_ms or 0))
            if end_ms <= start_ms:
                continue
            captions.append({
                'id': cue.pk,
                'track_id': cue.track_id,
                'cue_index': cue.cue_index,
                'language': cue.track.language,
                'start_ms': start_ms,
                'end_ms': end_ms,
                'text': cue.text,
                'is_source': cue.track.is_source,
            })
        timeline['captions'] = captions
        timeline['caption_clock'] = 'edited'
        return timeline

    @classmethod
    def compose(
        cls, project, source_manifest, decisions, revision,
        overlays_override=None, brolls_override=None, manual_captions=False,
    ):
        proxies = {
            item.source_id: item
            for item in project.source_proxies.filter(status=ProjectSourceProxy.Status.READY).select_related('profile')
        }
        operations = decisions.get('operations') or []
        audio_operation = next(
            (item for item in operations if item.get('type') == 'audio_automation' and item.get('enabled', True)),
            None,
        )
        audio_mix = deepcopy((audio_operation or {}).get('metadata') or {})
        cuts = sorted(
            (
                max(0, int(item.get('source_in_ms') or 0)),
                max(0, int(item.get('source_out_ms') or 0)),
            )
            for item in operations
            if item.get('type') == 'remove_segment' and item.get('enabled', True)
        )
        transforms = {
            item.get('source_id'): (item.get('metadata') or {}).get('manual_transform')
            for item in operations
            if item.get('type') == 'reframe' and item.get('enabled', True)
            and 'segment_start_ms' not in (item.get('metadata') or {})
        }
        scoped_reframes = {}
        for item in operations:
            metadata = item.get('metadata') or {}
            if item.get('type') != 'reframe' or 'segment_start_ms' not in metadata:
                continue
            scoped_reframes.setdefault(str(item.get('source_id')), []).append(item)
        for items in scoped_reframes.values():
            items.sort(key=lambda item: int((item.get('metadata') or {}).get('segment_start_ms') or 0))
        video_splits = sorted({
            max(0, int(value)) for value in (decisions.get('video_splits_ms') or [])
        })
        color_adjustments = {
            str(item.get('source_id')): (item.get('metadata') or {}).get('adjustment')
            for item in operations
            if item.get('type') == 'color_adjustment' and item.get('enabled', True)
        }
        assets, clips, markers = [], [], []
        source_cursor = timeline_cursor = 0
        # Ranges kept in the pre-cut "project_timeline" coordinate space (the
        # same clock used by remove_segment/audio_noise_reduction decisions),
        # so those decisions can later be traced back to the source that
        # produced them even though they are recorded against 'project-master'.
        master_source_ranges = []
        for source in source_manifest.get('sources') or []:
            if not (source.get('metadata') or {}).get('render_enabled', True):
                continue
            source_id = str(source['id'])
            proxy = proxies.get(source.get('proxy_source_id') or source_id)
            if not proxy:
                # A legacy project can have one proxy for the original take
                # while its current manifest splits it into -trecho-N ranges.
                # The ranges seek within that same file; they must therefore
                # inherit its real duration instead of collapsing to 1 ms when
                # an element edit creates a fresh timeline revision.
                base_source_id, marker, segment_index = source_id.rpartition('-trecho-')
                if marker and segment_index.isdigit():
                    proxy = proxies.get(base_source_id)
            trim = source.get('trim') or {}
            source_in = int(trim.get('start_ms') or 0)
            raw_duration = int(
                (source.get('duration_ms') if source.get('proxy_source_id') else None)
                or (proxy.duration_ms if proxy else None)
                or source.get('duration_ms')
                or (source.get('metadata') or {}).get('duration_ms')
                or source_in + 1
            )
            source_out = min(raw_duration, int(trim.get('end_ms') or raw_duration))
            effective_duration = max(1, source_out - source_in)
            global_start, global_end = source_cursor, source_cursor + effective_duration
            master_source_ranges.append((global_start, global_end, source['id']))
            kept = cls._subtract(global_start, global_end, cuts)
            asset = {
                'id': source['id'],
                'name': source.get('filename') or source.get('block_name') or source['id'],
                'role': source.get('role') or 'main',
                'duration_ms': raw_duration,
                'status': proxy.status if proxy else ProjectSourceProxy.Status.PENDING,
                'url': reverse(
                    'external_media_project_preview_source',
                    kwargs={'public_id': project.public_id, 'source_id': source['id']},
                ) if proxy else None,
            }
            if source.get('proxy_source_id'):
                asset['upload_preview'] = True
                asset['status'] = ProjectSourceProxy.Status.READY
                asset['url'] = reverse('external_media_project_preview_source', args=[
                    project.public_id, proxy.source_id,
                ]) if proxy else reverse('external_media_project_media_preview', args=[
                    project.public_id, source['source_reference'],
                ])
            elif getattr(project, 'version_root_id', None) and not proxy:
                # Keep the original available while its proxy is being prepared.
                asset['status'] = ProjectSourceProxy.Status.READY
                asset['url'] = reverse('external_media_project_preview_source', args=[project.public_id, source_id])
            assets.append(asset)
            marker_start = timeline_cursor
            for keep_start, keep_end in kept:
                # A blade is a real editorial boundary. Persisting it only as a
                # UI marker left both sides backed by the same clip object, so a
                # transform response could make the browser fall back to the
                # source-wide framing. Materialize every side as its own clip
                # while preserving the original assembled-master coordinates.
                boundaries = [
                    keep_start,
                    *(point for point in video_splits if keep_start < point < keep_end),
                    keep_end,
                ]
                for part_start, part_end in zip(boundaries, boundaries[1:]):
                    local_start = part_start - global_start
                    duration = part_end - part_start
                    scope_candidates = [
                        item for item in scoped_reframes.get(source_id, [])
                        if int((item.get('metadata') or {}).get('segment_start_ms') or 0) <= part_start
                        < int((item.get('metadata') or {}).get('segment_end_ms') or 0)
                    ]
                    # The operation list is append-only across revisions. Use
                    # the latest explicit/manual range for this take instead
                    # of letting an inherited auto operation mask it.
                    matching_scope = next(
                        (item for item in reversed(scope_candidates)
                         if not item.get('enabled', True)
                         or (item.get('metadata') or {}).get('manual_transform') is not None),
                        scope_candidates[-1] if scope_candidates else None,
                    )
                    scoped_transform = (
                        (matching_scope.get('metadata') or {}).get('manual_transform')
                        if matching_scope and matching_scope.get('enabled', True)
                        else None
                    )
                    # A disabled scoped decision explicitly restores the source
                    # framing for this segment and therefore blocks any
                    # source-wide manual transform from leaking into it.
                    transform = (
                        scoped_transform
                        if matching_scope
                        else transforms.get(source['id'])
                    )
                    clips.append({
                        'id': f'clip-{len(clips) + 1}',
                        'asset_id': source['id'],
                        'timeline_in_ms': timeline_cursor,
                        'timeline_out_ms': timeline_cursor + duration,
                        'source_in_ms': source_in + local_start,
                        'source_out_ms': source_in + local_start + duration,
                        'master_in_ms': part_start,
                        'master_out_ms': part_end,
                        'block': {
                            'id': source.get('block_id'),
                            'key': source.get('block_key'),
                            'name': source.get('block_name'),
                        },
                        'skip_extra_processing': bool((source.get('metadata') or {}).get('skip_extra_processing')),
                        'effects': ([{'type': 'transform', **transform}] if transform else []),
                        'color_adjustment': color_adjustments.get(source_id),
                    })
                    timeline_cursor += duration
            markers.append({
                'time_ms': marker_start,
                'name': source.get('block_name') or source.get('filename') or source['id'],
            })
            source_cursor = global_end

        order_clips(clips, decisions.get('video_order'))
        if decisions.get('video_order'):
            markers = [{'time_ms': clip['timeline_in_ms'], 'name': clip['block'].get('name') or clip['asset_id']}
                       for clip in clips]

        # The review UI lets the member click a specific take on the timeline
        # and see only the decisions that belong to it. remove_segment/
        # audio_noise_reduction operations are recorded against the virtual
        # 'project-master' timeline, so resolve which real source produced
        # each one from its position in that same coordinate space.
        for item in operations:
            if item.get('type') not in {'remove_segment', 'audio_noise_reduction'}:
                continue
            if item.get('source_id') != 'project-master':
                continue
            position = int(item.get('source_in_ms') or 0)
            for range_start, range_end, range_source_id in master_source_ranges:
                if range_start <= position < range_end:
                    item['related_source_id'] = range_source_id
                    break

        captions = []
        timing_review = (project.configuration or {}).get('caption_timing_review') or {}
        review_cues = {
            item.get('index'): item for item in timing_review.get('cues', [])
        } if timing_review.get('job_id') == project.render_job_id else {}
        if project.render_job_id and (project_editor_settings(project).subtitles_enabled or manual_captions):
            for cue in SubtitleCue.objects.filter(track__job_id=project.render_job_id).select_related('track').order_by(
                'track__language', 'start_ms', 'pk',
            ):
                # SubtitleCue timestamps already use the currently edited
                # timeline clock. Initial transcription is remapped after the
                # automatic speech edits, and member cuts shift the persisted
                # cues in `_shift_cues_for_decision`. Applying `cuts` here a
                # second time made every caption after a cut advance twice.
                start_ms = max(0, int(cue.start_ms or 0))
                end_ms = max(0, int(cue.end_ms or 0))
                if end_ms <= start_ms:
                    continue
                captions.append({
                    'id': cue.pk,
                    'track_id': cue.track_id,
                    'cue_index': cue.cue_index,
                    'language': cue.track.language,
                    'start_ms': start_ms,
                    'end_ms': end_ms,
                    'text': cue.text,
                    'is_source': cue.track.is_source,
                    'timing_review_required': bool(
                        cue.track.is_source and cue.cue_index in review_cues
                        and cue.text == review_cues[cue.cue_index].get('text')
                        and start_ms == review_cues[cue.cue_index].get('start_ms')
                        and end_ms == review_cues[cue.cue_index].get('end_ms')
                    ),
                })
        capabilities = PreviewCapabilityRegistry.resolve(project, manual_captions=manual_captions)
        overlays = (
            deepcopy(overlays_override)
            if overlays_override is not None
            else OverlayTimelineService.compose(project, clips, timeline_cursor)
        )
        composed_brolls, broll_assets = BrollTimelineService.compose(
            project, clips, timeline_cursor,
            time_mapper=lambda value: cls._source_to_timeline(value, cuts),
        )
        brolls = deepcopy(brolls_override) if brolls_override is not None else composed_brolls
        assets.extend(broll_assets)
        thresholds = project_editor_settings(project).preview_confidence_thresholds or {}
        flag_below = float(thresholds.get('flag_below') or 0.72)
        review_items = [
            item.get('id') for item in operations
            if item.get('type') in {'remove_segment', 'reframe', 'audio_noise_reduction'}
            and (
                (item.get('metadata') or {}).get('recommended_action') == 'REVIEW'
                or item.get('confidence') is None
                or float(item.get('confidence')) < flag_below
            )
        ]
        noise_preview_base = reverse('external_media_project_preview', kwargs={'public_id': project.public_id})
        for item in operations:
            if item.get('type') != 'audio_noise_reduction':
                continue
            metadata = item.setdefault('metadata', {})
            metadata['preview_original_url'] = reverse(
                'external_media_project_preview_noise_clip',
                kwargs={'public_id': project.public_id, 'decision_id': item.get('id')},
            ) + '?variant=original'
            metadata['preview_treated_url'] = reverse(
                'external_media_project_preview_noise_clip',
                kwargs={'public_id': project.public_id, 'decision_id': item.get('id')},
            ) + '?variant=treated'
        # The immutable timeline and individual source proxies drive playback.
        # Never revive a continuous video embedded in an older revision.
        review_master_url = None
        from .multicam import MulticamService
        cameras, camera_segments = MulticamService.compose(source_manifest, operations, clips, project.public_id)
        fidelity = {key: cls.FIDELITY[key] for key in capabilities['available']}
        output_preset = project.render_job.preset if project.render_job_id else project_editor_settings(project).preset
        format_framing = (project.configuration or {}).get('format_framing')
        return {
            'schema': 'connect.internal_timeline.v1',
            'timeline_revision': revision,
            'project': {
                'id': str(project.public_id), 'name': project.name,
                'mode': 'free' if project.is_free else 'template',
            },
            'sequence': {
                # Subtitles are burned using the render job's frozen preset.
                # The editor must use that same canvas, even if a template was
                # changed after this project was created.
                'width': output_preset.width or 1920,
                'height': output_preset.height or 1080,
                # The final assembly is rendered at 30 fps. RenderPreset only
                # describes the output dimensions/codecs, not a frame rate.
                'fps': 30,
                'duration_ms': timeline_cursor,
                **({'format_framing': format_framing} if format_framing else {}),
            },
            'assets': assets,
            'review_master_url': review_master_url,
            'has_music': bool(
                project_editor_settings(project).background_music_id or project_editor_settings(project).music_file
            ),
            'audio_mix': audio_mix,
            'clips': clips,
            'video_reordered': bool(decisions.get('video_order')),
            'cameras': cameras,
            'camera_segments': camera_segments,
            # Visual blade points do not remove media by themselves, but must
            # survive a reload so the member can select either resulting take.
            'video_splits_ms': sorted({
                clip['timeline_in_ms'] + int(value) - clip['master_in_ms']
                for clip in clips for value in (decisions.get('video_splits_ms') or [])
                if clip['master_in_ms'] <= int(value) < clip['master_out_ms']
                and 0 < clip['timeline_in_ms'] + int(value) - clip['master_in_ms'] < timeline_cursor
            }),
            'video_tracks': [
                {'id': 'V1', 'role': 'main', 'clips': clips},
                {'id': 'V2', 'role': 'broll', 'clips': brolls},
                {'id': 'V3', 'role': 'overlay', 'clips': overlays},
            ],
            'broll_tracks': [{'id': 'BROLL', 'role': 'broll', 'clips': brolls}],
            'brolls': brolls,
            'overlay_tracks': [{'id': 'OVERLAYS', 'role': 'overlay', 'clips': overlays}],
            'overlays': overlays,
            'captions': captions,
            **({'manual_captions_enabled': True} if manual_captions else {}),
            'caption_clock': 'edited',
            'caption_styles': cls.caption_styles(project),
            'markers': markers,
            'decisions': operations,
            'review_items': review_items,
            'capabilities': capabilities,
            'fidelity': {key: cls.FIDELITY[key] for key in capabilities['available']},
        }

    @staticmethod
    def _subtract(start, end, cuts):
        cursor, kept = start, []
        for cut_start, cut_end in cuts:
            if cut_end <= cursor or cut_start >= end:
                continue
            if cut_start > cursor:
                kept.append((cursor, min(cut_start, end)))
            cursor = max(cursor, min(cut_end, end))
            if cursor >= end:
                break
        if cursor < end:
            kept.append((cursor, end))
        return [(left, right) for left, right in kept if right > left]

    @staticmethod
    def _source_to_timeline(value, cuts):
        """Map assembled-master time into the edited timeline after removals."""
        value = max(0, int(value or 0))
        removed = 0
        for start, end in cuts:
            if value <= start:
                break
            removed += max(0, min(value, end) - start)
        return max(0, value - removed)


class TimelineRevisionService:
    @staticmethod
    def source_duration_reference(project, parent=None):
        """Return the newest usable source timeline for legacy manifests.

        Older projects can have a manifest with trim ranges but without media
        durations, and only a proxy for the unsplit take.  A source-only edit
        must never turn that into one millisecond per clip.
        """
        candidates = [parent] if parent else []
        candidates.extend(
            project.timeline_revisions.exclude(pk=getattr(parent, 'pk', None)).order_by('-revision')[:50]
        )
        for revision in candidates:
            if not revision:
                continue
            timeline = revision.timeline or {}
            duration = int((timeline.get('sequence') or {}).get('duration_ms') or 0)
            if duration >= 1000 and timeline.get('assets') and timeline.get('clips'):
                return timeline
        return {}

    @classmethod
    def manifest_with_reference_durations(cls, manifest, reference_timeline):
        prepared = deepcopy(manifest)
        known = {
            str(item.get('id')): int(item.get('duration_ms') or 0)
            for item in reference_timeline.get('assets', [])
            if item.get('id') and int(item.get('duration_ms') or 0) > 0
        }
        for clip in reference_timeline.get('clips', []):
            source_id = str(clip.get('asset_id') or '')
            known[source_id] = max(known.get(source_id, 0), int(clip.get('source_out_ms') or 0))
        for source in prepared.get('sources', []):
            if source.get('duration_ms'):
                continue
            source_id = str(source.get('id') or '')
            base_id, marker, segment_index = source_id.rpartition('-trecho-')
            duration = known.get(source_id) or (
                known.get(base_id) if marker and segment_index.isdigit() else 0
            )
            if duration:
                source['duration_ms'] = duration
        return prepared

    @staticmethod
    def _available_master_video_ranges(manifest, decisions):
        """Return uncut video ranges in the original assembled-master clock."""
        cuts = sorted(
            (
                max(0, int(item.get('source_in_ms') or 0)),
                max(0, int(item.get('source_out_ms') or 0)),
            )
            for item in (decisions.get('operations') or [])
            if item.get('type') == 'remove_segment' and item.get('enabled', True)
        )
        ranges, cursor = [], 0
        for source in manifest.get('sources') or []:
            if not (source.get('metadata') or {}).get('render_enabled', True):
                continue
            trim = source.get('trim') or {}
            source_start = max(0, int(trim.get('start_ms') or 0))
            source_duration = int(
                source.get('duration_ms')
                or (source.get('metadata') or {}).get('duration_ms')
                or trim.get('end_ms')
                or source_start
            )
            source_end = max(source_start, min(
                source_duration, int(trim.get('end_ms') or source_duration),
            ))
            duration = source_end - source_start
            if not duration:
                continue
            ranges.extend(PreviewCompositionService._subtract(cursor, cursor + duration, cuts))
            cursor += duration
        return ranges

    @classmethod
    @transaction.atomic
    def ensure_initial(cls, project, member=None):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        if locked.current_timeline_revision_id:
            return locked.current_timeline_revision
        state = ProjectProcessingState(locked)
        manifest = state.get_source_manifest() or SourceManifestBuilder.build(locked, locked.render_job_id)
        decisions = state.get_edit_decision_set() or EditDecisionSetBuilder.build(locked, manifest, locked.render_job_id)
        return cls._create(locked, manifest, decisions, 'Análise inicial', member)

    @classmethod
    @transaction.atomic
    def mutate_decision(cls, project, member, decision_id, enabled):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        decisions = deepcopy(current.edit_decision_set)
        target = next((item for item in decisions.get('operations', []) if item.get('id') == decision_id), None)
        if not target:
            raise ValueError('Decisão não encontrada nesta timeline.')
        previous = target.get('enabled', True)
        requested = bool(enabled)
        if previous == requested:
            return current
        if previous != requested and target.get('type') == 'remove_segment':
            cls._shift_cues_for_decision(locked, decisions, target, enabling=requested)
        target['enabled'] = requested
        target['review'] = {'member_id': member.pk, 'reviewed_at': timezone.now().isoformat()}
        restored_cut = target if not requested and (target.get('metadata') or {}).get('kind') == 'manual' else None
        revision = cls._create(locked, current.source_manifest, decisions, 'Revisão de corte', member, current,
                               restored_cut=restored_cut)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'SET_DECISION_ENABLED', {
            'decision_id': decision_id, 'enabled': bool(enabled),
        }, {'decision_id': decision_id, 'enabled': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def apply_all_noise_reductions(cls, project, member):
        """Accept every pending noise recommendation in one undoable revision."""
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        decisions = deepcopy(current.edit_decision_set)
        pending = [
            item for item in decisions.get('operations', [])
            if item.get('type') == 'audio_noise_reduction' and not item.get('enabled', False)
        ]
        if not pending:
            return current
        reviewed_at = timezone.now().isoformat()
        for item in pending:
            item['enabled'] = True
            item['review'] = {'member_id': member.pk, 'reviewed_at': reviewed_at}
        revision = cls._create(
            locked, current.source_manifest, decisions,
            f'{len(pending)} redução(ões) de ruído aplicada(s)', member, current,
        )
        session = cls.session(locked, member, revision)
        cls._record(
            session, current, revision, 'APPLY_ALL_NOISE_REDUCTIONS',
            {'decision_ids': [item['id'] for item in pending]},
            {'decision_ids': [item['id'] for item in pending], 'enabled': False}, member,
        )
        return revision

    @classmethod
    @transaction.atomic
    def create_manual_cut(cls, project, member, start_ms, end_ms, *, operation_id=None):
        """Add a user-selected removal in original-master time coordinates."""
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        start, end = max(0, int(start_ms)), max(0, int(end_ms))
        if end - start < MIN_MANUAL_CUT_MS:
            raise ValueError('Selecione um trecho de pelo menos um quadro.')
        decisions = deepcopy(current.edit_decision_set)
        operations = decisions.setdefault('operations', [])
        for item in operations:
            if item.get('type') != 'remove_segment' or not item.get('enabled', True):
                continue
            other_start, other_end = int(item.get('source_in_ms') or 0), int(item.get('source_out_ms') or 0)
            if start < other_end and end > other_start:
                raise ValueError('O trecho escolhido se sobrepõe a um corte já existente.')
        target = cls._manual_cut_operation(start, end)
        operations.append(target)
        cls._shift_cues_for_decision(locked, decisions, target, enabling=True)
        revision = cls._create(locked, current.source_manifest, decisions, 'Corte manual adicionado', member, current,
                               operation_id=operation_id)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'CREATE_MANUAL_CUT', {
            'decision_id': target['id'], 'source_in_ms': start, 'source_out_ms': end,
        }, {'decision_id': target['id']}, member)
        return revision

    @staticmethod
    def _manual_cut_operation(start, end):
        return {
            'id': f'user-cut-{uuid.uuid4().hex[:12]}', 'type': 'remove_segment',
            'source_id': 'project-master', 'source_in_ms': start, 'source_out_ms': end,
            'origin': 'USER', 'producer': 'member_review', 'producer_version': '1',
            'reason': 'Corte manual', 'confidence': 1.0, 'enabled': True,
            'metadata': {'kind': 'manual', 'recommended_action': 'KEEP'},
        }

    @classmethod
    def hydrate_source_audio(cls, project, revision, timeline):
        has_snapshot = 'source_audio_clips' in timeline
        pending = [
            asset for asset in timeline.get('assets', [])
            if not asset.get('asset_id') and asset.get('has_audio') is None
        ]
        assets_with_audio = {asset['id'] for asset in timeline.get('assets', []) if asset.get('has_audio') is True}
        unmanaged_audio = any(
            clip.get('asset_id') in assets_with_audio and not clip.get('source_audio_managed')
            for clip in timeline.get('clips', [])
        )
        if has_snapshot and not pending and not unmanaged_audio:
            return timeline
        previous = deepcopy(timeline) if has_snapshot else None
        manifest = deepcopy(revision.source_manifest)
        source_audio.detect_source_audio(project, manifest, timeline, StorageService(), VideoAssemblyService())
        if not has_snapshot or unmanaged_audio or any(asset.get('has_audio') is not None for asset in pending):
            source_audio.compose_source_audio(timeline, previous)
        return timeline

    @classmethod
    @transaction.atomic
    def change_audio_effects(cls, project, member, kind, clip_id, raw):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        timeline = deepcopy(current.timeline)
        if kind == 'audio':
            cls.hydrate_source_audio(locked, current, timeline)
        layer = {'audio': 'source_audio_clips', 'narration': 'narration_clips', 'music': 'music_tracks'}.get(kind)
        if not layer:
            raise ValueError('Tipo de faixa de áudio inválido.')
        clips = timeline.get(layer)
        if kind == 'music' and clips is None:
            clips = []
            for track in MusicService.selected_tracks(locked.editor_settings, timeline, locked.configuration):
                clips.append({
                    'track_id': track['id'] or 'template',
                    'clip_id': str(track['id'] or '0'),
                    'start_ms': 0, 'end_ms': timeline['sequence']['duration_ms'], 'source_in_ms': 0,
                    'transition': 'NONE', 'transition_duration_ms': 0, 'volume': 1,
                })
        if kind == 'music':
            for index, item in enumerate(clips or []):
                if not item.get('clip_id'):
                    item['clip_id'] = f'legacy-{index}'
            if clips and all(item.get('start_ms') is None for item in clips):
                cls._distribute_music_tracks(clips, timeline['sequence']['duration_ms'])
        id_field = 'clip_id' if kind == 'music' else 'id'
        clip = next((item for item in clips or [] if str(item.get(id_field)) == str(clip_id)), None)
        if clip is None:
            raise ValueError('Clipe de áudio não encontrado.')
        before = deepcopy(clip)
        effects = audio_effects.normalize(raw)
        audio_effects.set_clip_effects(clip, effects)
        if clip == before:
            return current
        changes = {'original_audio' if kind == 'audio' else layer: clips}
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set, 'Efeitos de áudio alterados',
            member, current, reuse_review_video=kind != 'audio', **changes,
        )
        cls._record(cls.session(locked, member, revision), current, revision, 'SET_AUDIO_EFFECTS',
                    {'kind': kind, 'clip': clip}, {'kind': kind, 'clip': before}, member)
        return revision

    @classmethod
    @transaction.atomic
    def mutate_source_audio(cls, project, member, payload, *, operation_id=None):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        previous = cls.hydrate_source_audio(locked, current, deepcopy(current.timeline))
        action = payload.get('action')
        item = next((clip for clip in previous['source_audio_clips'] if clip['id'] == payload.get('audio_id')), None)
        video = next((
            clip for clip in previous['clips']
            if item and item.get('link_group_id') and clip.get('link_group_id') == item['link_group_id']
        ), None)
        if video:
            if action == 'delete':
                return cls.create_manual_cut(locked, member, video['master_in_ms'], video['master_out_ms'])
            if action == 'trim':
                left, right = int(payload['start_ms']), int(payload['end_ms'])
                if not item['start_ms'] <= left < right <= item['end_ms'] or right - left < MIN_MANUAL_CUT_MS:
                    raise ValueError('Mantenha ao menos um quadro de áudio dentro do clipe.')
                start = video['source_in_ms']
                end = video['source_out_ms']
                start = min(start + left - item['start_ms'], end - MIN_MANUAL_CUT_MS)
                end = max(end - (item['end_ms'] - right), start + MIN_MANUAL_CUT_MS)
                return cls.trim_video(locked, member, clip_range(video), start, end)
            if action == 'split':
                point = int(payload['at_ms'])
                if not item['start_ms'] + MIN_MANUAL_CUT_MS <= point <= item['end_ms'] - MIN_MANUAL_CUT_MS:
                    raise ValueError('Mantenha ao menos um quadro de áudio em cada lado.')
                if video['timeline_in_ms'] + MIN_MANUAL_CUT_MS <= point <= video['timeline_out_ms'] - MIN_MANUAL_CUT_MS:
                    return cls.create_video_split(
                        locked, member, video['master_in_ms'] + point - video['timeline_in_ms'],
                    )
        audio, links = source_audio.edit_source_audio(previous, payload, operation_id=operation_id)
        revision = cls._create(
            locked, current.source_manifest, deepcopy(current.edit_decision_set), 'Áudio original editado',
            member, current, original_audio=audio, original_audio_links=links,
        )
        cls._record(cls.session(locked, member, revision), current, revision, 'SOURCE_AUDIO', {
            'action': action, 'audio_id': payload.get('audio_id'),
        }, {}, member)
        return revision

    @classmethod
    @transaction.atomic
    def trim_video(cls, project, member, take, source_start_ms, source_end_ms, *, operation_id=None):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        clips = current.timeline.get('clips', [])
        clip = next((clip for clip in clips if clip_range(clip) == take), None)
        if not clip:
            raise ValueError('O trecho selecionado não está nesta revisão da timeline.')
        start, end = int(source_start_ms), int(source_end_ms)
        left, right = clip['source_in_ms'], clip['source_out_ms']
        if not left <= start < end <= right or end - start < MIN_MANUAL_CUT_MS:
            raise ValueError('Escolha um intervalo dentro do take com pelo menos um quadro.')
        master_in, master_out = clip['master_in_ms'], clip['master_out_ms']
        parts = [(master_in, master_in + start - left), (master_out - (right - end), master_out)]
        cuts = [cls._manual_cut_operation(a, b) for a, b in parts if b > a]
        if not cuts:
            return current
        decisions = deepcopy(current.edit_decision_set)
        # A retained range can shift captions and attached elements once, even
        # when both edges are trimmed in the same undoable action.
        decisions['video_order'] = [clip_range(clip) for clip in clips]
        decisions.setdefault('operations', []).extend(cuts)
        revision = cls._create(locked, current.source_manifest, decisions, 'Bordas do take ajustadas', member, current,
                               operation_id=operation_id)
        cls._record(cls.session(locked, member, revision), current, revision, 'TRIM_VIDEO', {
            'take': take, 'source_in_ms': start, 'source_out_ms': end,
        }, {'source_in_ms': left, 'source_out_ms': right}, member)
        return revision

    @classmethod
    @transaction.atomic
    def create_video_split(cls, project, member, master_ms):
        """Persist a non-destructive main-video blade point in the timeline."""
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        point = max(0, int(master_ms))
        available_ranges = cls._available_master_video_ranges(
            current.source_manifest, current.edit_decision_set,
        )
        if not any(
            start + MIN_MANUAL_CUT_MS <= point <= end - MIN_MANUAL_CUT_MS
            for start, end in available_ranges
        ):
            raise ValueError('O corte precisa ficar dentro de um vídeo, com ao menos um quadro em cada lado.')
        decisions = deepcopy(current.edit_decision_set)
        points = {int(value) for value in (decisions.get('video_splits_ms') or [])}
        if point in points:
            return current
        if any(abs(existing - point) < MIN_MANUAL_CUT_MS for existing in points):
            raise ValueError('Já existe um corte neste quadro.')
        decisions['video_splits_ms'] = sorted(points | {point})
        # A blade is an editorial boundary, not a duplicated source file. Its
        # independent framing is added lazily when the member adjusts either
        # side; the scoped decision keeps both render and preview deterministic.
        revision = cls._create(locked, current.source_manifest, decisions, 'Vídeo dividido', member, current)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'SPLIT_VIDEO', {'master_ms': point}, {'master_ms': point}, member)
        return revision

    @classmethod
    @transaction.atomic
    def insert_video(cls, project, member, media_id, start_ms=None, end_ms=None, before=None):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        if locked.status not in {locked.Status.AWAITING_REVIEW, locked.Status.FINISHED}:
            raise ValueError('O projeto não está disponível para edição.')
        item = locked.block_media.select_related('block', 'custom_block', 'take_analysis').filter(
            pk=int(media_id), camera_role=ProjectBlockMedia.CameraRole.PRIMARY,
        ).first()
        if not item:
            raise ValueError('Vídeo não encontrado na biblioteca.')
        proxy_id = f'project-media-{item.pk}'
        source_ready = item.preview_status == item.PreviewStatus.READY and bool(item.preview_file)
        proxy = locked.source_proxies.filter(source_id=proxy_id, status=ProjectSourceProxy.Status.READY).exclude(
            proxy_file='',
        ).first()
        duration = item.duration_ms or (proxy.duration_ms if proxy else None)
        if not duration or not (source_ready or proxy):
            raise ValueError('Aguarde o vídeo ficar pronto para editar.')
        start = int(start_ms) if start_ms is not None else 0
        end = int(end_ms) if end_ms is not None else duration
        if not 0 <= start < end <= duration or end - start < MIN_MANUAL_CUT_MS:
            raise ValueError('Escolha um intervalo dentro do vídeo com pelo menos um quadro.')

        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        manifest = deepcopy(current.source_manifest)
        sources = manifest.setdefault('sources', [])
        order = [clip_range(clip) for clip in current.timeline.get('clips', [])]
        if before is not None and before not in order:
            raise ValueError('Escolha uma posição válida na timeline.')
        index = order.index(before) if before is not None else len(order)
        source_id = f'{proxy_id}-manual-{uuid.uuid4().hex}'
        # The composer appends new sources to its immutable master clock.
        # A provisional range covering that source places it correctly even
        # when a legacy proxy carries a slightly different duration.
        order.insert(index, {'source_id': source_id, 'start_ms': 0, 'end_ms': 2 ** 53 - 1})
        owner = item.block or item.custom_block
        sources.append({
            'id': source_id, 'proxy_source_id': proxy_id, 'kind': 'project_upload',
            'role': 'main', 'position': len(sources), 'source_reference': str(item.pk),
            'storage_name': item.file.name, 'filename': item.original_filename,
            'duration_ms': duration, 'trim': {'start_ms': start, 'end_ms': end},
            'block_id': owner.pk if owner else None,
            'block_type': 'template' if item.block_id else ('custom' if owner else None),
            'block_key': item.block.key if item.block_id else f'custom-{owner.pk}' if owner else '',
            'block_name': owner.name if owner else 'Vídeo principal',
            'metadata': {
                'render_enabled': True,
                'skip_extra_processing': bool(item.block and item.block.skip_extra_processing),
            },
        })
        decisions = {**deepcopy(current.edit_decision_set), 'video_order': order}
        transcript = None
        if locked.editor_settings.subtitles_enabled and (locked.is_free or item.editor_only):
            cache = item.take_analysis
            target = locked.editor_settings.output_languages[-1]
            translated = locked.editor_settings.translated_subtitles_enabled
            if cache and cache.transcript_ready and (not translated or target in cache.translations):
                transcript = {'words': cache.transcript, 'translated': cache.translations.get(target, [])}
            elif item.take_analysis_status in {'error', 'unavailable'}:
                raise ValueError('As legendas deste vídeo não estão disponíveis. Tente novamente mais tarde.')
            else:
                raise ValueError('A transcrição e a tradução do vídeo ainda estão sendo preparadas.')
        revision = cls._create(
            locked, manifest, decisions, 'Vídeo inserido', member, current,
            new_source_id=source_id, new_source_transcript=transcript,
        )
        cls._record(cls.session(locked, member, revision), current, revision, 'INSERT_VIDEO', {
            'take': revision.edit_decision_set['video_order'][index], 'before': before,
        }, {}, member)
        return revision

    @classmethod
    @transaction.atomic
    def move_video(cls, project, member, source_id, start_ms, end_ms, before=None, *, operation_id=None):
        """Insert a linked video/audio take before another take, or at the end."""
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        clips = current.timeline.get('clips') or []
        selected = {'source_id': str(source_id), 'start_ms': int(start_ms), 'end_ms': int(end_ms)}
        order = [clip_range(clip) for clip in clips]
        if selected not in order:
            raise ValueError('O trecho selecionado não está nesta revisão da timeline.')
        if before is not None and (not isinstance(before, dict) or before not in order):
            raise ValueError('Escolha uma posição válida na timeline.')
        if before == selected:
            return current
        remaining = [entry for entry in order if entry != selected]
        index = remaining.index(before) if before else len(remaining)
        remaining.insert(index, selected)
        if remaining == order:
            return current
        clips_by_range = {
            (clip['asset_id'], clip['master_in_ms'], clip['master_out_ms']): clip for clip in clips
        }
        ordered_clips = [
            clips_by_range[(entry['source_id'], entry['start_ms'], entry['end_ms'])] for entry in remaining
        ]
        source_audio.validate_video_reorder(current.timeline, ordered_clips)
        decisions = deepcopy(current.edit_decision_set)
        decisions['video_order'] = remaining
        revision = cls._create(locked, current.source_manifest, decisions, 'Vídeo e áudio movidos', member, current,
                               operation_id=operation_id)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'MOVE_VIDEO', {
            'take': selected, 'before': before,
        }, {'video_order': order}, member)
        return revision

    @classmethod
    @transaction.atomic
    def update_camera(cls, project, member, payload):
        from .multicam import MulticamService
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        decisions = deepcopy(current.edit_decision_set)
        operations = decisions.setdefault('operations', [])
        selection_id = str(payload.get('id') or '')
        existing = next((o for o in operations if o.get('id') == selection_id and o.get('type') == 'camera_selection'), None)
        if selection_id and not existing:
            raise ValueError('Alternância não encontrada.')
        if payload.get('delete'):
            if not existing:
                raise ValueError('Alternância não encontrada.')
            operations.remove(existing)
        else:
            start, end = int(payload['start_ms']), int(payload['end_ms'])
            # The UI uses the edited clock. Persist source coordinates so later
            # speech cuts and blades cannot move camera pictures out of sync.
            parts = [c for c in current.timeline['clips'] if c['timeline_in_ms'] < end and start < c['timeline_out_ms']]
            if (not parts or start < parts[0]['timeline_in_ms'] or end > parts[-1]['timeline_out_ms']
                or any(c['asset_id'] != parts[0]['asset_id'] for c in parts)):
                raise ValueError('O intervalo deve pertencer à mesma gravação principal.')
            first, last = parts[0], parts[-1]
            operation = MulticamService.selection(
                current.source_manifest, reference_id=first['asset_id'], camera_id=str(payload['camera_source_id']),
                start=first['source_in_ms'] + start - first['timeline_in_ms'],
                end=last['source_in_ms'] + end - last['timeline_in_ms'],
                offset=payload.get('offset_ms'), rate=payload.get('rate'), selection_id=selection_id or None,
            )
            if existing:
                operations.remove(existing)
            operations.append(operation)
        # Compose validates camera coverage and overlapping ranges before save.
        revision = cls._create(locked, current.source_manifest, decisions, 'Ajuste de câmera', member, parent=current)
        session = cls.session(locked, member, current)
        cls._record(session, current, revision, 'camera_selection', payload, {}, member)
        return revision

    @classmethod
    @transaction.atomic
    def update_subtitle(cls, project, member, cue_id, text=None, start_ms=None, end_ms=None, delete=False):
        """Update one cue without losing the revision/undo contract.

        Cues live in the edited timeline clock.  Keeping their values on the
        model means the final subtitle renderer, the review proxy and the
        interactive timeline all consume the same source of truth.
        """
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        cue = SubtitleCue.objects.select_for_update().get(pk=cue_id, track__job=locked.render_job)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        if delete:
            cue.delete()
            revision = cls._create(
                locked, current.source_manifest, current.edit_decision_set, 'Legenda removida', member, current,
            )
            session = cls.session(locked, member, revision)
            cls._record(session, current, revision, 'DELETE_SUBTITLE', {'cue_id': cue_id}, {'cue_id': cue_id}, member)
            return revision

        previous = {'text': cue.text, 'start_ms': cue.start_ms, 'end_ms': cue.end_ms}
        if text is not None:
            cue.text = str(text).strip()
        if start_ms is not None:
            cue.start_ms = max(0, int(start_ms))
        if end_ms is not None:
            cue.end_ms = int(end_ms)
        duration = int((current.timeline.get('sequence') or {}).get('duration_ms') or 0)
        if duration:
            cue.start_ms = min(cue.start_ms, max(0, duration - MIN_MANUAL_CUT_MS))
            cue.end_ms = min(cue.end_ms, duration)
        if not cue.text:
            raise ValueError('A legenda não pode ficar vazia.')
        if cue.end_ms - cue.start_ms < MIN_MANUAL_CUT_MS:
            raise ValueError('A legenda precisa ter ao menos um quadro de duração.')
        overlaps = SubtitleCue.objects.select_for_update().filter(
            track_id=cue.track_id,
            start_ms__lt=cue.end_ms,
            end_ms__gt=cue.start_ms,
        ).exclude(pk=cue.pk).exists()
        if overlaps:
            raise ValueError('As legendas da mesma faixa não podem se sobrepor.')
        if (cue.text, cue.start_ms, cue.end_ms) == (
            previous['text'], previous['start_ms'], previous['end_ms'],
        ):
            return locked.current_timeline_revision or cls.ensure_initial(locked, member)
        cue.save(update_fields=['text', 'start_ms', 'end_ms', 'update_at'])
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set, 'Legenda atualizada', member, current,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'UPDATE_SUBTITLE', {
            'cue_id': cue_id, 'text': cue.text, 'start_ms': cue.start_ms, 'end_ms': cue.end_ms,
        }, {'cue_id': cue_id, **previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def split_subtitle(cls, project, member, cue_id, split_at_ms, *, created_by_track=None):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        cue = SubtitleCue.objects.select_for_update().get(pk=cue_id, track__job=locked.render_job)
        point = int(split_at_ms)
        if point - cue.start_ms < MIN_MANUAL_CUT_MS or cue.end_ms - point < MIN_MANUAL_CUT_MS:
            raise ValueError('Posicione o corte dentro da legenda, deixando ao menos um quadro de cada lado.')
        # Keep an exactly synchronized bilingual pair aligned for final rendering.
        peers = list(SubtitleCue.objects.select_for_update().filter(
            track__job=locked.render_job, cue_index=cue.cue_index,
            start_ms=cue.start_ms, end_ms=cue.end_ms,
        ))
        next_index = (SubtitleCue.all_objects.filter(track__job=locked.render_job).aggregate(value=Max('cue_index'))['value'] or 0) + 1
        rights = []
        old_end = cue.end_ms
        for peer in peers:
            rights.append(SubtitleCue(track_id=peer.track_id, cue_index=next_index,
                                      start_ms=point, end_ms=peer.end_ms, text=peer.text))
            peer.end_ms = point
            peer.update_at = timezone.now()
        SubtitleCue.objects.bulk_update(peers, ['end_ms', 'update_at'])
        rights = SubtitleCue.objects.bulk_create(rights)
        created = {str(right.track_id): right.pk for right in rights}
        created_id = created[str(cue.track_id)]
        if created_by_track is not None:
            created_by_track.update(created)
        revision = cls._create(locked, current.source_manifest, current.edit_decision_set, 'Legenda dividida', member, current)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'SPLIT_SUBTITLE', {
            'cue_id': cue_id, 'split_at_ms': point, 'created_cue_id': created_id,
        }, {'cue_id': cue_id, 'end_ms': old_end}, member)
        return revision, created_id

    @classmethod
    @transaction.atomic
    def move_subtitles(cls, project, member, changes):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        cues = SubtitleCue.objects.filter(track__job_id=locked.render_job_id)
        targets = {cue.pk: cue for cue in cues.select_for_update().filter(pk__in=changes)}
        if not changes or len(targets) != len(changes):
            raise ValueError('Selecione legendas desta timeline.')
        duration = current.timeline['sequence']['duration_ms']
        previous = []
        for cue_id, (start, end) in changes.items():
            cue = targets[cue_id]
            if start < 0 or end > duration or end - start != cue.end_ms - cue.start_ms:
                raise ValueError('O grupo precisa permanecer dentro da timeline.')
            previous.append({'id': cue_id, 'start_ms': cue.start_ms, 'end_ms': cue.end_ms})
            cue.start_ms, cue.end_ms, cue.update_at = start, end, timezone.now()
        if all(changes[entry['id']] == (entry['start_ms'], entry['end_ms']) for entry in previous):
            return current
        tracks = {cue.track_id for cue in targets.values()}
        neighbors = cues.filter(track_id__in=tracks, start_ms__lt=max(cue.end_ms for cue in targets.values()),
                                end_ms__gt=min(cue.start_ms for cue in targets.values())).exclude(pk__in=targets)
        intervals = [(cue.track_id, cue.start_ms, cue.end_ms, cue.pk in targets)
                     for cue in [*targets.values(), *neighbors]]
        active = {}
        for track, start, end, moved in sorted(intervals):
            limits = active.setdefault(track, [0, 0])
            if (moved and start < max(limits)) or (not moved and start < limits[1]):
                raise ValueError('As legendas da mesma faixa não podem se sobrepor.')
            limits[moved] = max(limits[moved], end)
        SubtitleCue.objects.bulk_update(targets.values(), ['start_ms', 'end_ms', 'update_at'])
        revision = cls._create(locked, current.source_manifest, current.edit_decision_set, 'Legendas movidas', member, current)
        cls._record(cls.session(locked, member, revision), current, revision, 'MOVE_SUBTITLES',
                    {'items': changes}, {'items': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def create_subtitle(cls, project, member, track_id, text, start_ms, duration_ms):
        from ..models.external_media import SubtitleTrack
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        track = SubtitleTrack.objects.get(pk=track_id, job=locked.render_job)
        text = str(text or '').strip()
        start = int(start_ms)
        duration = int(duration_ms)
        limit = int(current.timeline['sequence']['duration_ms'])
        end = min(limit, start + duration)
        if not text:
            raise ValueError('A legenda precisa ter um texto.')
        if start < 0 or duration < MIN_MANUAL_CUT_MS or end - start < MIN_MANUAL_CUT_MS:
            raise ValueError('Escolha uma posição dentro da timeline com espaço para a nova legenda.')
        if SubtitleCue.objects.filter(track=track, start_ms__lt=end, end_ms__gt=start).exists():
            raise ValueError('Já existe uma legenda nesse intervalo. Posicione o cursor em um espaço vazio desta faixa.')
        cue = SubtitleCue.objects.create(
            track=track,
            cue_index=(SubtitleCue.all_objects.filter(track__job=locked.render_job).aggregate(value=Max('cue_index'))['value'] or 0) + 1,
            text=text, start_ms=start, end_ms=end,
        )
        revision = cls._create(locked, current.source_manifest, current.edit_decision_set, 'Legenda colada', member, current)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'CREATE_SUBTITLE', {'cue_id': cue.pk}, {'cue_id': cue.pk}, member)
        return revision, cue.pk

    @classmethod
    @transaction.atomic
    def update_transform(cls, project, member, decision_id, values):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        decisions = deepcopy(current.edit_decision_set)
        target = next((item for item in decisions.get('operations', []) if item.get('id') == decision_id), None)
        if target is None:
            # A take does not need an automatic reframe plan to support manual
            # framing. Resolve the neutral UI handle against this revision's
            # own source manifest before creating an editorial operation.
            source = next((item for item in (current.source_manifest or {}).get('sources', [])
                           if decision_id == f"reframe-source-{item.get('id')}"
                           and (item.get('metadata') or {}).get('render_enabled', True)), None)
            if source is not None:
                target = {
                    'id': decision_id, 'type': 'reframe', 'source_id': str(source['id']),
                    'enabled': True, 'origin': 'USER', 'metadata': {},
                }
                decisions.setdefault('operations', []).append(target)
        if not target or target.get('type') != 'reframe':
            raise ValueError('Enquadramento não encontrado nesta timeline.')
        try:
            segment_start = int(values.get('segment_start_ms'))
            segment_end = int(values.get('segment_end_ms'))
        except (TypeError, ValueError):
            segment_start = segment_end = None
        if segment_start is not None and segment_end is not None and segment_end - segment_start >= MIN_MANUAL_CUT_MS:
            # A blade only changes the timeline; it does not create a new
            # source file. Create a scoped child decision so a zoom made to
            # one side of the blade never leaks into the other side.
            scoped = next((item for item in decisions.get('operations', []) if (
                item.get('type') == 'reframe'
                and item.get('source_id') == target.get('source_id')
                and int((item.get('metadata') or {}).get('segment_start_ms', -1)) == segment_start
                and int((item.get('metadata') or {}).get('segment_end_ms', -1)) == segment_end
            )), None)
            if not scoped:
                scoped = deepcopy(target)
                scoped['id'] = f'reframe-segment-{uuid.uuid4().hex[:12]}'
                scoped['metadata'] = {
                    **(scoped.get('metadata') or {}),
                    'segment_start_ms': segment_start,
                    'segment_end_ms': segment_end,
                }
                scoped['metadata'].pop('manual_transform', None)
                decisions['operations'].append(scoped)
            target = scoped
        previous = deepcopy((target.get('metadata') or {}).get('manual_transform'))
        if values.get('restore_original'):
            target['enabled'] = False
            target.setdefault('metadata', {}).pop('manual_transform', None)
            revision = cls._create(locked, current.source_manifest, decisions, 'Enquadramento original restaurado', member, current)
            session = cls.session(locked, member, revision)
            cls._record(session, current, revision, 'RESTORE_ORIGINAL_REFRAME', {
                'decision_id': decision_id,
            }, {'decision_id': decision_id, 'manual_transform': previous}, member)
            return revision
        if values.get('restore_auto'):
            target['enabled'] = True
            target.setdefault('metadata', {}).pop('manual_transform', None)
            revision = cls._create(locked, current.source_manifest, decisions, 'Enquadramento automático restaurado', member, current)
            session = cls.session(locked, member, revision)
            cls._record(session, current, revision, 'RESTORE_AUTO_REFRAME', {
                'decision_id': decision_id,
            }, {'decision_id': decision_id, 'manual_transform': previous}, member)
            return revision
        transform = {
            'scale': min(2.0, max(1.0, float(values.get('scale') or 1))),
            'x': min(1.0, max(-1.0, float(values.get('x') or 0))),
            'y': min(1.0, max(-1.0, float(values.get('y') or 0))),
        }
        if 'rotation' in values:
            transform['rotation'] = min(180.0, max(-180.0, float(values.get('rotation') or 0)))
        elif previous and 'rotation' in previous:
            transform['rotation'] = previous['rotation']
        fit = values.get('fit', (previous or {}).get('fit', ''))
        if fit not in ('', 'contain', 'cover'):
            raise ValueError('Escolha um modo de enquadramento válido.')
        if fit:
            transform['fit'] = fit
        if previous == transform and target.get('enabled', True):
            return current
        # Moving a slider is an explicit manual framing choice, including when
        # the member had previously opted out of Auto Reframe.
        target['enabled'] = True
        target.setdefault('metadata', {})['manual_transform'] = transform
        target['origin'] = 'USER'
        revision = cls._create(locked, current.source_manifest, decisions, 'Enquadramento ajustado', member, current)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'UPDATE_TRANSFORM', {
            'decision_id': decision_id, **transform,
        }, {'decision_id': decision_id, 'manual_transform': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def update_color_adjustment(cls, project, member, source_id, values):
        """Persist the Lumetri-like basic grade in the editorial revision.

        The operation is deliberately source-scoped: selecting a take in the
        video lane never changes the other camera takes.  Both the review
        compositor and the delivery assembly consume this same metadata.
        """
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        valid_sources = {str(item.get('id')) for item in (current.source_manifest or {}).get('sources') or []}
        if str(source_id) not in valid_sources:
            raise ValueError('Camada de vídeo não encontrada nesta timeline.')
        adjustment = {
            'brightness': min(100, max(-100, int(float(values.get('brightness', 0))))),
            'contrast': min(200, max(0, int(float(values.get('contrast', 100))))),
            'saturation': min(200, max(0, int(float(values.get('saturation', 100))))),
            'temperature': min(100, max(-100, int(float(values.get('temperature', 0))))),
            **{
                channel: min(100, max(-100, int(float(values.get(channel, 0)))))
                for channel in ('red', 'yellow', 'green', 'cyan', 'blue', 'magenta')
            },
        }
        decisions = deepcopy(current.edit_decision_set)
        operations = decisions.setdefault('operations', [])
        target = next((item for item in operations if item.get('type') == 'color_adjustment' and str(item.get('source_id')) == str(source_id)), None)
        previous = deepcopy((target or {}).get('metadata', {}).get('adjustment'))
        if values.get('reset'):
            if not target:
                return current
            operations.remove(target)
            reason, operation = 'Cor restaurada', 'RESET_COLOR_ADJUSTMENT'
        else:
            if previous == adjustment:
                return current
            if not target:
                target = {
                    'id': f'color-adjustment-{len(operations) + 1}', 'type': 'color_adjustment',
                    'source_id': str(source_id), 'origin': 'USER', 'producer': 'interactive_preview',
                    'producer_version': '1', 'reason': 'basic_color_grade', 'confidence': None, 'metadata': {},
                }
                operations.append(target)
            target['enabled'] = True
            target['origin'] = 'USER'
            target.setdefault('metadata', {})['adjustment'] = adjustment
            reason, operation = 'Cor ajustada', 'UPDATE_COLOR_ADJUSTMENT'
        revision = cls._create(locked, current.source_manifest, decisions, reason, member, current)
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, operation, {
            'source_id': str(source_id), 'adjustment': None if values.get('reset') else adjustment,
        }, {'source_id': str(source_id), 'adjustment': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def update_music(cls, project, member, track_id):
        """Store the chosen music in the immutable editorial snapshot.

        Music used to be written directly to ``project.configuration``.  That
        made undo/redo and reopening a finished project disagree with the
        version that would actually be rendered.  Keeping its id in the
        timeline gives it exactly the same history semantics as captions,
        framing and B-roll.
        """
        return cls.update_music_tracks(project, member, [{'track_id': track_id}])

    @classmethod
    @transaction.atomic
    def update_music_tracks(cls, project, member, tracks):
        """Persist an ordered soundtrack playlist in the editorial revision.

        Each item carries the transition *into* that track.  Keeping this in the
        revision makes multi-track choices deterministic for preview, undo/redo
        and the final render.
        """
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        normalized = []
        for item in (tracks or []):
            track_id = (item or {}).get('track_id')
            if track_id != 'template':
                try:
                    track_id = int(track_id)
                except (TypeError, ValueError):
                    continue
                if track_id <= 0:
                    continue
            # A music source may occur more than once after the editor splits
            # it into independently adjustable clips.
            transition = str((item or {}).get('transition') or 'NONE').upper()
            if transition not in {'CONSTANT_POWER', 'NONE'}:
                transition = 'NONE'
            try:
                duration_ms = int((item or {}).get('transition_duration_ms', 2000))
            except (TypeError, ValueError):
                duration_ms = 2000
            normalized_item = {
                'clip_id': str((item or {}).get('clip_id') or uuid.uuid4()),
                'track_id': track_id,
                'transition': transition,
                'transition_duration_ms': max(0, min(10_000, duration_ms)),
            }
            if item.get('layer') is not None:
                try:
                    layer = int(item['layer'])
                except (TypeError, ValueError):
                    raise ValueError('Camada de música inválida.') from None
                if layer < 0 or layer > 100:
                    raise ValueError('Camada de música inválida.')
                normalized_item['layer'] = layer
            try:
                normalized_item['volume'] = max(0.0, min(1.0, float((item or {}).get('volume', 1))))
            except (TypeError, ValueError):
                normalized_item['volume'] = 1.0
            if effects := audio_effects.normalize(item.get('audio_effects')):
                normalized_item['audio_effects'] = effects
            # Structured transitions are explicit and tied to a neighbour. A null
            # value is a deliberate removal, never a legacy automatic fade.
            if 'audio_transition' in item:
                spec = item.get('audio_transition')
                normalized_item['audio_transition'] = None
                if isinstance(spec, dict) and spec.get('type') == 'CONSTANT_POWER':
                    try:
                        normalized_item['audio_transition'] = {
                            'id': str(spec.get('id') or f'music-join-{normalized_item["clip_id"]}')[:100],
                            'type': 'CONSTANT_POWER',
                            'from_clip_id': str(spec.get('from_clip_id') or spec.get('from_track_id') or '')[:100],
                            'duration_ms': max(0, min(10000, int(spec['duration_ms']))),
                        }
                    except (KeyError, TypeError, ValueError):
                        pass
                normalized_item['transition'] = 'NONE'
            for key in ('start_ms', 'end_ms', 'source_in_ms'):
                if (item or {}).get(key) is None:
                    continue
                try:
                    normalized_item[key] = max(0, int((item or {}).get(key)))
                except (TypeError, ValueError):
                    continue
            if normalized_item.get('end_ms', 0) <= normalized_item.get('start_ms', -1):
                normalized_item.pop('start_ms', None)
                normalized_item.pop('end_ms', None)
            normalized.append(normalized_item)
        # Only an entirely unscheduled legacy playlist may be distributed.
        # Adding one new source must never overwrite the cuts of edited clips.
        if normalized and any('start_ms' not in item or 'end_ms' not in item for item in normalized):
            sequence_duration = max(1_000, int(((current.timeline or {}).get('sequence') or {}).get('duration_ms') or 0))
            scheduled = [item for item in normalized if 'start_ms' in item and 'end_ms' in item]
            if scheduled:
                for item in normalized:
                    if 'start_ms' in item and 'end_ms' in item:
                        continue
                    cursor = 0
                    for placed in sorted(scheduled, key=lambda row: row['start_ms']):
                        if placed['start_ms'] - cursor >= 1000:
                            break
                        cursor = max(cursor, placed['end_ms'])
                    if sequence_duration - cursor < 1000:
                        cursor = 0
                    next_start = min((row['start_ms'] for row in scheduled if row['start_ms'] > cursor), default=sequence_duration)
                    item['start_ms'] = cursor
                    item['end_ms'] = max(cursor + 1000, min(sequence_duration, next_start))
                    scheduled.append(item)
            else:
                cls._distribute_music_tracks(normalized, sequence_duration)
        if normalized and all('layer' in item for item in normalized):
            normalized.sort(key=lambda item: (item['layer'], item.get('start_ms', 0)))
        else:
            normalized.sort(key=lambda item: item.get('start_ms', 0))
        previous = (current.timeline or {}).get('music_tracks')
        explicit_previous = isinstance(previous, list)
        had_implicit_music = not explicit_previous and bool(MusicService.selected_tracks(
            locked.editor_settings, current.timeline, locked.configuration or {},
        ))
        if previous is None:
            legacy_id = (current.timeline or {}).get('music_override_track_id')
            previous = ([{'track_id': int(legacy_id), 'transition': 'CONSTANT_POWER', 'transition_duration_ms': 2000}]
                        if legacy_id else [])
        # Once the project is edited again, do not let a pre-revision override
        # shadow an undo back to the template music.
        legacy_configuration = dict(locked.configuration or {})
        # The parent may predate revisioned music and rely on this setting.
        # Keep it when undo needs it to reconstruct that implicit playlist;
        # an explicit music_tracks list still takes precedence in the new revision.
        preserve_legacy_override = had_implicit_music and not (current.timeline or {}).get('music_override_track_id')
        if not preserve_legacy_override and legacy_configuration.pop('music_override_track_id', None) is not None:
            locked.configuration = legacy_configuration
            locked.save(update_fields=['configuration', 'update_at'])
        if previous == normalized and not (had_implicit_music and not normalized):
            return current
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set,
            'Trilha sonora alterada', member, current,
            music_override_track_id=normalized[0]['track_id'] if normalized and normalized[0]['track_id'] != 'template' else '',
            music_tracks=normalized, reuse_review_video=True,
        )
        session = cls.session(locked, member, revision)
        cls._record(
            session, current, revision, 'UPDATE_MUSIC',
            {'tracks': normalized}, {'tracks': previous}, member,
        )
        return revision

    @staticmethod
    def _distribute_music_tracks(normalized, sequence_duration):
        transition_durations = [
            min(
                int(item.get('transition_duration_ms') or 0),
                sequence_duration / max(2 * len(normalized), 1),
            ) if index and item.get('transition') == 'CONSTANT_POWER' else 0
            for index, item in enumerate(normalized)
        ]
        slot = (sequence_duration + sum(transition_durations)) / len(normalized)
        cursor = 0
        for index, item in enumerate(normalized):
            if index:
                cursor -= transition_durations[index]
            item['start_ms'] = round(max(0, cursor))
            cursor += slot
            item['end_ms'] = round(min(sequence_duration, cursor))

    @classmethod
    @transaction.atomic
    def update_caption_design(cls, project, member, payload):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        track = SubtitleTrack.objects.filter(pk=payload['track_id'], job_id=locked.render_job_id).first()
        if not track or not editorial_captions_enabled(locked.editor_settings, current.timeline):
            raise ValueError('Faixa de legenda não encontrada.')
        role = 'source' if track.language == locked.render_job.original_language else 'translated'
        designs = deepcopy(current.timeline.get('caption_design') or {})
        scope = payload.get('scope', 'track')
        if scope not in ('track', 'all'):
            raise ValueError('Escolha a faixa atual ou todas as legendas.')
        split_captions = payload.get('split_captions', False)
        if type(split_captions) is not bool:
            raise ValueError('Opção de divisão de legendas inválida.')
        roles = ('source', 'translated') if scope == 'all' else (role,)
        style_id = payload.get('style_id')
        if style_id is not None:
            style = SubtitleStyle.objects.filter(pk=style_id, is_active=True).first()
            if style is None:
                raise ValueError('Modelo de legenda indisponível.')
            design = PreviewCompositionService.subtitle_style_payload(style)
        else:
            design = designs.get(role) or PreviewCompositionService.caption_styles(locked)[role]
        changes = payload.get('design', {})
        if not isinstance(changes, dict):
            raise ValueError('Ajustes de legenda inválidos.')
        bounds = {
            'font_size': (8, 500), 'font_weight': (400, 900), 'alignment': (1, 9),
            'margin_bottom': (0, current.timeline['sequence']['height'] // 2),
            'outline_width': (0, 30), 'background_opacity': (0, 100),
            'max_characters': (1, 500), 'max_lines': (1, 10),
            'background_padding_x': (0, 200), 'background_padding_y': (0, 200),
            'background_height_percent': (40, 100), 'shadow': (0, 80),
            'shadow_opacity': (0, 100), 'primary_opacity': (0, 100),
            'glow_opacity': (0, 100), 'glow_radius': (2, 60), 'glow_period_ms': (400, 5000),
        }
        for key, value in changes.items():
            if key in bounds:
                low, high = bounds[key]
                if type(value) is not int or not low <= value <= high:
                    raise ValueError('Ajuste de legenda fora dos limites.')
                if key == 'font_weight' and value not in SubtitleStyle.FontWeight.values:
                    raise ValueError('Peso de fonte inválido.')
            elif key == 'font':
                if not isinstance(value, str) or value not in dict(SUBTITLE_FONT_CHOICES):
                    raise ValueError('Fonte de legenda inválida.')
            elif key in {'color', 'outline_color', 'background_color', 'glow_color'}:
                if not isinstance(value, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                    raise ValueError('Cor de legenda inválida.')
            elif key not in {'background_enabled', 'uppercase', 'glow_enabled'} or type(value) is not bool:
                raise ValueError('Ajuste de legenda inválido.')
        previous = {target: designs.get(target) for target in roles}
        design = {**CAPTION_GLOW_DEFAULTS, **design, **changes}
        if 'font_face_id' in payload:
            face_id = payload['font_face_id']
            if face_id is None:
                design.pop('font_face', None)
            elif (design.get('font_face') or {}).get('id') != face_id:
                design['font_face'] = caption_font_face(face_id)
        face = design.get('font_face')
        design['font_em_scale'] = face['font_em_scale'] if face else SubtitleService.preview_font_em_scale(
            design['font'], design['font_weight'],
        )
        updated = {target: design for target in roles}
        split_count = cls._split_captions_to_limit(
            locked, track.pk if scope == 'track' else None, design,
        ) if split_captions else 0
        if previous == updated and not split_count:
            return current
        designs.update(updated)
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set,
            'Legendas divididas pelo limite de caracteres' if split_count else 'Design da legenda ajustado',
            member, current, caption_design=designs,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'UPDATE_CAPTION_DESIGN',
                    {**updated, 'split_caption_count': split_count} if split_count else updated, previous, member)
        return revision

    @staticmethod
    def _split_captions_to_limit(project, track_id, design):
        job_cues = SubtitleCue.objects.filter(track__job_id=project.render_job_id)
        groups = {}
        for cue in job_cues.select_for_update().order_by('-track__is_source', 'pk'):
            groups.setdefault(cue.cue_index, []).append(cue)
        next_index = (SubtitleCue.all_objects.filter(track__job_id=project.render_job_id)
                      .aggregate(value=Max('cue_index'))['value'] or 0) + 1
        changed, created, replaced = [], [], []
        now = timezone.now()
        for original_index, cues in groups.items():
            plans, windows = [], {}
            for cue in cues:
                if track_id is not None and cue.track_id != track_id:
                    continue
                parts = split_caption_text(cue.text, design['max_characters'], uppercase=design.get('uppercase', False))
                if len(parts) < 2:
                    continue
                key = (cue.start_ms, cue.end_ms, len(parts))
                if key not in windows:
                    windows[key] = caption_part_windows(cue.start_ms, cue.end_ms, parts, MIN_MANUAL_CUT_MS)
                plans.append((cue, parts, windows[key]))
            # ASS pairs languages by cue index. Reuse it only if all of its
            # cues share the first new interval. Pair other parts by interval.
            reuse_first = bool(plans) and len(plans) == len(cues) and len({plan[2][0] for plan in plans}) == 1
            indexes = {plans[0][2][0]: original_index} if reuse_first else {}
            for cue, parts, intervals in plans:
                for part, (start, end) in zip(parts, intervals):
                    interval = (start, end)
                    if interval not in indexes:
                        indexes[interval] = next_index
                        next_index += 1
                    index = indexes[interval]
                    if index == original_index:
                        cue.end_ms, cue.text, cue.update_at = end, part, now
                        changed.append(cue)
                    else:
                        created.append(SubtitleCue(
                            track_id=cue.track_id, cue_index=index, start_ms=start, end_ms=end, text=part,
                        ))
                if not reuse_first:
                    replaced.append(cue.pk)
        if replaced:
            job_cues.filter(pk__in=replaced).delete()
        SubtitleCue.objects.bulk_update(changed, ['end_ms', 'text', 'update_at'])
        SubtitleCue.objects.bulk_create(created)
        return len(changed) + len(replaced)

    @classmethod
    @transaction.atomic
    def update_caption_visibility(cls, project, member, track_id, visible):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        if not editorial_captions_enabled(locked.editor_settings, current.timeline) or not isinstance(visible, bool):
            raise ValueError('Visibilidade de legenda inválida.')
        track = SubtitleTrack.objects.filter(pk=track_id, job_id=locked.render_job_id).first()
        if not track:
            raise ValueError('Faixa de legenda não encontrada.')
        hidden = set((current.timeline or {}).get('hidden_caption_track_ids') or [])
        previous = track.pk not in hidden
        if visible == previous:
            return current
        if visible:
            hidden.discard(track.pk)
        else:
            hidden.add(track.pk)
        revision = cls._create(locked, current.source_manifest, current.edit_decision_set,
                               'Visibilidade da legenda ajustada', member, current,
                               hidden_caption_track_ids=sorted(hidden))
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'UPDATE_CAPTION_VISIBILITY',
                    {'track_id': track.pk, 'visible': visible},
                    {'track_id': track.pk, 'visible': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def update_music_volume(cls, project, member, volume):
        """Save the member's music gain in the same immutable revision."""
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        requested = max(0.0, min(1.0, float(volume)))
        previous = float((current.timeline or {}).get(
            'music_volume', locked.editor_settings.music_volume,
        ))
        if abs(previous - requested) < .0001:
            return current
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set,
            'Volume da trilha ajustado', member, current,
            music_volume=requested, reuse_review_video=True,
        )
        session = cls.session(locked, member, revision)
        cls._record(
            session, current, revision, 'UPDATE_MUSIC_VOLUME',
            {'volume': requested}, {'volume': previous}, member,
        )
        return revision

    @classmethod
    @transaction.atomic
    def update_audio_mix(cls, project, member, payload):
        """Persist manual mix choices in an immutable timeline revision.

        This deliberately stores project choices on the revision instead of
        mutating template defaults. Manual keyframes/configuration therefore
        survive reload/undo and cannot be silently replaced by automation.
        """
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        previous = deepcopy((current.timeline or {}).get('audio_mix') or {})
        requested = deepcopy(payload or {})
        if not isinstance(requested, dict):
            raise ValueError('Configuração de mixagem inválida.')
        if requested.pop('restore_auto', False):
            template_operation = next(
                (
                    item for item in (current.edit_decision_set.get('operations') or [])
                    if item.get('type') == 'audio_automation'
                ),
                {},
            )
            retained = {key: requested[key] for key in ('buses', 'speech_source', 'speech_analysis') if key in requested}
            requested = {**deepcopy(template_operation.get('metadata') or {}), **retained}
            if 'speech_source' in retained:
                requested['ducking'] = {'enabled': False}
        from .editor_audio_mix import normalize_mixer
        normalize_mixer(requested)
        requested['schema'] = 'connect.audio_mix.v1'
        for key in ('music_keyframes', 'voice_keyframes'):
            points = []
            for point in (requested.get(key) or [])[:250]:
                if not isinstance(point, dict):
                    continue
                try:
                    points.append({
                        'time_ms': max(0, int(point.get('time_ms') or 0)),
                        'gain_db': max(-60.0, min(12.0, float(point.get('gain_db') or 0))),
                    })
                except (TypeError, ValueError):
                    continue
            requested[key] = sorted(points, key=lambda item: item['time_ms'])
        if requested == previous:
            return current
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set,
            'Mixagem de áudio ajustada', member, current, audio_mix=requested, reuse_review_video=True,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'UPDATE_AUDIO_MIX', requested, previous, member)
        return revision

    @classmethod
    @transaction.atomic
    def mutate_overlay(cls, project, member, overlay_id, payload, *, create=False, delete=False, return_overlay=False):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        overlays = deepcopy(current.timeline.get('overlays') or [])
        target = next((item for item in overlays if item.get('id') == overlay_id), None)
        previous = deepcopy(target)
        split_at = payload.get('split_at_ms')
        from .text_composition import edit_graphics, is_graphic, paste_text_items, roots

        graphic = bool(payload.get('graphic_action') or create and payload.get('graphic_version') == 1
                       or target and is_graphic(target))
        pasted_ids = []
        if create and payload.get('graphic_action') == 'paste_text':
            source = locked.timeline_revisions.filter(revision=int(payload['source_revision'])).first()
            if source is None:
                raise ValueError('A revisão dos textos copiados não está disponível.')
            copies = paste_text_items(source.timeline.get('overlays') or [], payload.get('ids'),
                                      current.timeline['sequence'], payload.get('start_ms'))
            overlays.extend(copies)
            pasted_roots = roots(copies)
            pasted_ids = [item['id'] for item in pasted_roots]
            target = pasted_roots[0]
            overlay_id = target['id']
            reason, operation = 'Textos colados', 'PASTE_TEXT'
        elif graphic:
            target, operation = edit_graphics(
                overlays, target, overlay_id, payload, current.timeline['sequence'], member,
                create=create and not payload.get('graphic_action'), delete=delete,
            )
            reason = 'Composição de texto atualizada'
            overlay_id = target['id']
        elif split_at is not None and not create and not delete:
            if not target:
                raise ValueError('Overlay não encontrado nesta timeline.')
            point = int(split_at)
            start, end = int(target.get('start_ms') or 0), int(target.get('end_ms') or 0)
            if point - start < MIN_MANUAL_CUT_MS or end - point < MIN_MANUAL_CUT_MS:
                raise ValueError('O corte precisa deixar pelo menos um quadro em cada lado.')
            right = deepcopy(target)
            target['end_ms'] = point
            right['id'] = payload.get('_editor_created_id') or f'{overlay_id}-split-{uuid.uuid4().hex[:8]}'
            right['start_ms'] = point
            # A blade cut is instantaneous; do not replay the original entry
            # animation in the middle of an otherwise continuous overlay.
            right['animation'] = {**(right.get('animation') or {}), 'type': 'NONE'}
            if 'transitions' in target:
                target['transitions'].pop('out', None)
                right['transitions'].pop('in', None)
            right['source'] = 'USER'
            overlays.append(right)
            reason, operation = 'Overlay dividido', 'SPLIT_OVERLAY'
        elif payload.get('duplicate') and not delete:
            if not target or target.get('type') != 'TEXT':
                raise ValueError('Este item não pode ser duplicado.')
            target = deepcopy(target)
            target['id'] = payload.get('_editor_created_id') or f'{overlay_id}-copy-{uuid.uuid4().hex[:8]}'
            target['source'] = 'MANUAL'
            # Put the copy next to the original when the sequence has room.
            length = target['end_ms'] - target['start_ms']
            if target['end_ms'] + length <= current.timeline['sequence']['duration_ms']:
                target['start_ms'] += length
                target['end_ms'] += length
            overlays.append(target)
            reason, operation = 'Elemento duplicado', 'DUPLICATE_OVERLAY'
        elif delete:
            if not target:
                raise ValueError('Overlay não encontrado nesta timeline.')
            overlays.remove(target)
            reason, operation = 'Overlay removido', 'DELETE_OVERLAY'
        elif create:
            if target:
                raise ValueError('Já existe um overlay com este identificador.')
            overlay_type = str(payload.get('type') or 'TEXT').upper()
            # New timeline elements are text-only.  QR Codes, images and
            # videos are uploaded as visual media so they get the same crop,
            # timing, transform and preview workflow as every other asset.
            if overlay_type != 'TEXT':
                raise ValueError('Adicione QR Codes e imagens como mídia visual. Elementos novos aceitam apenas texto.')
            target = {
                'id': overlay_id, 'type': overlay_type, 'purpose': payload.get('purpose', ''),
                'start_ms': max(0, int(payload.get('start_ms') or 0)),
                'end_ms': max(1, int(payload.get('end_ms') or min(current.timeline['sequence']['duration_ms'], 5000))),
                'position': payload.get('position') or {'x': .5, 'y': .82, 'width': .25},
                'style': payload.get('style') or {},
                'animation': payload.get('animation') or {'type': 'FADE', 'duration': .35, 'easing': 'ease-out'},
                'content': payload.get('content') or {}, 'content_schema': {},
                'allowed_overrides': ['content', 'position', 'style', 'animation', 'timing'],
                'source': 'MANUAL', 'block_id': None, 'preset': payload.get('preset'),
                'portability': 'APPROXIMATE',
            }
            overlays.append(target)
            reason, operation = 'Overlay adicionado', 'CREATE_OVERLAY'
        else:
            if not target:
                raise ValueError('Overlay não encontrado nesta timeline.')
            allowed = set(target.get('allowed_overrides') or [])
            for key in ('content', 'position', 'style', 'animation'):
                if key in payload and (key == 'content' or key in allowed):
                    target[key] = {**(target.get(key) or {}), **deepcopy(payload[key])}
            if 'timing' in allowed:
                if 'start_ms' in payload:
                    target['start_ms'] = max(0, int(payload['start_ms']))
                if 'end_ms' in payload:
                    target['end_ms'] = max(target['start_ms'] + 1, int(payload['end_ms']))
            target['end_ms'] = min(target['end_ms'], current.timeline['sequence']['duration_ms'])
            reason, operation = 'Overlay atualizado', 'UPDATE_OVERLAY'
        if not graphic and not delete and 'transitions' in payload:
            if target.get('type') != 'TEXT' or (
                target.get('source') not in {'USER', 'MANUAL'} and 'animation' not in (target.get('allowed_overrides') or [])
            ):
                raise ValueError('Este elemento não aceita transições.')
            target['transitions'] = normalize_transitions(payload['transitions'])
        if not delete and ('blend_mode' in payload or 'opacity' in payload):
            if target.get('locked') or target.get('parent_id'):
                raise ValueError('A mesclagem está disponível para elementos editáveis no nível principal.')
            target.update(blend_patch(payload))
        if operation == 'UPDATE_OVERLAY' and target == previous:
            return (current, overlay_id) if return_overlay else current
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set, reason, member, current,
            overlays=overlays,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, operation, {
            'overlay_id': overlay_id, 'overlay': deepcopy(target),
        }, {'overlay_id': overlay_id, 'overlay': previous}, member)
        revision.editor_pasted_overlay_ids = pasted_ids
        return (revision, overlay_id) if return_overlay else revision

    @classmethod
    @transaction.atomic
    def mutate_broll(cls, project, member, broll_id, payload, *, delete=False, restore=False):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        brolls = deepcopy(current.timeline.get('brolls') or [])
        target = next((item for item in brolls if item.get('id') == broll_id), None)
        if not target:
            raise ValueError('B-roll não encontrado nesta timeline.')
        previous = deepcopy(target)
        if 'move_group' in payload:
            changes = payload['move_group']
            if not isinstance(changes, list) or not changes:
                raise ValueError('Selecione os elementos para mover.')
            by_id = {str(item['id']): item for item in brolls}
            duration = int((current.timeline.get('sequence') or {}).get('duration_ms') or 0)
            seen = set()
            previous_group = []
            for change in changes:
                key = str(change.get('id') or '')
                item = by_id.get(key)
                start, end = int(change.get('start_ms')), int(change.get('end_ms'))
                if not item or key in seen or start < 0 or end > duration or end - start != int(item['end_ms']) - int(item['start_ms']):
                    raise ValueError('Não foi possível mover os elementos selecionados.')
                seen.add(key)
                previous_group.append(deepcopy(item))
                item['start_ms'], item['end_ms'] = start, end
            revision = cls._create(locked, current.source_manifest, current.edit_decision_set,
                                   'Elementos movidos', member, current, brolls=brolls)
            cls._record(cls.session(locked, member, revision), current, revision, 'MOVE_BROLLS',
                        {'items': changes}, {'items': previous_group}, member)
            return revision
        split_at = payload.get('split_at_ms')
        if split_at is not None and not delete and not restore:
            point = int(split_at)
            start, end = int(target.get('start_ms') or 0), int(target.get('end_ms') or 0)
            if point - start < MIN_MANUAL_CUT_MS or end - point < MIN_MANUAL_CUT_MS:
                raise ValueError('O corte precisa deixar pelo menos um quadro em cada lado.')
            right = deepcopy(target)
            target['end_ms'] = point
            right['id'] = payload.get('_editor_created_id') or f'{broll_id}-split-{uuid.uuid4().hex[:8]}'
            right['start_ms'] = point
            broll_keyframes.split(target, right, point - start)
            target['exit'] = {**(target.get('exit') or {}), 'type': 'NONE'}
            right['entry'] = {**(right.get('entry') or {}), 'type': 'NONE'}
            # A video B-roll must continue from the matching source frame.
            if str(right.get('media_type') or '').upper() == ProjectBrollAsset.MediaType.VIDEO:
                right['source_in_ms'] = int(right.get('source_in_ms') or 0) + (point - start)
            if 'transitions' in target:
                target['transitions'].pop('out', None)
                right['transitions'].pop('in', None)
            right['source'] = 'USER'
            brolls.append(right)
            reason, operation = 'B-roll dividido', 'SPLIT_BROLL'
        elif payload.get('duplicate') and not delete:
            target = deepcopy(target)
            target['id'] = payload.get('_editor_created_id') or f'{broll_id}-copy-{uuid.uuid4().hex[:8]}'
            target['source'] = 'USER'
            # Put the copy next to the original when the sequence has room.
            length = target['end_ms'] - target['start_ms']
            if target['end_ms'] + length <= current.timeline['sequence']['duration_ms']:
                target['start_ms'] += length
                target['end_ms'] += length
            brolls.append(target)
            occupied = {int(item.get('layer') or 0) for item in brolls if item is not target
                        and item['start_ms'] < target['end_ms'] and item['end_ms'] > target['start_ms']}
            if int(target.get('layer') or 0) in occupied:
                target['layer'] = next((layer for layer in range(21) if layer not in occupied), target.get('layer', 0))
            reason, operation = 'Elemento duplicado', 'DUPLICATE_BROLL'
        elif delete:
            brolls.remove(target)
            reason, operation = 'B-roll removido', 'DELETE_BROLL'
        elif restore:
            automatic = deepcopy(target.get('auto') or {})
            if not automatic:
                raise ValueError('Este B-roll não possui uma decisão automática para restaurar.')
            automatic['auto'] = deepcopy(target.get('auto'))
            target.clear()
            target.update(automatic)
            reason, operation = 'B-roll restaurado', 'RESTORE_BROLL'
        else:
            duration = int(current.timeline.get('sequence', {}).get('duration_ms') or 1)
            if 'start_ms' in payload:
                target['start_ms'] = max(0, min(duration - 1, int(payload['start_ms'])))
            if 'end_ms' in payload:
                target['end_ms'] = min(duration, max(target['start_ms'] + 1, int(payload['end_ms'])))
            if 'layer' in payload:
                target['layer'] = max(0, min(20, int(payload['layer'])))
            if 'source_in_ms' in payload:
                target['source_in_ms'] = max(0, int(payload['source_in_ms']))
            if 'source_out_ms' in payload:
                target['source_out_ms'] = max(target.get('source_in_ms', 0) + 1, int(payload['source_out_ms']))
            if 'display_mode' in payload:
                mode = str(payload['display_mode']).upper()
                if mode not in {'FULLSCREEN', 'OVERLAY'}:
                    raise ValueError('Modo de exibição inválido.')
                target['display_mode'] = mode
            if 'asset_id' in payload:
                asset = ProjectBrollAsset.objects.filter(project=locked, public_id=payload['asset_id'], is_enabled=True).first()
                if not asset:
                    raise ValueError('Asset de substituição não encontrado.')
                target['asset_id'] = str(asset.public_id)
                target['media_type'] = asset.media_type
            for key in ('transform', 'motion', 'entry', 'exit', 'fit', 'crop_mode'):
                if key in payload:
                    value = deepcopy(payload[key])
                    target[key] = {**(target.get(key) or {}), **value} if isinstance(value, dict) else value
            if 'audio_gain' in payload:
                from .transitions import number
                target['audio_gain'] = number(payload['audio_gain'], 0, 1)
            target['source'] = 'USER'
            target.update(blend_patch(payload))
            reason, operation = 'B-roll ajustado', 'UPDATE_BROLL'
        if not delete and 'transitions' in payload:
            target['transitions'] = normalize_transitions(payload['transitions'])
        if not delete and 'transform_keyframes' in payload:
            broll_keyframes.set_points(target, payload['transform_keyframes'])
        elif not delete and ('start_ms' in payload or 'end_ms' in payload) and target.get('transform_keyframes'):
            duration = target['end_ms'] - target['start_ms']
            original_points = target['transform_keyframes']
            if any(point['time_ms'] > duration for point in original_points):
                end_pose = broll_keyframes.sample(target, duration)
                target['transform_keyframes'] = [point for point in original_points if point['time_ms'] < duration]
                target['transform_keyframes'].append({'time_ms': duration, **end_pose})
        if operation == 'UPDATE_BROLL' and target == previous:
            return current
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set, reason, member, current,
            overlays=deepcopy(current.timeline.get('overlays') or []), brolls=brolls,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, operation, {
            'broll_id': broll_id, 'broll': deepcopy(target) if not delete else None,
        }, {'broll_id': broll_id, 'broll': previous}, member)
        return revision

    @classmethod
    @transaction.atomic
    def add_broll(cls, project, member, asset, start_ms=0):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        current = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        brolls = deepcopy(current.timeline.get('brolls') or [])
        duration = int(current.timeline.get('sequence', {}).get('duration_ms') or 0)
        length = min(6000, max(1000, int(asset.duration_ms or 5000)))
        start = max(0, min(duration, int(start_ms or 0)))
        end = start + length
        description = (asset.description or asset.original_filename).lower()
        display_mode = 'OVERLAY' if any(word in description for word in ('qr', 'logo', 'card')) else 'FULLSCREEN'
        item = {
            'id': f'broll-{asset.public_id}', 'type': 'BROLL', 'asset_id': str(asset.public_id),
            'media_type': asset.media_type, 'start_ms': start, 'end_ms': max(start + 1, end),
            **blend_patch({key: value for key, value in (asset.defaults or {}).items() if key in {'blend_mode', 'opacity'}}),
            'source_in_ms': int(asset.trim_start_ms or 0),
            'source_out_ms': int(asset.trim_end_ms or (asset.trim_start_ms or 0) + max(1, end - start)),
            'display_mode': display_mode, 'fit': 'COVER', 'crop_mode': 'CENTER',
            'transform': {'x': .82 if display_mode == 'OVERLAY' else .5, 'y': .78 if display_mode == 'OVERLAY' else .5, 'scale': .28 if display_mode == 'OVERLAY' else 1},
            'motion': {'type': 'ZOOM_IN' if asset.media_type == 'IMAGE' else 'NONE', 'from_scale': 1, 'to_scale': 1.06, 'easing': 'EASE_IN_OUT'},
            'entry': {'type': 'FADE', 'duration_ms': 300, 'easing': 'ease-out'},
            'exit': {'type': 'FADE', 'duration_ms': 250, 'easing': 'ease-in'},
            'source': 'USER', 'confidence': 1, 'enabled': True,
        }
        item['auto'] = deepcopy(item)
        brolls.append(item)
        revision = cls._create(
            locked, current.source_manifest, current.edit_decision_set,
            'B-roll adicionado', member, current,
            overlays=deepcopy(current.timeline.get('overlays') or []), brolls=brolls,
        )
        session = cls.session(locked, member, revision)
        cls._record(session, current, revision, 'CREATE_BROLL', {'broll_id': item['id'], 'broll': item}, {'broll_id': item['id']}, member)
        return revision

    @classmethod
    def session(cls, project, member, revision=None):
        session, _ = PreviewSession.objects.get_or_create(project=project, member=member)
        if revision and session.current_revision_id != revision.pk:
            session.current_revision = revision
            session.last_seen_at = timezone.now()
            session.save(update_fields=['current_revision', 'last_seen_at', 'update_at'])
        return session

    @staticmethod
    def history_state(project, member):
        """Return the availability of per-edit undo/redo for this member."""
        session = PreviewSession.objects.filter(project=project, member=member).only(
            'undo_stack', 'redo_stack',
        ).first()
        return {
            'can_undo': bool(session and session.undo_stack),
            'can_redo': bool(session and session.redo_stack),
        }

    @classmethod
    @transaction.atomic
    def navigate_history(cls, project, member, direction):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        session = cls.session(locked, member, locked.current_timeline_revision)
        source = list(session.undo_stack if direction == 'undo' else session.redo_stack)
        if not source:
            return locked.current_timeline_revision
        revision_id = source.pop()
        target = TimelineRevision.objects.get(pk=revision_id, project=locked)
        opposite = list(session.redo_stack if direction == 'undo' else session.undo_stack)
        if locked.current_timeline_revision_id:
            opposite.append(locked.current_timeline_revision_id)
        if direction == 'undo':
            session.undo_stack, session.redo_stack = source, opposite
        else:
            session.redo_stack, session.undo_stack = source, opposite
        session.current_revision = target
        session.save(update_fields=['undo_stack', 'redo_stack', 'current_revision', 'update_at'])
        locked.current_timeline_revision = target
        locked.preview_dirty = True
        locked.final_render_outdated = True
        locked.save(update_fields=['current_timeline_revision', 'preview_dirty', 'final_render_outdated', 'update_at'])
        cls._sync_cues_from_revision(locked, target)
        ExternalMediaProject.objects.filter(pk=locked.pk).update(editorial_version=F('editorial_version') + 1)
        return target

    @classmethod
    @transaction.atomic
    def approve(cls, project, member):
        locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        revision = locked.current_timeline_revision or cls.ensure_initial(locked, member)
        if revision.timeline.get('person_cutouts'):
            from .person_composition import ready_masks
            ready_masks(locked, revision)
        if locked.is_free:
            if not revision.timeline.get('clips') and not revision.timeline.get('source_audio_clips') and not any(
                item.get('enabled', True) for item in revision.timeline.get('brolls', [])
            ):
                raise ValueError('Adicione um vídeo à faixa principal antes de renderizar.')
            ExternalMediaProjectPipeline.ensure_editor_render_job(locked)
        from .editor_duplicate import next_editor_render_job
        revision = next_editor_render_job(locked, revision, member)
        # The revision proxy improves visual review, but it is asynchronous
        # infrastructure. A slow preview worker must never prevent approval
        # or leave a project stuck in review; the final renderer consumes this
        # immutable revision directly.
        # Scoped reframes are intentional editorial decisions.  Keep them
        # untouched on approval: collapsing them into one source-wide crop
        # would make the last adjusted side of a blade overwrite all others.
        revision.approved_at = timezone.now()
        revision.save(update_fields=['approved_at', 'update_at'])
        # Approval must pin both pointers to the same immutable snapshot.  If an
        # approval had to consolidate legacy per-segment reframes, ``revision``
        # is a new child and leaving ``current`` on its parent made the editor
        # and the final worker legitimately read different timelines.
        locked.current_timeline_revision = revision
        locked.approved_timeline_revision = revision
        locked.preview_dirty = False
        locked.final_render_outdated = True
        locked.save(update_fields=[
            'current_timeline_revision', 'approved_timeline_revision', 'preview_dirty',
            'final_render_outdated', 'update_at',
        ])
        return revision

    @classmethod
    def _create(
        cls, project, manifest, decisions, reason, member, parent=None,
        overlays=None, brolls=None, music_override_track_id=None, music_tracks=None, music_volume=None, audio_mix=None,
        reuse_review_video=False, hidden_caption_track_ids=None, new_source_id=None, new_source_transcript=None,
        restored_cut=None, narration_clips=None, original_audio=None, original_audio_links=None, operation_id=None,
        manual_captions=False, caption_design=None,
    ):
        number = (project.timeline_revisions.aggregate(value=Max('revision'))['value'] or 0) + 1
        manual_captions = manual_captions or bool(parent and parent.timeline.get('manual_captions_enabled'))
        # Overlay edits live in the revision itself. Preserve them when another
        # kind of edit creates a child revision, otherwise template overlays
        # would silently return and manual overlays would disappear.
        if overlays is None and parent:
            overlays = deepcopy(parent.timeline.get('overlays') or [])
        if brolls is None and parent:
            brolls = deepcopy(parent.timeline.get('brolls') or [])
        composition_manifest = cls.manifest_with_reference_durations(
            manifest, cls.source_duration_reference(project, parent),
        )
        durations = dict(project.source_proxies.filter(status=ProjectSourceProxy.Status.READY).values_list('source_id', 'duration_ms'))
        for source in composition_manifest.get('sources', []):
            if not source.get('duration_ms'):
                source['duration_ms'] = durations.get(source['id'])
        timeline = PreviewCompositionService.compose(
            project, composition_manifest, decisions, number,
            overlays_override=overlays, brolls_override=brolls, manual_captions=manual_captions,
        )
        caption_aliases = {}
        if parent:
            mapping = timeline_mapping(parent.timeline.get('clips') or [], timeline.get('clips') or [])
            if any(offset for _, _, offset in mapping) or sum(end - start for start, end, _ in mapping) != sum(
                clip['timeline_out_ms'] - clip['timeline_in_ms'] for clip in parent.timeline.get('clips') or []
            ):
                ordered = decisions.get('video_order') or parent.edit_decision_set.get('video_order')
                if ordered:
                    timeline['captions'] = cls._relocate_cues(project, parent.timeline, mapping,
                                                              operation_id=operation_id, aliases=caption_aliases)
                for layer in ('overlays', 'brolls'):
                    relocated = []
                    for item in timeline.get(layer) or []:
                        if layer == 'overlays' and (not ordered or project.is_free or item.get('source') in {'USER', 'MANUAL'}):
                            relocated.append(item)
                            continue
                        for index, part in enumerate(relocate_item(item, mapping)):
                            if index:
                                part['id'] = f"{part['id']}-part-{index}-{part['start_ms']}-{part['end_ms']}"
                            relocated.append(part)
                    timeline[layer] = relocated
                timeline['overlay_tracks'] = [{'id': 'OVERLAYS', 'role': 'overlay', 'clips': timeline['overlays']}]
                timeline['broll_tracks'] = [{'id': 'BROLL', 'role': 'broll', 'clips': timeline['brolls']}]
                for track in timeline['video_tracks']:
                    if track['id'] == 'V2':
                        track['clips'] = timeline['brolls']
                    elif track['id'] == 'V3':
                        track['clips'] = timeline['overlays']
        if new_source_id is not None:
            decisions = {**decisions, 'video_order': [clip_range(clip) for clip in timeline['clips']]}
        if new_source_transcript:
            cls._append_source_captions(project, timeline, new_source_id, new_source_transcript)
        if restored_cut and project.render_job_id:
            cls._restore_manual_cut_captions(project, parent, timeline, restored_cut)
        if parent is None:
            from .multicam import MulticamService
            proposals = MulticamService.propose(project, composition_manifest, timeline)
            if proposals:
                decisions = {**decisions, 'operations': [*(decisions.get('operations') or []), *proposals]}
                timeline = PreviewCompositionService.compose(
                    project, composition_manifest, decisions, number,
                    overlays_override=overlays, brolls_override=brolls, manual_captions=manual_captions,
                )
        if narration_clips is None and parent:
            narration_clips = parent.timeline.get('narration_clips')
        if narration_clips is not None:
            timeline['narration_clips'] = deepcopy(narration_clips)
        source_audio.detect_source_audio(project, composition_manifest, timeline, StorageService(), VideoAssemblyService())
        previous = parent.timeline if parent else None
        if previous is not None:
            previous = cls.hydrate_source_audio(project, parent, deepcopy(previous))
        source_audio.compose_source_audio(
            timeline, previous, audio_override=original_audio, video_links=original_audio_links,
        )
        # Keep the selected track through every unrelated mutation.  ``None``
        # means inherit the parent; callers changing music pass an explicit
        # id (or the empty-string sentinel when clearing it in the future).
        if hidden_caption_track_ids is None and parent:
            hidden_caption_track_ids = (parent.timeline or {}).get('hidden_caption_track_ids')
        if hidden_caption_track_ids is not None:
            timeline['hidden_caption_track_ids'] = list(hidden_caption_track_ids)
        if music_override_track_id is None and parent:
            music_override_track_id = (parent.timeline or {}).get('music_override_track_id')
        if music_override_track_id:
            timeline['music_override_track_id'] = int(music_override_track_id)
        if music_tracks is None and parent:
            music_tracks = deepcopy((parent.timeline or {}).get('music_tracks'))
        if music_tracks is not None:
            timeline['music_tracks'] = deepcopy(music_tracks)
        if music_volume is None and parent:
            music_volume = (parent.timeline or {}).get('music_volume')
        if music_volume is not None:
            timeline['music_volume'] = max(0.0, min(1.0, float(music_volume)))
        if audio_mix is None and parent:
            audio_mix = deepcopy((parent.timeline or {}).get('audio_mix') or {})
        if audio_mix:
            timeline['audio_mix'] = deepcopy(audio_mix)
        if reuse_review_video and parent:
            # Soundtrack edits do not alter the proxy's video or original take audio.
            timeline['review_video_revision_id'] = (parent.timeline or {}).get('review_video_revision_id') or parent.pk
        if 'person_cutouts' in decisions:
            timeline['person_cutouts'] = deepcopy(decisions['person_cutouts'])
        if 'person_depth' in decisions:
            previous_depth = decisions['person_depth']
            depth = {}
            for kind, collection in (('overlay', 'overlays'), ('broll', 'brolls')):
                for item in timeline.get(collection, []):
                    key = f'{kind}:{item["id"]}'
                    if item.get('person_depth', previous_depth.get(key)) == 'behind':
                        depth[key] = 'behind'
            timeline['person_depth'] = depth
            decisions = {**decisions, 'person_depth': depth}
        if caption_design is None and parent:
            caption_design = parent.timeline.get('caption_design')
        if caption_design:
            timeline['caption_design'] = caption_design
            timeline['caption_styles'].update(caption_design)
        revision = TimelineRevision.objects.create(
            project=project, revision=number, parent=parent, timeline=timeline,
            source_manifest=composition_manifest, edit_decision_set=decisions, reason=reason, created_by=member,
        )
        if caption_aliases:
            revision.editor_caption_aliases = caption_aliases
        project.current_timeline_revision = revision
        project.preview_dirty = bool(parent)
        project.final_render_outdated = bool(parent)
        project.save(update_fields=[
            'current_timeline_revision', 'preview_dirty', 'final_render_outdated', 'update_at',
        ])
        ExternalMediaProject.objects.filter(pk=project.pk).update(editorial_version=F('editorial_version') + 1)
        # Review uses the existing source previews. Rendering a complete video
        # for each saved revision makes ordinary editing unnecessarily costly.
        return revision

    @staticmethod
    def _append_source_captions(project, timeline, source_id, transcript):
        from .services import ExternalMediaPipeline, TranscriptionService
        from .take_suggestions import remap_source_transcript

        clip = next((clip for clip in timeline['clips'] if clip['asset_id'] == source_id), None)
        if not clip:
            return
        start, end = clip['source_in_ms'], clip['source_out_ms']
        words = remap_source_transcript(
            [word for word in transcript['words'] if start <= word['start_ms'] and word['end_ms'] <= end],
            start, end, clip['timeline_in_ms'],
        )
        if not words:
            return
        job = ExternalMediaProjectPipeline.ensure_editor_render_job(project)
        track, _ = SubtitleTrack.objects.get_or_create(
            job=job, language=job.original_language, defaults={'is_source': True},
        )
        last_index = SubtitleCue.all_objects.filter(track=track).aggregate(value=Max('cue_index'))['value'] or 0
        segments = TranscriptionService.group_for_subtitles(
            words, style=job.subtitle_style, language=ExternalMediaPipeline._transcription_language(job),
        )
        for index, segment in enumerate(segments, start=last_index + 1):
            cue = SubtitleCue.objects.create(
                track=track, cue_index=index, start_ms=segment.start_ms, end_ms=segment.end_ms, text=segment.text,
            )
            timeline['captions'].append({
                'id': cue.pk, 'track_id': track.pk, 'language': track.language, 'is_source': True,
                'start_ms': cue.start_ms, 'end_ms': cue.end_ms, 'text': cue.text,
            })
        target = project.editor_settings.output_languages[-1]
        translated_segments = [
            segment for segment in transcript['translated']
            if start <= segment['start_ms'] and segment['end_ms'] <= end
        ]
        if translated_segments:
            translated_track, _ = SubtitleTrack.objects.get_or_create(
                job=job, language=target, defaults={'is_source': False},
            )
            next_index = SubtitleCue.all_objects.filter(track=translated_track).aggregate(value=Max('cue_index'))['value'] or 0
            for index, segment in enumerate(translated_segments, start=next_index + 1):
                cue = SubtitleCue.objects.create(
                    track=translated_track, cue_index=index,
                    start_ms=clip['timeline_in_ms'] + segment['start_ms'] - start,
                    end_ms=clip['timeline_in_ms'] + segment['end_ms'] - start,
                    text=segment['text'],
                )
                timeline['captions'].append({
                    'id': cue.pk, 'track_id': translated_track.pk, 'language': target, 'is_source': False,
                    'start_ms': cue.start_ms, 'end_ms': cue.end_ms, 'text': cue.text,
                })
            timeline['caption_styles']['translated'] = PreviewCompositionService.subtitle_style_payload(job.translated_subtitle_style or job.subtitle_style)
        timeline['caption_styles']['source'] = PreviewCompositionService.subtitle_style_payload(job.subtitle_style)
        timeline['captions'].sort(key=lambda cue: (cue['language'], cue['start_ms'], cue['id']))

    @staticmethod
    def _enqueue_timeline_review_proxy(project_id, revision_id):
        """Compatibility shim for callers deployed before source-only review."""
        return False

    @classmethod
    def _record(cls, session, previous, revision, operation_type, payload, inverse_payload, member):
        TimelineMutation.objects.create(
            project=revision.project, session=session, from_revision=previous, to_revision=revision,
            operation_type=operation_type, payload=payload, inverse_payload=inverse_payload, created_by=member,
        )
        undo = list(session.undo_stack)
        undo.append(previous.pk)
        session.undo_stack = undo[-50:]
        session.redo_stack = []
        session.current_revision = revision
        session.save(update_fields=['undo_stack', 'redo_stack', 'current_revision', 'update_at'])

    @staticmethod
    def _relocate_cues(project, previous_timeline, mapping, *, operation_id=None, aliases=None):
        if not project.render_job_id:
            return []
        captions = []
        descriptors = {item['id']: item for item in previous_timeline.get('captions') or []}
        changed = []
        siblings = []
        next_index = None
        split_indexes = {}
        for cue in SubtitleCue.objects.select_for_update().filter(track__job=project.render_job).select_related('track'):
            descriptor = descriptors.get(cue.pk, {
                'id': cue.pk, 'track_id': cue.track_id, 'language': cue.track.language,
                'cue_index': cue.cue_index,
                'text': cue.text, 'is_source': cue.track.is_source,
                'start_ms': cue.start_ms, 'end_ms': cue.end_ms,
            })
            parts = relocate_item(descriptor, mapping)
            if not parts:
                cue.delete()
                continue
            for index, part in enumerate(parts):
                if index:
                    # Bilingual rendering pairs languages by cue_index. Give
                    # corresponding split pieces the same index in every track.
                    key = (cue.cue_index, index)
                    if key not in split_indexes:
                        if next_index is None:
                            next_index = (SubtitleCue.all_objects.filter(track__job=project.render_job)
                                          .aggregate(value=Max('cue_index'))['value'] or 0) + 1
                        split_indexes[key] = next_index
                        next_index += 1
                    sibling = SubtitleCue(
                        track_id=cue.track_id,
                        cue_index=split_indexes[key],
                        text=cue.text, start_ms=part['start_ms'], end_ms=part['end_ms'],
                    )
                    siblings.append((sibling, part))
                else:
                    part['cue_index'] = cue.cue_index
                    if (cue.start_ms, cue.end_ms) != (part['start_ms'], part['end_ms']):
                        cue.start_ms, cue.end_ms, cue.update_at = part['start_ms'], part['end_ms'], timezone.now()
                        changed.append(cue)
                captions.append(part)
        SubtitleCue.objects.bulk_update(changed, ['start_ms', 'end_ms', 'update_at'])
        if siblings:
            created = SubtitleCue.objects.bulk_create([sibling for sibling, _ in siblings])
            for sibling, (_, part) in zip(created, siblings):
                part.update(id=sibling.pk, cue_index=sibling.cue_index)
                if operation_id:
                    alias = f'relocated-{operation_id}-track-{sibling.track_id}-{sibling.start_ms}-{sibling.end_ms}'
                    aliases[alias] = sibling.pk
        return captions

    @staticmethod
    def _restore_manual_cut_captions(project, revision, timeline, cut):
        def cut_enabled(snapshot):
            return any(
                item.get('id') == cut['id'] and item.get('enabled', True)
                for item in snapshot.edit_decision_set.get('operations', [])
            )

        before_cut = revision.parent
        while before_cut and cut_enabled(before_cut):
            revision, before_cut = before_cut, before_cut.parent
        if not before_cut:
            return

        # Map only the source range reintroduced by this edit. Later cuts and
        # moves are reflected in the newly composed clips.
        restored_clips = []
        for clip in timeline.get('clips', []):
            start = max(clip['master_in_ms'], cut['source_in_ms'])
            end = min(clip['master_out_ms'], cut['source_out_ms'])
            if end > start:
                restored_clips.append({
                    **clip, 'master_in_ms': start, 'master_out_ms': end,
                    'timeline_in_ms': clip['timeline_in_ms'] + start - clip['master_in_ms'],
                })
        mapping = timeline_mapping(before_cut.timeline.get('clips', []), restored_clips)
        if not mapping:
            return
        captions = timeline['captions']
        active = {item['id']: item for item in captions}
        survived_cut = {item['id'] for item in revision.timeline.get('captions', [])}
        for original in before_cut.timeline.get('captions', []):
            cue_id = original['id']
            existing = active.get(cue_id)
            if existing is None and cue_id in survived_cut:
                continue  # An explicit deletion after the cut takes precedence.
            parts = relocate_item(original, mapping)
            if not parts:
                continue
            cue = SubtitleCue.all_objects.filter(pk=cue_id, track__job=project.render_job).first()
            if not cue:
                continue
            for part in parts:
                if existing:
                    if part['end_ms'] < existing['start_ms'] or part['start_ms'] > existing['end_ms']:
                        continue
                    existing['start_ms'] = min(existing['start_ms'], part['start_ms'])
                    existing['end_ms'] = max(existing['end_ms'], part['end_ms'])
                else:
                    cue.undelete()
                    existing = part
                    captions.append(existing)
                cue.start_ms, cue.end_ms = existing['start_ms'], existing['end_ms']
                cue.save(update_fields=['start_ms', 'end_ms', 'update_at'])
        captions.sort(key=lambda item: (item['start_ms'], item['id']))

    @staticmethod
    def _shift_cues_for_decision(project, decisions, target, enabling):
        """Keep subtitle cues on the same edited clock as a removed take.

        A cut collapses the timeline. Shifting only captions that start after
        the cut left captions that intersected the removed video untouched,
        making them survive over unrelated takes and overlap the next cue.
        Trim the intersecting part instead; a cue contained entirely in the
        deleted take is soft-deleted so revision history can restore it.
        """
        if decisions.get('video_order'):
            # _create maps the retained source ranges through both clip lists;
            # subtraction alone cannot locate a cut after a take was moved.
            return
        duration = max(0, int(target.get('source_out_ms') or 0) - int(target.get('source_in_ms') or 0))
        if not duration or not project.render_job_id:
            return
        other_cuts = sorted([
            item for item in decisions.get('operations', [])
            if item.get('type') == 'remove_segment'
            and item.get('id') != target.get('id')
            and item.get('enabled', True)
        ], key=lambda item: int(item.get('source_in_ms') or 0))
        source_start = int(target.get('source_in_ms') or 0)
        removed_before = sum(
            max(0, min(source_start, int(item.get('source_out_ms') or 0)) - int(item.get('source_in_ms') or 0))
            for item in other_cuts
            if int(item.get('source_in_ms') or 0) < source_start
        )
        timeline_point = max(0, source_start - removed_before)
        if not enabling:
            # Open the gap on the edited clock. For manual cuts, captions
            # spanning the insertion point also regain their original length.
            manual = (target.get('metadata') or {}).get('kind') == 'manual'
            cues = list(SubtitleCue.objects.filter(
                track__job=project.render_job,
                **({'end_ms__gt': timeline_point} if manual else {'start_ms__gte': timeline_point}),
            ))
            for cue in cues:
                if cue.start_ms >= timeline_point:
                    cue.start_ms += duration
                cue.end_ms += duration
            SubtitleCue.objects.bulk_update(cues, ['start_ms', 'end_ms'])
            return

        cut_end = timeline_point + duration
        changed = []
        removed = []
        cues = SubtitleCue.objects.select_for_update().filter(track__job=project.render_job)
        for cue in cues:
            start, end = int(cue.start_ms), int(cue.end_ms)
            if end <= timeline_point:
                continue
            if start >= cut_end:
                cue.start_ms = start - duration
                cue.end_ms = end - duration
            elif start >= timeline_point and end <= cut_end:
                # The entire caption belongs to the video being removed.
                removed.append(cue)
                continue
            elif start < timeline_point and end <= cut_end:
                # Keep only the words shown before the cut.
                cue.end_ms = timeline_point
            elif start >= timeline_point and end > cut_end:
                # Keep only the portion after the cut; it begins where the
                # two remaining video edges meet.
                cue.start_ms = timeline_point
                cue.end_ms = end - duration
            else:
                # The caption spans both sides of the removed segment.
                cue.end_ms = end - duration
            if cue.end_ms - cue.start_ms < MIN_MANUAL_CUT_MS:
                removed.append(cue)
            else:
                changed.append(cue)
        if changed:
            SubtitleCue.objects.bulk_update(changed, ['start_ms', 'end_ms'])
        for cue in removed:
            cue.delete()

    @staticmethod
    def _sync_cues_from_revision(project, revision):
        if not project.render_job_id:
            return
        by_id = {int(item['id']): item for item in revision.timeline.get('captions') or []}
        # Cues are soft-deleted so Delete can be undone/redone just like every
        # other timeline operation.  The revision snapshot is authoritative:
        # an id present there must be restored, and one absent must be hidden.
        cues = list(SubtitleCue.all_objects.filter(track__job=project.render_job))
        for cue in cues:
            item = by_id.get(cue.pk)
            if item is None:
                if cue.deleted is None:
                    cue.delete()
                continue
            if cue.deleted is not None:
                cue.undelete()
            cue.start_ms = int(item['start_ms'])
            cue.end_ms = int(item['end_ms'])
            cue.text = item['text']
        active = [cue for cue in cues if cue.pk in by_id]
        SubtitleCue.objects.bulk_update(active, ['start_ms', 'end_ms', 'text'])
