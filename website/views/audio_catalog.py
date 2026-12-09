"""Authenticated search for the editor's external audio catalog."""
import json
import re
import uuid

from django.core import signing
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views import View

from website.external_media.audio_catalog.search import SearchError, configured, search
from website.models.external_media import ExternalMediaProject, StockImport
from website.external_media.stock.imports import EDITABLE
from .external_media import preview_revision_response
from .mixins import ExternalMediaRequiredMixin
from .stock_media import ACTIVE, describe, dispatch, expire_imports


class AudioCatalogSearchView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            result = search(request.GET.get('q', ''), request.GET.get('provider', ''),
                            request.GET.get('kind', ''), member_id=self.member.pk,
                            cursor=request.GET.get('cursor', ''))
        except SearchError as error:
            return JsonResponse({'error': str(error)}, status=400)
        response = JsonResponse(result)
        response['Cache-Control'] = 'private, no-store'
        return response


class AudioCatalogImportView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        jobs = StockImport.objects.filter(project=project, member=self.member, kind='audio')
        expire_imports(jobs)
        job = jobs.filter(status__in=ACTIVE).order_by('-pk').first() or jobs.order_by('-pk').first()
        if not job:
            return JsonResponse({'imports': []})
        payload = {'imports': [describe(job)]}
        if job.status == StockImport.State.READY and project.current_timeline_revision:
            return preview_revision_response(project, self.member, project.current_timeline_revision, editorial_version=project.editorial_version, **payload)
        return JsonResponse(payload)

    def post(self, request, public_id):
        try:
            data = json.loads(request.body)
            request_id = uuid.UUID(data['request_id'])
            retry = data.get('action') == 'retry'
            if not retry:
                provider, identifier, member_id = signing.loads(data['asset'], salt='audio-catalog-v1', max_age=86400)
                if member_id != self.member.pk or not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', identifier):
                    raise ValueError
                if provider not in configured() or data.get('license_confirmed') is not True:
                    raise ValueError
                position = max(0, min(86400000, int(data['position_ms'])))
        except (signing.BadSignature, KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return JsonResponse({'error': 'Resultado inválido ou expirado. Pesquise novamente e confirme a licença.'}, status=400)

        with transaction.atomic():
            project = get_object_or_404(ExternalMediaProject.objects.select_for_update(), public_id=public_id)
            if project.status not in EDITABLE:
                return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
            jobs = StockImport.objects.filter(project=project, member=self.member, kind='audio')
            expire_imports(jobs)
            job = jobs.filter(request_id=request_id).first()
            if job and (not retry or job.status != StockImport.State.ERROR):
                return JsonResponse({'import': describe(job)}, status=202)
            if jobs.filter(status__in=ACTIVE).exists():
                return JsonResponse({'error': 'Já há um áudio sendo importado neste projeto.'}, status=409)
            if retry:
                if not job:
                    return JsonResponse({'error': 'Importação não encontrada.'}, status=404)
                job.status, job.stage, job.error, job.progress = StockImport.State.QUEUED, '', '', 0
                job.attempt += 1
                job.save(update_fields=['status', 'stage', 'error', 'progress', 'attempt', 'updated_at'])
            else:
                job = jobs.create(project=project, member=self.member, request_id=request_id,
                                  kind='audio', target='audio', provider=provider, external_id=identifier, position_ms=position)
            transaction.on_commit(lambda: dispatch(job.pk, job.attempt))
        return JsonResponse({'import': describe(job)}, status=202)
