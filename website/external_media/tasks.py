from decimal import Decimal
from contextlib import contextmanager
import logging
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.core.files import File
from django.db import connection, transaction
from django.utils.text import slugify
from django.utils import timezone

from website.processing_costs.instrumentation import record_workflow_revision

from ..models.external_media import (
    ExternalMediaJob,
    ExternalMediaProject,
    ExternalMediaProjectExport,
    MediaTemplateVersion,
    ProjectBlockMedia,
    ProjectBrollAsset,
    SubtitleReviewEvent,
    SubtitleReviewSession,
    SubtitleTrack,
    SubtitleVideoVersion,
    SubtitleVideoVersionAsset,
    VideoMasteringJob,
    project_export_path,
)
from .audio_analysis import AudioAnalysisService
from .audio_mastering import AudioMasteringService, MasteringTarget
from .audio_muxing import AudioMuxingService
from .audio_validation import AudioValidationService
from .exceptions import ExternalMediaError
from .ffmpeg_runner import FFmpegRunner
from .media_input import media_input_factory
from .premiere_export import PremierePackageService, S3MultipartUploadWriter
from .services import ExternalMediaPipeline, ExternalMediaProjectPipeline, VideoAssemblyService
from .subtitle_reviews import SubtitleReviewService
from .timeline import InternalTimelineBuilder
from .workspace import JobWorkspace, MediaWorkspaceGarbageCollector


logger = logging.getLogger(__name__)


@shared_task(bind=True, name='external_media.analyze_source_take', max_retries=2,
             soft_time_limit=6600, time_limit=6900)
def analyze_source_take(self, media_id):
    from .take_suggestions import analyze_source
    try:
        analyze_source(media_id)
    except Exception as exc:
        if self.request.id:
            raise self.retry(exc=exc, countdown=60 * (self.request.retries + 1))
        raise


def enqueue_source_analysis(media_id):
    """Optional dispatch failures must never invalidate an upload preview."""
    from .render_workflow import enqueue_video_work
    item = ProjectBlockMedia.objects.select_related('project__template_version').filter(pk=media_id).first()
    if not item:
        return
    if item.project.is_free or item.editor_only:
        enabled = item.project.editor_settings.subtitles_enabled
    else:
        enabled = (
            settings.EXTERNAL_MEDIA_TAKE_SUGGESTIONS_ENABLED
            and item.project.template_version.upload_processing == MediaTemplateVersion.UploadProcessing.FULL
        )
    if not enabled:
        ProjectBlockMedia.objects.filter(pk=media_id).update(take_analysis_status='unavailable')
        return
    try:
        if settings.RENDER_WORKFLOW_ENABLED:
            enqueue_video_work('take-analysis', media_id)
        else:
            enqueue_video_work('take-analysis', media_id)
    except Exception:
        ProjectBlockMedia.objects.filter(pk=media_id).update(take_analysis_status='error')
        logger.exception('take_analysis_enqueue_failed media=%s', media_id)


@shared_task(name='external_media.recover_source_analysis')
def recover_source_analysis():
    """Recover expired leases after a killed worker; never backfill historical uploads."""
    from website.models import SourceTakeAnalysis
    from datetime import timedelta
    from django.db.models import Q

    eligible = Q(project__template_version__isnull=True, project__configuration__automatic_captions=True)
    eligible |= Q(project__template_version__subtitles_enabled=True, editor_only=True)
    if settings.EXTERNAL_MEDIA_TAKE_SUGGESTIONS_ENABLED:
        eligible |= Q(
            project__status='DRAFT', editor_only=False,
            project__template_version__upload_processing=MediaTemplateVersion.UploadProcessing.FULL,
        )
    cutoff = timezone.now() - timedelta(hours=2)
    # A worker may be killed while hashing, before it can associate a cache.
    for item_id in ProjectBlockMedia.objects.filter(
        eligible, preview_status='READY', take_analysis__isnull=True,
        take_analysis_status__in=['pending', 'running'], update_at__lt=cutoff,
    ).values_list('pk', flat=True)[:20]:
        if ProjectBlockMedia.objects.filter(pk=item_id, update_at__lt=cutoff).update(update_at=timezone.now()):
            enqueue_source_analysis(item_id)
    for cache_id in SourceTakeAnalysis.objects.filter(status='running', lease_until__lt=timezone.now()).values_list('pk', flat=True)[:20]:
        item = ProjectBlockMedia.objects.filter(eligible, take_analysis_id=cache_id).first()
        if not item:
            continue
        if SourceTakeAnalysis.objects.filter(pk=cache_id, status='running', lease_until__lt=timezone.now()).update(status='pending', lease=None, lease_until=None):
            enqueue_source_analysis(item.pk)


@shared_task(name='external_media.create_preview_artifact', autoretry_for=())
def create_preview_artifact(artifact_id, lease):
    from .preview_artifacts import PreviewArtifactService
    PreviewArtifactService.build(artifact_id, lease)


@shared_task(name='external_media.create_timeline_thumbnail', autoretry_for=())
def create_timeline_thumbnail(proxy_id, token):
    from .thumbnails import TimelineThumbnailService
    TimelineThumbnailService.build(proxy_id, token)


@shared_task(bind=True, autoretry_for=(), name='external_media.prepare_subtitles')
def prepare_external_media(self, job_id):
    ExternalMediaPipeline().prepare_subtitles(job_id)


@shared_task(bind=True, autoretry_for=(), name='external_media.render_outputs')
def render_external_media(self, job_id):
    ExternalMediaPipeline().render_outputs(job_id)


@shared_task(name='external_media.cleanup_render_checkpoints')
def cleanup_render_checkpoints():
    from io import StringIO
    from django.core.management import call_command
    output = StringIO()
    call_command('cleanup_render_checkpoints', apply=True, stdout=output)
    return output.getvalue().splitlines()[-1:]


@shared_task(name='external_media.cleanup_workspaces')
def cleanup_external_media_workspaces():
    """Safety net for scratch directories left by interrupted workers."""
    return MediaWorkspaceGarbageCollector.collect()


@shared_task(bind=True, autoretry_for=(), name='external_media.run_project')
def run_external_media_project(self, project_id):
    with _project_execution_lock(project_id) as acquired:
        if not acquired:
            return {'skipped': True, 'reason': 'project-already-processing'}
        if not _execution_is_current(project_id, self.request.id):
            return {'skipped': True, 'reason': 'stale-execution'}
        ExternalMediaProjectPipeline().run(project_id)


@shared_task(bind=True, autoretry_for=(), name='external_media.create_project_preview')
def create_project_preview(self, media_id):
    try:
        item = ProjectBlockMedia.objects.get(pk=media_id)
    except ProjectBlockMedia.DoesNotExist:
        # The upload may have been removed while its preview job was queued.
        return {'skipped': True, 'reason': 'media-deleted'}
    item.preview_status = ProjectBlockMedia.PreviewStatus.PENDING
    item.preview_error = ''
    item.save(update_fields=['preview_status', 'preview_error', 'update_at'])
    try:
        from .preview import ProjectProxyService
        from .source_proxies import SharedSourceProxyService
        shared = SharedSourceProxyService.resolve(item.file, ProjectProxyService._profile(item.project), item.pk, project_id=item.project_id, operation='project-preview')
        item.preview_file.name = shared.file.name
        item.duration_ms = shared.source_duration_ms
        # Dashboard thumbnail remains an independent auxiliary asset.
        try:
            media_input = media_input_factory(item.file)
            with JobWorkspace(item.pk, 'upload-thumbnail',
                              estimated_bytes=media_input.workspace_estimate()) as workspace:
                thumbnail = workspace.file('frames', 'dashboard.jpg')
                FFmpegRunner().run([
                    settings.FFMPEG_BINARY, '-y', '-ss', '1',
                    '-i', FFmpegRunner.input_arg(media_input.get_ffmpeg_input()), '-frames:v', '1',
                    '-vf', 'scale=640:-2', '-q:v', '3', str(thumbnail),
                ])
                if thumbnail.exists() and thumbnail.stat().st_size:
                    with thumbnail.open('rb') as handle:
                        item.thumbnail.save('dashboard.jpg', File(handle), save=False)
        except Exception:
            logger.warning('project_media_thumbnail_failed media=%s', item.pk, exc_info=True)
        item.preview_status = ProjectBlockMedia.PreviewStatus.READY
        item.preview_error = ''
        item.save(update_fields=['preview_file', 'thumbnail', 'duration_ms', 'preview_status', 'preview_error', 'update_at'])
    except Exception as exc:
        item.preview_status = ProjectBlockMedia.PreviewStatus.ERROR
        item.preview_error = str(exc)[:255]
        item.save(update_fields=['preview_status', 'preview_error', 'update_at'])
        raise


@shared_task(bind=True, autoretry_for=(), name='external_media.create_timeline_review_proxy')
def create_timeline_review_proxy(self, project_id, revision_id):
    """Discard jobs queued by older deployments without invoking FFmpeg."""
    return {'status': 'SKIPPED', 'reason': 'source-only-review', 'revision_id': revision_id}


@shared_task(bind=True, autoretry_for=(), name='external_media.create_project_broll_preview')
def create_project_broll_preview(self, asset_id):
    """Create a browser-compatible proxy for a video B-roll asset."""
    try:
        asset = ProjectBrollAsset.objects.get(pk=asset_id)
    except ProjectBrollAsset.DoesNotExist:
        return {'skipped': True, 'reason': 'broll-deleted'}
    if asset.media_type != ProjectBrollAsset.MediaType.VIDEO:
        return {'skipped': True, 'reason': 'broll-is-image'}
    asset.preview_status = ProjectBrollAsset.PreviewStatus.PENDING
    asset.preview_error = ''
    asset.save(update_fields=['preview_status', 'preview_error', 'update_at'])
    try:
        from .preview import ProjectProxyService
        from .source_proxies import SharedSourceProxyService
        from .alpha_video import encode_alpha_preview, video_alpha
        from .media_input import media_input_factory

        profile = ProjectProxyService._profile(asset.project)
        media = media_input_factory(asset.file)
        source = media.get_ffmpeg_input()
        assembly = VideoAssemblyService()
        has_alpha, decoder = video_alpha(assembly.runner, source)
        if has_alpha:
            with JobWorkspace(asset.pk, 'broll-alpha-preview',
                              estimated_bytes=media.workspace_estimate(needs_proxy=True)) as workspace:
                output = workspace.path / 'preview.webm'
                encode_alpha_preview(assembly.runner, source, output, profile.max_width, decoder)
                asset.duration_ms = assembly._duration_ms(source)
                with output.open('rb') as handle:
                    asset.preview_file.save(output.name, File(handle), save=False)
        else:
            shared = SharedSourceProxyService.resolve(asset.file, profile, asset.pk, project_id=asset.project_id, operation='broll-preview')
            asset.preview_file.name = shared.file.name
            asset.duration_ms = shared.source_duration_ms
        asset.preview_status = ProjectBrollAsset.PreviewStatus.READY
        asset.preview_error = ''
        asset.save(update_fields=['preview_file', 'preview_status', 'preview_error', 'duration_ms', 'update_at'])
    except Exception as exc:
        asset.preview_status = ProjectBrollAsset.PreviewStatus.ERROR
        asset.preview_error = str(exc)[:255]
        asset.save(update_fields=['preview_status', 'preview_error', 'update_at'])
        raise


@shared_task(bind=True, autoretry_for=(), name='external_media.create_subtitle_review_preview')
def create_subtitle_review_preview(self, session_id):
    session = SubtitleReviewSession.objects.select_related('job').get(pk=session_id)
    source_file = session.job.original_video
    media_input = media_input_factory(source_file)
    with JobWorkspace(
        session.pk,
        'subtitle-review-preview',
        estimated_bytes=media_input.workspace_estimate(needs_proxy=True),
    ) as workspace:
        preview = workspace.file('proxy', 'preview.mp4')
        VideoAssemblyService().create_proxy(media_input.get_ffmpeg_input(), preview)
        with preview.open('rb') as handle:
            session.preview_file.save('preview.mp4', File(handle), save=False)
        session.save(update_fields=['preview_file', 'update_at'])


@shared_task(bind=True, autoretry_for=(), name='external_media.render_reviewed_subtitles')
def render_reviewed_subtitles(self, project_id, review_session_id=None):
    with _project_execution_lock(project_id) as acquired:
        if not acquired:
            return {'skipped': True, 'reason': 'project-already-processing'}
        if not _execution_is_current(project_id, self.request.id):
            return {'skipped': True, 'reason': 'stale-execution'}
        project = ExternalMediaProject.objects.select_related('render_job').get(pk=project_id)
        job = project.render_job
        if not job:
            raise ExternalMediaError('O projeto ainda não possui um vídeo preparado.')
        try:
            project.status = ExternalMediaProject.Status.PROCESSING
            project.progress = 86
            project.current_step = 'Aplicando as legendas revisadas'
            project.error_message = ''
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'error_message', 'update_at',
            ])
            ExternalMediaPipeline().render_outputs(job.pk)
            SubtitleTrack.objects.filter(job=job).update(subtitle_dirty=False)
            session = SubtitleReviewSession.objects.filter(pk=review_session_id).first()
            video_version = SubtitleVideoVersion.objects.create(
                project=project,
                job=job,
                version=SubtitleReviewService.next_video_version(project),
                subtitle_revisions={
                    track.language: track.revision
                    for track in SubtitleTrack.objects.filter(job=job)
                },
                review_session=session,
            )
            for asset in job.assets.all():
                version_asset = SubtitleVideoVersionAsset(
                    version=video_version,
                    kind=asset.kind,
                    language=asset.language,
                    file_size=asset.file_size,
                )
                with asset.file.open('rb') as source:
                    version_asset.file.save(Path(asset.file.name).name, File(source), save=False)
                version_asset.save()
            project.status = ExternalMediaProject.Status.FINISHED
            project.progress = 100
            project.current_step = 'Vídeo atualizado'
            project.finished_at = timezone.now()
            project.save(update_fields=[
                'status', 'progress', 'current_step', 'finished_at', 'update_at',
            ])
            if session:
                SubtitleReviewEvent.objects.create(
                    session=session,
                    event='RENDER_COMPLETED',
                    details={'video_version': video_version.version},
                )
        except Exception as exc:
            project.status = ExternalMediaProject.Status.ERROR
            project.current_step = 'Não foi possível atualizar o vídeo'
            project.error_message = str(exc)
            project.save(update_fields=[
                'status', 'current_step', 'error_message', 'update_at',
            ])
            raise


@shared_task(bind=True, autoretry_for=(), name='external_media.render_project')
def render_external_media_project(self, project_id):
    with _project_execution_lock(project_id) as acquired:
        if not acquired:
            return {'skipped': True, 'reason': 'project-already-processing'}
        if not _execution_is_current(project_id, self.request.id):
            return {'skipped': True, 'reason': 'stale-execution'}
        ExternalMediaProjectPipeline().render(project_id)


@contextmanager
def _project_execution_lock(project_id):
    """Serialize a project across workers; PostgreSQL releases this lock on crashes."""
    if connection.vendor != 'postgresql':
        yield True
        return
    namespace = settings.EXTERNAL_MEDIA_TASK_LOCK_NAMESPACE
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', [namespace, int(project_id)])
        acquired = bool(cursor.fetchone()[0])
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', [namespace, int(project_id)])


def _execution_is_current(project_id, task_id):
    project = ExternalMediaProject.objects.only('status', 'celery_task_id').get(pk=project_id)
    if task_id and project.celery_task_id and str(task_id) != project.celery_task_id:
        return False
    return project.status not in {
        ExternalMediaProject.Status.FINISHED,
        ExternalMediaProject.Status.CANCELLED,
    }


def _mastering_failure(job_id, exc):
    VideoMasteringJob.objects.filter(pk=job_id).update(
        status=VideoMasteringJob.Status.ERROR,
        error_message=str(exc) or 'Não foi possível processar o áudio deste vídeo.',
        current_step='Processamento interrompido',
        finished_at=timezone.now(),
    )


def _extract_audio(runner, video_path, audio_path):
    runner.run([
        settings.FFMPEG_BINARY, '-y', '-i', FFmpegRunner.input_arg(video_path), '-vn',
        '-ac', '2', '-ar', '48000', '-c:a', 'pcm_s24le', str(audio_path),
    ])


@shared_task(bind=True, autoretry_for=(), name='external_media.analyze_video_mastering')
def analyze_video_mastering(self, job_id):
    try:
        job = VideoMasteringJob.objects.get(pk=job_id)
        job.status = VideoMasteringJob.Status.ANALYZING
        job.progress = 10
        job.current_step = 'Extraindo e analisando o áudio'
        job.started_at = job.started_at or timezone.now()
        job.error_message = ''
        job.save(update_fields=['status', 'progress', 'current_step', 'started_at', 'error_message', 'update_at'])
        media_input = media_input_factory(job.original_video)
        with JobWorkspace(
            job.public_id,
            'mastering-analysis',
            estimated_bytes=media_input.workspace_estimate(),
        ) as workspace:
            audio = workspace.file('audio', 'audio_extracted.wav')
            runner = FFmpegRunner()
            _extract_audio(runner, media_input.get_ffmpeg_input(), audio)
            metrics = AudioAnalysisService(runner).analyze(audio)
        job.input_metrics = metrics
        job.input_lufs = _decimal_or_none(metrics.get('integrated_lufs'))
        job.input_true_peak = _decimal_or_none(metrics.get('true_peak_dbtp'))
        job.status = VideoMasteringJob.Status.READY
        job.progress = 25
        job.current_step = 'Análise concluída. Selecione um perfil.'
        job.save(update_fields=[
            'input_metrics', 'input_lufs', 'input_true_peak', 'status', 'progress',
            'current_step', 'update_at',
        ])
    except Exception as exc:
        _mastering_failure(job_id, exc)
        raise


@shared_task(bind=True, autoretry_for=(), name='external_media.master_video')
def master_video(self, job_id):
    try:
        job = VideoMasteringJob.objects.select_related('mastering_profile').get(pk=job_id)
        if not job.mastering_profile:
            raise ValueError('Selecione um perfil de masterização.')
        profile = job.mastering_profile
        job.status = VideoMasteringJob.Status.MASTERING
        job.progress = 38
        job.current_step = 'Masterizando o mix final'
        job.started_at = timezone.now()
        job.finished_at = None
        job.error_message = ''
        job.save(update_fields=['status', 'progress', 'current_step', 'started_at', 'finished_at', 'error_message', 'update_at'])
        media_input = media_input_factory(job.original_video)
        with JobWorkspace(
            job.public_id,
            'mastering',
            estimated_bytes=media_input.workspace_estimate(),
        ) as workspace:
            extracted = workspace.file('audio', 'audio_extracted.wav')
            mastered = workspace.file('audio', 'audio_mastered.wav')
            output = workspace.file('output', 'video_mastered.mp4')
            runner = FFmpegRunner()
            source = media_input.get_ffmpeg_input()
            _extract_audio(runner, source, extracted)
            result = AudioMasteringService(runner).master_audio(
                extracted, mastered, MasteringTarget.from_profile(profile),
            )
            VideoMasteringJob.objects.filter(pk=job.pk).update(
                status=VideoMasteringJob.Status.VALIDATING,
                progress=70,
                current_step='Validando loudness e true peak',
            )
            output_metrics = AudioValidationService(AudioAnalysisService(runner)).validate(mastered, profile)
            if not output_metrics.get('integrity_ok'):
                raise ExternalMediaError('O áudio masterizado não passou na validação de integridade.')
            if not output_metrics.get('true_peak_compliant'):
                raise ExternalMediaError('O resultado excedeu o limite de True Peak do perfil.')
            VideoMasteringJob.objects.filter(pk=job.pk).update(
                status=VideoMasteringJob.Status.MUXING,
                progress=86,
                current_step='Substituindo o áudio sem recomprimir a imagem',
            )
            mux_result = AudioMuxingService(runner).mux(source, mastered, output)
            if job.output_video:
                job.output_video.delete(save=False)
            with output.open('rb') as handle:
                job.output_video.save('mastered.mp4', File(handle), save=False)
        master_metrics = result.metrics
        job.output_metrics = output_metrics
        job.output_lufs = _decimal_or_none(output_metrics.get('integrated_lufs'))
        job.output_true_peak = _decimal_or_none(output_metrics.get('true_peak_dbtp'))
        job.gain_applied = _decimal_or_none(master_metrics.get('gain_applied_db'))
        job.limiter_gain_reduction = _decimal_or_none(master_metrics.get('limiter_gain_reduction_db'))
        job.video_reencoded = mux_result.video_reencoded
        job.status = VideoMasteringJob.Status.FINISHED
        job.progress = 100
        job.current_step = 'Masterização concluída'
        job.finished_at = timezone.now()
        job.save(update_fields=[
            'output_video', 'output_metrics', 'output_lufs', 'output_true_peak',
            'gain_applied', 'limiter_gain_reduction',
            'video_reencoded', 'status', 'progress', 'current_step', 'finished_at', 'update_at',
        ])
    except Exception as exc:
        _mastering_failure(job_id, exc)
        raise


def _decimal_or_none(value):
    return Decimal(str(value)) if value is not None else None


def _premiere_archive_filename(project):
    stem = slugify(project.name)[:120]
    if not stem:
        stem = f'projeto-{str(project.public_id).split("-")[0]}'
    return f'{stem}-premiere.zip'


@shared_task(bind=True, autoretry_for=(), name='external_media.export_premiere_project')
def export_premiere_project(self, export_id):
    export = ExternalMediaProjectExport.objects.select_related(
        'project__created_by',
        'project__template_version__template',
        'project__template_version__preset',
        'project__template_version__background_music',
        'project__template_version__mastering_profile',
        'project__render_job__subtitle_style',
        'project__render_job__translated_subtitle_style',
        'project__approved_timeline_revision',
    ).get(pk=export_id)

    def progress(status, percent, label):
        ExternalMediaProjectExport.objects.filter(pk=export.pk).update(
            status=status, progress=percent, current_step=label,
        )

    try:
        project = export.project
        revision = project.approved_timeline_revision
        if (project.preview_dirty or project.current_timeline_revision_id != project.approved_timeline_revision_id
                or export.timeline_revision is not None and (revision is None or revision.revision != export.timeline_revision)):
            raise ValueError('A revisão aprovada mudou antes da exportação. Solicite uma nova exportação.')
        record_workflow_revision(revision)
        version = project.editorial_version
        export.status = ExternalMediaProjectExport.Status.PREPARING
        export.progress = 5
        export.current_step = 'Preparando exportação editável'
        export.started_at = timezone.now()
        export.finished_at = None
        export.error_message = ''
        export.save(update_fields=[
            'status', 'progress', 'current_step', 'started_at', 'finished_at',
            'error_message', 'update_at',
        ])
        # Delete an earlier retry's objects before creating the replacement at
        # the same deterministic S3 key. Deleting afterwards would remove the
        # newly completed multipart archive.
        if export.archive:
            export.archive.delete(save=False)
            export.archive.name = ''
        if export.timeline_json:
            export.timeline_json.delete(save=False)
            export.timeline_json.name = ''
        with JobWorkspace(export.public_id, 'premiere-export') as workspace:
            package_root = workspace.path / 'package'
            archive_filename = _premiere_archive_filename(export.project)
            archive_writer = None
            if settings.USE_S3:
                archive_writer = S3MultipartUploadWriter(
                    export.archive.storage, project_export_path(export, archive_filename),
                )
                output_zip = archive_writer
            else:
                output_zip = workspace.file('output', archive_filename)
            progress(
                ExternalMediaProjectExport.Status.BUILDING_TIMELINE,
                18,
                'Construindo timeline a partir dos arquivos originais',
            )
            try:
                timeline, report, timeline_path, archive_path = PremierePackageService().build(
                    export.project,
                    package_root,
                    output_zip,
                    InternalTimelineBuilder(),
                    progress=progress,
                )
                if not ExternalMediaProject.objects.filter(pk=project.pk, editorial_version=version).exists():
                    raise ValueError('A edição mudou durante a exportação. Solicite uma nova exportação.')
                if archive_writer:
                    archive_writer.complete()
            except Exception:
                if archive_writer:
                    archive_writer.abort()
                raise
            if archive_writer:
                # The multipart upload already used the final FieldFile key.
                export.archive.name = archive_writer.name
            else:
                with archive_path.open('rb') as handle:
                    export.archive.save(archive_filename, File(handle), save=False)
            with timeline_path.open('rb') as handle:
                export.timeline_json.save('timeline.json', File(handle), save=False)
        export.compatibility = timeline.get('compatibility') or {}
        export.validation_report = report
        export.timeline_revision = timeline.get('timeline_revision')
        export.status = ExternalMediaProjectExport.Status.FINISHED
        export.progress = 100
        export.current_step = 'Projeto editável pronto'
        export.finished_at = timezone.now()
        with transaction.atomic():
            current = ExternalMediaProject.objects.select_for_update().only('editorial_version').get(pk=project.pk)
            if current.editorial_version != version:
                raise ValueError('A edição mudou durante a exportação. Solicite uma nova exportação.')
            export.save(update_fields=[
                'archive', 'timeline_json', 'compatibility', 'validation_report', 'timeline_revision', 'status',
                'progress', 'current_step', 'finished_at', 'update_at',
            ])
    except Exception as exc:
        ExternalMediaProjectExport.objects.filter(pk=export_id).update(
            status=ExternalMediaProjectExport.Status.ERROR,
            current_step='Exportação interrompida',
            error_message=str(exc) or 'Não foi possível criar o pacote para o Premiere.',
            finished_at=timezone.now(),
        )
        raise


@shared_task(name='external_media.sync_processing_costs')
def sync_processing_costs():
    from website.processing_costs.currency import refresh_currency_quote
    from website.processing_costs.sync import sync_pending
    refresh_currency_quote()
    return sync_pending()


@shared_task(name='external_media.process_local_segmentation', autoretry_for=(), time_limit=310)
def process_local_segmentation(reservation_id, intent_id):
    if not settings.PERSON_SEGMENTATION_LOCAL_ENABLED or settings.USE_S3 or settings.RENDER_WORKFLOW_ENABLED:
        return
    from .segmentation_worker import run_segmentation
    from website.models.processing_costs import ProcessingRun

    try:
        result = run_segmentation(reservation_id, intent_id)
    except Exception:
        ProcessingRun.objects.filter(intent_id=intent_id, provider='local').update(
            status='failed', finished_at=timezone.now(),
        )
        raise
    if result.get('status') == 'ready':
        ProcessingRun.objects.filter(intent_id=intent_id, provider='local').update(
            status='completed', finished_at=timezone.now(),
        )
    return result


@shared_task(name='external_media.recover_render_dispatches')
def recover_render_dispatches(run_id=None):
    from website.processing_costs.dispatch import dispatch_intent, recover_pending
    if run_id is not None:
        return dispatch_intent(run_id)
    return recover_pending()


@shared_task(name='external_media.evaluate_processing_alerts')
def evaluate_processing_alerts():
    from website.processing_costs.alerts import evaluate_alerts
    return evaluate_alerts()



@shared_task(name='external_media.import_stock_media', soft_time_limit=6600, time_limit=6900)
def import_stock_media(job_id, attempt=1):
    from .stock.imports import run_import

    run_import(job_id, int(attempt))


@shared_task(name='external_media.youtube_audio', soft_time_limit=600, time_limit=660)
def youtube_audio(job_id, phase):
    from .youtube_import import run
    run(job_id, phase)
