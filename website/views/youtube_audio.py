"""Editor-only endpoints for explicitly authorised YouTube audio imports."""
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views import View

from website.external_media.stock.imports import EDITABLE
from website.external_media.youtube_urls import InvalidYouTubeURL, canonical_video_url
from website.models.external_media import ExternalMediaProject, YouTubeAudioImport
from .mixins import ExternalMediaRequiredMixin

logger = logging.getLogger(__name__)


def dispatch(job_id, phase):
    try:
        if settings.RENDER_WORKFLOW_ENABLED:
            from website.external_media.render_workflow import enqueue_video_work
            enqueue_video_work('youtube-info' if phase == 'info' else 'youtube-import', job_id)
        else:
            from website.external_media.tasks import youtube_audio
            youtube_audio.delay(job_id, phase)
    except Exception:
        logger.exception('youtube_audio_dispatch_failed job=%s', job_id)
        YouTubeAudioImport.objects.filter(pk=job_id, status__in=['queued_info', 'queued_import']).update(
            status='error', error='Não foi possível iniciar o processamento.', updated_at=timezone.now())


def describe(job):
    return {'id': job.pk, 'status': job.status, 'metadata': job.metadata, 'error': job.error,
            'track': {'id': job.track_id, 'name': job.track.name, 'category': job.track.category,
                      'tempo': job.track.tempo} if job.track_id else None}


class YouTubeAudioView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        jobs = YouTubeAudioImport.objects.filter(project=project, member=self.member)
        jobs.filter(status__in=['queued_info', 'consulting', 'queued_import', 'downloading', 'processing', 'saving'], updated_at__lt=timezone.now() - timedelta(minutes=30)).update(status='error', error='A importação expirou. Consulte o link novamente.')
        jobs = jobs.select_related('track').order_by('-pk')[:15]
        response = JsonResponse({'imports': [describe(job) for job in jobs]})
        response['Cache-Control'] = 'private, no-store'
        return response

    def post(self, request, public_id):
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Solicitação inválida.'}, status=400)
        with transaction.atomic():
            project = get_object_or_404(ExternalMediaProject.objects.select_for_update(), public_id=public_id)
            if project.status not in EDITABLE:
                return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
            if payload.get('action') == 'confirm':
                if payload.get('authorized') is not True:
                    return JsonResponse({'error': 'Confirme que possui autorização para baixar e utilizar o áudio.'}, status=400)
                try:
                    job_id = int(payload.get('id'))
                except (ValueError, TypeError):
                    return JsonResponse({'error': 'Solicitação inválida.'}, status=400)
                job = get_object_or_404(YouTubeAudioImport.objects.select_for_update(), pk=job_id, project=project, member=self.member)
                if job.status != 'awaiting_confirmation':
                    return JsonResponse({'error': 'Esta importação não está aguardando confirmação.'}, status=409)
                if YouTubeAudioImport.objects.filter(project=project, member=self.member, status__in=['queued_info', 'consulting', 'queued_import', 'downloading', 'processing', 'saving']).count() >= 2:
                    return JsonResponse({'error': 'Aguarde as importações em andamento.'}, status=429)
                job.status, job.error = 'queued_import', ''
                job.save(update_fields=['status', 'error', 'updated_at'])
                transaction.on_commit(lambda: dispatch(job.pk, 'import'))
            else:
                try:
                    video_id, _ = canonical_video_url(payload.get('url'))
                except InvalidYouTubeURL as error:
                    return JsonResponse({'error': str(error)}, status=400)
                if YouTubeAudioImport.objects.filter(project=project, member=self.member, status__in=['queued_info', 'consulting', 'queued_import', 'downloading', 'processing', 'saving']).count() >= 2:
                    return JsonResponse({'error': 'Aguarde as importações em andamento.'}, status=429)
                job = YouTubeAudioImport.objects.create(project=project, member=self.member, video_id=video_id, status='queued_info')
                transaction.on_commit(lambda: dispatch(job.pk, 'info'))
        return JsonResponse({'import': describe(job)}, status=202)
