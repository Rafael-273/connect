"""Editor entry points for the same stock service a future agent can call."""
import json
import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from ..external_media.editor_persistence import PreviewMutationMixin
from ..external_media.preview import TimelineRevisionService
from ..external_media.stock.imports import EDITABLE
from ..external_media.stock.providers import StockError, configured
from ..external_media.stock.search import Search, integer, read_ticket, resolve, search_media
from ..models.external_media import ExternalMediaProject, ProjectBrollAsset, StockImport
from .external_media import preview_revision_response
from .mixins import ExternalMediaRequiredMixin

logger = logging.getLogger(__name__)
ACTIVE = (StockImport.State.QUEUED, StockImport.State.RUNNING)


class StockSearchView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            data = search_media(Search.parse(request.GET), member_id=self.member.pk, cursor=request.GET.get('cursor', ''))
        except StockError as error:
            return JsonResponse({'error': str(error)}, status=400)
        response = JsonResponse(data)
        response['Cache-Control'] = 'private, no-store'
        return response


class StockPreviewView(ExternalMediaRequiredMixin, View):
    def get(self, request, public_id):
        get_object_or_404(ExternalMediaProject, public_id=public_id)
        try:
            token = request.GET.get('asset', '')
            _, item = resolve(*read_ticket(token), preview_only=True)
            if not item.preview:
                raise StockError('Este fornecedor não retornou uma prévia para o vídeo.')
        except StockError as error:
            return JsonResponse({'error': str(error)}, status=400)
        response = JsonResponse({'preview': item.preview})
        response['Cache-Control'] = 'private, no-store'
        return response


def dispatch(job_id, attempt):
    try:
        if settings.RENDER_WORKFLOW_ENABLED:
            from ..external_media.render_workflow import enqueue_video_work
            enqueue_video_work('stock-import', job_id, attempt)
        else:
            from ..external_media.tasks import import_stock_media
            import_stock_media.delay(job_id, attempt)
    except Exception:
        logger.exception('stock_import_dispatch_failed job=%s', job_id)
        StockImport.objects.filter(pk=job_id, attempt=attempt, status=StockImport.State.QUEUED).update(
            status=StockImport.State.ERROR, error='Não foi possível iniciar a importação no worker.',
            updated_at=timezone.now(),
        )


def describe(job):
    return {'id': job.pk, 'request_id': str(job.request_id), 'provider': job.provider, 'kind': job.kind,
            'status': job.status, 'stage': job.stage, 'progress': job.progress, 'error': job.error, 'target': job.target,
            'credit': job.media.metadata if job.media_id and job.status == StockImport.State.READY else None}


class StockImportView(ExternalMediaRequiredMixin, View):
    @method_decorator(never_cache)
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject.objects.select_related('current_timeline_revision'), public_id=public_id)
        jobs = StockImport.objects.filter(project=project, member=self.member).exclude(kind='audio').select_related('media')
        expire_imports(jobs)
        try:
            since = integer(request.GET.get('version'), 0, 2 ** 63 - 1)
        except StockError as error:
            return JsonResponse({'error': str(error)}, status=400)
        active = list(jobs.filter(status__in=ACTIVE).order_by('pk'))
        finished = list(jobs.exclude(status__in=ACTIVE).order_by('-pk')[:12])
        payload = [describe(job) for job in [*active, *finished]]
        if project.current_timeline_revision and project.editorial_version > since and any(
            job.status == StockImport.State.READY for job in finished
        ):
            return preview_revision_response(project, self.member, project.current_timeline_revision,
                                             editorial_version=project.editorial_version, imports=payload)
        return JsonResponse({'imports': payload})

    def post(self, request, public_id):
        try:
            payload = json.loads(request.body)
            if not isinstance(payload, dict):
                raise ValueError
            request_id = uuid.UUID(payload.get('request_id', ''))
            if payload.get('action') == 'retry':
                return self.retry(public_id, request_id)
            provider, kind, external_id = read_ticket(payload.get('asset', ''))
            target = payload.get('target')
            position = integer(payload.get('position_ms'), 0, 86400000)
            if target not in ('main', 'layer'):
                raise StockError('Escolha a faixa de destino.')
            adapter = configured().get(provider)
            if not adapter or kind not in adapter.kinds:
                raise StockError('O fornecedor está indisponível.')
        except StockError as error:
            return JsonResponse({'error': str(error)}, status=400)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'error': 'Pedido de importação inválido.'}, status=400)
        with transaction.atomic():
            project = get_object_or_404(ExternalMediaProject.objects.select_for_update(), public_id=public_id)
            jobs = StockImport.objects.filter(project=project, member=self.member)
            existing = jobs.filter(request_id=request_id).first()
            if existing:
                if (provider, kind, external_id, target, position) != (
                    existing.provider, existing.kind, existing.external_id, existing.target, existing.position_ms,
                ):
                    return JsonResponse({'error': 'Identificador já utilizado para uma importação diferente.'}, status=409)
                return JsonResponse({'import': describe(existing)}, status=202)
            if project.status not in EDITABLE:
                return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
            if target == 'layer' and not (project.current_timeline_revision and project.current_timeline_revision.timeline.get('clips')):
                return JsonResponse({'error': 'Adicione um vídeo à faixa principal primeiro.'}, status=400)
            expire_imports(jobs)
            if jobs.filter(status__in=ACTIVE).count() >= 3:
                return JsonResponse({'error': 'Aguarde uma das três importações em andamento.'}, status=429)
            job = StockImport.objects.create(
                project=project, member=self.member, request_id=request_id, provider=provider,
                kind=kind, external_id=external_id, target=target, position_ms=position,
            )
            transaction.on_commit(lambda: dispatch(job.pk, job.attempt))
        return JsonResponse({'import': describe(job)}, status=202)


    def retry(self, public_id, request_id):
        with transaction.atomic():
            project = get_object_or_404(ExternalMediaProject.objects.select_for_update(), public_id=public_id)
            jobs = StockImport.objects.filter(project=project, member=self.member).exclude(kind='audio')
            expire_imports(jobs)
            job = get_object_or_404(jobs, request_id=request_id)
            if job.status == StockImport.State.ERROR:
                if project.status not in EDITABLE:
                    return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
                if jobs.filter(status__in=ACTIVE).count() >= 3:
                    return JsonResponse({'error': 'Aguarde uma das três importações em andamento.'}, status=429)
                job.status, job.stage, job.progress, job.error = StockImport.State.QUEUED, '', 0, ''
                job.attempt += 1
                job.save(update_fields=['status', 'stage', 'progress', 'error', 'attempt', 'updated_at'])
                transaction.on_commit(lambda: dispatch(job.pk, job.attempt))
            return JsonResponse({'import': describe(job)}, status=202)


def expire_imports(jobs):
    jobs.filter(status__in=ACTIVE, updated_at__lt=timezone.now() - timedelta(hours=7)).update(
        status=StockImport.State.ERROR, error='A importação expirou. Tente novamente.',
    )


class EditorLayerLibraryView(ExternalMediaRequiredMixin, PreviewMutationMixin, View):
    def get(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        revision = project.current_timeline_revision
        used = {str(item['asset_id']) for item in (revision.timeline.get('brolls', []) if revision else []) if item.get('enabled', True)}
        assets = project.broll_assets.filter(is_enabled=True).order_by('pk')
        return JsonResponse({'items': [{
            'id': str(asset.public_id), 'name': asset.original_filename, 'in_timeline': str(asset.public_id) in used,
            'status': asset.preview_status, 'error': asset.preview_error, 'duration_ms': asset.duration_ms or 5000,
        } for asset in assets]})

    def post(self, request, public_id):
        project = get_object_or_404(ExternalMediaProject, public_id=public_id)
        if project.status not in EDITABLE:
            return JsonResponse({'error': 'O projeto não está disponível para edição.'}, status=409)
        try:
            data = json.loads(request.body)
            asset_id = uuid.UUID(data.get('media_id', ''))
            position = integer(data.get('position_ms'), 0, 86400000)
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({'error': 'Camada inválida.'}, status=400)
        current = project.current_timeline_revision
        if not current or not current.timeline.get('clips'):
            return JsonResponse({'error': 'Adicione um vídeo à faixa principal primeiro.'}, status=400)
        if any(str(item.get('asset_id')) == str(asset_id) for item in current.timeline.get('brolls', [])):
            return JsonResponse({'error': 'Esta camada já está na timeline.'}, status=400)
        asset = get_object_or_404(ProjectBrollAsset, project=project, public_id=asset_id, is_enabled=True)
        if asset.preview_status != ProjectBrollAsset.PreviewStatus.READY:
            return JsonResponse({'error': 'Aguarde a camada ficar pronta.'}, status=400)
        return preview_revision_response(project, self.member, TimelineRevisionService.add_broll(project, self.member, asset, position))
