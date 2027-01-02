import hashlib
import hmac as _hmac
import mimetypes
import json
import logging
import math
import re
import uuid
import wave
from copy import deepcopy
from functools import partial
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

from PIL import Image, UnidentifiedImageError
from asgiref.sync import sync_to_async
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.contrib import messages
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.db.models import Case, Exists, F, IntegerField, Max, OuterRef, Prefetch, Q, Sum, Value, When, prefetch_related_objects
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.datastructures import MultiValueDict
from django.utils.http import content_disposition_header
from django.views import View
from safedelete.models import HARD_DELETE

from ..external_media.caption_design import CAPTION_GLOW_DEFAULTS, SUBTITLE_FONT_CHOICES
from ..external_media.editor_duplicate import duplicate_revision, referenced_project_files
from ..external_media.project_versions import lock_version, versions_for
from ..external_media.format_adaptation import FORMATS, FRAMING_CHOICES, adapt_snapshot, adapted_preset, parse_format
from ..external_media.s3_upload import SESSION_SECONDS, S3DirectUpload, UploadError
from ..external_media.tasks import (
    analyze_video_mastering,
    create_project_broll_preview,
    create_project_preview,
    enqueue_source_analysis,
    export_premiere_project,
    master_video,
    prepare_external_media,
    render_external_media,
    render_external_media_project,
    run_external_media_project,
)
from ..forms.external_media import (
    ExternalMediaJobForm,
    ExternalMediaProjectEditForm,
    ExternalMediaProjectForm,
    ExternalMediaProjectSettingsForm,
    GlossaryTermForm,
    ProjectBlockMediaForm,
    ProjectBrollAssetForm,
    ProjectCustomBlockForm,
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    VideoMasteringProfileForm,
    VideoMasteringUploadForm,
)
from ..models.member import Member
from ..models.external_media import (
    BackgroundMusicTrack,
    ExternalMediaJob,
    ExternalMediaProject,
    ExternalMediaProjectExport,
    GlossaryTerm,
    MediaAsset,
    MediaTemplateBlock,
    MediaTemplateVersion,
    ProjectPipelineStep,
    ProjectBlockMedia,
    ProjectBrollAsset,
    ProjectCustomBlock,
    ProjectSourceProxy,
    ProjectOverlay,
    OverlayPreset,
    SubtitleCue,
    SubtitleStyle,
    ProjectNarration,
    SubtitleReviewSession,
    SubtitleSuggestion,
    SubtitleTrack,
    TimelineMutation,
    VideoMasteringJob,
    external_media_broll_asset_path,
    external_media_project_upload_path,
    get_external_media_storage,
)
from ..external_media.services import ExternalMediaProjectPipeline, MusicService, ProjectService
from tempfile import TemporaryDirectory

from ..external_media.editor_persistence import PreviewMutationMixin
from ..external_media import audio_effects
from ..external_media.audio_noise import AudioCleanupService, NoiseReductionDecision, ReductionMode
from ..external_media.audio_mixing import ducking_options, resolved_ducking_config
from ..external_media.preview import (
    PreviewCompositionService, ProjectProxyService, REVIEW_MASTER_PROXY_ID, TimelineRevisionService,
)
from ..external_media.overlays import OverlayAssetRenderer, OverlayTimelineService
from ..external_media.broll import (
    BrollTimelineService, copy_template_brolls, import_missing_template_brolls,
)
from ..external_media.render_workflow import (
    RenderWorkflowError, enqueue_project as enqueue_render_project, enqueue_video_work, reconcile_project_render,
    reconcile_project_run, refresh_queued_project_run,
)
from ..external_media.services import StorageService
from ..external_media.subtitle_reviews import SubtitleReviewService
from .mixins import ExternalMediaRequiredMixin

logger = logging.getLogger(__name__)


_RANGE_RE = re.compile(r'bytes=(\d*)-(\d*)')


def project_processing_estimate(project):
    """Returns a conservative ETA based on this project's completed renders."""
    start = project.stage_started_at or project.started_at
    if not start or project.status in {
        ExternalMediaProject.Status.FINISHED,
        ExternalMediaProject.Status.ERROR,
        ExternalMediaProject.Status.CANCELLED,
        ExternalMediaProject.Status.DRAFT,
    }:
        return None, None, None
    elapsed_seconds = max(0, int((timezone.now() - start).total_seconds()))
    completed = list(
        project.processing_history.filter(
            status=ExternalMediaJob.Status.FINISHED,
            started_at__isnull=False,
            finished_at__isnull=False,
        ).exclude(pk=project.render_job_id).order_by('-finished_at')[:5]
    )
    durations = [max(1, int((job.finished_at - job.started_at).total_seconds())) for job in completed]
    historical_total = sorted(durations)[len(durations) // 2] if durations else None
    pace_total = None
    if project.progress >= 12 and elapsed_seconds >= 20:
        pace_total = round(elapsed_seconds * 100 / max(1, project.progress))
    if historical_total and pace_total:
        estimated_total, source = round(historical_total * 0.8 + pace_total * 0.2), 'histórico e andamento atual'
    elif historical_total:
        estimated_total, source = historical_total, 'histórico deste projeto'
    elif pace_total:
        estimated_total, source = pace_total, 'andamento atual'
    else:
        return elapsed_seconds, None, None
    return elapsed_seconds, max(0, estimated_total - elapsed_seconds), source


def _file_chunks(file_handle, start, length, block_size=8192):
    file_handle.seek(start)
    remaining = length
    while remaining > 0:
        chunk = file_handle.read(min(block_size, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        yield chunk


def _asgi_stream_response(request, response):
    """Keep synchronous file reads bounded when Django serves an ASGI request."""
    if not isinstance(request, ASGIRequest) or not response.streaming:
        return response
    iterator = iter(response.streaming_content)
    sentinel = object()

    async def chunks():
        while True:
            chunk = await sync_to_async(next, thread_sensitive=True)(iterator, sentinel)
            if chunk is sentinel:
                break
            yield chunk

    response.streaming_content = chunks()
    return response


def protected_file_response(request, field_file, force_stream=False):
    """Serve locally (with HTTP Range for video seek) or redirect to a signed S3 URL."""
    # Web Audio fetches must stay on the authenticated app origin. A signed
    # storage redirect may play in <audio> while fetch/decode fails on CORS.
    force_stream = force_stream or request.GET.get('waveform') == '1'
    filename = Path(field_file.name).name
    preview = request.GET.get('preview') == '1'
    content_type = mimetypes.guess_type(field_file.name)[0] or 'application/octet-stream'
    if settings.USE_S3 and not force_stream:
        disposition = 'inline' if preview else 'attachment'
        try:
            url = field_file.storage.url(
                field_file.name,
                parameters={'ResponseContentDisposition': f'{disposition}; filename="{filename}"'},
            )
        except TypeError:
            url = field_file.url
        return redirect(url)
    if settings.USE_S3 and force_stream:
        from ..external_media.streaming import s3_stream_response
        return _asgi_stream_response(request, s3_stream_response(request, field_file, content_type, preview=preview))
    try:
        file_handle = field_file.open('rb')
    except FileNotFoundError as exc:
        raise Http404('Arquivo não encontrado.') from exc

    # FileResponse in Django 4.2 does not honor Range requests. HTML5 <video> seeking
    # requires Accept-Ranges + 206 Partial Content, otherwise the scrubber stays stuck.
    try:
        file_size = int(getattr(field_file, 'size', None) or 0)
    except (TypeError, ValueError, OSError):
        file_size = 0
    if not file_size and hasattr(file_handle, 'seek') and hasattr(file_handle, 'tell'):
        current = file_handle.tell()
        file_handle.seek(0, 2)
        file_size = file_handle.tell()
        file_handle.seek(current)

    disposition = content_disposition_header(not preview, filename)
    range_header = (request.META.get('HTTP_RANGE') or '').strip()
    if range_header and file_size > 0:
        match = _RANGE_RE.fullmatch(range_header)
        if not match or (not match.group(1) and not match.group(2)):
            file_handle.close()
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{file_size}'})
        start_raw, end_raw = match.groups()
        if start_raw == '':
            # bytes=-N → last N bytes
            length = min(int(end_raw), file_size)
            start = file_size - length
            end = file_size - 1
        else:
            start = int(start_raw)
            end = int(end_raw) if end_raw else file_size - 1
            end = min(end, file_size - 1)
        if start < 0 or start > end or start >= file_size:
            file_handle.close()
            return HttpResponse(status=416, headers={'Content-Range': f'bytes */{file_size}'})
        length = end - start + 1
        response = StreamingHttpResponse(
            _file_chunks(file_handle, start, length),
            status=206,
            content_type=content_type,
        )
        response['Content-Length'] = str(length)
        response['Content-Range'] = f'bytes {start}-{end}/{file_size}'
        response['Accept-Ranges'] = 'bytes'
        if disposition:
            response['Content-Disposition'] = disposition
        response._resource_closers.append(file_handle.close)
        return _asgi_stream_response(request, response)

    response = FileResponse(
        file_handle,
        content_type=content_type,
        as_attachment=not preview,
        filename=filename,
    )
    response['Accept-Ranges'] = 'bytes'
    return _asgi_stream_response(request, response)


def cached_preview_response(request, project, kind, field, *, version='', options=None):
    from ..external_media.preview_artifacts import PreviewArtifactService
    artifact = PreviewArtifactService.request(project, kind, field, version=version, options=options)
    if artifact.status != 'READY' or not artifact.file:
        if request.GET.get('cache_status') == '1':
            try:
                from website.processing_costs.artifact_recovery import recover_artifact
                if recover_artifact(artifact):
                    artifact.refresh_from_db()
            except Exception:
                logger.warning('artifact_receipt_recovery_unavailable', exc_info=False)
        if artifact.status == 'READY' and artifact.file:
            return JsonResponse({'status': 'READY', 'key': artifact.key}, headers={'Cache-Control': 'no-store'})
        if request.GET.get('cache_status') == '1' and artifact.status in {'PENDING', 'PROCESSING'}:
            try:
                from website.processing_costs.on_demand import recover_media_status
                recover_media_status(project_id=project.pk, operation='preview-artifact', primary_id=artifact.pk)
            except Exception:
                logger.warning('artifact_recovery_unavailable', exc_info=False)
        return PreviewArtifactService.pending_response(artifact)
    if request.GET.get('cache_status') == '1':
        return JsonResponse({'status': 'READY', 'key': artifact.key}, headers={'Cache-Control': 'no-store'})
    request.GET = request.GET.copy()
    request.GET['preview'] = '1'
    response = protected_file_response(request, artifact.file)
    # This URL can outlive a replaced source or changed noise settings. The
    # underlying cached file is immutable, but revalidate the logical URL.
    response['Cache-Control'] = 'private, no-cache'
    return response


class ExternalMediaContextMixin:
    def media_context(self, **kwargs):
        from website.models.ministry_membership import MinistryMembership
        is_media_leader = MinistryMembership.objects.filter(
            member=self.member,
            ministry__code='midia_externa',
            ministry__is_active=True,
            is_active=True,
            role='leader',
        ).exists()
        return {
            'member': self.member,
            'is_external_media_member': True,
            'is_media_leader': is_media_leader,
            'is_media_member': is_media_leader,
            'can_consolidate': self.member.is_available_to_consolidate,
            'is_ministration_member': False,
            'external_media_max_upload_display': (
                f'{settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB // 1024} GB'
                if settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB % 1024 == 0
                else f'{settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB} MB'
            ),
            **kwargs,
        }


class ExternalMediaDashboardView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request):
        query = request.GET.get('q', '').strip()
        status = request.GET.get('status', 'all')

        projects = ExternalMediaProject.objects.select_related(
            'created_by', 'template_version__template', 'render_job',
        ).prefetch_related(
            Prefetch(
                'render_job__assets',
                queryset=MediaAsset.objects.filter(kind=MediaAsset.Kind.THUMBNAIL),
                to_attr='dashboard_thumbnails',
            ),
            Prefetch(
                'block_media',
                queryset=ProjectBlockMedia.objects.exclude(thumbnail='').order_by('block__order', 'position', 'pk'),
                to_attr='dashboard_media',
            ),
        ).filter(version_root__isnull=True).annotate(
            has_versions=Exists(ExternalMediaProject.objects.filter(version_root_id=OuterRef('pk'))),
            has_unfinished_versions=Exists(
                ExternalMediaProject.objects.filter(version_root_id=OuterRef('pk')).exclude(
                    status=ExternalMediaProject.Status.FINISHED,
                )
            ),
        ).order_by(
            Case(
                When(status=ExternalMediaProject.Status.FINISHED, then=Value(2)),
                When(status__in=[ExternalMediaProject.Status.ERROR, ExternalMediaProject.Status.CANCELLED], then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            ),
            '-created_at', '-pk',
        )

        if query:
            projects = projects.filter(
                Q(name__icontains=query) | Q(template_version__template__name__icontains=query),
            )

        if status == 'preparation':
            projects = projects.filter(status=ExternalMediaProject.Status.DRAFT)
        elif status == 'review':
            projects = projects.filter(status=ExternalMediaProject.Status.AWAITING_REVIEW)
        elif status == 'processing':
            projects = projects.exclude(status__in=[
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.ERROR,
                ExternalMediaProject.Status.CANCELLED,
            ])
        elif status == 'finished':
            projects = projects.filter(status=ExternalMediaProject.Status.FINISHED)
        elif status == 'error':
            projects = projects.filter(status=ExternalMediaProject.Status.ERROR)

        all_projects = ExternalMediaProject.objects.filter(version_root__isnull=True)
        summary = ExternalMediaJob.objects.filter(processing_project__isnull=False).aggregate(
            total=Sum('assets__download_count'),
        )

        return render(request, 'member/external_media/dashboard.html', self.media_context(
            create_form=self.create_form if hasattr(self, 'create_form') else ExternalMediaProjectForm(),
            create_mode=getattr(self, 'create_mode', request.GET.get('create', '')),
            query=query,
            status=status,
            total=projects.count(),
            projects=projects[:50],
            total_all=all_projects.count(),
            processing_count=all_projects.exclude(status__in=[
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.ERROR,
                ExternalMediaProject.Status.CANCELLED,
            ]).count(),
            finished_count=all_projects.filter(status=ExternalMediaProject.Status.FINISHED).count(),
            total_downloads=summary['total'] or 0,
        ))


class VideoMasteringCreateView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request):
        return render(request, 'member/external_media/mastering_create.html', self.media_context(
            form=VideoMasteringUploadForm(),
        ))

    def post(self, request):
        form = VideoMasteringUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(request, 'member/external_media/mastering_create.html', self.media_context(form=form))
        job = form.save(commit=False)
        job.created_by = self.member
        job.status = VideoMasteringJob.Status.ANALYZING
        job.progress = 5
        job.current_step = 'Análise adicionada à fila'
        job.save()
        try:
            if settings.RENDER_WORKFLOW_ENABLED:
                task_id = enqueue_video_work('mastering-analyze', job.pk)
            else:
                task_id = enqueue_video_work('mastering-analyze', job.pk)
            job.celery_task_id = task_id or ''
            job.save(update_fields=['celery_task_id', 'update_at'])
        except Exception:
            job.status = VideoMasteringJob.Status.ERROR
            job.error_message = 'Não foi possível iniciar o processamento no Render Workflows.'
            job.save(update_fields=['status', 'error_message', 'update_at'])
        return redirect('external_media_mastering_detail', public_id=job.public_id)


class VideoMasteringDetailView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(
            VideoMasteringJob.objects.select_related('created_by', 'mastering_profile'),
            public_id=public_id,
        )
        initial = {'mastering_profile': job.mastering_profile_id} if job.mastering_profile_id else None
        return render(request, 'member/external_media/mastering_detail.html', self.media_context(
            job=job,
            profile_form=VideoMasteringProfileForm(initial=initial),
        ))


class VideoMasteringRunView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        form = VideoMasteringProfileForm(request.POST)
        if not form.is_valid():
            messages.error(request, 'Selecione um perfil de masterização válido.')
            return redirect('external_media_mastering_detail', public_id=public_id)
        with transaction.atomic():
            job = get_object_or_404(
                VideoMasteringJob.objects.select_for_update(), public_id=public_id,
            )
            if job.status not in {
                VideoMasteringJob.Status.READY,
                VideoMasteringJob.Status.FINISHED,
                VideoMasteringJob.Status.ERROR,
            }:
                messages.warning(request, 'Aguarde a etapa atual terminar.')
                return redirect('external_media_mastering_detail', public_id=public_id)
            job.mastering_profile = form.cleaned_data['mastering_profile']
            job.status = VideoMasteringJob.Status.MASTERING
            job.progress = 30
            job.current_step = 'Masterização adicionada à fila'
            job.error_message = ''
            job.finished_at = None
            job.save(update_fields=[
                'mastering_profile', 'status', 'progress', 'current_step', 'error_message',
                'finished_at', 'update_at',
            ])
            if settings.RENDER_WORKFLOW_ENABLED:
                self._enqueue(job.pk)
            else:
                transaction.on_commit(lambda: self._enqueue(job.pk))
        return redirect('external_media_mastering_detail', public_id=public_id)

    @staticmethod
    def _enqueue(job_id):
        try:
            task_id = (
                enqueue_video_work('mastering-render', job_id)
                if settings.RENDER_WORKFLOW_ENABLED else enqueue_video_work('mastering-render', job_id)
            )
            VideoMasteringJob.objects.filter(pk=job_id).update(celery_task_id=task_id or '')
        except Exception:
            VideoMasteringJob.objects.filter(pk=job_id).update(
                status=VideoMasteringJob.Status.ERROR,
                error_message='Não foi possível iniciar o processamento no Render Workflows.',
            )


class VideoMasteringStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(VideoMasteringJob, public_id=public_id)
        return JsonResponse({
            'status': job.status,
            'status_label': job.get_status_display(),
            'progress': job.progress,
            'current_step': job.current_step,
            'duration_label': job.duration_label,
            'error': job.error_message,
            'is_terminal': job.status in {
                VideoMasteringJob.Status.READY,
                VideoMasteringJob.Status.FINISHED,
                VideoMasteringJob.Status.ERROR,
            },
            'detail_url': reverse('external_media_mastering_detail', kwargs={'public_id': public_id}),
        })


class VideoMasteringOriginalView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(VideoMasteringJob, public_id=public_id)
        return protected_file_response(request, job.original_video)


class VideoMasteringOutputView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(VideoMasteringJob, public_id=public_id)
        if not job.output_video:
            raise Http404('O vídeo masterizado ainda não está disponível.')
        if request.GET.get('preview') != '1':
            VideoMasteringJob.objects.filter(pk=job.pk).update(download_count=F('download_count') + 1)
        return protected_file_response(request, job.output_video)


class ExternalMediaCreateView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request):
        mode = request.GET.get('mode', '')
        url = reverse('external_media_dashboard')
        return redirect(f'{url}?create={mode}' if mode in {'template', 'free'} else url)

    @transaction.atomic
    def post(self, request):
        form = ExternalMediaProjectForm(request.POST)
        mode = 'free' if request.POST.get('mode') == 'free' else 'template'
        if not form.is_valid():
            dashboard = ExternalMediaDashboardView()
            dashboard.setup(request)
            dashboard.member = self.member
            dashboard.create_form = form
            dashboard.create_mode = mode
            return dashboard.get(request)
        project = form.save(commit=False)
        project.created_by = self.member
        if project.is_free:
            project.free_preset = form.cleaned_data['free_preset']
            project.configuration = {
                'automatic_captions': form.cleaned_data['automatic_captions'],
                'source_language': form.cleaned_data['source_language'] or 'pt',
                'caption_language': form.cleaned_data['caption_language'] or form.cleaned_data['source_language'] or 'pt',
                'bilingual_captions': form.cleaned_data['bilingual_captions'],
                'proxy_pipeline': True,
            }
            project.status = ExternalMediaProject.Status.AWAITING_REVIEW
            project.current_step = 'Em edição'
        else:
            project.configuration = dict(project.template_version.default_settings)
        project.save()
        if not project.is_free:
            for block in project.template_version.blocks.prefetch_related('default_brolls'):
                for asset in copy_template_brolls(project, block):
                    if settings.RENDER_WORKFLOW_ENABLED:
                        ExternalMediaProjectBrollUploadView._enqueue_preview(asset)
                    else:
                        transaction.on_commit(lambda asset=asset: ExternalMediaProjectBrollUploadView._enqueue_preview(asset))
        if project.is_free:
            TimelineRevisionService.ensure_initial(project, self.member)
            return redirect('external_media_project_preview', public_id=project.public_id)
        messages.success(request, 'Projeto criado com sucesso.')
        return redirect('external_media_project_detail', public_id=project.public_id)


class ExternalMediaProjectDetailView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    @staticmethod
    def _can_retry_project_render(project):
        job = project.render_job
        if not job:
            return False
        if project.is_free:
            return bool(project.approved_timeline_revision_id)
        available_languages = set(job.subtitle_tracks.values_list('language', flat=True))
        return set(job.output_languages).issubset(available_languages)

    def get_project(self, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_related(
                'created_by', 'template_version__template', 'template_version__preset',
                'template_version__subtitle_style', 'free_preset', 'render_job',
                'current_timeline_revision',
            ),
            public_id=public_id,
        )
        if project.status != project.Status.FINISHED:
            prefetch_related_objects(
                [project],
                'template_version__blocks', 'template_version__plugins',
                'block_media', 'custom_blocks', 'pipeline_steps', 'render_job__assets',
                'processing_history__assets', 'subtitle_review_sessions',
            )
        return project

    def get(self, request, public_id):
        project = self.get_project(public_id)
        if project.status == project.Status.FINISHED:
            assets = list(project.render_job.assets.all()) if project.render_job_id else []
            editions = list(versions_for(project))
            rendered_versions = []
            if len(editions) > 1:
                jobs = ExternalMediaJob.objects.filter(
                    Q(processing_project_id__in=[edition.pk for edition in editions])
                    | Q(pk__in=[edition.render_job_id for edition in editions if edition.render_job_id]),
                    status=ExternalMediaJob.Status.FINISHED,
                ).select_related('preset').prefetch_related(Prefetch(
                    'assets', queryset=MediaAsset.objects.filter(kind=MediaAsset.Kind.VIDEO).exclude(file=''),
                    to_attr='rendered_videos',
                )).order_by('-created_at')
                by_id = {edition.pk: edition for edition in editions}
                current_jobs = {edition.render_job_id: edition.pk for edition in editions if edition.render_job_id}
                for job in jobs:
                    edition = by_id.get(job.processing_project_id or current_jobs.get(job.pk))
                    if edition and job.rendered_videos:
                        rendered_versions.append((edition, job))
            return render(request, 'member/external_media/project_detail.html', self.media_context(
                project=project,
                assets=assets,
                rendered_versions=rendered_versions,
                version_formats=FORMATS, version_framing_choices=FRAMING_CHOICES,
                project_header_thumbnail=next((asset for asset in assets if asset.kind == MediaAsset.Kind.THUMBNAIL), None),
                project_exports=project.exports.order_by('-created_at')[:1],
            ))
        if project.is_free and project.status == project.Status.AWAITING_REVIEW:
            return redirect('external_media_project_preview', public_id=public_id)
        if project.template_version_id and project.status == project.Status.DRAFT:
            try:
                import_missing_template_brolls(project, draft_only=True)
            except (OSError, BotoCoreError, ClientError):
                logger.warning('template_broll_sync_failed project=%s', project.public_id, exc_info=True)
                messages.warning(request, 'Alguns B-rolls do modelo não puderam ser carregados. Atualize a página para tentar novamente.')
        # Storage checks can require network requests; reuse their result only
        # within this page load, including upload validation below.
        file_existence = {}

        def file_exists(field_file):
            if not field_file or not getattr(field_file, 'name', ''):
                return False
            key = (id(field_file.storage), field_file.name)
            if key not in file_existence:
                file_existence[key] = ProjectService.file_exists(field_file)
            return file_existence[key]

        project_overlays = OverlayTimelineService.ensure_project_overlays(project)
        overlays_by_block = {}
        for overlay in project_overlays:
            overlay.form_fields = [
                {
                    'key': key,
                    'label': options.get('label') or key.replace('_', ' ').title(),
                    'required': bool(options.get('required')),
                    'placeholder': options.get('placeholder', ''),
                    'max_length': int(options.get('max_length') or 2048),
                    'value': (overlay.content or {}).get(
                        key, options.get('default', options.get('default_value', '')),
                    ),
                }
                for key, options in (overlay.content_schema or {}).items()
                if isinstance(options, dict)
            ]
            overlays_by_block.setdefault(overlay.block_id, []).append(overlay)
        restore_job = None
        restore_job_id = (project.configuration or {}).get('_editable_previous_render_job_id')
        if project.status == ExternalMediaProject.Status.DRAFT and restore_job_id:
            restore_job = next(
                (job for job in project.processing_history.all()
                 if job.pk == restore_job_id and job.status == ExternalMediaJob.Status.FINISHED),
                None,
            )
        media_by_block = {}
        broll_by_block = {}
        missing_media_by_block = {}
        direct_media = []
        direct_brolls = []
        for item in project.block_media.all():
            if item.editor_only:
                continue
            if file_exists(item.file):
                if not item.block_id and not item.custom_block_id:
                    direct_media.append(item)
                    continue
                media_by_block.setdefault(('custom', item.custom_block_id) if item.custom_block_id else ('template', item.block_id), []).append(item)
            else:
                if not item.block_id and not item.custom_block_id:
                    continue
                missing_media_by_block.setdefault(('custom', item.custom_block_id) if item.custom_block_id else ('template', item.block_id), []).append(item)
        for asset in project.broll_assets.all():
            if not asset.is_enabled:
                continue
            if not asset.block_id and not asset.custom_block_id:
                direct_brolls.append(asset)
                continue
            key = ('custom', asset.custom_block_id) if asset.custom_block_id else ('template', asset.block_id)
            broll_by_block.setdefault(key, []).append(asset)
        blocks = [
            {
                'definition': block,
                'media': media_by_block.get(('template', block.pk), []),
                'missing_media': missing_media_by_block.get(('template', block.pk), []),
                'has_default_video': file_exists(block.default_video),
                'has_missing_default_video': bool(block.default_video and block.default_video.name),
                'is_custom': False,
                'overlays': overlays_by_block.get(block.pk, []),
                'brolls': broll_by_block.get(('template', block.pk), []),
            }
            for block in project.editor_settings.blocks.all()
        ]
        blocks.extend({
            'definition': block,
            'media': media_by_block.get(('custom', block.pk), []),
            'missing_media': missing_media_by_block.get(('custom', block.pk), []),
            'has_default_video': False,
            'has_missing_default_video': False,
            'is_custom': True,
            'overlays': [],
            'brolls': broll_by_block.get(('custom', block.pk), []),
        } for block in project.custom_blocks.all())
        for block_data in blocks:
            block_data['primary_media'] = [
                media for media in block_data['media']
                if media.camera_role == ProjectBlockMedia.CameraRole.PRIMARY
            ]
            block_data['extra_media'] = [
                media for media in block_data['media']
                if media.camera_role == ProjectBlockMedia.CameraRole.SECONDARY
            ]
        # Blocos com vídeo padrão já fazem parte da edição automaticamente. Eles
        # não exigem nenhuma ação de quem está criando o projeto e, portanto,
        # não devem competir visualmente com os campos de upload.
        blocks = [block for block in blocks if not block['has_default_video']]
        block_by_key = {
            f"{'c' if item['is_custom'] else 't'}-{item['definition'].pk}": item
            for item in blocks
        }
        ordered_blocks = []
        for key in (project.configuration or {}).get('block_order', []):
            item = block_by_key.pop(key, None)
            if item:
                ordered_blocks.append(item)
        blocks = ordered_blocks + list(block_by_key.values())
        return render(request, 'member/external_media/project_detail.html', self.media_context(
            project=project,
            blocks=blocks,
            version_formats=FORMATS, version_framing_choices=FRAMING_CHOICES,
            has_template_scenes=project.editor_settings.blocks.exists(),
            direct_media=direct_media,
            direct_primary_media=[m for m in direct_media if m.camera_role == ProjectBlockMedia.CameraRole.PRIMARY],
            direct_brolls=direct_brolls,
            plugins=project.editor_settings.plugins.all(),
            steps=project.pipeline_steps.order_by('order', 'pk'),
            upload_form=ProjectBlockMediaForm(),
            custom_block_form=ProjectCustomBlockForm(),
            settings_form=ExternalMediaProjectSettingsForm(project=project),
            assets=project.render_job.assets.all() if project.render_job_id else [],
            project_header_thumbnail=(
                project.render_job.assets.filter(kind=MediaAsset.Kind.THUMBNAIL).first()
                if project.render_job_id else None
            ),
            validation_errors=ProjectService.validate_uploads(project, file_exists=file_exists, overlays=project_overlays),
            can_retry_render=self._can_retry_project_render(project),
            restore_processed_result=restore_job,
            use_s3=settings.USE_S3,
            broll_config=BrollTimelineService.configuration(project),
            project_exports=project.exports.order_by('-created_at')[:1],
            processing_history=project.processing_history.select_related('preset').prefetch_related('assets'),
        ))


class ExternalMediaProjectEditView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get_project(self, public_id):
        return get_object_or_404(
            ExternalMediaProject.objects.select_related('template_version__template'),
            public_id=public_id,
        )

    def get(self, request, public_id):
        project = self.get_project(public_id)
        return render(request, 'member/external_media/project_edit.html', self.media_context(
            project=project,
            form=ExternalMediaProjectEditForm(instance=project),
        ))

    def post(self, request, public_id):
        project = self.get_project(public_id)
        form = ExternalMediaProjectEditForm(request.POST, instance=project)
        if form.is_valid():
            form.save()
            messages.success(request, 'Nome do projeto atualizado.')
            return redirect('external_media_project_detail', public_id=project.public_id)
        return render(request, 'member/external_media/project_edit.html', self.media_context(
            project=project, form=form,
        ))


class ExternalMediaProjectResumeEditingView(ExternalMediaRequiredMixin, View):
    """Returns a terminal project to the upload screen without losing its media/history."""

    editable_statuses = {
        ExternalMediaProject.Status.FINISHED,
        ExternalMediaProject.Status.AWAITING_REVIEW,
        ExternalMediaProject.Status.ERROR,
        ExternalMediaProject.Status.CANCELLED,
    }

    def post(self, request, public_id):
        with transaction.atomic():
            project = get_object_or_404(
                ExternalMediaProject.objects.select_for_update().prefetch_related('template_version__plugins'),
                public_id=public_id,
            )
            if project.status not in self.editable_statuses:
                messages.warning(request, 'Aguarde o processamento terminar antes de editar os vídeos.')
                return redirect('external_media_project_detail', public_id=project.public_id)

            if project.is_free:
                project.status = project.Status.AWAITING_REVIEW
                project.save(update_fields=['status', 'update_at'])
                return redirect('external_media_project_preview', public_id=project.public_id)

            # The current job stays in processing_history, including generated files,
            # while the project itself becomes editable and its next run gets a new job.
            configuration = dict(project.configuration or {})
            configuration['_editable_previous_render_job_id'] = project.render_job_id
            configuration['_editable_previous_steps'] = list(project.pipeline_steps.values(
                'code', 'status', 'progress', 'message',
            ))
            project.status = ExternalMediaProject.Status.DRAFT
            project.progress = 0
            project.current_step = ''
            project.error_message = ''
            project.started_at = None
            project.finished_at = None
            project.celery_task_id = ''
            project.render_job = None
            project.configuration = configuration
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'started_at',
                'finished_at', 'celery_task_id', 'render_job', 'configuration', 'update_at',
            ])
            ProjectService().initialize_steps(project, project.editor_settings.plugins.all())
        messages.success(request, 'Projeto aberto para edição. Seus vídeos e cortes foram preservados.')
        return redirect('external_media_project_detail', public_id=project.public_id)


class ExternalMediaProjectReopenReviewView(ExternalMediaRequiredMixin, View):
    """Reopens the interactive editor without discarding the processed media."""

    def post(self, request, public_id):
        with transaction.atomic():
            project = get_object_or_404(
                ExternalMediaProject.objects.select_for_update(),
                public_id=public_id,
            )
            if not project.editor_settings.interactive_preview_enabled:
                messages.warning(request, 'A etapa de edição não está habilitada neste template.')
                return redirect('external_media_project_detail', public_id=project.public_id)
            revision = (
                project.current_timeline_revision if project.is_free
                else project.approved_timeline_revision or project.current_timeline_revision
            )
            if project.status not in {
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.ERROR,
                ExternalMediaProject.Status.CANCELLED,
            } or not revision:
                messages.warning(request, 'A edição ficará disponível quando houver uma versão preparada para revisão.')
                return redirect('external_media_project_detail', public_id=project.public_id)

            # A terminal project can have a current revision that drifted through
            # session history. Reopen the immutable snapshot actually approved
            # for the final render, so B-rolls, cuts and duration match it.
            configuration = dict(project.configuration or {})
            configuration['_reopened_for_review'] = True
            project.status = ExternalMediaProject.Status.AWAITING_REVIEW
            project.progress = 66
            project.current_step = 'Revise e aprove a edição antes de finalizar'
            project.error_message = ''
            project.finished_at = None
            project.current_timeline_revision = revision
            project.editorial_version = F('editorial_version') + 1
            project.configuration = configuration
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'finished_at',
                'current_timeline_revision', 'editorial_version', 'configuration', 'update_at',
            ])
            project.preview_sessions.update(current_revision=revision, undo_stack=[], redo_stack=[])
        messages.success(request, 'Edição reaberta. O resultado anterior continua preservado até uma nova aprovação.')
        return redirect('external_media_project_preview', public_id=project.public_id)


class ExternalMediaProjectRestoreProcessedResultView(ExternalMediaRequiredMixin, View):
    """Reattaches the latest finished result when the user leaves edit mode."""

    def post(self, request, public_id):
        with transaction.atomic():
            project = get_object_or_404(
                ExternalMediaProject.objects.select_for_update().prefetch_related('pipeline_steps'),
                public_id=public_id, status=ExternalMediaProject.Status.DRAFT,
            )
            configuration = dict(project.configuration or {})
            job_id = configuration.get('_editable_previous_render_job_id')
            job = get_object_or_404(
                ExternalMediaJob, pk=job_id, processing_project=project,
                status=ExternalMediaJob.Status.FINISHED,
            )
            previous_steps = configuration.pop('_editable_previous_steps', [])
            configuration.pop('_editable_previous_render_job_id', None)
            project.status = ExternalMediaProject.Status.FINISHED
            project.progress = 100
            project.current_step = 'Processamento finalizado'
            project.error_message = ''
            project.started_at = job.started_at
            project.finished_at = job.finished_at
            project.stage_started_at = job.started_at
            project.render_job = job
            project.configuration = configuration
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'started_at',
                'finished_at', 'stage_started_at', 'render_job', 'configuration', 'update_at',
            ])
            for step in previous_steps:
                ProjectPipelineStep.objects.filter(project=project, code=step['code']).update(
                    status=step['status'], progress=step['progress'], message=step['message'],
                )
        messages.success(request, 'Resultado processado restaurado. Nenhuma nova renderização foi iniciada.')
        return redirect('external_media_project_detail', public_id=project.public_id)


class ExternalMediaProjectDeleteView(ExternalMediaRequiredMixin, View):
    @transaction.atomic
    def post(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_related('render_job').prefetch_related(
                'block_media', 'exports', 'render_job__assets', 'processing_history__assets',
            ),
            public_id=public_id,
        )

        try:
            locked = lock_version(project)
        except ExternalMediaProject.DoesNotExist as exc:
            raise Http404 from exc
        project.refresh_from_db()
        if locked.version_root_id and locked.status in ACTIVE_VERSION_STATUSES:
            messages.error(request, 'Aguarde o processamento desta versão antes de excluí-la.')
            return redirect('external_media_project_versions', public_id=project.public_id)
        if not locked.version_root_id and locked.editor_versions.exists():
            messages.error(request, 'Exclua as versões derivadas antes de excluir o original.')
            return redirect('external_media_project_versions', public_id=project.public_id)

        files = []
        storages = {}

        def remember(field_file):
            # Shared derivatives have an independent lifetime and may be
            # referenced by another project; never delete them here.
            if field_file and field_file.name and field_file.name.startswith(('external_media/shared-proxies/', 'external_media/shared-stock/')):
                return
            if field_file and field_file.name:
                files.append((field_file.storage, field_file.name))
                storages[id(field_file.storage)] = field_file.storage

        for item in project.block_media.all():
            remember(item.file)
            remember(item.thumbnail)
            remember(item.preview_file)
        for asset in project.broll_assets.all():
            remember(asset.file)
            remember(asset.preview_file)
        for overlay in project.overlays.all():
            remember(overlay.image_file)
        for narration in project.narrations.all():
            remember(narration.audio_file)
        for proxy in project.source_proxies.all():
            remember(proxy.proxy_file)
            thumbnail = (proxy.metadata or {}).get('timeline_thumbnail') or {}
            if thumbnail.get('name'):
                from ..external_media.media_input import StoredMediaFile
                remember(StoredMediaFile(proxy.proxy_file.storage, thumbnail['name']))
        for artifact in project.preview_artifacts.all():
            remember(artifact.file)
        for session in project.subtitle_review_sessions.all():
            remember(session.preview_file)
        for version in project.subtitle_video_versions.all():
            for asset in version.assets.all():
                remember(asset.file)
        for export in project.exports.all():
            remember(export.archive)
            remember(export.timeline_json)
        processing_jobs = list(project.processing_history.all())
        if project.render_job_id and all(job.pk != project.render_job_id for job in processing_jobs):
            # Compatibilidade para execuções feitas antes do histórico de projeto.
            processing_jobs.append(project.render_job)
        for job in processing_jobs:
            remember(job.original_video)
            for asset in job.assets.all():
                remember(asset.file)

        project_name = project.name
        with transaction.atomic():
            # Suggestions deliberately protect their cue.  Delete them before
            # deleting jobs/tracks so the database collector cannot be blocked
            # by a review suggestion that belongs to this same project.
            for suggestion in SubtitleSuggestion.objects.filter(session__project=project):
                suggestion.delete(force_policy=HARD_DELETE)
            # Timeline mutations protect their source/target revisions.  They
            # are project-scoped audit records and must go before the project's
            # revisions are collected for hard deletion.
            for mutation in TimelineMutation.objects.filter(project=project):
                mutation.delete(force_policy=HARD_DELETE)
            # A remoção é feita antes do projeto porque o job atual é referenciado por
            # `render_job`; o banco então limpa esse ponteiro sem deixar histórico órfão.
            for job in processing_jobs:
                job.delete(force_policy=HARD_DELETE)
            project.delete(force_policy=HARD_DELETE)

            def remove_files():
                prefix = f'external_media/projects/{project.public_id}'
                retained = referenced_project_files({name for _, name in files}, prefix)
                for storage, name in set((id(storage), name) for storage, name in files):
                    if name in retained:
                        continue
                    storage = storages[storage]
                    try:
                        storage.delete(name)
                    except Exception:
                        # A exclusão do registro já foi concluída; uma mídia ausente
                        # não deve impedir a limpeza do projeto.
                        continue

                # Direct browser uploads can leave an object in S3 before a
                # database row is created.  Every project-owned object lives
                # under this isolated prefix, so remove it as a final sweep.
                for storage in list(storages.values()) or [get_external_media_storage()]:
                    self._delete_storage_prefix(storage, prefix, retained)

            transaction.on_commit(remove_files)
        if project.version_root_id:
            messages.success(request, 'Versão excluída.')
            return redirect('external_media_project_versions', public_id=locked.version_root.public_id)
        messages.success(request, f'Projeto “{project_name}” excluído.')
        return redirect('external_media_dashboard')

    @classmethod
    def _delete_storage_prefix(cls, storage, prefix, retained=()):
        """Best-effort recursive cleanup for all project-owned storage objects."""
        try:
            directories, filenames = storage.listdir(prefix)
        except Exception:
            return
        for filename in filenames:
            name = f'{prefix}/{filename}'
            if name in retained:
                continue
            try:
                storage.delete(name)
            except Exception:
                continue
        for directory in directories:
            cls._delete_storage_prefix(storage, f'{prefix}/{directory}', retained)


def _camera_primary_id(media, raw_position):
    if str(raw_position) == '0':
        # Position zero is reserved for angles waiting for a primary take.
        return None
    try:
        position = int(raw_position)
    except (TypeError, ValueError):
        position = None
    primary_id = media.filter(
        position=position, camera_role=ProjectBlockMedia.CameraRole.PRIMARY,
    ).values_list('pk', flat=True).first()
    if primary_id is None:
        raise ValueError('Escolha o vídeo principal ao qual esta câmera pertence.')
    return primary_id


def _save_project_camera(item, *, primary_id=None):
    """Save under the project lock and attach any angles waiting for a take."""
    if (
        not item.editor_only and not item.project.is_free
        and item.project.template_version.upload_processing == MediaTemplateVersion.UploadProcessing.ON_GENERATE
    ):
        item.preview_status = ProjectBlockMedia.PreviewStatus.DEFERRED
        item.take_analysis_status = 'unavailable'
    scope = dict(project=item.project, block=item.block, custom_block=item.custom_block)
    all_media = ProjectBlockMedia.all_objects.filter(**scope)
    active = ProjectBlockMedia.objects.filter(**scope, editor_only=item.editor_only)
    primaries = active.filter(camera_role=ProjectBlockMedia.CameraRole.PRIMARY)
    if item.camera_role == ProjectBlockMedia.CameraRole.PRIMARY:
        if all_media.filter(position=item.position).exists():
            item.position = (all_media.aggregate(value=Max('position'))['value'] or 0) + 1
        item.save()
        if not item.editor_only:
            active.filter(position=0, camera_role=ProjectBlockMedia.CameraRole.SECONDARY).update(position=item.position)
        return

    if primary_id is not None:
        primary = primaries.filter(pk=primary_id).first()
        if primary is None:
            raise ValueError('O vídeo principal foi removido. Escolha outro vídeo para esta câmera.')
        item.position = primary.position
    elif item.position == 0:
        item.position = primaries.order_by('position', 'pk').values_list('position', flat=True).first() or 0
    slot = all_media.filter(position=item.position)
    if item.camera_order != 1 or item.position == 0 or primary_id is not None or slot.exists():
        order = slot.aggregate(value=Max('camera_order'))['value']
        item.camera_order = max(1, order or 0) + 1
    item.save()


class ExternalMediaProjectUploadView(ExternalMediaRequiredMixin, View):
    @staticmethod
    def _enqueue_preview(item):
        if item.preview_status == ProjectBlockMedia.PreviewStatus.DEFERRED:
            return None
        try:
            if settings.RENDER_WORKFLOW_ENABLED:
                task_id = enqueue_video_work('project-preview', item.pk)
                ProjectBlockMedia.objects.filter(pk=item.pk).update(preview_error='')
                return task_id
            return enqueue_video_work('project-preview', item.pk)
        except Exception:
            ProjectBlockMedia.objects.filter(pk=item.pk).update(
                preview_status=ProjectBlockMedia.PreviewStatus.ERROR,
                preview_error=(
                    'Não foi possível iniciar a prévia no worker de vídeo do Render.'
                    if settings.RENDER_WORKFLOW_ENABLED else
                    'O Render Workflows não está habilitado.'
                ),
            )
            return None
        finally:
            if settings.RENDER_WORKFLOW_ENABLED:
                enqueue_source_analysis(item.pk)
            else:
                transaction.on_commit(lambda: enqueue_source_analysis(item.pk))

    @classmethod
    def _enqueue_editor_upload(cls, item):
        # Storage and editor transactions finish before publishing to a remote worker.
        def enqueue():
            close_old_connections()
            try:
                cls._enqueue_preview(item)
            finally:
                connections.close_all()

        if settings.RENDER_WORKFLOW_ENABLED:
            cls._enqueue_preview(item)
        else:
            transaction.on_commit(lambda: Thread(target=enqueue, daemon=True).start())

    @staticmethod
    def _error_response(request, public_id, detail):
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'detail': detail}, status=400)
        messages.error(request, detail)
        return redirect('external_media_project_detail', public_id=public_id)

    custom = False

    def post(self, request, public_id, block_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            return self._error_response(request, public_id, 'Os uploads ficam bloqueados após iniciar o pipeline.')
        block = (get_object_or_404(ProjectCustomBlock, pk=block_id, project=project) if self.custom
                 else get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version))
        owner = {'custom_block': block} if self.custom else {'block': block}
        media = project.block_media.filter(**owner)
        all_media = ProjectBlockMedia.all_objects.filter(project=project, **owner)
        form = ProjectBlockMediaForm(request.POST, request.FILES)
        if not form.is_valid():
            return self._error_response(request, public_id, 'Não foi possível enviar o vídeo: ' + ' '.join(
                error for errors in form.errors.values() for error in errors
            ))
        existing_camera_key = (form.cleaned_data.get('camera_key') or '').strip()
        existing_camera = media.filter(camera_key=existing_camera_key).order_by('camera_order', 'pk').first() if existing_camera_key else None
        requested_camera_role = (
            existing_camera.camera_role if existing_camera
            else form.cleaned_data.get('camera_role') or ProjectBlockMedia.CameraRole.PRIMARY
        )
        is_extra_camera = requested_camera_role == ProjectBlockMedia.CameraRole.SECONDARY
        count = sum(
            1 for existing in media.filter(camera_role=ProjectBlockMedia.CameraRole.PRIMARY) if ProjectService.file_exists(existing.file)
        )
        if not existing_camera and not is_extra_camera and block.max_occurrences > 0 and count >= block.max_occurrences:
            return self._error_response(request, public_id, f'O bloco {block.name} aceita no máximo {block.max_occurrences} vídeo(s).')
        item = form.save(commit=False)
        item.project = project
        if self.custom:
            item.custom_block = block
        else:
            item.block = block
        primary_id = None
        item.camera_role = requested_camera_role
        item.camera_hint = form.cleaned_data.get('camera_hint') or ProjectBlockMedia.CameraHint.AUTO
        if existing_camera:
            item.position = (
                all_media
                .aggregate(value=Max('position'))['value'] or 0
            ) + 1
            item.camera_order = 1
            item.camera_key = existing_camera.camera_key
            item.camera_label = existing_camera.camera_label
            item.camera_hint = existing_camera.camera_hint
        elif is_extra_camera:
            try:
                primary_id = _camera_primary_id(media, request.POST.get('camera_position'))
            except ValueError as error:
                return self._error_response(request, public_id, str(error))
            item.position = 0
            item.camera_order = 2
            item.camera_key = f'camera-{get_random_string(12).lower()}'
        else:
            item.position = (
                all_media
                .aggregate(value=Max('position'))['value'] or 0
            ) + 1
            item.camera_order = 1
            item.camera_role = ProjectBlockMedia.CameraRole.PRIMARY
            item.camera_key = 'primary'
        item.camera_label = item.camera_label.strip() or (
            'Câmera extra' if is_extra_camera else 'Câmera principal'
        )
        item.original_filename = item.file.name
        item.file_size = item.file.size
        item.trim_start_ms = ProjectBlockMediaForm.seconds_to_ms(form.cleaned_data.get('trim_start_seconds')) or 0
        item.trim_end_ms = ProjectBlockMediaForm.seconds_to_ms(form.cleaned_data.get('trim_end_seconds'))
        item.preview_status = ProjectBlockMedia.PreviewStatus.PENDING
        try:
            with transaction.atomic():
                locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
                if locked.status != ExternalMediaProject.Status.DRAFT:
                    return self._error_response(request, public_id, 'Os uploads ficam bloqueados após iniciar o pipeline.')
                _save_project_camera(item, primary_id=primary_id)
        except ValueError as error:
            return self._error_response(request, public_id, str(error))
        self._enqueue_preview(item)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({
                'id': item.pk,
                'name': item.original_filename,
                'size': item.file_size,
                'preview_status': item.preview_status,
                'status_url': reverse('external_media_project_media_status', args=[project.public_id, item.pk]),
                'delete_url': reverse('external_media_project_media_delete', args=[project.public_id, item.pk]),
            })
        messages.success(request, f'Vídeo adicionado ao bloco {block.name}.')
        return redirect('external_media_project_detail', public_id=public_id)


EDITOR_UPLOAD_STATUSES = {
    ExternalMediaProject.Status.AWAITING_REVIEW, ExternalMediaProject.Status.FINISHED,
}


def accepts_project_upload(project, *, editor_only=False):
    return project.status in EDITOR_UPLOAD_STATUSES if editor_only else (
        not project.is_free and project.status == project.Status.DRAFT
    )


class ExternalMediaProjectDirectUploadView(ExternalMediaProjectUploadView):
    """Upload for templates intentionally created without project scenes."""

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        editor_only = request.GET.get('editor') == '1'
        if not accepts_project_upload(project, editor_only=editor_only):
            return self._error_response(request, public_id, 'Os uploads estão indisponíveis neste estado do projeto.')
        if not editor_only and project.editor_settings.blocks.exists():
            return self._error_response(request, public_id, 'Este template organiza os vídeos por cenas.')
        uploads = request.FILES.getlist('file')
        if not uploads:
            return self._error_response(request, public_id, 'Escolha pelo menos um vídeo para enviar.')
        forms = []
        for upload in uploads:
            form = ProjectBlockMediaForm(request.POST, MultiValueDict({'file': [upload]}))
            if not form.is_valid():
                return self._error_response(request, public_id, 'Não foi possível enviar o vídeo: ' + ' '.join(
                    error for errors in form.errors.values() for error in errors
                ))
            forms.append(form)
        requested_camera_role = forms[0].cleaned_data.get('camera_role') or ProjectBlockMedia.CameraRole.PRIMARY
        is_extra_camera = requested_camera_role == ProjectBlockMedia.CameraRole.SECONDARY
        if editor_only and is_extra_camera:
            return self._error_response(request, public_id, 'Envie um vídeo principal para a biblioteca.')
        if is_extra_camera and len(forms) > 1:
            return self._error_response(request, public_id, 'Envie uma câmera extra por vez para vinculá-la ao vídeo principal correto.')
        direct_media = project.block_media.filter(editor_only=editor_only, block__isnull=True, custom_block__isnull=True)
        primary_id = None
        if is_extra_camera:
            try:
                primary_id = _camera_primary_id(direct_media, request.POST.get('camera_position'))
            except ValueError as error:
                return self._error_response(request, public_id, str(error))
        created = []
        with transaction.atomic():
            locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
            if not accepts_project_upload(locked, editor_only=editor_only):
                return self._error_response(request, public_id, 'Os uploads estão indisponíveis neste estado do projeto.')
            for form in forms:
                item = form.save(commit=False)
                item.project = locked
                item.editor_only = editor_only
                if is_extra_camera:
                    item.position = 0
                    item.camera_role = ProjectBlockMedia.CameraRole.SECONDARY
                    item.camera_key = f'camera-{get_random_string(12).lower()}'
                    item.camera_order = 2
                    item.camera_label = (form.cleaned_data.get('camera_label') or '').strip() or 'Câmera extra'
                else:
                    item.position = (direct_media.aggregate(value=Max('position'))['value'] or 0) + 1
                    item.camera_role = ProjectBlockMedia.CameraRole.PRIMARY
                    item.camera_key = 'primary'
                    item.camera_order = 1
                    item.camera_label = 'Vídeo principal'
                item.camera_hint = form.cleaned_data.get('camera_hint') or ProjectBlockMedia.CameraHint.AUTO
                item.original_filename = item.file.name
                item.file_size = item.file.size
                item.trim_start_ms = ProjectBlockMediaForm.seconds_to_ms(form.cleaned_data.get('trim_start_seconds')) or 0
                item.trim_end_ms = ProjectBlockMediaForm.seconds_to_ms(form.cleaned_data.get('trim_end_seconds'))
                item.preview_status = ProjectBlockMedia.PreviewStatus.PENDING
                try:
                    _save_project_camera(item, primary_id=primary_id)
                except ValueError as error:
                    return self._error_response(request, public_id, str(error))
                created.append(item)
        for item in created:
            if editor_only:
                self._enqueue_editor_upload(item)
            else:
                self._enqueue_preview(item)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            payload = [{
                'id': item.pk, 'name': item.original_filename, 'size': item.file_size,
                'preview_status': item.preview_status,
                'status_url': reverse('external_media_project_media_status', args=[project.public_id, item.pk]),
                'delete_url': reverse('external_media_project_media_delete', args=[project.public_id, item.pk]),
            } for item in created]
            return JsonResponse({'items': payload, **(payload[0] if len(payload) == 1 else {})})
        messages.success(request, f'{len(created)} vídeo(s) adicionado(s) ao projeto.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectSettingsView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.prefetch_related('template_version__plugins'),
            public_id=public_id,
            status=ExternalMediaProject.Status.DRAFT,
        )
        form = ExternalMediaProjectSettingsForm(request.POST, project=project)
        if form.is_valid():
            form.save()
            messages.success(request, 'Configurações do projeto atualizadas.')
        else:
            messages.error(request, 'Não foi possível atualizar as configurações.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectCustomBlockView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, block_id=None):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id, status=ExternalMediaProject.Status.DRAFT)
        instance = get_object_or_404(ProjectCustomBlock, pk=block_id, project=project) if block_id else None
        form = ProjectCustomBlockForm(request.POST, instance=instance)
        if form.is_valid():
            custom_block = form.save(commit=False)
            custom_block.project = project
            if not custom_block.pk:
                custom_block.position = (project.custom_blocks.aggregate(value=Max('position'))['value'] or 0) + 1
            custom_block.save()
            messages.success(request, 'Cena personalizada salva.')
        else:
            messages.error(request, 'Informe um nome para a cena personalizada.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectCustomBlockDeleteView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, block_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id, status=ExternalMediaProject.Status.DRAFT)
        get_object_or_404(ProjectCustomBlock, pk=block_id, project=project).delete()
        messages.success(request, 'Cena personalizada removida.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectCustomBlockReorderView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id, status=ExternalMediaProject.Status.DRAFT)
        item_ids = request.POST.getlist('item_ids[]')
        template_blocks = list(project.editor_settings.blocks.all().order_by('order', 'pk'))
        all_ids = [f't-{block.pk}' for block in template_blocks]
        all_ids.extend(f'c-{pk}' for pk in project.custom_blocks.values_list('pk', flat=True))
        expected = set(all_ids)
        # Match the detail page: scenes with an available default video are hidden.
        hidden_ids = {
            f't-{block.pk}' for block in template_blocks
            if ProjectService.file_exists(block.default_video)
        }
        submitted = set(item_ids)
        if len(item_ids) != len(submitted) or submitted not in (expected, expected - hidden_ids):
            return JsonResponse({'detail': 'Ordem de blocos inválida.'}, status=400)
        configuration = dict(project.configuration or {})
        if submitted != expected:
            # Reorder visible scenes in their existing slots, keeping automatic
            # scenes in place in the full sequence consumed by the renderer.
            current_order = dict.fromkeys(
                key for key in configuration.get('block_order', []) if key in expected
            )
            current_order.update(dict.fromkeys(all_ids))
            visible_order = iter(item_ids)
            item_ids = [key if key in hidden_ids else next(visible_order) for key in current_order]
        configuration['block_order'] = item_ids
        project.configuration = configuration
        project.save(update_fields=['configuration', 'update_at'])
        return JsonResponse({'ok': True})


class ExternalMediaProjectCustomBlockUploadView(ExternalMediaProjectUploadView):
    custom = True


# ── S3 direct-upload helpers ──────────────────────────────────────────────────

def _sign_upload_allocation(allocation: dict) -> str:
    """HMAC-SHA256 over the sorted JSON allocation so the client cannot tamper."""
    message = json.dumps(allocation, sort_keys=True, ensure_ascii=True).encode()
    return _hmac.new(settings.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()


def _verify_upload_allocation(allocation: dict, signature: str) -> bool:
    return (isinstance(allocation, dict) and isinstance(signature, str)
            and re.fullmatch(r'[0-9a-f]{64}', signature) is not None
            and _hmac.compare_digest(_sign_upload_allocation(allocation), signature))


def _prepare_s3_upload(storage_key, size, content_type):
    return S3DirectUpload(get_external_media_storage()).begin(storage_key, size, content_type)


def _s3_upload_response(project, allocation, upload, content_type, *, broll=False):
    if allocation.get('camera_role') == ProjectBlockMedia.CameraRole.SECONDARY:
        logger.info('camera_upload_prepared project=%s size=%s multipart=%s',
                    project.public_id, allocation['size'], bool(upload.get('multipart')))
    allocation['storage_key'] = upload['storage_key']
    if upload.get('multipart'):
        allocation['multipart'] = upload['multipart']
    return JsonResponse({
        'upload_mode': 'multipart' if upload.get('multipart') else 'single',
        'upload_url': upload.get('upload_url'),
        'part_size': upload.get('multipart', {}).get('part_size'),
        'expires_at': upload['multipart']['started_at'] + SESSION_SECONDS if upload.get('multipart') else None,
        'multipart_url': reverse('external_media_project_upload_multipart', args=[project.public_id]),
        'content_type': content_type,
        'complete_url': reverse('external_media_project_broll_upload_complete' if broll else 'external_media_project_upload_complete', args=[project.public_id]),
        'allocation': allocation, 'allocation_sig': _sign_upload_allocation(allocation),
    })


def _complete_s3_upload(allocation):
    if not allocation.get('multipart'):
        return None
    try:
        S3DirectUpload(get_external_media_storage()).complete(allocation)
    except UploadError as error:
        return JsonResponse({'detail': str(error)}, status=400)
    except Exception:
        return JsonResponse({'detail': 'Não foi possível concluir o arquivo no S3. Tente novamente.'}, status=502)
    return None


class ExternalMediaProjectUploadMultipartView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        if not settings.USE_S3:
            return JsonResponse({'detail': 'Upload direto ao S3 requer USE_S3=TRUE.'}, status=400)
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            data = json.loads(request.body)
            allocation, signature = data['allocation'], data['allocation_sig']
            if not isinstance(allocation, dict) or not isinstance(signature, str):
                raise ValueError
        except (TypeError, ValueError, KeyError):
            return JsonResponse({'detail': 'Dados de upload inválidos.'}, status=400)
        if not _verify_upload_allocation(allocation, signature) or allocation.get('project_id') != str(project.public_id):
            return JsonResponse({'detail': 'Assinatura de upload inválida.'}, status=400)
        action = data.get('action')
        if action != 'abort' and not accepts_project_upload(project, editor_only=bool(allocation.get('editor_only'))):
            return JsonResponse({'detail': 'Os uploads ficam bloqueados após iniciar o pipeline.'}, status=400)
        service = S3DirectUpload(get_external_media_storage())
        try:
            if action == 'part':
                url = service.part_url(allocation, data.get('part_number'))
                if data.get('part_number') == 1 and allocation.get('camera_role') == ProjectBlockMedia.CameraRole.SECONDARY:
                    logger.info('camera_upload_first_part_signed project=%s size=%s', public_id, allocation['size'])
                return JsonResponse({'upload_url': url})
            if action == 'status':
                return JsonResponse(service.status(allocation))
            if action == 'abort':
                service.abort(allocation)
                return JsonResponse({'aborted': True})
            return JsonResponse({'detail': 'Operação de upload inválida.'}, status=400)
        except UploadError as error:
            return JsonResponse({'detail': str(error)}, status=400)
        except Exception:
            return JsonResponse({'detail': 'Não foi possível preparar o envio desta parte ao S3. Tente novamente.'}, status=502)


def direct_project_upload_path(item, filename):
    # Direct PUT does not use Django storage's collision handling. Always issue
    # a fresh object key, including when a position was reused after deletion.
    path = Path(external_media_project_upload_path(item, filename))
    return str(path.with_name(f'{path.stem}-{uuid.uuid4().hex}{path.suffix}'))


class ExternalMediaProjectUploadPresignView(ExternalMediaRequiredMixin, View):
    """Allocate position/camera and a signed single or multipart S3 upload.

    The browser uploads directly to S3 (no bytes through Django), then POSTs to
    ExternalMediaProjectUploadCompleteView to create the DB record.
    """

    custom = False

    def post(self, request, public_id, block_id):
        if not settings.USE_S3:
            return JsonResponse({'detail': 'Upload direto ao S3 requer USE_S3=TRUE.'}, status=400)

        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            return JsonResponse({'detail': 'Os uploads ficam bloqueados após iniciar o pipeline.'}, status=400)
        block = (get_object_or_404(ProjectCustomBlock, pk=block_id, project=project) if self.custom
                 else get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version))
        owner = {'custom_block': block} if self.custom else {'block': block}
        media = project.block_media.filter(**owner)
        all_media = ProjectBlockMedia.all_objects.filter(project=project, **owner)

        try:
            data = json.loads(request.body)
            file_size = int(data.get('size') or 0)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'detail': 'Corpo da requisição inválido.'}, status=400)

        filename = str(data.get('filename') or '').strip()
        content_type = str(data.get('content_type') or 'video/octet-stream').strip() or 'video/octet-stream'

        if Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
            return JsonResponse({'detail': 'Formato não suportado. Envie MP4, MOV, MKV, WEBM, AVI ou M4V.'}, status=400)
        if file_size <= 0 or file_size > settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB * 1024 * 1024:
            return JsonResponse({'detail': f'O vídeo excede o limite de {settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB} MB.'}, status=400)

        # ── camera/position allocation (mirrors ExternalMediaProjectUploadView) ──
        existing_camera_key = str(data.get('camera_key') or '').strip()
        existing_camera = media.filter(camera_key=existing_camera_key).order_by('camera_order', 'pk').first() if existing_camera_key else None
        camera_role = (
            existing_camera.camera_role if existing_camera
            else str(data.get('camera_role') or ProjectBlockMedia.CameraRole.PRIMARY)
        )
        is_extra = camera_role == ProjectBlockMedia.CameraRole.SECONDARY

        count = sum(
            1 for m in media.filter(camera_role=ProjectBlockMedia.CameraRole.PRIMARY)
            if ProjectService.file_exists(m.file)
        )
        if not existing_camera and not is_extra and block.max_occurrences > 0 and count >= block.max_occurrences:
            return JsonResponse({'detail': f'O bloco {block.name} aceita no máximo {block.max_occurrences} vídeo(s).'}, status=400)

        camera_hint = str(data.get('camera_hint') or ProjectBlockMedia.CameraHint.AUTO)
        camera_label = str(data.get('camera_label') or '').strip()

        primary_id = None
        if existing_camera:
            position = (all_media
                        .aggregate(v=Max('position'))['v'] or 0) + 1
            camera_order = 1
            camera_key = existing_camera.camera_key
            camera_label = existing_camera.camera_label
            camera_hint = existing_camera.camera_hint
        elif is_extra:
            try:
                primary_id = _camera_primary_id(media, data.get('camera_position'))
            except ValueError as error:
                return JsonResponse({'detail': str(error)}, status=400)
            position, camera_order = 0, 2
            camera_key = f'camera-{get_random_string(12).lower()}'
        else:
            position = (all_media
                        .aggregate(v=Max('position'))['v'] or 0) + 1
            camera_order = 1
            camera_key = 'primary'
            camera_role = ProjectBlockMedia.CameraRole.PRIMARY

        camera_label = camera_label or ('Câmera extra' if is_extra else 'Câmera principal')

        # ── compute storage key ──
        storage_key = direct_project_upload_path(
            SimpleNamespace(project=project, block_id=None if self.custom else block.pk, block=None if self.custom else block, position=position),
            filename,
        )

        try:
            upload = _prepare_s3_upload(storage_key, file_size, content_type)
        except Exception:
            return JsonResponse({'detail': 'Não foi possível gerar o acesso de upload ao S3.'}, status=500)

        allocation = {
            'project_id': str(project.public_id),
            'block_id': None if self.custom else block.pk,
            'custom_block_id': block.pk if self.custom else None,
            'camera_primary_id': primary_id,
            'storage_key': storage_key,
            'filename': filename,
            'size': file_size,
            'position': position,
            'camera_key': camera_key,
            'camera_role': camera_role,
            'camera_order': camera_order,
            'camera_label': camera_label,
            'camera_hint': camera_hint,
            'trim_start_ms': ProjectBlockMediaForm.seconds_to_ms(data.get('trim_start_seconds')) or 0,
            'trim_end_ms': ProjectBlockMediaForm.seconds_to_ms(data.get('trim_end_seconds')),
        }
        return _s3_upload_response(project, allocation, upload, content_type)


class ExternalMediaProjectDirectUploadPresignView(ExternalMediaRequiredMixin, View):
    """Allocate an S3 upload for a template without scenes."""

    def post(self, request, public_id):
        if not settings.USE_S3:
            return JsonResponse({'detail': 'Upload direto ao S3 requer USE_S3=TRUE.'}, status=400)
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        editor_only = request.GET.get('editor') == '1'
        if not accepts_project_upload(project, editor_only=editor_only):
            return JsonResponse({'detail': 'Os uploads estão indisponíveis neste estado do projeto.'}, status=409)
        if not editor_only and project.editor_settings.blocks.exists():
            return JsonResponse({'detail': 'Este template organiza os vídeos por cenas.'}, status=400)
        try:
            data = json.loads(request.body)
            filename = str(data.get('filename') or '').strip()
            file_size = int(data.get('size') or 0)
        except (ValueError, TypeError):
            return JsonResponse({'detail': 'Corpo da requisição inválido.'}, status=400)
        if Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
            return JsonResponse({'detail': 'Formato não suportado. Envie MP4, MOV, MKV, WEBM, AVI ou M4V.'}, status=400)
        if file_size <= 0 or file_size > settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB * 1024 * 1024:
            return JsonResponse({'detail': f'O vídeo excede o limite de {settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB} MB.'}, status=400)
        media = ProjectBlockMedia.all_objects.filter(
            project=project, editor_only=editor_only, block__isnull=True, custom_block__isnull=True,
        )
        is_extra = data.get('camera_role') == ProjectBlockMedia.CameraRole.SECONDARY
        primary_id = None
        if is_extra:
            if editor_only:
                return JsonResponse({'detail': 'Envie um vídeo principal para a biblioteca.'}, status=400)
            try:
                active = project.block_media.filter(editor_only=False, block__isnull=True, custom_block__isnull=True)
                primary_id = _camera_primary_id(active, data.get('camera_position'))
            except ValueError as error:
                return JsonResponse({'detail': str(error)}, status=400)
            position, camera_order = 0, 2
            camera_key = f'camera-{get_random_string(12).lower()}'
            camera_label = str(data.get('camera_label') or '').strip()[:80] or 'Câmera extra'
        else:
            position = (media.aggregate(value=Max('position'))['value'] or 0) + 1
            camera_key, camera_order, camera_label = 'primary', 1, 'Vídeo principal'
        storage_key = direct_project_upload_path(
            SimpleNamespace(project=project, block_id=None, block=None, position=position, editor_only=editor_only), filename,
        )
        try:
            upload = _prepare_s3_upload(storage_key, file_size, str(data.get('content_type') or 'video/octet-stream'))
        except Exception:
            return JsonResponse({'detail': 'Não foi possível gerar o acesso de upload ao S3.'}, status=500)
        allocation = {
            'project_id': str(project.public_id), 'block_id': None, 'custom_block_id': None,
            'editor_only': editor_only, 'storage_key': storage_key, 'filename': filename, 'size': file_size, 'position': position,
            'camera_primary_id': primary_id,
            'camera_key': camera_key, 'camera_order': camera_order, 'camera_label': camera_label,
            'camera_role': ProjectBlockMedia.CameraRole.SECONDARY if is_extra else ProjectBlockMedia.CameraRole.PRIMARY,
            'camera_hint': str(data.get('camera_hint') or ProjectBlockMedia.CameraHint.AUTO),
            'trim_start_ms': ProjectBlockMediaForm.seconds_to_ms(data.get('trim_start_seconds')) or 0,
            'trim_end_ms': ProjectBlockMediaForm.seconds_to_ms(data.get('trim_end_seconds')),
        }
        return _s3_upload_response(project, allocation, upload, str(data.get('content_type') or 'video/octet-stream'))


class ExternalMediaProjectCustomBlockUploadPresignView(ExternalMediaProjectUploadPresignView):
    custom = True


class ExternalMediaProjectBrollUploadPresignView(ExternalMediaRequiredMixin, View):
    """Allocate and sign a B-roll upload so the browser sends bytes straight to S3."""

    def post(self, request, public_id, block_id=None, custom=False):
        if not settings.USE_S3:
            return JsonResponse({'detail': 'Upload direto ao S3 requer USE_S3=TRUE.'}, status=400)
        project = get_object_or_404(
            ExternalMediaProject, public_id=public_id, status=ExternalMediaProject.Status.DRAFT,
        )
        direct = block_id is None
        if direct and project.editor_settings.blocks.exists():
            return JsonResponse({'detail': 'Este template organiza os elementos por cenas.'}, status=400)
        block = None if custom or direct else get_object_or_404(
            MediaTemplateBlock, pk=block_id, version=project.template_version,
        )
        custom_block = get_object_or_404(ProjectCustomBlock, pk=block_id, project=project) if custom else None
        try:
            data = json.loads(request.body)
            filename = str(data.get('filename') or '').strip()
            file_size = int(data.get('size') or 0)
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'Dados do arquivo inválidos.'}, status=400)
        suffix = Path(filename).suffix.lower()
        if suffix in VIDEO_EXTENSIONS:
            media_type = ProjectBrollAsset.MediaType.VIDEO
            limit = settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB * 1024 * 1024
        elif suffix in IMAGE_EXTENSIONS:
            media_type = ProjectBrollAsset.MediaType.IMAGE
            limit = 20 * 1024 * 1024
        else:
            return JsonResponse({'detail': 'Envie MP4, MOV, MKV, WEBM, AVI, M4V, PNG, JPG, JPEG, WEBP, GIF ou BMP.'}, status=400)
        if file_size <= 0 or file_size > limit:
            return JsonResponse({'detail': f'O arquivo excede o limite de {limit // (1024 * 1024)} MB.'}, status=400)
        config = BrollTimelineService.configuration(project)
        option = 'allow_video' if media_type == ProjectBrollAsset.MediaType.VIDEO else 'allow_image'
        if not direct and (not config.get('enabled') or not config.get(option, True)):
            return JsonResponse({'detail': 'Este Template não permite este tipo de B-roll.'}, status=400)
        duration_value = data.get('duration_seconds')
        try:
            duration_ms = round(float(duration_value) * 1000) if duration_value not in (None, '') else None
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'A duração sugerida é inválida.'}, status=400)
        if duration_ms is not None and not 100 <= duration_ms <= 3_600_000:
            return JsonResponse({'detail': 'A duração sugerida deve ficar entre 0,1 e 3600 segundos.'}, status=400)
        asset_public_id = uuid.uuid4()
        owner_filter = {'block': block, 'custom_block': custom_block}
        position = (project.broll_assets.filter(**owner_filter).aggregate(value=Max('position'))['value'] or 0) + 1
        storage_key = external_media_broll_asset_path(
            SimpleNamespace(project=project, public_id=asset_public_id), filename,
        )
        try:
            upload = _prepare_s3_upload(storage_key, file_size, str(data.get('content_type') or 'application/octet-stream'))
        except Exception:
            return JsonResponse({'detail': 'Não foi possível gerar o acesso de upload ao S3.'}, status=500)
        allocation = {
            'project_id': str(project.public_id), 'block_id': block.pk if block else None,
            'custom_block_id': custom_block.pk if custom_block else None,
            'public_id': str(asset_public_id), 'storage_key': storage_key,
            'filename': filename, 'size': file_size, 'media_type': media_type,
            'description': str(data.get('description') or '').strip()[:500],
            'duration_ms': duration_ms, 'position': position,
        }
        return _s3_upload_response(project, allocation, upload, str(data.get('content_type') or 'application/octet-stream'), broll=True)


class ExternalMediaProjectBrollUploadCompleteView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject, public_id=public_id, status=ExternalMediaProject.Status.DRAFT,
        )
        try:
            data = json.loads(request.body)
            allocation, signature = data['allocation'], data['allocation_sig']
        except (TypeError, ValueError, KeyError):
            return JsonResponse({'detail': 'Dados de confirmação inválidos.'}, status=400)
        if not _verify_upload_allocation(allocation, signature) or str(allocation.get('project_id')) != str(project.public_id):
            return JsonResponse({'detail': 'Assinatura de upload inválida.'}, status=400)
        block_id, custom_block_id = allocation.get('block_id'), allocation.get('custom_block_id')
        block = get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version) if block_id else None
        custom_block = get_object_or_404(ProjectCustomBlock, pk=custom_block_id, project=project) if custom_block_id else None
        if (block and custom_block) or (not block and not custom_block and project.editor_settings.blocks.exists()):
            return JsonResponse({'detail': 'Bloco de B-roll inválido.'}, status=400)
        if allocation.get('multipart'):
            existing = project.broll_assets.filter(file=allocation['storage_key']).first()
            if existing:
                return JsonResponse({
                    'id': str(existing.public_id), 'name': existing.original_filename,
                    'media_type': existing.media_type, 'description': existing.description,
                    'preview_status': existing.preview_status,
                    'status_url': reverse('external_media_project_broll_status', args=[project.public_id, existing.public_id]),
                })
        error = _complete_s3_upload(allocation)
        if error is not None:
            return error
        try:
            asset = ProjectBrollAsset.objects.create(
                public_id=uuid.UUID(str(allocation['public_id'])), project=project,
                block=block, custom_block=custom_block, file=allocation['storage_key'],
                original_filename=allocation['filename'], file_size=int(allocation['size']),
                media_type=allocation['media_type'], description=allocation.get('description', ''),
                duration_ms=allocation.get('duration_ms'), position=int(allocation['position']),
                preview_status=(ProjectBrollAsset.PreviewStatus.PENDING if allocation['media_type'] == ProjectBrollAsset.MediaType.VIDEO else ProjectBrollAsset.PreviewStatus.READY),
            )
        except (ValueError, IntegrityError):
            return JsonResponse({'detail': 'Não foi possível registrar este B-roll. Tente novamente.'}, status=409)
        ExternalMediaProjectBrollUploadView._enqueue_preview(asset)
        asset.refresh_from_db(fields=['preview_status', 'preview_error'])
        return JsonResponse({
            'id': str(asset.public_id),
            'name': asset.original_filename,
            'media_type': asset.media_type,
            'description': asset.description,
            'preview_status': asset.preview_status,
            'status_url': reverse('external_media_project_broll_status', args=[project.public_id, asset.public_id]),
        })


class ExternalMediaProjectUploadCompleteView(ExternalMediaRequiredMixin, View):
    """Verify and finalize the S3 object before registering ProjectBlockMedia."""

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)

        try:
            data = json.loads(request.body)
            allocation = data['allocation']
            sig = data['allocation_sig']
        except (ValueError, TypeError, KeyError):
            return JsonResponse({'detail': 'Dados de confirmação inválidos.'}, status=400)

        if not _verify_upload_allocation(allocation, sig):
            return JsonResponse({'detail': 'Assinatura de upload inválida.'}, status=400)
        if str(allocation.get('project_id')) != str(project.public_id):
            return JsonResponse({'detail': 'Projeto não corresponde.'}, status=400)

        editor_only = bool(allocation.get('editor_only'))
        if not accepts_project_upload(project, editor_only=editor_only):
            return JsonResponse({'detail': 'Os uploads estão indisponíveis neste estado do projeto.'}, status=409)
        block_id = allocation.get('block_id')
        custom_block_id = allocation.get('custom_block_id')
        block = get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version) if block_id else None
        custom_block = get_object_or_404(ProjectCustomBlock, pk=custom_block_id, project=project) if custom_block_id else None
        if not editor_only and not block and not custom_block and project.editor_settings.blocks.exists():
            return JsonResponse({'detail': 'Este template organiza os vídeos por cenas.'}, status=400)

        if editor_only or allocation.get('multipart'):
            existing = project.block_media.filter(file=allocation['storage_key']).first()
            if existing:
                return self.upload_result(project, existing)
        error = _complete_s3_upload(allocation)
        if error is not None:
            return error
        if editor_only and not allocation.get('multipart'):
            try:
                size = get_external_media_storage().size(allocation['storage_key'])
            except FileNotFoundError:
                return JsonResponse({'detail': 'O upload ainda não está disponível no armazenamento.'}, status=400)
            except Exception:
                return JsonResponse({'detail': 'Não foi possível verificar o upload. Tente novamente.'}, status=502)
            if size != int(allocation['size']):
                return JsonResponse({'detail': 'O tamanho do arquivo enviado não confere.'}, status=400)

        item = ProjectBlockMedia(
            project=project,
            editor_only=editor_only,
            block=block,
            custom_block=custom_block,
            file=allocation['storage_key'],
            original_filename=allocation['filename'],
            file_size=int(allocation.get('size') or 0),
            position=int(allocation['position']),
            camera_key=allocation.get('camera_key', 'primary'),
            camera_role=allocation.get('camera_role', ProjectBlockMedia.CameraRole.PRIMARY),
            camera_order=int(allocation.get('camera_order', 1)),
            camera_label=allocation.get('camera_label', ''),
            camera_hint=allocation.get('camera_hint', ProjectBlockMedia.CameraHint.AUTO),
            trim_start_ms=int(allocation.get('trim_start_ms') or 0),
            trim_end_ms=allocation.get('trim_end_ms'),
            preview_status=ProjectBlockMedia.PreviewStatus.PENDING,
            preview_error='',
        )
        try:
            with transaction.atomic():
                locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
                if editor_only or allocation.get('multipart'):
                    existing = locked.block_media.filter(file=item.file.name).first()
                    if existing:
                        return self.upload_result(project, existing)
                if not accepts_project_upload(locked, editor_only=editor_only):
                    return JsonResponse({'detail': 'Os uploads estão indisponíveis neste estado do projeto.'}, status=409)
                _save_project_camera(item, primary_id=allocation.get('camera_primary_id'))
        except ValueError as error:
            return JsonResponse({'detail': str(error)}, status=400)
        except IntegrityError:
            return JsonResponse({'detail': 'Conflito ao registrar o vídeo. Tente novamente.'}, status=409)

        if editor_only:
            ExternalMediaProjectUploadView._enqueue_editor_upload(item)
        else:
            ExternalMediaProjectUploadView._enqueue_preview(item)
        return self.upload_result(project, item)

    @staticmethod
    def upload_result(project, item):
        return JsonResponse({
            'id': item.pk,
            'name': item.original_filename,
            'size': item.file_size,
            'preview_status': item.preview_status,
            'status_url': reverse('external_media_project_media_status', args=[project.public_id, item.pk]),
            'delete_url': reverse('external_media_project_media_delete', args=[project.public_id, item.pk]),
        })


# ── end S3 direct-upload ──────────────────────────────────────────────────────


class ExternalMediaProjectMediaDeleteView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, media_id):
        item = get_object_or_404(
            ProjectBlockMedia, pk=media_id, project__public_id=public_id,
            project__status=ExternalMediaProject.Status.DRAFT,
        )
        # Keep the storage reference on the deleted row for historical revisions
        # and for derivatives which may be adopting this same object.
        item.delete()
        messages.success(request, 'Vídeo removido do bloco.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectBrollUploadView(ExternalMediaRequiredMixin, View):
    @staticmethod
    def _error_response(request, project, detail, status=400):
        """Keep asynchronous uploads on the page instead of following a redirect."""
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'detail': detail}, status=status)
        messages.error(request, detail)
        return redirect('external_media_project_detail', public_id=project.public_id)

    @staticmethod
    def _enqueue_preview(asset):
        if asset.media_type != ProjectBrollAsset.MediaType.VIDEO:
            return None
        try:
            if settings.RENDER_WORKFLOW_ENABLED:
                task_id = enqueue_video_work('broll-preview', asset.pk)
                ProjectBrollAsset.objects.filter(pk=asset.pk).update(preview_error='')
                return task_id
            return enqueue_video_work('broll-preview', asset.pk)
        except Exception:
            ProjectBrollAsset.objects.filter(pk=asset.pk).update(
                preview_status=ProjectBrollAsset.PreviewStatus.ERROR,
                preview_error=(
                    'Não foi possível iniciar a prévia no worker de vídeo do Render.'
                    if settings.RENDER_WORKFLOW_ENABLED else
                    'O Render Workflows não está habilitado.'
                ),
            )
            return None

    def post(self, request, public_id, block_id=None, custom=False):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            return self._error_response(
                request, project, 'Adicione novos B-rolls processados diretamente no Preview.', status=409,
            )
        block = None
        custom_block = None
        if block_id is None:
            if project.editor_settings.blocks.exists():
                return self._error_response(request, project, 'Este template organiza os elementos por cenas.')
        elif custom:
            custom_block = get_object_or_404(ProjectCustomBlock, pk=block_id, project=project)
        else:
            block = get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version)
        if request.POST.get('import_template_brolls') == '1' and block:
            imported = import_missing_template_brolls(project, block_id=block.pk)
            if imported:
                messages.success(request, 'B-rolls do modelo adicionados ao bloco.')
            else:
                messages.info(request, 'Nenhum novo B-roll do modelo foi adicionado ao bloco.')
            return redirect('external_media_project_detail', public_id=public_id)
        form = ProjectBrollAssetForm(request.POST, request.FILES)
        if not form.is_valid():
            return self._error_response(request, project, 'Não foi possível adicionar o B-roll: ' + ' '.join(
                error for errors in form.errors.values() for error in errors
            ))
        upload = form.cleaned_data['file']
        suffix = Path(upload.name).suffix.lower()
        media_type = (
            ProjectBrollAsset.MediaType.VIDEO if suffix in VIDEO_EXTENSIONS
            else ProjectBrollAsset.MediaType.IMAGE
        )
        item = form.save(commit=False)
        item.project = project
        item.block = block
        item.custom_block = custom_block
        item.description = ''
        item.media_type = media_type
        item.original_filename = upload.name
        item.file_size = upload.size
        duration = form.cleaned_data.get('duration_seconds')
        item.duration_ms = round(float(duration) * 1000) if duration is not None else None
        item.preview_status = (
            ProjectBrollAsset.PreviewStatus.PENDING
            if media_type == ProjectBrollAsset.MediaType.VIDEO
            else ProjectBrollAsset.PreviewStatus.READY
        )
        owner_filter = (
            {'custom_block': custom_block} if custom_block else
            {'block': block} if block else
            {'block__isnull': True, 'custom_block__isnull': True}
        )
        item.position = (project.broll_assets.filter(**owner_filter).aggregate(value=Max('position'))['value'] or 0) + 1
        item.save()
        self._enqueue_preview(item)
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            item.refresh_from_db(fields=['preview_status', 'preview_error'])
            return JsonResponse({
                'id': str(item.public_id),
                'name': item.original_filename,
                'media_type': item.media_type,
                'description': item.description,
                'preview_status': item.preview_status,
                'status_url': reverse('external_media_project_broll_status', args=[project.public_id, item.public_id]),
            })
        messages.success(request, 'B-roll adicionado. A IA escolherá o melhor momento dentro deste bloco.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectBrollDeleteView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, asset_id):
        asset = get_object_or_404(
            ProjectBrollAsset, project__public_id=public_id, public_id=asset_id,
            project__status=ExternalMediaProject.Status.DRAFT,
        )
        project = asset.project
        asset.delete()
        # Defensive: an asset removed here (rather than through the review's
        # own remove-broll action) can leave a stale decision baked into the
        # timeline revision. Purge it so a future render never has to rely on
        # the render-time "skip missing asset" fallback.
        BrollTimelineService.purge_asset_references(project, asset, member=self.member)
        messages.success(request, 'B-roll removido.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectBrollPreviewView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, asset_id):
        asset = get_object_or_404(ProjectBrollAsset, project__public_id=public_id, public_id=asset_id)
        selected = asset.preview_file if asset.preview_status == ProjectBrollAsset.PreviewStatus.READY and asset.preview_file else asset.file
        if not ProjectService.file_exists(selected):
            raise Http404('O preview deste B-roll não está disponível.')
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        return protected_file_response(request, selected)


class ExternalMediaProjectBrollStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, asset_id):
        asset = get_object_or_404(ProjectBrollAsset, project__public_id=public_id, public_id=asset_id)
        if asset.preview_status == ProjectBrollAsset.PreviewStatus.PENDING:
            try:
                from website.processing_costs.on_demand import recover_media_status
                recover_media_status(project_id=asset.project_id, operation='broll-preview', primary_id=asset.pk)
                asset.refresh_from_db()
            except Exception:
                logger.warning('broll_status_recovery_unavailable', exc_info=False)
        return JsonResponse({
            'status': asset.preview_status,
            'error': asset.preview_error,
        })


class ExternalMediaProjectBrollTrimView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, asset_id):
        asset = get_object_or_404(
            ProjectBrollAsset, project__public_id=public_id, public_id=asset_id,
            project__status=ExternalMediaProject.Status.DRAFT,
            media_type=ProjectBrollAsset.MediaType.VIDEO,
        )
        if asset.preview_status != ProjectBrollAsset.PreviewStatus.READY:
            return JsonResponse({'detail': 'Aguarde o preview do B-roll ficar pronto antes de cortar.'}, status=409)
        try:
            start = float(request.POST.get('trim_start_seconds') or 0)
            end_value = request.POST.get('trim_end_seconds')
            end = float(end_value) if end_value else None
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'Informe tempos de corte válidos.'}, status=400)
        raw_ranges = request.POST.get('trim_ranges')
        if raw_ranges:
            try:
                ranges = json.loads(raw_ranges)
            except (TypeError, ValueError, json.JSONDecodeError):
                return JsonResponse({'detail': 'O trecho selecionado não é válido.'}, status=400)
            if not isinstance(ranges, list) or len(ranges) != 1 or not isinstance(ranges[0], dict):
                return JsonResponse({'detail': 'B-roll aceita um único trecho contínuo.'}, status=400)
            start, end = float(ranges[0].get('start_seconds', -1)), float(ranges[0].get('end_seconds', -1))
        if start < 0 or end is not None and end <= start:
            return JsonResponse({'detail': 'O fim do corte precisa ser maior que o início.'}, status=400)
        asset.trim_start_ms = ProjectBlockMediaForm.seconds_to_ms(start) or 0
        asset.trim_end_ms = ProjectBlockMediaForm.seconds_to_ms(end)
        asset.save(update_fields=['trim_start_ms', 'trim_end_ms', 'update_at'])
        return JsonResponse({'ok': True, 'trim_start_ms': asset.trim_start_ms, 'trim_end_ms': asset.trim_end_ms, 'trim_ranges': []})


class ExternalMediaProjectMediaPreviewView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, media_id):
        item = get_object_or_404(ProjectBlockMedia, pk=media_id, project__public_id=public_id)
        if not ProjectService.file_exists(item.file):
            raise Http404('O vídeo não está mais disponível.')
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        preview = item.preview_file if item.preview_status == ProjectBlockMedia.PreviewStatus.READY else item.file
        if request.GET.get('waveform') == '1' and item.preview_status == item.PreviewStatus.READY:
            return cached_preview_response(request, item.project, 'waveform', preview, version=item.update_at.isoformat())
        if request.GET.get('thumbnail') == '1':
            if not item.thumbnail:
                raise Http404('Miniatura indisponível.')
            return protected_file_response(request, item.thumbnail)
        return protected_file_response(request, preview, force_stream=any(request.GET.get(mode) == '1' for mode in ('filmstrip', 'matte', 'audio_graph')))


class ExternalMediaProjectMediaStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, media_id):
        item = get_object_or_404(ProjectBlockMedia, pk=media_id, project__public_id=public_id)
        if item.preview_status == ProjectBlockMedia.PreviewStatus.PENDING:
            try:
                from website.processing_costs.on_demand import recover_media_status
                recover_media_status(project_id=item.project_id, operation='project-preview', primary_id=item.pk)
                item.refresh_from_db()
            except Exception:
                logger.warning('media_status_recovery_unavailable', exc_info=False)
        if item.take_analysis_status in {'pending', 'running'}:
            try:
                from website.processing_costs.on_demand import recover_media_status
                recover_media_status(project_id=item.project_id, operation='take-analysis', primary_id=item.pk)
                item.refresh_from_db()
            except Exception:
                logger.warning('take_analysis_recovery_unavailable', exc_info=False)
        from website.external_media.take_suggestions import analysis_payload
        return JsonResponse({
            'status': item.preview_status,
            'error': item.preview_error,
            'name': item.original_filename,
            'preview_url': reverse('external_media_project_media_preview', args=[public_id, item.pk]),
            'trim_url': reverse('external_media_project_media_trim', args=[public_id, item.pk]),
            'duration_ms': item.duration_ms,
            'trim_start_ms': item.trim_start_ms,
            'trim_end_ms': item.trim_end_ms,
            'trim_ranges': item.trim_ranges or [],
            'take_analysis': analysis_payload(item),
        })


class ExternalMediaProjectMediaTrimView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, media_id):
        item = get_object_or_404(
            ProjectBlockMedia,
            pk=media_id,
            project__public_id=public_id,
            project__status=ExternalMediaProject.Status.DRAFT,
        )
        try:
            start = float(request.POST.get('trim_start_seconds') or 0)
            end_value = request.POST.get('trim_end_seconds')
            end = float(end_value) if end_value else None
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'Informe tempos de corte válidos.'}, status=400)
        raw_ranges = request.POST.get('trim_ranges')
        ranges = []
        if raw_ranges:
            try:
                values = json.loads(raw_ranges)
            except (TypeError, ValueError, json.JSONDecodeError):
                return JsonResponse({'detail': 'Os trechos selecionados não são válidos.'}, status=400)
            if not isinstance(values, list) or len(values) > 20:
                return JsonResponse({'detail': 'Informe entre um e 20 trechos válidos.'}, status=400)
            previous_end = -1
            for value in values:
                if not isinstance(value, dict):
                    return JsonResponse({'detail': 'Os trechos selecionados não são válidos.'}, status=400)
                try:
                    range_start, range_end = float(value.get('start_seconds', -1)), float(value.get('end_seconds', -1))
                except (TypeError, ValueError, OverflowError):
                    return JsonResponse({'detail': 'Os tempos dos trechos não são válidos.'}, status=400)
                if not math.isfinite(range_start) or not math.isfinite(range_end) or (item.duration_ms and ProjectBlockMediaForm.seconds_to_ms(range_end) > item.duration_ms):
                    return JsonResponse({'detail': 'Os tempos precisam respeitar a duração do vídeo.'}, status=400)
                if range_start < 0 or range_end <= range_start or range_start < previous_end:
                    return JsonResponse({'detail': 'Os trechos precisam estar em ordem e não podem se sobrepor.'}, status=400)
                ranges.append({'start_ms': ProjectBlockMediaForm.seconds_to_ms(range_start), 'end_ms': ProjectBlockMediaForm.seconds_to_ms(range_end)})
                previous_end = range_end
        if not math.isfinite(start) or (end is not None and not math.isfinite(end)) or (item.duration_ms and (ProjectBlockMediaForm.seconds_to_ms(start) >= item.duration_ms or end is not None and ProjectBlockMediaForm.seconds_to_ms(end) > item.duration_ms)):
            return JsonResponse({'detail': 'Os tempos precisam respeitar a duração do vídeo.'}, status=400)
        if start < 0 or (end is not None and (end < 0 or end <= start)):
            return JsonResponse({'detail': 'O fim do corte precisa ser maior que o início.'}, status=400)

        item.trim_reviewed = True
        item.trim_ranges = ranges
        item.trim_start_ms = ranges[0]['start_ms'] if ranges else (ProjectBlockMediaForm.seconds_to_ms(start) or 0)
        item.trim_end_ms = ranges[0]['end_ms'] if ranges else ProjectBlockMediaForm.seconds_to_ms(end)
        item.save(update_fields=['trim_start_ms', 'trim_end_ms', 'trim_ranges', 'trim_reviewed', 'update_at'])
        return JsonResponse({'ok': True, 'trim_start_ms': item.trim_start_ms, 'trim_end_ms': item.trim_end_ms, 'trim_ranges': item.trim_ranges})


class ExternalMediaProjectMediaReorderView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, block_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            return JsonResponse({'detail': 'Os vídeos só podem ser ordenados durante a edição.'}, status=409)
        block = get_object_or_404(MediaTemplateBlock, pk=block_id, version=project.template_version)
        raw_ids = request.POST.getlist('media_ids[]') or request.POST.getlist('media_ids')
        try:
            media_ids = [int(value) for value in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'Ordem de vídeos inválida.'}, status=400)
        with transaction.atomic():
            items = list(
                ProjectBlockMedia.objects.select_for_update().filter(
                    project=project, block=block, pk__in=media_ids,
                )
            )
            if len(media_ids) != len(items) or len(set(media_ids)) != len(media_ids):
                return JsonResponse({'detail': 'A ordem precisa conter todos os vídeos do bloco uma única vez.'}, status=400)

            # Ponto de partida seguro: acima de qualquer posição existente no bloco
            # (ativos + soft-deletados), bem dentro do limite SMALLINT (32767).
            max_pos = (
                ProjectBlockMedia.all_objects
                .filter(project=project, block=block)
                .aggregate(m=Max('position'))['m'] or 0
            )

            # Soft-deletados ainda participam da constraint única
            # (project, block, position, camera_order). Movemos para além de
            # max_pos para liberar o espaço de posições antes do update em duas fases.
            deleted_media = ProjectBlockMedia.deleted_objects.deleted_only().filter(
                project=project, block=block, position__lte=len(media_ids),
            )
            deleted_items = list(deleted_media.select_for_update())
            del_count = len(deleted_items)
            if deleted_items:
                for offset, d_item in enumerate(deleted_items, start=1):
                    d_item.position = max_pos + offset
                deleted_media.bulk_update(deleted_items, ['position'])

            # Phase 1: posições temporárias para os itens ativos (acima dos deletados).
            for offset, item in enumerate(items, start=1):
                item.position = max_pos + del_count + offset
            ProjectBlockMedia.objects.bulk_update(items, ['position'])

            # Phase 2: posições finais 1..N.
            by_id = {item.pk: item for item in items}
            for position, media_id in enumerate(media_ids, start=1):
                by_id[media_id].position = position
            ProjectBlockMedia.objects.bulk_update(items, ['position'])
        return JsonResponse({'ok': True})


class ExternalMediaProjectCustomBlockMediaReorderView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, block_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            return JsonResponse({'detail': 'Os vídeos só podem ser ordenados durante a edição.'}, status=409)
        block = get_object_or_404(ProjectCustomBlock, pk=block_id, project=project)
        raw_ids = request.POST.getlist('media_ids[]') or request.POST.getlist('media_ids')
        try:
            media_ids = [int(value) for value in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({'detail': 'Ordem de vídeos inválida.'}, status=400)
        with transaction.atomic():
            # A ordenação padrão usa o relacionamento opcional com o bloco do
            # template, cujo LEFT JOIN não pode ser bloqueado no PostgreSQL.
            items = list(
                ProjectBlockMedia.objects.select_for_update().filter(
                    project=project, custom_block=block, pk__in=media_ids,
                ).order_by('pk')
            )
            if len(media_ids) != len(items) or len(set(media_ids)) != len(media_ids):
                return JsonResponse({'detail': 'A ordem precisa conter todos os vídeos do bloco uma única vez.'}, status=400)

            max_pos = (
                ProjectBlockMedia.all_objects
                .filter(project=project, custom_block=block)
                .aggregate(m=Max('position'))['m'] or 0
            )

            # Para blocos customizados a constraint não aplica (block=NULL),
            # mas movemos soft-deletados para evitar duplicatas na exibição.
            deleted_media = ProjectBlockMedia.deleted_objects.deleted_only().filter(
                project=project, custom_block=block, position__lte=len(media_ids),
            )
            deleted_items = list(deleted_media.select_for_update().order_by('pk'))
            del_count = len(deleted_items)
            if deleted_items:
                for offset, d_item in enumerate(deleted_items, start=1):
                    d_item.position = max_pos + offset
                deleted_media.bulk_update(deleted_items, ['position'])

            for offset, item in enumerate(items, start=1):
                item.position = max_pos + del_count + offset
            ProjectBlockMedia.objects.bulk_update(items, ['position'])

            by_id = {item.pk: item for item in items}
            for position, media_id in enumerate(media_ids, start=1):
                by_id[media_id].position = position
            ProjectBlockMedia.objects.bulk_update(items, ['position'])
        return JsonResponse({'ok': True})


class ExternalMediaProjectRunView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        if settings.RENDER_WORKFLOW_ENABLED:
            project_id = ExternalMediaProject.objects.filter(public_id=public_id).values_list('pk', flat=True).first()
            if project_id is not None:
                reconcile_project_run(project_id)
        try:
            return self._request_run(request, public_id)
        except RenderWorkflowError as exc:
            messages.warning(request, str(exc))
            return redirect('external_media_project_detail', public_id=public_id)

    def _request_run(self, request, public_id):
        with transaction.atomic():
            project = get_object_or_404(
                ExternalMediaProject.objects.select_for_update().prefetch_related(
                    'template_version__blocks', 'block_media',
                ),
                public_id=public_id,
            )
            if project.status not in {
                ExternalMediaProject.Status.DRAFT,
                # The interactive editor is reached after the first assembly.
                # Its “Reprocessar” action intentionally starts a fresh pipeline
                # from the uploaded blocks, so this review state must be allowed
                # here instead of silently treating the project as still running.
                ExternalMediaProject.Status.AWAITING_REVIEW,
                ExternalMediaProject.Status.ERROR,
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.CANCELLED,
            }:
                messages.warning(request, 'Este projeto já foi iniciado.')
                return redirect('external_media_project_detail', public_id=public_id)
            if project.is_free:
                return redirect('external_media_project_preview', public_id=public_id)
            if project.has_manual_sequence and request.POST.get('reset_manual_sequence') != '1':
                messages.warning(request, 'Confirme a substituição da montagem manual antes de reprocessar.')
                return redirect('external_media_project_detail', public_id=public_id)
            errors = ProjectService.validate_uploads(project)
            if errors:
                for error in errors:
                    messages.error(request, error)
                return redirect('external_media_project_detail', public_id=public_id)
            project.status = ExternalMediaProject.Status.PENDING
            project.progress = 2
            project.current_step = 'Projeto adicionado à fila'
            project.error_message = ''
            # A reprocess is a new execution. Keep prior jobs in
            # processing_history, but restart the timer shown for this project.
            project.started_at = None
            project.finished_at = None
            project.stage_started_at = timezone.now()
            project.celery_task_id = ''
            editorial_brolls = BrollTimelineService.editorial_decisions_for_reprocess(project)
            project.current_timeline_revision = None
            project.editorial_version = F('editorial_version') + 1
            project.approved_timeline_revision = None
            project.preview_dirty = False
            project.final_render_outdated = False
            configuration = dict(project.configuration or {})
            configuration.pop('_reopened_for_review', None)
            from website.external_media.video_enhancement import OPTION
            configuration.pop(OPTION, None)
            if editorial_brolls:
                configuration['broll_decisions'] = editorial_brolls
            else:
                configuration.pop('broll_decisions', None)
            project.configuration = configuration
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'started_at', 'finished_at', 'stage_started_at', 'celery_task_id',
                'current_timeline_revision', 'approved_timeline_revision',
                'preview_dirty', 'final_render_outdated', 'configuration', 'editorial_version', 'update_at',
            ])
            project.preview_sessions.update(current_revision=None, undo_stack=[], redo_stack=[])
            if settings.RENDER_WORKFLOW_ENABLED:
                try:
                    task_id = enqueue_render_project(project.pk, 'run', require_new=True)
                    if task_id:
                        project.celery_task_id = task_id
                        project.save(update_fields=['celery_task_id'])
                except RenderWorkflowError:
                    raise
                except Exception:
                    logger.exception('project_run_enqueue_failed project=%s', project.pk)
                    raise RenderWorkflowError('Não foi possível registrar o envio ao Render. Tente novamente.') from None
            else:
                transaction.on_commit(lambda: self._enqueue(project.pk))
        messages.success(request, 'Processamento solicitado.')
        return redirect('external_media_project_detail', public_id=public_id)

    @staticmethod
    def _enqueue(project_id):
        try:
            enqueue_render_project(project_id, 'run')
        except Exception:
            ExternalMediaProject.objects.filter(pk=project_id).update(
                status=ExternalMediaProject.Status.ERROR,
                current_step='Não foi possível acessar a fila de processamento',
                error_message=(
                    'Não foi possível iniciar o worker de vídeo no Render.'
                    if settings.RENDER_WORKFLOW_ENABLED else
                    'Configure o Render Workflows para processar vídeos.'
                ),
            )


class ExternalMediaProjectRenderView(ExternalMediaRequiredMixin, View):
    eligible_statuses = {ExternalMediaProject.Status.ERROR, ExternalMediaProject.Status.AWAITING_REVIEW}

    def post(self, request, public_id):
        self._reconcile_previous(public_id, self.eligible_statuses)
        try:
            return self._request_render(request, public_id)
        except RenderWorkflowError as exc:
            messages.warning(request, str(exc))
            return redirect('external_media_project_detail', public_id=public_id)

    @transaction.atomic
    def _request_render(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_for_update(), public_id=public_id,
        )
        if project.status not in self.eligible_statuses:
            messages.warning(request, 'O projeto ainda não está pronto para renderização.')
            return redirect('external_media_project_detail', public_id=public_id)
        if project.editor_settings.interactive_preview_enabled and not project.approved_timeline_revision_id:
            messages.warning(request, 'Revise e aprove a edição antes de renderizar.')
            return redirect('external_media_project_preview', public_id=public_id)
        if (
            project.editor_settings.interactive_preview_enabled
            and (
                project.preview_dirty
                or project.current_timeline_revision_id != project.approved_timeline_revision_id
            )
        ):
            messages.warning(
                request,
                'A edição exibida mudou após a última aprovação. Aprove esta revisão antes de renderizar.',
            )
            return redirect('external_media_project_preview', public_id=public_id)
        self._queue(project, 84, 'Renderização adicionada à fila')
        return redirect('external_media_project_detail', public_id=public_id)

    @staticmethod
    def _reconcile_previous(public_id, eligible_statuses):
        if settings.RENDER_WORKFLOW_ENABLED:
            project_id = ExternalMediaProject.objects.filter(
                public_id=public_id, status__in=eligible_statuses,
            ).values_list('pk', flat=True).first()
            if project_id is not None:
                reconcile_project_render(project_id)

    @classmethod
    def _queue(cls, project, progress, step, *, intensity=0):
        project.status = ExternalMediaProject.Status.PENDING
        project.progress = progress
        project.current_step = step
        project.error_message = ''
        project.started_at = None
        project.finished_at = None
        project.stage_started_at = timezone.now()
        project.celery_task_id = ''
        from website.external_media.video_enhancement import OPTION

        fields = ['status', 'progress', 'current_step', 'error_message', 'started_at', 'finished_at',
                  'stage_started_at', 'celery_task_id', 'update_at']
        if intensity or OPTION in (project.configuration or {}):
            project.configuration = dict(project.configuration or {})
            if intensity:
                project.configuration[OPTION] = intensity
            else:
                project.configuration.pop(OPTION, None)
            fields.append('configuration')
        project.save(update_fields=fields)
        cls._enqueue(project.pk)

    @staticmethod
    def _enqueue(project_id):
        return enqueue_render_project(project_id, 'render', require_new=True)


class ExternalMediaProjectPreviewView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_related(
                'template_version__template', 'template_version__preset', 'current_timeline_revision',
                'approved_timeline_revision', 'render_job',
            ).prefetch_related('template_version__plugins', 'source_proxies'),
            public_id=public_id,
        )
        if project.status not in {ExternalMediaProject.Status.AWAITING_REVIEW, ExternalMediaProject.Status.FINISHED}:
            messages.warning(request, 'O preview ficará disponível após a análise inicial.')
            return redirect('external_media_project_detail', public_id=public_id)
        revision = TimelineRevisionService.ensure_initial(project, self.member)
        project.refresh_from_db(fields=['editorial_version'])
        # Reopening a finished project keeps its approved revision as the
        # baseline, but any edit creates a child in ``current``. Never reset
        # that pointer on page load: doing so silently discarded saved editor
        # choices such as the music playlist and its timeline positions.
        session = TimelineRevisionService.session(project, self.member, revision)
        # Revisions are immutable snapshots. Older ones were created before the
        # normalized master was exposed to the browser, so enrich only this
        # response rather than rewriting editorial history just to change a URL.
        timeline = deepcopy(revision.timeline)
        PreviewCompositionService.hydrate_legacy_caption_clock(project, timeline)
        # Recover legacy revisions that were saved while a split source had no
        # matching proxy/duration. Keep this revision's element changes, but
        # borrow the video structure from the newest intact revision so a page
        # reload immediately restores its real timeline instead of showing
        # 00:00 until the next edit.
        current_duration = int((timeline.get('sequence') or {}).get('duration_ms') or 0)
        if not project.is_free and current_duration < 1000 and not revision.edit_decision_set.get('video_order'):
            reference_timeline = TimelineRevisionService.source_duration_reference(project, revision.parent)
            if reference_timeline:
                for key in ('sequence', 'assets', 'clips', 'markers', 'video_splits_ms', 'video_tracks'):
                    if key in reference_timeline:
                        timeline[key] = deepcopy(reference_timeline[key])
        hydrate_preview_sources(project, revision, timeline)
        # Keep legacy revisions aligned with the final assembly frame rate.
        # RenderPreset has no fps field.
        timeline.setdefault('sequence', {})['fps'] = 30
        # Caption styling was added after some revision snapshots already existed.
        # Enrich those read-only snapshots with the exact styles frozen on the job.
        if project.render_job_id:
            timeline['caption_styles'] = PreviewCompositionService.caption_styles(project, timeline)
            for cue in timeline.get('captions', []):
                cue['is_source'] = cue.get('language') == timeline['caption_styles']['source_language']
        # Older snapshots and cached continuous proxies must not override the
        # current editable timeline or its individual source proxies.
        timeline['review_master_url'] = None
        timeline['review_master_is_edited'] = False
        timeline['review_rendered_layers'] = []
        timeline['review_proxy_status'] = 'SOURCE'
        timeline = preview_timeline_with_music(project, timeline)
        TimelineRevisionService.hydrate_source_audio(project, revision, timeline)
        hydrate_person_cutouts(project, timeline)
        from ..external_media.stock.providers import configured

        subtitle_styles = list(SubtitleStyle.objects.filter(is_active=True).order_by('name'))
        return render(request, 'member/external_media/preview.html', self.media_context(
            project=project, revision=revision, session=session, timeline=timeline,
            editor_versions=versions_for(project), version_formats=FORMATS, version_framing_choices=FRAMING_CHOICES,
            use_s3=settings.USE_S3, stock_media_enabled=bool(configured()),
            audio_effects_schema=audio_effects.EDITOR_SCHEMA,
            audio_effects_presets=self.member.editor_audio_presets,
            video_enhancement_enabled=settings.EXTERNAL_MEDIA_VIDEO_ENHANCEMENT_ENABLED,
            person_segmentation_enabled=settings.PERSON_SEGMENTATION_ENABLED,
            person_segmentation_max_ms=settings.PERSON_SEGMENTATION_MAX_MS,
            music_tracks=list(BackgroundMusicTrack.objects.exclude(audio_file='').values('id', 'name', 'category', 'tempo')),
            subtitle_styles=subtitle_styles,
            caption_design_presets=[
                {'id': style.pk, 'name': style.name, **PreviewCompositionService.subtitle_style_payload(style)}
                for style in subtitle_styles
            ],
            caption_alignment_choices=SubtitleStyle.Alignment.choices,
            caption_weight_choices=SubtitleStyle.FontWeight.choices,
            caption_font_choices=SUBTITLE_FONT_CHOICES,
            caption_glow_defaults=CAPTION_GLOW_DEFAULTS,
        ))


def preview_source_ids(source_id, source):
    # Inserted clips can share an upload proxy. Older trimmed clips use the base ID.
    return (source_id, source.get('proxy_source_id'), re.sub(r'-trecho-\d+$', '', source_id))


def preview_upload_reference(source):
    if source.get('kind') not in {'upload', 'custom_upload', 'project_upload'}:
        return None
    reference = str(source.get('source_reference') or '')
    if reference.isascii() and reference.isdecimal():
        return int(reference)
    return None


def hydrate_preview_sources(project, revision, timeline):
    """Resolve the same playback URLs on page load and after an edit."""
    sources = {source['id']: source for source in revision.source_manifest.get('sources', [])}
    proxies = {
        proxy.source_id: proxy
        for proxy in project.source_proxies.filter(status=ProjectSourceProxy.Status.READY)
        .exclude(proxy_file='').order_by('-pk')
    }
    uploads = {
        item.pk: item
        for item in project.block_media.filter(
            pk__in={preview_upload_reference(source) for source in sources.values()} - {None},
            preview_status=ProjectBlockMedia.PreviewStatus.READY,
        ).exclude(preview_file='')
    }
    for asset in timeline.get('assets') or []:
        if asset.get('asset_id'):
            continue  # B-roll has its own delivery endpoint.
        source_id = str(asset.get('id') or '')
        source = sources.get(source_id, {})
        proxy = next((proxies[key] for key in preview_source_ids(source_id, source) if key in proxies), None)
        upload = uploads.get(preview_upload_reference(source))
        if proxy:
            route, args = 'external_media_project_preview_source', [project.public_id, proxy.source_id]
            media, thumbnail = proxy, True
        elif upload and upload.file.name == source.get('storage_name'):
            route, args = 'external_media_project_media_preview', [project.public_id, upload.pk]
            media, thumbnail = upload, bool(upload.thumbnail)
        else:
            if project.version_root_id and source.get('storage_name'):
                asset['url'] = reverse('external_media_project_preview_source', args=[project.public_id, source_id])
                asset['status'] = ProjectSourceProxy.Status.READY
                asset['has_preview_thumbnail'] = False
            elif not asset.get('upload_preview'):
                asset['url'] = None
            continue
        asset['url'] = reverse(route, args=args) + f'?v={int(media.update_at.timestamp() * 1000)}'
        asset['status'] = ProjectSourceProxy.Status.READY
        asset['has_preview_thumbnail'] = thumbnail


class ExternalMediaProjectPreviewSourceView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, source_id):
        proxies = ProjectSourceProxy.objects.filter(
            project__public_id=public_id,
            status=ProjectSourceProxy.Status.READY,
        ).exclude(proxy_file='')
        proxy = proxies.filter(source_id=source_id).order_by('pk').first()
        if not proxy:
            project = get_object_or_404(
                ExternalMediaProject.objects.select_related('current_timeline_revision'), public_id=public_id,
            )
            revision = project.current_timeline_revision
            source = next((item for item in revision.source_manifest.get('sources', [])
                           if item.get('id') == source_id), {}) if revision else {}
            _, alias, base = preview_source_ids(source_id, source)
            candidates = {
                item.source_id: item
                for item in proxies.filter(source_id__in={alias, base} - {None, source_id}).order_by('-pk')
            }
            proxy = candidates.get(alias) or candidates.get(base)
        if not proxy:
            upload_reference = preview_upload_reference(source)
            if upload_reference and project.block_media.filter(
                pk=upload_reference, file=source.get('storage_name'),
                preview_status=ProjectBlockMedia.PreviewStatus.READY,
            ).exclude(preview_file='').exists():
                return ExternalMediaProjectMediaPreviewView().get(request, public_id, upload_reference)
            if not project.version_root_id or not source.get('storage_name') or request.GET.get('thumbnail') == '1':
                raise Http404('Proxy de preview não encontrado.')
            from ..external_media.media_input import StoredMediaFile

            original = StoredMediaFile(get_external_media_storage(), source['storage_name'])
            request.GET = request.GET.copy()
            request.GET['preview'] = '1'
            if request.GET.get('waveform') == '1':
                return cached_preview_response(request, project, 'waveform', original, version=str(revision.pk))
            return protected_file_response(
                request, original, force_stream=any(request.GET.get(mode) == '1' for mode in ('filmstrip', 'matte', 'audio_graph')),
            )
        if request.GET.get('waveform') == '1':
            return cached_preview_response(request, proxy.project, 'waveform', proxy.proxy_file, version=proxy.update_at.isoformat())
        if request.GET.get('thumbnail') == '1':
            from ..external_media.thumbnails import TimelineThumbnailService, ready_thumbnail
            from ..external_media.media_input import StoredMediaFile
            name = ready_thumbnail(proxy)
            if not name:
                TimelineThumbnailService.request(proxy)
                try:
                    from website.processing_costs.on_demand import recover_media_status
                    recover_media_status(project_id=proxy.project_id, operation='timeline-thumbnail', primary_id=proxy.pk)
                except Exception:
                    logger.warning('thumbnail_recovery_unavailable', exc_info=False)
                return JsonResponse({'status': 'PENDING'}, status=202, headers={'Cache-Control': 'no-store', 'Retry-After': '5'})
            request.GET = request.GET.copy()
            request.GET['preview'] = '1'
            response = protected_file_response(request, StoredMediaFile(proxy.proxy_file.storage, name))
            response['Cache-Control'] = 'private, max-age=300' if response.status_code == 302 else 'private, max-age=86400'
            return response
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        # A frame extracted by the editor is painted into a canvas.  Redirecting
        # this request to a signed S3 URL makes that canvas cross-origin and
        # browsers block ``toDataURL``. Keep only those small, sequential
        # filmstrip requests same-origin; normal player playback can still use
        # the efficient signed-storage redirect.
        return protected_file_response(
            request, proxy.proxy_file, force_stream=any(request.GET.get(mode) == '1' for mode in ('filmstrip', 'matte', 'audio_graph')),
        )


class ExternalMediaProjectPreviewMasterView(ExternalMediaRequiredMixin, View):
    """Serve the normalized review master, including the pipeline's auto reframe."""

    def get(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_related('render_job'), public_id=public_id,
        )
        master = ProjectProxyService.original_review_master(project)
        if not master or not ProjectService.file_exists(master):
            raise Http404('A prévia com enquadramento final ainda não está disponível.')
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        return protected_file_response(
            request, master, force_stream=request.GET.get('filmstrip') == '1' or request.GET.get('matte') == '1',
        )


class ExternalMediaProjectPreviewRevisionProxyView(ExternalMediaRequiredMixin, View):
    """Reports whether the current revision has its continuous proxy ready."""

    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = project.current_timeline_revision
        if not revision:
            return JsonResponse({'status': 'SOURCE'})
        return JsonResponse({'status': 'SOURCE', 'revision': revision.revision})

    def post(self, request, public_id):
        """Older editor sessions should fall back to existing source previews."""
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = project.current_timeline_revision
        if not revision:
            return JsonResponse({'error': 'Não há uma revisão para preparar.'}, status=409)
        return JsonResponse({'status': 'SOURCE', 'revision': revision.revision})


class ExternalMediaProjectPreviewMusicView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    """Streams the template music so it can be synchronized in the browser."""

    upload_extensions = {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac', '.webm'}

    def get(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_related(
                'template_version__background_music',
            ).prefetch_related('template_version__plugins'),
            public_id=public_id,
        )
        requested_track_id = request.GET.get('track_id')
        revision = project.current_timeline_revision
        revision_timeline = (revision.timeline if revision else {}) or {}
        # A requested track is an audition only. It never alters the current
        # revision; the POST endpoint remains the sole save operation.
        if request.GET.get('template') == '1':
            requested_track_id = None
            music = MusicService.selected_file(project.editor_settings)
        elif requested_track_id:
            override = get_object_or_404(
                BackgroundMusicTrack, pk=requested_track_id, audio_file__isnull=False,
            )
            music = override.audio_file
        else:
            selected_tracks = MusicService.selected_tracks(
                project.editor_settings, revision_timeline, project.configuration or {},
            )
            music = selected_tracks[0]['file'] if selected_tracks else None
        if not music:
            raise Http404('A trilha deste template não está disponível.')
        if not ProjectService.file_exists(music):
            if request.GET.get('waveform') == '1':
                return JsonResponse({'error': 'O arquivo desta música não está disponível.'}, status=404)
            raise Http404('O arquivo desta música não está disponível.')
        if request.GET.get('waveform') == '1':
            version = override.update_at.isoformat() if requested_track_id else str(project.template_version_id)
            return cached_preview_response(request, project, 'waveform', music, version=version)
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        # Web Audio requires same-origin bytes; signed S3 redirects would make
        # the MediaElementSource silent without bucket CORS configuration.
        return protected_file_response(request, music, force_stream=request.GET.get('audio_graph') == '1')

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        upload = request.FILES.get('audio_file')
        if upload:
            suffix = Path(upload.name).suffix.lower()
            max_bytes = settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB * 1024 * 1024
            if suffix not in self.upload_extensions:
                return JsonResponse({
                    'error': 'Envie um arquivo MP3, WAV, M4A, AAC, OGG, FLAC ou WEBM.',
                }, status=400)
            if upload.size <= 0 or upload.size > max_bytes:
                return JsonResponse({
                    'error': f'A música deve ter até {settings.EXTERNAL_MEDIA_MAX_UPLOAD_MB} MB.',
                }, status=400)
            current_revision = project.current_timeline_revision
            tracks = list(((current_revision.timeline if current_revision else {}) or {}).get('music_tracks') or [])
            if len(tracks) >= 8:
                return JsonResponse({'error': 'Escolha entre uma e oito músicas.'}, status=400)
            name = Path(upload.name).stem.strip()[:200] or 'Nova música'
            # Save once before assigning the file so the storage path contains
            # this track's id instead of the shared "pending" placeholder.
            track = BackgroundMusicTrack.objects.create(
                name=name, category=BackgroundMusicTrack.Category.OTHER,
            )
            track.audio_file = upload
            track.save(update_fields=['audio_file', 'update_at'])
            tracks.append({
                'track_id': track.pk,
                'transition': 'NONE',
                'transition_duration_ms': 2000,
            })
            try:
                revision = TimelineRevisionService.update_music_tracks(project, self.member, tracks)
            except Exception:
                track.audio_file.delete(save=False)
                track.delete()
                raise
            return preview_revision_response(
                project, self.member, revision,
                music_track={
                    'id': track.pk, 'name': track.name, 'category': track.category, 'tempo': track.tempo,
                },
            )
        payload = json.loads(request.body or '{}')
        if 'audio_mix' in payload:
            try:
                revision = TimelineRevisionService.update_audio_mix(
                    project, self.member, payload['audio_mix'],
                )
            except (TypeError, ValueError):
                return JsonResponse({'error': 'Configuração de mixagem inválida.'}, status=400)
            return preview_revision_response(project, self.member, revision)
        if 'volume' in payload:
            try:
                revision = TimelineRevisionService.update_music_volume(
                    project, self.member, payload['volume'],
                )
            except (TypeError, ValueError):
                return JsonResponse({'error': 'Volume de música inválido.'}, status=400)
            return preview_revision_response(project, self.member, revision)
        if 'tracks' in payload:
            tracks = payload.get('tracks')
            if not isinstance(tracks, list) or len(tracks) > 32:
                return JsonResponse({'error': 'A timeline suporta até 32 clipes de música.'}, status=400)
            if any(isinstance(item, dict) and item.get('track_id') == 'template' for item in tracks):
                current = project.current_timeline_revision
                selected = MusicService.selected_tracks(
                    project.editor_settings, current.timeline if current else {}, project.configuration or {},
                )
                template_file = next((item.get('file') for item in selected if item.get('id') is None), None)
                if not template_file or not ProjectService.file_exists(template_file):
                    return JsonResponse({'error': 'A música do template não está disponível.'}, status=400)
                # Legacy template files have no library id. Give the existing
                # file a library record when it first becomes an editable clip.
                template_track = BackgroundMusicTrack.objects.filter(audio_file=template_file.name).first()
                if template_track is None:
                    template_track = BackgroundMusicTrack.objects.create(
                        name=Path(template_file.name).stem[:200] or 'Trilha de fundo',
                        category=BackgroundMusicTrack.Category.OTHER, audio_file=template_file.name,
                    )
                tracks = [{**item, 'track_id': template_track.pk} if isinstance(item, dict) and item.get('track_id') == 'template' else item for item in tracks]
            track_ids = []
            for item in tracks:
                try:
                    track_id = int((item or {}).get('track_id'))
                except (TypeError, ValueError):
                    return JsonResponse({'error': 'Uma música selecionada é inválida.'}, status=400)
                if track_id <= 0:
                    return JsonResponse({'error': 'Uma música selecionada é inválida.'}, status=400)
                track_ids.append(track_id)
            available = set(BackgroundMusicTrack.objects.filter(
                pk__in=track_ids,
            ).exclude(audio_file='').values_list('pk', flat=True))
            if set(track_ids) != available:
                return JsonResponse({'error': 'Uma das músicas selecionadas não está disponível.'}, status=400)
            revision = TimelineRevisionService.update_music_tracks(project, self.member, tracks)
            return preview_revision_response(project, self.member, revision)
        track = get_object_or_404(BackgroundMusicTrack, pk=payload.get('track_id'), audio_file__isnull=False)
        revision = TimelineRevisionService.update_music(project, self.member, track.pk)
        return preview_revision_response(project, self.member, revision, music_name=track.name)


def hydrate_person_cutouts(project, timeline):
    if settings.PERSON_SEGMENTATION_ENABLED and timeline.get('person_cutouts'):
        from ..external_media.segmentation import timeline_mask_payload
        timeline['person_masks'] = timeline_mask_payload(project, timeline)


def preview_revision_response(project, member, revision, *, status=200, request=None, **extra):
    """Keep preview mutations and history navigation on the same response shape."""
    if getattr(revision, 'editor_caption_aliases', None):
        extra['caption_aliases'] = revision.editor_caption_aliases
    if (request and getattr(request, 'editor_operation_id', None) and status == 200
            and request.headers.get('X-Editor-Ack') == 'compact'):
        return JsonResponse({'revision': revision.revision, **extra})
    timeline = preview_timeline_with_music(project, revision.timeline)
    PreviewCompositionService.hydrate_legacy_caption_clock(project, timeline)
    if project.render_job_id:
        timeline['caption_styles'] = PreviewCompositionService.caption_styles(project, timeline)
    hydrate_preview_sources(project, revision, timeline)
    timeline['review_master_url'] = None
    timeline['review_master_is_edited'] = False
    timeline['review_rendered_layers'] = []
    timeline['review_proxy_status'] = 'SOURCE'
    TimelineRevisionService.hydrate_source_audio(project, revision, timeline)
    hydrate_person_cutouts(project, timeline)
    return JsonResponse({
        'revision': revision.revision,
        'timeline': timeline,
        'history': TimelineRevisionService.history_state(project, member),
        **extra,
    }, status=status)


def has_preview_cuts(timeline):
    return any(
        item.get('type') == 'remove_segment' and item.get('enabled', True)
        for item in timeline.get('decisions', [])
    )


def preview_timeline_with_music(project, timeline):
    """Add browser-only music metadata without mutating a stored revision."""
    from ..external_media.editor_audio_mix import editor_ducking

    timeline = deepcopy(timeline or {})
    raw_audio_mix = timeline.get('audio_mix')
    audio_mix = raw_audio_mix if isinstance(raw_audio_mix, dict) else {}
    timeline['music_volume'] = max(0.0, min(1.0, float(timeline.get(
        'music_volume', audio_mix.get('music_volume', project.editor_settings.music_volume),
    ))))
    timeline['editor_ducking'] = editor_ducking(timeline, project.editor_settings)
    # Legacy snapshots may have advertised baked layers as exact.
    timeline['fidelity'] = {
        key: PreviewCompositionService.FIDELITY.get(key, value)
        for key, value in (timeline.get('fidelity') or {}).items()
    }
    # A manual take uses its original source. Keep the normalized master
    # available independently so untouched takes retain their automatic crop.
    timeline['framing_master_url'] = (
        reverse('external_media_project_preview_master', kwargs={'public_id': project.public_id})
        if not has_preview_cuts(timeline) and project.render_job_id
        and ProjectService.file_exists(ProjectProxyService.original_review_master(project))
        else None
    )
    if timeline.get('narration_clips'):
        from ..external_media.narration import timeline_clips

        timeline['narration_clips'] = [
            {**clip, 'url': reverse('external_media_narration_audio', kwargs={
                'public_id': project.public_id, 'narration_id': clip['narration_id'],
            })}
            for clip in timeline_clips(timeline)
        ]
    selected_tracks = MusicService.selected_tracks(
        project.editor_settings, timeline, project.configuration or {},
    )
    selected_tracks = [item for item in selected_tracks if item.get('file') and ProjectService.file_exists(item['file'])]
    music = selected_tracks[0]['file'] if selected_tracks else None
    timeline['has_music'] = bool(selected_tracks)
    if timeline['has_music']:
        effective_mix = resolved_ducking_config(audio_mix or project.editor_settings.audio_mixing_config)
        ducking = ducking_options(audio_mix)
        music_url = reverse('external_media_project_preview_music', kwargs={'public_id': project.public_id})
        browser_tracks = []
        for item in selected_tracks:
            url = music_url + ('?template=1' if item.get('id') is None else '')
            if item.get('id'):
                url += f'?track_id={item["id"]}'
            browser_tracks.append({
                'id': item.get('id'), 'clip_id': item.get('clip_id') or str(item.get('id') or '0'), 'name': item.get('name') or '', 'url': url,
                'transition': item.get('transition') or 'CONSTANT_POWER',
                'transition_duration_ms': int(item.get('transition_duration_ms', 2000)),
                'start_ms': item.get('start_ms'), 'end_ms': item.get('end_ms'),
                'source_in_ms': item.get('source_in_ms'),
                'audio_transition': item.get('audio_transition'),
                **({'layer': item['layer']} if item.get('layer') is not None else {}),
                'volume': item.get('volume', 1),
                **({'audio_effects': item['audio_effects']} if item.get('audio_effects') else {}),
            })
        timeline['music'] = {
            'url': browser_tracks[0]['url'],
            'name': browser_tracks[0]['name'],
            'tracks': browser_tracks,
            'volume': timeline['music_volume'],
            'fade_in_seconds': float(project.editor_settings.fade_in_seconds),
            'fade_out_seconds': float(project.editor_settings.fade_out_seconds),
            'audio_mix': audio_mix,
            'profile': effective_mix.get('profile', 'balanced'),
            'ducking_enabled': bool(ducking.get('enabled', project.editor_settings.audio_mixing_enabled and project.editor_settings.audio_ducking_enabled)),
            'spectral_enabled': bool(ducking.get('spectral_enabled', project.editor_settings.audio_spectral_ducking_enabled)),
            'duck_db': float(effective_mix.get('base_duck_db', 11.0)),
            'attack_ms': int(effective_mix.get('attack_ms', 140)),
            'hold_ms': int(effective_mix.get('hold_ms', 300)),
            'release_ms': int(effective_mix.get('release_ms', 850)),
            'speech_gap_hold_ms': int(effective_mix.get('speech_gap_hold_ms', 1800)),
            'between_speech_gain': float(effective_mix.get('between_speech_gain', 1.0)),
            'voice_gain_db': float(effective_mix.get('voice_gain_db', 0.0)),
            'voice_activation_db': float(effective_mix.get('voice_activation_db', -96.0)),
        }
    return timeline


class ExternalMediaProjectPreviewSpeechAnalysisView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        from ..external_media.canonical import SourceManifestBuilder
        from ..external_media.editor_audio_mix import SPEECH_SOURCES, analyze_source, audible_clips, selected_kinds
        from ..external_media.exceptions import ExternalMediaError

        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            payload = json.loads(request.body)
            source = payload.get('source')
            revision = project.current_timeline_revision
            if not revision or payload.get('editorial_version') != project.editorial_version:
                return JsonResponse({'error': 'A edição mudou. Tente analisar a fala novamente.'}, status=409)
            if source not in SPEECH_SOURCES:
                raise ValueError('Selecione a fonte de fala.')
            timeline = TimelineRevisionService.hydrate_source_audio(project, revision, deepcopy(revision.timeline))
            storage = StorageService()
            result = {}
            for kind in selected_kinds(source):
                ids = {asset_id for asset_id, *_ in audible_clips(timeline, kind)}
                if kind == 'narration':
                    files = {str(item.public_id): item.audio_file for item in project.narrations.filter(
                        public_id__in=ids, status=ProjectNarration.Status.READY,
                    )}
                else:
                    manifest = {str(item['id']): item for item in revision.source_manifest.get('sources', [])}
                    bases = {key: manifest.get(key, {}).get('proxy_source_id') or re.sub(r'-trecho-\d+$', '', key) for key in ids}
                    proxies = {item.source_id: item.proxy_file for item in project.source_proxies.filter(
                        source_id__in=ids | set(bases.values()), status=ProjectSourceProxy.Status.READY,
                    )}
                    files = {key: proxies.get(key) or proxies.get(base) for key, base in bases.items()}
                    uploads = {str(item.pk): item.preview_file for item in project.block_media.filter(
                        pk__in=[manifest[key]['source_reference'] for key in ids if not files[key]
                                and key in manifest and manifest[key].get('proxy_source_id')],
                        preview_status=ProjectBlockMedia.PreviewStatus.READY,
                    )}
                    for key in ids:
                        files[key] = files[key] or uploads.get(str(manifest.get(key, {}).get('source_reference')))
                        item = manifest.get(key) or manifest.get(bases[key])
                        if not files[key] and item:
                            files[key] = SourceManifestBuilder.resolve_field(project, item)
                for key in sorted(ids):
                    if not files.get(key):
                        raise ValueError('Há um arquivo de áudio indisponível para análise.')
                    result[f'{kind}:{key}'] = analyze_source(files[key], storage, prefer_local=kind == 'narration')
            return JsonResponse({'speech_analysis': result})
        except (ValueError, TypeError, AttributeError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        except ProjectBlockMedia.DoesNotExist:
            return JsonResponse({'error': 'Há um arquivo de áudio indisponível para análise.'}, status=400)
        except (ExternalMediaError, OSError, BotoCoreError, ClientError):
            return JsonResponse({'error': 'Não foi possível analisar a fala desta faixa.'}, status=502)


class ExternalMediaProjectPreviewDecisionView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id, decision_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.mutate_decision(
                project, self.member, decision_id, payload.get('enabled', False),
            )
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=404)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewApplyAllNoiseView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = TimelineRevisionService.apply_all_noise_reductions(project, self.member)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewCutView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.create_manual_cut(
                project, self.member, payload.get('start_ms'), payload.get('end_ms'),
                operation_id=getattr(request, 'editor_operation_id', None),
            )
        except (TypeError, ValueError) as exc:
            if project.current_timeline_revision_id:
                return preview_revision_response(
                    project, self.member, project.current_timeline_revision,
                    status=400, error=str(exc), editorial_version=project.editorial_version,
                )
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewVideoSplitView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.create_video_split(
                project, self.member, payload.get('master_ms'),
            )
        except (TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewMediaView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        items = project.block_media.filter(camera_role=ProjectBlockMedia.CameraRole.PRIMARY).select_related(
            'take_analysis',
        ).order_by('pk')
        captions = project.editor_settings.subtitles_enabled
        proxy_durations = dict(project.source_proxies.filter(
            status=ProjectSourceProxy.Status.READY, source_id__startswith='project-media-',
        ).exclude(proxy_file='').values_list('source_id', 'duration_ms'))
        revision = project.current_timeline_revision
        timeline = (revision.timeline or {}) if revision else {}
        active_sources = {str(clip.get('asset_id')) for clip in timeline.get('clips', [])}
        used_media = {
            str(source.get('source_reference'))
            for source in ((revision.source_manifest or {}).get('sources', []) if revision else [])
            if str(source.get('id')) in active_sources
            and source.get('kind') in {'upload', 'custom_upload', 'project_upload'}
        }
        results = []
        for item in items:
            proxy_duration = proxy_durations.get(f'project-media-{item.pk}')
            results.append({
                'id': item.pk,
                'in_timeline': str(item.pk) in used_media,
                'name': item.original_filename,
                'duration_ms': item.duration_ms or proxy_duration,
                'status': ProjectBlockMedia.PreviewStatus.READY if proxy_duration else item.preview_status,
                'error': item.preview_error,
                'captions': (
                    'ready' if item.take_analysis and item.take_analysis.transcript_ready and (not project.editor_settings.translated_subtitles_enabled or project.editor_settings.output_languages[-1] in item.take_analysis.translations)
                    else item.take_analysis_status
                ) if captions and (project.is_free or item.editor_only) else None,
            })
        return JsonResponse({'items': results})

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status not in EDITOR_UPLOAD_STATUSES:
            return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
        try:
            payload = json.loads(request.body or '{}')
            if payload.get('auto_insert'):
                current = project.current_timeline_revision
                manifest = current.source_manifest if current else {}
                active = {str(clip.get('asset_id')) for clip in (current.timeline.get('clips', []) if current else [])}
                if any(str(source.get('source_reference')) == str(payload.get('media_id'))
                       and str(source.get('id')) in active
                       for source in manifest.get('sources', [])
                       if source.get('kind') in {'upload', 'custom_upload', 'project_upload'}):
                    return preview_revision_response(project, self.member, current)
            revision = TimelineRevisionService.insert_video(
                project, self.member, payload.get('media_id'), payload.get('start_ms'),
                payload.get('end_ms'), payload.get('before'),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewVideoTrimView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            payload = json.loads(request.body or '{}')
            revision = TimelineRevisionService.trim_video(
                project, self.member, payload.get('take'), payload.get('source_in_ms'), payload.get('source_out_ms'),
                operation_id=getattr(request, 'editor_operation_id', None),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectAudioEffectsView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status not in EDITOR_UPLOAD_STATUSES:
            return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
        try:
            payload = json.loads(request.body or '{}')
            if not isinstance(payload.get('effects'), dict):
                raise ValueError('Configuração de efeitos inválida.')
            revision = TimelineRevisionService.change_audio_effects(
                project, self.member, payload.get('kind'), payload.get('clip_id'), payload['effects'],
            )
        except (AttributeError, TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaAudioEffectPresetsView(ExternalMediaRequiredMixin, View):
    @transaction.atomic
    def post(self, request):
        member = Member.objects.select_for_update().only('editor_audio_presets').get(pk=self.member.pk)
        presets = dict(member.editor_audio_presets)
        try:
            payload = json.loads(request.body or '{}')
            action, preset_id = payload.get('action'), payload.get('id')
            if action == 'create' and len(presets) >= 100:
                raise ValueError('O limite é de 100 presets personalizados.')
            if action not in {'create', 'rename', 'delete'} or (action != 'create' and preset_id not in presets):
                raise ValueError('Preset não encontrado.')
            if action == 'delete':
                del presets[preset_id]
            else:
                name = payload.get('name')
                if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                    raise ValueError('Informe um nome de até 80 caracteres.')
                if action == 'create':
                    preset_id = str(uuid.uuid4())
                    presets[preset_id] = {'effects': audio_effects.normalize(payload.get('effects'))}
                presets[preset_id]['name'] = name.strip()
        except (AttributeError, TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        Member.objects.filter(pk=member.pk).update(editor_audio_presets=presets)
        return JsonResponse({'id': preset_id, 'presets': presets})


class ExternalMediaProjectPreviewSourceAudioView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            payload = json.loads(request.body or '{}')
            revision = TimelineRevisionService.mutate_source_audio(
                project, self.member, payload, operation_id=getattr(request, 'editor_operation_id', None),
            )
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewVideoMoveView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.move_video(
                project, self.member, payload.get('source_id'),
                payload.get('start_ms'), payload.get('end_ms'), payload.get('before'),
                operation_id=getattr(request, 'editor_operation_id', None),
            )
        except (TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewNoiseClipView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, decision_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if not project.render_job_id:
            raise Http404
        revision = project.current_timeline_revision
        if not revision:
            raise Http404
        operation = next(
            (
                item for item in (revision.edit_decision_set.get('operations') or [])
                if item.get('id') == decision_id
            ),
            None,
        )
        if not operation or operation.get('type') != 'audio_noise_reduction':
            raise Http404
        metadata = operation.get('metadata') or {}
        variant = request.GET.get('variant', 'original')
        if variant not in {'original', 'treated'}:
            variant = 'original'
        decision = NoiseReductionDecision(
            int(operation.get('source_in_ms') or 0),
            int(operation.get('source_out_ms') or operation.get('source_in_ms') or 0),
            metadata.get('mode', ReductionMode.LOCAL),
            metadata.get('strength', 'LIGHT'),
            metadata.get('source', 'AUTO_NOISE_ANALYSIS'),
            metadata.get('noise_type', 'UNKNOWN_NOISE'),
            bool(operation.get('enabled', False)),
            metadata.get('recommended_action', 'REVIEW'),
            bool(metadata.get('speech_overlap')),
            float(operation.get('confidence') or 0),
            metadata.get('label') or operation.get('reason') or '',
            metadata.get('event_index'),
        )
        options = decision.as_dict()
        # Applying/ignoring a suggestion changes editorial state, not the
        # Original/Treated comparison sound. Keep that cache reusable.
        options.pop('enabled', None)
        return cached_preview_response(request, project, 'noise_comparison', project.render_job.original_video,
            version=str(project.render_job_id), options={'decision': options, 'variant': variant})


class ExternalMediaProjectPreviewSubtitleView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def resolve_cue(self, project, reference):
        if isinstance(reference, int) or str(reference).isdecimal():
            return int(reference)
        from ..models.external_media import PreviewOperation

        reference = str(reference)
        relocated = reference.startswith('relocated-')
        prefix = 'relocated-' if relocated else 'pending-'
        if not reference.startswith(prefix):
            raise Http404
        operation_id, _, track_id = reference.removeprefix(prefix).partition('-track-')
        try:
            operation_id = uuid.UUID(operation_id)
        except ValueError:
            raise Http404 from None
        receipt = PreviewOperation.objects.filter(
            project=project, member=self.member, operation_id=operation_id,
        ).values_list('response', flat=True).first()
        mapping = (receipt or {}).get('caption_aliases' if relocated else 'created_cue_ids') or {}
        cue_id = mapping.get(reference if relocated else track_id)
        if cue_id is None:
            raise Http404
        return cue_id

    def post(self, request, public_id, cue_id):
        project = getattr(request, 'editor_project', None) or get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        if cue_id == 'move':
            try:
                items = payload['move_group']
                changes = {self.resolve_cue(project, item['id']): (int(item['start_ms']), int(item['end_ms'])) for item in items}
                if len(items) != len(changes):
                    raise ValueError('Uma legenda foi selecionada duas vezes.')
                revision = TimelineRevisionService.move_subtitles(project, self.member, changes)
            except (ValueError, TypeError, KeyError) as exc:
                return JsonResponse({'error': str(exc) or 'A seleção de legendas é inválida.'}, status=400)
            return preview_revision_response(project, self.member, revision, request=request)
        cue_id = self.resolve_cue(project, cue_id)
        delete = bool(payload.get('delete'))
        text = payload.get('text') if 'text' in payload else None
        try:
            if 'split_at_ms' in payload:
                created_ids = {}
                revision, created_id = TimelineRevisionService.split_subtitle(
                    project, self.member, cue_id, payload['split_at_ms'], created_by_track=created_ids,
                )
                return preview_revision_response(project, self.member, revision, request=request,
                                                 created_cue_id=created_id, created_cue_ids=created_ids)
            revision = TimelineRevisionService.update_subtitle(
                project, self.member, cue_id,
                text=text,
                start_ms=payload.get('start_ms'), end_ms=payload.get('end_ms'),
                delete=delete,
            )
        except SubtitleCue.DoesNotExist:
            raise Http404 from None
        except (ValueError, TypeError) as exc:
            return JsonResponse({'error': str(exc) or 'Os dados da legenda são inválidos.'}, status=400)
        return preview_revision_response(project, self.member, revision, request=request)


class ExternalMediaProjectPreviewCaptionDesignView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            payload = json.loads(request.body or '{}')
            revision = TimelineRevisionService.update_caption_design(project, self.member, payload)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewCaptionVisibilityView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.update_caption_visibility(
                project, self.member, payload.get('track_id'), payload.get('visible'),
            )
        except (TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewTranscribeAudioView(ExternalMediaRequiredMixin, View):
    """Transcribe a timeline audio layer and save in one editorial revision."""

    @staticmethod
    def clip_sources(project, timeline, kind):
        duration = timeline['sequence']['duration_ms']
        if kind == 'music':
            tracks = MusicService.selected_tracks(project.editor_settings, timeline, project.configuration or {})
            tracks = [track for track in tracks if track.get('file') and ProjectService.file_exists(track['file'])]
            slot = duration / max(1, len(tracks))

            def fade(track, default):
                if track.get('transition') != 'CONSTANT_POWER':
                    return 0
                return min(float(track.get('transition_duration_ms') or default), slot * .45)

            sources = {}
            for index, track in enumerate(tracks):
                start, end = track.get('start_ms'), track.get('end_ms')
                if start is None:
                    start = max(0, index * slot - (fade(track, 2000) if index else 0))
                if end is None:
                    end = min(duration, (index + 1) * slot + (fade(tracks[index + 1], 2000) if index + 1 < len(tracks) else 0))
                key = str(track.get('clip_id') or track.get('id') or '0')
                sources[key] = ({**track, 'start_ms': round(start), 'end_ms': round(end)}, track['file'])
            return sources
        if kind == 'narration':
            from ..external_media.narration import timeline_clips

            clips = timeline_clips(timeline)
            narrations = {str(item.public_id): item.audio_file for item in ProjectNarration.objects.filter(
                project=project, public_id__in={clip['narration_id'] for clip in clips}, status=ProjectNarration.Status.READY,
            )}
            return {str(clip['id']): (clip, narrations.get(str(clip['narration_id']))) for clip in clips}
        if kind == 'audio':
            clips = timeline.get('source_audio_clips') or []
            source_ids = {str(clip['asset_id']) for clip in clips}
            base_id = lambda source: re.sub(r'-trecho-\d+$', '', source)
            proxies = {proxy.source_id: proxy.proxy_file for proxy in project.source_proxies.filter(
                source_id__in=source_ids | {base_id(source) for source in source_ids}, status=ProjectSourceProxy.Status.READY,
            )}
            return {str(clip['id']): (clip, proxies.get(str(clip['asset_id'])) or proxies.get(base_id(str(clip['asset_id'])))) for clip in clips}
        return {}

    def post(self, request, public_id):
        from ..external_media.caption_audio import CaptionAudioExtractor
        from ..external_media.exceptions import ExternalMediaError
        from ..external_media.services import TranscriptionService
        from website.ai import AIServiceError

        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status not in {project.Status.AWAITING_REVIEW, project.Status.FINISHED}:
            return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
        try:
            payload = json.loads(request.body or '{}')
            expected = int(payload.get('editorial_version'))
            style_id = payload.get('style_id')
            style = SubtitleStyle.objects.get(pk=int(style_id), is_active=True) if style_id else None
            revision = project.current_timeline_revision
            if not revision or expected != project.editorial_version:
                return JsonResponse({'error': 'A edição foi alterada. Atualize a página e tente novamente.'}, status=409)
            timeline = deepcopy(revision.timeline or {})
            TimelineRevisionService.hydrate_source_audio(project, revision, timeline)
            ids = payload.get('clip_ids')
            if ids is None and payload.get('clip_id'):
                ids = [payload['clip_id']]
            if not isinstance(ids, list) or not ids or not all(isinstance(key, str) for key in ids):
                raise ValueError('Selecione uma faixa de áudio da timeline.')
            sources = self.clip_sources(project, timeline, payload.get('kind'))
            if any(key not in sources or not sources[key][1] for key in ids):
                raise ValueError('Há áudio indisponível na faixa selecionada. Verifique os arquivos da timeline.')
            selected = sorted((sources[key] for key in dict.fromkeys(ids)), key=lambda pair: pair[0]['start_ms'])
            caption_style = style or ExternalMediaProjectPipeline.editor_subtitle_style(project)
            language = project.editor_settings.original_language
            duration = timeline['sequence']['duration_ms']
            mapped = []
            transcriber = None
            with TemporaryDirectory(prefix='editor-audio-captions-') as directory:
                workspace = Path(directory)
                extractor = CaptionAudioExtractor(workspace)
                for index, (clip, field) in enumerate(selected):
                    start, end = int(clip['start_ms']), min(duration, int(clip['end_ms']))
                    if start < 0 or end <= start:
                        raise ValueError('A faixa contém um trecho de áudio fora da timeline.')
                    source_in = int(clip.get('source_in_ms') or 0)
                    rate = audio_effects.clip_speed(clip)
                    # Keep speech on its own side of each cut and skip gaps.
                    with TemporaryDirectory(dir=workspace) as clip_dir:
                        try:
                            chunks = extractor.extract(field, Path(clip_dir), source_in, (end - start) * rate,
                                                       prefer_local=payload.get('kind') == 'narration')
                        except (ExternalMediaError, OSError, EOFError, wave.Error, BotoCoreError, ClientError) as exc:
                            logger.warning(
                                'caption_audio_extraction_failed project=%s clip_index=%s start_ms=%s end_ms=%s reason=%s',
                                project.public_id, index, start, end, type(exc).__name__,
                            )
                            def clock(ms):
                                seconds = ms // 1000
                                return f'{seconds // 60:02d}:{seconds % 60:02d}'

                            return JsonResponse({'error': f'Não foi possível ler o áudio entre {clock(start)} e {clock(end)}.'}, status=502)
                        if not chunks:
                            continue
                        if transcriber is None:
                            transcriber = TranscriptionService()
                        segments = transcriber.group_for_subtitles(transcriber.transcribe_detailed(
                            chunks, language, allow_empty=True,
                        ), style=caption_style, language=language)
                    for segment in segments:
                        left = max(start, start + round(segment.start_ms / rate))
                        right = min(end, start + round(segment.end_ms / rate))
                        text = segment.text.strip()
                        if right > left and text:
                            mapped.append((left, right, text))
            # Older music lanes can contain overlapping crossfades. Keep a
            # single readable cue on the destination caption track at a time.
            ordered = sorted(mapped)
            mapped = []
            for left, right, text in ordered:
                start = max(left, mapped[-1][1]) if mapped else left
                if right > start:
                    mapped.append((start, right, text))
            if not mapped:
                raise ValueError('Nenhuma fala foi encontrada nesta faixa de áudio.')
            with transaction.atomic():
                locked = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
                if locked.editorial_version != expected or locked.current_timeline_revision_id != revision.pk:
                    return JsonResponse({'error': 'A timeline foi alterada durante a transcrição. Tente novamente.'}, status=409)
                if locked.status not in {locked.Status.AWAITING_REVIEW, locked.Status.FINISHED}:
                    return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
                job = ExternalMediaProjectPipeline.ensure_editor_render_job(locked, subtitle_style=style)
                track, _ = SubtitleTrack.objects.get_or_create(job=job, language=job.original_language, defaults={'is_source': True})
                existing = list(SubtitleCue.objects.filter(
                    track=track, start_ms__lt=mapped[-1][1], end_ms__gt=mapped[0][0],
                ).values_list('start_ms', 'end_ms'))
                if any(old_start < right and old_end > left for left, right, _ in mapped for old_start, old_end in existing):
                    raise ValueError('Já existem legendas no intervalo transcrito. Remova ou mova as legendas existentes antes de gerar outras.')
                if style:
                    job.subtitle_style = style
                    job.save(update_fields=['subtitle_style', 'update_at'])
                index = (SubtitleCue.all_objects.filter(track=track).aggregate(value=Max('cue_index'))['value'] or 0)
                SubtitleCue.objects.bulk_create([SubtitleCue(track=track, cue_index=index+i, start_ms=left, end_ms=right, text=text) for i, (left, right, text) in enumerate(mapped, 1)])
                updated = TimelineRevisionService._create(
                    locked, revision.source_manifest, revision.edit_decision_set, 'Legendas geradas do áudio',
                    self.member, revision, manual_captions=True,
                )
                TimelineRevisionService._record(TimelineRevisionService.session(locked, self.member, updated), revision, updated, 'GENERATE_AUDIO_CAPTIONS', {}, {}, self.member)
                locked.refresh_from_db(fields=['editorial_version'])
                return preview_revision_response(locked, self.member, updated, editorial_version=locked.editorial_version)
        except (ValueError, TypeError, KeyError, SubtitleStyle.DoesNotExist) as exc:
            return JsonResponse({'error': str(exc) or 'Selecione um modelo de legenda válido.'}, status=400)
        except AIServiceError:
            logger.warning('caption_audio_provider_failed project=%s', project.public_id)
            return JsonResponse({'error': 'O serviço de transcrição não concluiu a solicitação. Tente novamente.'}, status=502)
        except (ExternalMediaError, OSError, BotoCoreError, ClientError):
            return JsonResponse({'error': 'Não foi possível acessar os arquivos de áudio desta faixa.'}, status=502)


class ExternalMediaProjectPreviewSubtitleCreateView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = getattr(request, 'editor_project', None) or get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision, created_id = TimelineRevisionService.create_subtitle(
                project, self.member, payload.get('track_id'), payload.get('text'),
                payload.get('start_ms'), payload.get('duration_ms'),
            )
        except SubtitleTrack.DoesNotExist:
            raise Http404 from None
        except (TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision, request=request, created_cue_id=created_id,
                                         created_cue_ids={str(payload['track_id']): created_id})


class ExternalMediaProjectPreviewTransformView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id, decision_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        try:
            revision = TimelineRevisionService.update_transform(
                project, self.member, decision_id, payload,
            )
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=404)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewColorView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id, source_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            revision = TimelineRevisionService.update_color_adjustment(
                project, self.member, source_id, json.loads(request.body or '{}'),
            )
        except (TypeError, ValueError) as exc:
            return JsonResponse({'error': str(exc) or 'Os ajustes de cor são inválidos.'}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectOverlayDataView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id, overlay_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        overlay = get_object_or_404(ProjectOverlay, project=project, overlay_id=overlay_id)
        if project.status != ExternalMediaProject.Status.DRAFT:
            messages.warning(request, 'Edite overlays processados diretamente no Preview.')
            return redirect('external_media_project_detail', public_id=public_id)
        content = {
            key: request.POST.get(f'content_{key}', '')
            for key in (overlay.content_schema or {})
        }
        image_upload = request.FILES.get('image_file')
        try:
            if image_upload:
                if not str(image_upload.content_type or '').startswith('image/'):
                    raise ValueError('Selecione um arquivo de imagem válido.')
                if image_upload.size > 20 * 1024 * 1024:
                    raise ValueError('A imagem deve ter no máximo 20 MB.')
                try:
                    Image.open(image_upload).verify()
                    image_upload.seek(0)
                except (UnidentifiedImageError, OSError, ValueError) as exc:
                    raise ValueError('A imagem enviada está corrompida ou não é suportada.') from exc
            if not overlay.is_required and not OverlayTimelineService.has_renderable_content(
                overlay.overlay_type, content, image_upload or overlay.image_file,
            ):
                overlay.content = content
            else:
                overlay.content = OverlayTimelineService.validate_content(
                    overlay.overlay_type, overlay.content_schema, content,
                    image_upload or overlay.image_file,
                )
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            update_fields = ['content', 'update_at']
            if image_upload:
                overlay.image_file.save(image_upload.name, image_upload, save=False)
                update_fields.append('image_file')
            overlay.save(update_fields=update_fields)
            messages.success(request, 'Conteúdo visual salvo.')
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectPreviewOverlayView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id, overlay_id=None):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        from .graphic_library import graphic_payload

        create = overlay_id is None
        if create:
            overlay_id = f'manual-{getattr(request, "editor_operation_id", None) or uuid.uuid4()}'
        try:
            payload = graphic_payload(request)
            payload.pop('_editor_created_id', None)
            if ('split_at_ms' in payload or payload.get('duplicate')) and getattr(request, 'editor_operation_id', None):
                payload['_editor_created_id'] = f'manual-{request.editor_operation_id}'
            preset_code = payload.get('preset')
            if preset_code:
                preset = OverlayPreset.objects.filter(code=preset_code, is_active=True).first()
                if not preset:
                    raise ValueError('Preset de overlay não encontrado.')
                payload['type'] = payload.get('type') or preset.overlay_type
                payload['style'] = {**preset.style, **(payload.get('style') or {})}
                payload['position'] = {**preset.position, **(payload.get('position') or {})}
                payload['animation'] = {**preset.animation, **(payload.get('animation') or {})}
            if create and not (payload.get('graphic_version') or payload.get('graphic_action')):
                payload['content'] = OverlayTimelineService.validate_content(
                    str(payload.get('type') or 'TEXT').upper(), {}, payload.get('content') or {},
                )
            if not create and not payload.get('delete'):
                current = project.current_timeline_revision
                target = next(
                    (item for item in ((current.timeline if current else {}).get('overlays') or []) if item.get('id') == overlay_id),
                    None,
                )
                if target and not target.get('graphic_version') and 'content' in payload:
                    payload['content'] = OverlayTimelineService.validate_content(
                        target.get('type'), target.get('content_schema') or {}, {**(target.get('content') or {}), **payload['content']},
                        target.get('image_storage_name'),
                    )
            revision, selection_id = TimelineRevisionService.mutate_overlay(
                project, self.member, overlay_id, payload,
                create=create, delete=bool(payload.get('delete')), return_overlay=True,
            )
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        extra = {'overlay_ids': revision.editor_pasted_overlay_ids} if getattr(revision, 'editor_pasted_overlay_ids', None) else {}
        return preview_revision_response(project, self.member, revision, request=request, overlay_id=selection_id, **extra)


class ExternalMediaProjectPreviewOverlayAssetView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, overlay_id):
        return self.asset(request, public_id, overlay_id)

    def post(self, request, public_id, overlay_id):
        return self.asset(request, public_id, overlay_id, draft=True)

    def asset(self, request, public_id, overlay_id, *, draft=False):
        from ..external_media.text_composition import clean_style, is_graphic, TRANSFORMS
        from ..external_media.text_raster import raster_key, text_png
        from ..external_media.transitions import number
        from .graphic_library import cached_response, graphic_payload

        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = project.current_timeline_revision or TimelineRevisionService.ensure_initial(project, self.member)
        requested_revision = request.GET.get('r', '')
        if not draft and requested_revision.isdecimal() and len(requested_revision) <= 10:
            number_requested = int(requested_revision)
            if number_requested < 2 ** 31 and number_requested != revision.revision:
                revision = get_object_or_404(project.timeline_revisions, revision=number_requested)
        overlay = next((item for item in revision.timeline.get('overlays', []) if item['id'] == overlay_id), None)
        if not overlay or overlay['type'] == 'TEXT_GROUP':
            raise Http404('Overlay não encontrado.')
        if is_graphic(overlay):
            width = revision.timeline['sequence']['width']
            height = revision.timeline['sequence']['height']
            if draft:
                try:
                    payload = graphic_payload(request)
                    overlay = {**overlay, 'content': {'text': str(payload.get('text', ''))[:2048]},
                               'style': clean_style(payload.get('style'), active_font=False),
                               'position': dict(overlay['position'])}
                    for key in ('box_width', 'box_height'):
                        value = payload.get(key)
                        if value is None:
                            overlay['position'].pop(key, None)
                        else:
                            overlay['position'][key] = number(value, *TRANSFORMS[key])
                except (ValueError, TypeError) as error:
                    return JsonResponse({'error': str(error)}, status=400)
            key = raster_key(overlay)
            if draft:
                return HttpResponse(text_png(key, min(width, height)), content_type='image/png')
            return cached_response(request, f'v1:{width}:{height}:{key}', 'image/png',
                                   lambda: text_png(key, min(width, height)), immutable=bool(requested_revision))
        if draft:
            raise Http404('Texto editável não encontrado.')
        width = project.editor_settings.preset.width or 1920
        height = project.editor_settings.preset.height or 1080
        with TemporaryDirectory(prefix='connect-overlay-preview-') as temp:
            output = Path(temp) / 'overlay.png'
            OverlayAssetRenderer().render(overlay, width, height, output)
            return HttpResponse(output.read_bytes(), content_type='image/png')


class ExternalMediaProjectPreviewCameraView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            payload = json.loads(request.body or '{}')
            if not isinstance(payload, dict):
                raise ValueError('Dados de câmera inválidos.')
            revision = TimelineRevisionService.update_camera(project, self.member, payload)
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewBrollView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id, broll_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        payload.pop('_editor_created_id', None)
        if ('split_at_ms' in payload or payload.get('duplicate')) and getattr(request, 'editor_operation_id', None):
            payload['_editor_created_id'] = f'broll-{request.editor_operation_id}'
        try:
            revision = TimelineRevisionService.mutate_broll(
                project, self.member, broll_id, payload,
                delete=bool(payload.get('delete')), restore=bool(payload.get('restore')),
            )
        except (ValueError, TypeError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        return preview_revision_response(project, self.member, revision, request=request)


class ExternalMediaProjectPreviewBrollAssetView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, asset_id):
        asset = get_object_or_404(ProjectBrollAsset, project__public_id=public_id, public_id=asset_id)
        selected = asset.preview_file if asset.media_type == ProjectBrollAsset.MediaType.VIDEO and asset.preview_status == ProjectBrollAsset.PreviewStatus.READY and asset.preview_file else asset.file
        if request.GET.get('thumbnail') == '1':
            return cached_preview_response(request, asset.project, 'broll_thumbnail', selected, version=asset.update_at.isoformat())
        if not ProjectService.file_exists(selected):
            raise Http404('O asset de B-roll não está mais disponível.')
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        return protected_file_response(
            request, selected, force_stream=request.GET.get('filmstrip') == '1' or request.GET.get('matte') == '1',
        )


class ExternalMediaProjectPreviewBrollUploadView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        form = ProjectBrollAssetForm(request.POST, request.FILES)
        if not form.is_valid():
            return JsonResponse({'error': ' '.join(error for errors in form.errors.values() for error in errors)}, status=400)
        block_ref = str(request.POST.get('block') or '')
        if block_ref.startswith('custom-'):
            custom_block = get_object_or_404(ProjectCustomBlock, project=project, pk=block_ref.removeprefix('custom-'))
            block = None
        elif not block_ref:
            block = custom_block = None
        else:
            block = get_object_or_404(MediaTemplateBlock, version=project.template_version, pk=block_ref)
            custom_block = None
        upload = form.cleaned_data['file']
        media_type = (
            ProjectBrollAsset.MediaType.VIDEO
            if Path(upload.name).suffix.lower() in VIDEO_EXTENSIONS
            else ProjectBrollAsset.MediaType.IMAGE
        )
        asset = form.save(commit=False)
        asset.project, asset.block, asset.custom_block = project, block, custom_block
        asset.media_type = media_type
        asset.original_filename, asset.file_size = upload.name, upload.size
        duration = form.cleaned_data.get('duration_seconds')
        asset.duration_ms = round(float(duration) * 1000) if duration is not None else None
        asset.preview_status = (
            ProjectBrollAsset.PreviewStatus.PENDING
            if media_type == ProjectBrollAsset.MediaType.VIDEO
            else ProjectBrollAsset.PreviewStatus.READY
        )
        asset.position = project.broll_assets.count() + 1
        asset.save()
        ExternalMediaProjectBrollUploadView._enqueue_preview(asset)
        try:
            revision = TimelineRevisionService.add_broll(
                project, self.member, asset, request.POST.get('start_ms') or 0,
            )
        except Exception:
            asset.file.delete(save=False)
            asset.delete()
            raise
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewSessionView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        payload = json.loads(request.body or '{}')
        session = TimelineRevisionService.session(project, self.member, project.current_timeline_revision)
        session.position_ms = max(0, int(payload.get('position_ms') or 0))
        session.filters = payload.get('filters') or session.filters
        session.ui_state = payload.get('ui_state') or session.ui_state
        session.last_seen_at = timezone.now()
        session.save(update_fields=['position_ms', 'filters', 'ui_state', 'last_seen_at', 'update_at'])
        return JsonResponse({'saved': True})


class ExternalMediaProjectPreviewHistoryView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    direction = 'undo'

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = TimelineRevisionService.navigate_history(project, self.member, self.direction)
        return preview_revision_response(project, self.member, revision)


class ExternalMediaProjectPreviewRedoView(ExternalMediaProjectPreviewHistoryView):
    direction = 'redo'


class ExternalMediaProjectPreviewApproveView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    eligible_statuses = {ExternalMediaProject.Status.AWAITING_REVIEW, ExternalMediaProject.Status.FINISHED}

    def before_preview_mutation(self, public_id):
        ExternalMediaProjectRenderView._reconcile_previous(public_id, self.eligible_statuses)

    def post(self, request, public_id):
        try:
            from website.external_media.video_enhancement import requested_intensity

            payload = json.loads(request.body) if request.content_type == 'application/json' else {}
            if not isinstance(payload, dict):
                raise ValueError('Opções de renderização inválidas.')
            return self._approve(public_id, intensity=requested_intensity(payload))
        except (RenderWorkflowError, ValueError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)

    @transaction.atomic
    def _approve(self, public_id, *, intensity=0):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_for_update(), public_id=public_id,
        )
        if project.status not in self.eligible_statuses:
            return JsonResponse({'error': 'Este projeto não está aguardando revisão.'}, status=409)
        current = project.current_timeline_revision
        if intensity and current and not current.timeline.get('clips'):
            return JsonResponse({'error': 'Adicione um clipe de vídeo para usar o aprimoramento com IA.'}, status=400)
        try:
            revision = TimelineRevisionService.approve(project, self.member)
        except ValueError as exc:
            return JsonResponse({'error': str(exc)}, status=400)
        ExternalMediaProjectRenderView._queue(
            project, 68, 'Renderização aprovada e adicionada à fila', intensity=intensity,
        )
        return JsonResponse({
            'approved_revision': revision.revision,
            'redirect_url': reverse('external_media_project_detail', kwargs={'public_id': project.public_id}),
        })


class ExternalMediaProjectStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status in {project.Status.PENDING, project.Status.ASSEMBLING, project.Status.PROCESSING}:
            try:
                if project.status == project.Status.PENDING and project.progress == 2 and not project.started_at:
                    refresh_queued_project_run(project)
                else:
                    from website.models.processing_costs import ProcessingRun
                    from website.processing_costs.on_demand import recover_one
                    run = ProcessingRun.objects.filter(project=project, operation__in=['project-run', 'project-render', 'review-render'],
                        created_at__gte=project.started_at or project.created_at).order_by('-created_at').first()
                    if run:
                        recover_one(project_id=project.pk, run_id=run.pk)
                        project.refresh_from_db()
            except Exception:
                logger.warning('project_status_recovery_unavailable', exc_info=False)
        elapsed_seconds, estimated_remaining_seconds, estimate_source = project_processing_estimate(project)
        steps = list(project.pipeline_steps.order_by('order', 'pk').values(
            'code', 'label', 'status', 'progress', 'message',
        ))
        response = JsonResponse({
            'status': project.status,
            'status_label': project.get_status_display(),
            'progress': project.progress,
            'current_step': project.current_step,
            'duration_label': project.stage_duration_label,
            'elapsed_seconds': elapsed_seconds,
            'estimated_remaining_seconds': estimated_remaining_seconds,
            'estimate_source': estimate_source,
            'steps': steps,
            'error': project.error_message,
            'is_terminal': project.status in {
                ExternalMediaProject.Status.DRAFT,
                ExternalMediaProject.Status.AWAITING_REVIEW,
                ExternalMediaProject.Status.FINISHED,
                ExternalMediaProject.Status.ERROR,
                ExternalMediaProject.Status.CANCELLED,
            },
            'detail_url': reverse('external_media_project_detail', kwargs={'public_id': project.public_id}),
        })
        # O navegador não pode reutilizar uma resposta antiga deste endpoint: ele é
        # consultado enquanto o worker atualiza o projeto em segundo plano.
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response


ACTIVE_VERSION_STATUSES = {
    ExternalMediaProject.Status.PENDING,
    ExternalMediaProject.Status.ASSEMBLING,
    ExternalMediaProject.Status.PROCESSING,
}


class ExternalMediaProjectVersionsView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if request.GET.get('choices') == '1':
            return JsonResponse({'versions': [
                {
                    'name': edition.edition_name,
                    'original': not edition.version_root_id,
                    'width': edition.edition_preset.width,
                    'height': edition.edition_preset.height,
                    'status': edition.get_status_display(),
                    'url': reverse(
                        'external_media_project_preview'
                        if edition.status in {edition.Status.AWAITING_REVIEW, edition.Status.FINISHED}
                        else 'external_media_project_detail',
                        args=[edition.public_id],
                    ),
                }
                for edition in versions_for(project)
            ]})
        if request.GET.get('reframe') == '1':
            from ..processing_costs.on_demand import recover_media_status
            from ..processing_costs.sync import TERMINAL
            from ..models.processing_costs import ProcessingRun
            from ..external_media.version_reframe import mark_fallback

            if project.configuration.get('smart_reframe_status') == 'pending':
                recover_media_status(project_id=project.pk, operation='version-reframe', primary_id=project.pk)
                last_run = ProcessingRun.objects.filter(project=project, operation='version-reframe').order_by('-pk').first()
                if last_run and (last_run.status in TERMINAL or last_run.dispatch_status == 'expired'):
                    mark_fallback(project.pk)
                project.refresh_from_db(fields=['configuration', 'editorial_version'])
            return JsonResponse({
                'status': project.configuration.get('smart_reframe_status'),
                'editorial_version': project.editorial_version,
            })
        return render(request, 'member/external_media/project_versions.html', self.media_context(
            project=project,
            editor_versions=versions_for(project),
            active_version_statuses=ACTIVE_VERSION_STATUSES,
            render_history=ExternalMediaJob.objects.filter(
                Q(processing_project=project) | Q(pk=project.render_job_id),
                status=ExternalMediaJob.Status.FINISHED,
            ).prefetch_related('assets').order_by('-created_at'),
        ))

    @transaction.atomic
    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            source = lock_version(project)
        except ExternalMediaProject.DoesNotExist as exc:
            raise Http404 from exc
        action = request.POST.get('action')
        name = request.POST.get('name', '').strip()
        if not name or len(name) > 180 or action not in {'rename', 'duplicate', 'adapt'}:
            return JsonResponse({'error': 'Informe um nome válido para a versão.'}, status=400)
        if source.status in ACTIVE_VERSION_STATUSES:
            return JsonResponse({'error': 'Aguarde o processamento desta versão.'}, status=409)
        expected = request.POST.get('editorial_version')
        if expected is not None and expected != str(source.editorial_version):
            return JsonResponse({'error': 'A edição mudou em outra sessão. Recarregue antes de continuar.'}, status=409)
        if action == 'rename':
            source.version_name = name
            source.save(update_fields=['version_name', 'update_at'])
            target = source
        else:
            if not source.current_timeline_revision_id:
                return JsonResponse({'error': 'Abra o editor da versão original primeiro.'}, status=409)
            dimensions = None
            preset = source.free_preset
            if action == 'adapt':
                try:
                    dimensions = parse_format(request.POST)
                except ValueError as exc:
                    return JsonResponse({'error': str(exc)}, status=400)
                preset = adapted_preset(source.edition_preset, *dimensions[:3])
            target = ExternalMediaProject.objects.create(
                name=source.name, version_name=name, version_root_id=source.version_group_id,
                version_origin=source.public_id, created_by=self.member,
                template_version_id=source.template_version_id, free_preset=preset,
            )
            duplicate_revision(
                source, target, source.current_timeline_revision, self.member,
                adapt=partial(adapt_snapshot, dimensions=dimensions) if dimensions else None,
            )
            if dimensions and request.POST.get('smart_reframe') == '1':
                target.configuration['smart_reframe_status'] = 'pending'
                target.save(update_fields=['configuration', 'update_at'])
                try:
                    enqueue_video_work('version-reframe', target.pk, target.current_timeline_revision_id)
                except RenderWorkflowError:
                    from ..external_media.version_reframe import mark_fallback
                    mark_fallback(target.pk)
        return JsonResponse({'url': reverse('external_media_project_preview', args=[target.public_id])})


class ExternalMediaProjectDuplicateView(ExternalMediaRequiredMixin, View):
    @transaction.atomic
    def post(self, request, public_id):
        source = get_object_or_404(ExternalMediaProject.objects.select_for_update(), public_id=public_id)
        duplicate = ExternalMediaProject.objects.create(
            name=f'Cópia de {source.name}',
            template_version=source.template_version,
            created_by=self.member,
            free_preset=source.free_preset,
            status=source.Status.AWAITING_REVIEW if source.is_free else source.Status.DRAFT,
            configuration=(
                {'automatic_captions': source.editor_settings.subtitles_enabled, 'source_language': source.editor_settings.original_language, 'caption_language': (source.configuration or {}).get('caption_language', 'pt'), 'bilingual_captions': (source.configuration or {}).get('bilingual_captions', False), 'proxy_pipeline': True}
                if source.is_free else dict(source.configuration)
            ),
        )
        if source.current_timeline_revision_id:
            duplicate_revision(source, duplicate, source.current_timeline_revision, self.member)
            messages.success(request, 'Projeto duplicado com a edição atual.')
        else:
            messages.success(request, 'Projeto duplicado. Os uploads começam vazios.')
        return redirect('external_media_project_detail', public_id=duplicate.public_id)


class ExternalMediaProjectPremiereExportView(ExternalMediaRequiredMixin, View):
    @transaction.atomic
    def post(self, request, public_id):
        project = get_object_or_404(
            ExternalMediaProject.objects.select_for_update(of=('self',)).select_related('render_job'), public_id=public_id,
        )
        if not project.render_job_id or project.status != ExternalMediaProject.Status.FINISHED:
            messages.error(request, 'Finalize o processamento antes de exportar para o Premiere.')
            return redirect('external_media_project_detail', public_id=public_id)
        expected = request.POST.get('editorial_version')
        if (expected is not None and expected != str(project.editorial_version)
                or project.preview_dirty
                or project.current_timeline_revision_id != project.approved_timeline_revision_id):
            messages.error(request, 'A edição mudou. Abra o editor e aprove a revisão atual antes de exportar.')
            return redirect('external_media_project_preview', public_id=public_id)
        revision = project.approved_timeline_revision
        revision_number = revision.revision if revision else None
        active = project.exports.exclude(status__in=[
            ExternalMediaProjectExport.Status.FINISHED,
            ExternalMediaProjectExport.Status.ERROR,
        ]).first()
        if active:
            messages.warning(request, 'Já existe uma exportação deste projeto em andamento.')
            return redirect('external_media_project_detail', public_id=public_id)
        previous = project.exports.order_by('-created_at').first()
        if previous and previous.status == ExternalMediaProjectExport.Status.ERROR:
            export = previous
            export.status = ExternalMediaProjectExport.Status.PREPARING
            export.progress = 2
            export.current_step = 'Nova tentativa adicionada à fila'
            export.error_message = ''
            export.compatibility = {}
            export.validation_report = {}
            export.timeline_revision = revision_number
            export.celery_task_id = ''
            export.started_at = None
            export.finished_at = None
            export.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'compatibility', 'timeline_revision',
                'validation_report', 'celery_task_id', 'started_at', 'finished_at', 'update_at',
            ])
        else:
            export = ExternalMediaProjectExport.objects.create(
                project=project,
                created_by=self.member,
                timeline_revision=revision_number,
                status=ExternalMediaProjectExport.Status.PREPARING,
                progress=2,
                current_step='Exportação adicionada à fila',
            )
        try:
            task_id = (
                enqueue_video_work('premiere-export', export.pk)
                if settings.RENDER_WORKFLOW_ENABLED else enqueue_video_work('premiere-export', export.pk)
            )
            export.celery_task_id = task_id or ''
            export.save(update_fields=['celery_task_id', 'update_at'])
            messages.success(request, 'A exportação editável foi iniciada em segundo plano.')
        except Exception:
            export.status = ExternalMediaProjectExport.Status.ERROR
            export.error_message = 'Não foi possível iniciar o processamento no Render Workflows.'
            export.save(update_fields=['status', 'error_message', 'update_at'])
        return redirect('external_media_project_detail', public_id=public_id)


class ExternalMediaProjectExportStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, export_public_id):
        item = get_object_or_404(
            ExternalMediaProjectExport, public_id=export_public_id, project__public_id=public_id,
        )
        if item.status not in {item.Status.FINISHED, item.Status.ERROR}:
            try:
                from website.processing_costs.on_demand import recover_media_status
                recover_media_status(project_id=item.project_id, operation='premiere-export', primary_id=item.pk)
                item.refresh_from_db()
            except Exception:
                logger.warning('export_status_recovery_unavailable', exc_info=False)
        return JsonResponse({
            'status': item.status,
            'status_label': item.get_status_display(),
            'progress': item.progress,
            'current_step': item.current_step,
            'duration_label': item.duration_label,
            'error': item.error_message,
            'is_terminal': item.status in {
                ExternalMediaProjectExport.Status.FINISHED,
                ExternalMediaProjectExport.Status.ERROR,
            },
        })


class ExternalMediaProjectExportDownloadView(ExternalMediaRequiredMixin, View):
    field_name = 'archive'

    def get(self, request, public_id, export_public_id):
        item = get_object_or_404(
            ExternalMediaProjectExport, public_id=export_public_id, project__public_id=public_id,
        )
        field = getattr(item, self.field_name)
        if not field:
            raise Http404('O arquivo desta exportação ainda não está disponível.')
        if self.field_name == 'archive':
            ExternalMediaProjectExport.objects.filter(pk=item.pk).update(
                download_count=F('download_count') + 1,
            )
        return protected_file_response(request, field)


class ExternalMediaProjectTimelineDownloadView(ExternalMediaProjectExportDownloadView):
    field_name = 'timeline_json'


class ExternalMediaDetailView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    @staticmethod
    def _can_retry_render(job):
        available_languages = set(job.subtitle_tracks.values_list('language', flat=True))
        return set(job.output_languages).issubset(available_languages)

    def get(self, request, public_id):
        job = get_object_or_404(
            ExternalMediaJob.objects.select_related('created_by', 'preset', 'subtitle_style')
            .prefetch_related('assets', 'subtitle_tracks'),
            public_id=public_id,
        )
        return render(request, 'member/external_media/detail.html', self.media_context(
            job=job,
            assets=job.assets.all(),
            can_retry_render=self._can_retry_render(job),
        ))


class ExternalMediaStatusView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(ExternalMediaJob, public_id=public_id)
        return JsonResponse({
            'status': job.status,
            'status_label': job.get_status_display(),
            'progress': job.progress,
            'current_step': job.current_step,
            'duration_label': job.duration_label,
            'error': job.error_message,
            'is_terminal': job.status in {
                ExternalMediaJob.Status.FINISHED,
                ExternalMediaJob.Status.ERROR,
                ExternalMediaJob.Status.CANCELLED,
            },
            'detail_url': reverse('external_media_detail', kwargs={'public_id': job.public_id}),
        })


class ExternalMediaEditorView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    editable_statuses = {
        ExternalMediaJob.Status.FINISHED,
        ExternalMediaJob.Status.ERROR,
    }

    def get_job(self, public_id):
        return get_object_or_404(
            ExternalMediaJob.objects.select_related(
                'preset',
                'subtitle_style',
                'translated_subtitle_style',
            ).prefetch_related('subtitle_tracks__cues'),
            public_id=public_id,
        )

    def get(self, request, public_id):
        job = self.get_job(public_id)
        if job.status not in self.editable_statuses:
            messages.warning(request, 'As legendas ainda não estão disponíveis para edição.')
            return redirect('external_media_detail', public_id=public_id)
        return render(request, 'member/external_media/editor.html', self.media_context(
            job=job,
            tracks=job.subtitle_tracks.all(),
        ))

    def post(self, request, public_id):
        job = self.get_job(public_id)
        if job.status not in self.editable_statuses:
            raise Http404
        cues = SubtitleCue.objects.filter(track__job=job)
        changed = []
        for cue in cues:
            key = f'cue_{cue.pk}'
            if key not in request.POST:
                continue
            text = request.POST[key].strip()
            if not text:
                messages.error(request, f'O bloco {cue.cue_index} não pode ficar vazio.')
                return redirect('external_media_editor', public_id=public_id)
            if cue.text != text:
                cue.text = text
                changed.append(cue)
        if changed:
            SubtitleCue.objects.bulk_update(changed, ['text'])
            changed_track_ids = {cue.track_id for cue in changed}
            for track in SubtitleTrack.objects.filter(pk__in=changed_track_ids):
                track.revision += 1
                track.human_reviewed = True
                track.subtitle_dirty = True
                track.save(update_fields=['revision', 'human_reviewed', 'subtitle_dirty', 'update_at'])
                SubtitleReviewService.ensure_revision_snapshot(
                    track, member=self.member, reason='Edição interna',
                )
                if track.is_source:
                    SubtitleTrack.objects.filter(job=job).exclude(pk=track.pk).update(
                        translation_status=SubtitleTrack.TranslationStatus.SOURCE_CHANGED,
                    )
        messages.success(request, 'Textos salvos. Aplique as alterações ao vídeo quando terminar a revisão.')
        return redirect('external_media_editor', public_id=public_id)


class ExternalMediaRenderView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        with transaction.atomic():
            job = get_object_or_404(
                ExternalMediaJob.objects.select_for_update(),
                public_id=public_id,
            )
            if job.status != ExternalMediaJob.Status.ERROR:
                messages.warning(request, 'Este processamento não está pronto para renderização.')
                return redirect('external_media_detail', public_id=public_id)
            job.status = ExternalMediaJob.Status.PENDING
            job.progress = 84
            job.current_step = 'Renderização adicionada à fila'
            job.error_message = ''
            job.started_at = timezone.now()
            job.finished_at = None
            job.save(update_fields=['status', 'progress', 'current_step', 'error_message', 'started_at', 'finished_at', 'update_at'])
            if settings.RENDER_WORKFLOW_ENABLED:
                self._enqueue(job.pk)
            else:
                transaction.on_commit(lambda: self._enqueue(job.pk))
        messages.success(request, 'Renderização iniciada em segundo plano.')
        return redirect('external_media_detail', public_id=public_id)

    @staticmethod
    def _enqueue(job_id):
        try:
            task_id = (
                enqueue_video_work('legacy-render', job_id)
                if settings.RENDER_WORKFLOW_ENABLED else enqueue_video_work('legacy-render', job_id)
            )
            ExternalMediaJob.objects.filter(pk=job_id).update(celery_task_id=task_id or '')
        except Exception:
            ExternalMediaJob.objects.filter(pk=job_id).update(
                status=ExternalMediaJob.Status.ERROR,
                current_step='Não foi possível acessar a fila de renderização',
                error_message='Configure o Render Workflows para processar vídeos.',
            )


class ExternalMediaRetryView(ExternalMediaRequiredMixin, View):
    def post(self, request, public_id):
        with transaction.atomic():
            job = get_object_or_404(
                ExternalMediaJob.objects.select_for_update(),
                public_id=public_id,
            )
            if job.status != ExternalMediaJob.Status.ERROR:
                messages.warning(request, 'Este processamento não está em erro no momento.')
                return redirect('external_media_detail', public_id=public_id)
            job.status = ExternalMediaJob.Status.PENDING
            job.progress = 5
            job.current_step = 'Processamento adicionado novamente à fila'
            job.error_message = ''
            job.save(update_fields=['status', 'progress', 'current_step', 'error_message', 'update_at'])
            if settings.RENDER_WORKFLOW_ENABLED:
                self._enqueue(job.pk)
            else:
                transaction.on_commit(lambda: self._enqueue(job.pk))
        messages.success(request, 'Processamento reenviado para a fila.')
        return redirect('external_media_detail', public_id=public_id)

    @staticmethod
    def _enqueue(job_id):
        try:
            task_id = (
                enqueue_video_work('legacy-prepare', job_id)
                if settings.RENDER_WORKFLOW_ENABLED else enqueue_video_work('legacy-prepare', job_id)
            )
            ExternalMediaJob.objects.filter(pk=job_id).update(celery_task_id=task_id or '')
        except Exception:
            ExternalMediaJob.objects.filter(pk=job_id).update(
                status=ExternalMediaJob.Status.ERROR,
                current_step='Não foi possível acessar a fila de processamento',
                error_message='Configure o Render Workflows para processar vídeos.',
            )


class ExternalMediaAssetDownloadView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id, asset_id):
        asset = get_object_or_404(MediaAsset, pk=asset_id, job__public_id=public_id)
        if request.GET.get('preview') != '1':
            MediaAsset.objects.filter(pk=asset.pk).update(download_count=F('download_count') + 1)
        return protected_file_response(
            request, asset.file, force_stream=request.GET.get('download') == '1',
        )


class ExternalMediaOriginalDownloadView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        job = get_object_or_404(ExternalMediaJob, public_id=public_id)
        return protected_file_response(request, job.original_video)


class ExternalMediaGlossaryView(ExternalMediaRequiredMixin, ExternalMediaContextMixin, View):
    def get(self, request):
        return render(request, 'member/external_media/glossary.html', self.media_context(
            form=GlossaryTermForm(),
            terms=GlossaryTerm.objects.filter(is_active=True),
        ))

    def post(self, request):
        form = GlossaryTermForm(request.POST)
        if form.is_valid():
            # Older glossary deletions were soft-deletes. Remove a matching
            # tombstone before inserting, so a user can recreate a term that was
            # deliberately deleted without tripping the database unique key.
            GlossaryTerm.all_objects.filter(
                source_language=form.cleaned_data['source_language'],
                target_language=form.cleaned_data['target_language'],
                source_text=form.cleaned_data['source_text'],
                deleted__isnull=False,
            ).delete(force_policy=HARD_DELETE)
            try:
                form.save()
            except IntegrityError:
                # The form catches normal duplicates. This protects against two
                # simultaneous submissions reaching the database at once.
                form.add_error(
                    'source_text',
                    'Este termo já existe para este par de idiomas. Edite ou remova o termo existente.',
                )
            else:
                messages.success(request, 'Termo adicionado ao glossário.')
                return redirect('external_media_glossary')
        return render(request, 'member/external_media/glossary.html', self.media_context(
            form=form,
            terms=GlossaryTerm.objects.filter(is_active=True),
        ))


class ExternalMediaGlossaryDeleteView(ExternalMediaRequiredMixin, View):
    def post(self, request, term_id):
        term = get_object_or_404(GlossaryTerm, pk=term_id)
        # Glossary terms have no processing history to preserve. A real delete
        # means the same language pair/term can be created again immediately.
        term.delete(force_policy=HARD_DELETE)
        messages.success(request, 'Termo removido do glossário.')
        return redirect('external_media_glossary')
