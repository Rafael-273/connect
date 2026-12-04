"""Editor endpoints for explicit mask generation and ordinary revision edits."""
import json
import logging

from django.conf import settings
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views import View

from website.external_media import segmentation
from website.external_media.editor_persistence import PreviewMutationMixin
from website.models.external_media import ExternalMediaProject
from website.models.media_segmentation import MediaSegmentationRequest
from .external_media import preview_revision_response, protected_file_response
from .mixins import ExternalMediaRequiredMixin

logger = logging.getLogger(__name__)


class SegmentationView(ExternalMediaRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if not settings.PERSON_SEGMENTATION_ENABLED:
            raise Http404
        return super().dispatch(request, *args, **kwargs)


def project_for(public_id):
    return get_object_or_404(ExternalMediaProject.objects.select_related('current_timeline_revision'), public_id=public_id)


def json_body(request):
    payload = json.loads(request.body or '{}')
    if not isinstance(payload, dict):
        raise ValueError('Dados de recorte inválidos.')
    return payload


def failure(exc, status=400):
    return JsonResponse({'error': str(exc)}, status=status)


class SegmentationRequestView(SegmentationView, View):
    def get(self, request, public_id):
        project = project_for(public_id)
        revision = project.current_timeline_revision
        if not revision:
            raise Http404
        try:
            source, start, end = segmentation.source_interval(
                revision, request.GET.get('clip_id'), int(request.GET['start_ms']), int(request.GET['end_ms']),
            )
            _, _, key = segmentation.identity_for(project, revision, source)
        except segmentation.SegmentationError as exc:
            return failure(exc)
        except (KeyError, ValueError):
            return JsonResponse({'error': 'Selecione um intervalo válido.'}, status=400)
        except Exception:
            return JsonResponse({'error': 'A versão da mídia está indisponível.'}, status=503)
        coverage = segmentation.coverage(start, end, segmentation.cache(key, start, end))
        previous = MediaSegmentationRequest.objects.filter(project=project, member=self.member, source_id=source,
            source_key=key, start_ms__lte=start, end_ms__gte=end, cancelled_at__isnull=True).order_by('-pk').first()
        if previous:
            from website.processing_costs.on_demand import recover_one
            run_id = previous.masks.filter(reservation__status='uncertain', reservation__run__external_id__isnull=False).values_list('reservation__run_id', flat=True).first()
            if run_id:
                try:
                    recover_one(project_id=project.pk, run_id=run_id)
                    segmentation.expire_reservations(project.pk)
                except Exception:
                    logger.warning('segmentation_recovery_unavailable', exc_info=False)
        return JsonResponse({
            'ready_ms': sum(right-left for left, right, mask in coverage if mask and mask.status == 'ready'),
            'queued_ms': sum(right-left for left, right, mask in coverage if mask and mask.status in segmentation.ACTIVE),
            'missing_ms': sum(right-left for left, right, mask in coverage if not mask),
            'request': segmentation.request_state(previous) if previous else None,
        }, headers={'Cache-Control': 'private, no-store'})

    def post(self, request, public_id):
        project = project_for(public_id)
        revision = project.current_timeline_revision
        try:
            payload = json_body(request)
            if payload.get('confirmed') is not True:
                raise segmentation.SegmentationError('Confirme a geração do recorte.')
            if not revision or payload.get('revision') != revision.revision:
                return JsonResponse({'error': 'Atualize a seleção para a revisão atual.'}, status=409)
            result = segmentation.request_masks(project, self.member, revision, payload.get('clip_id'),
                                                payload.get('start_ms'), payload.get('end_ms'))
        except segmentation.SegmentationLimit as exc:
            from website.processing_costs.instrumentation import record
            record('segmentation_limit_block', operation=segmentation.OPERATION, project_id=project.pk)
            return failure(exc, 429)
        except segmentation.SegmentationError as exc:
            return failure(exc)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Dados de recorte inválidos.'}, status=400)
        except Exception:
            logger.exception('person_segmentation_request_failed project=%s', project.pk)
            return JsonResponse({'error': 'O serviço de recorte está indisponível.'}, status=503)
        return JsonResponse(segmentation.request_state(result), status=202)


class SegmentationStatusView(SegmentationView, View):
    def get(self, request, public_id, request_id):
        item = get_object_or_404(MediaSegmentationRequest, pk=request_id, project__public_id=public_id)
        if item.cancelled_at is None:
            from website.processing_costs.on_demand import recover_one
            from website.models.media_segmentation import MediaSegmentationReservation
            runs = MediaSegmentationReservation.objects.filter(
                masks__in=item.masks.all(), project_id=item.project_id, run__isnull=False,
                status__in=(*segmentation.ACTIVE, 'uncertain'),
            ).values_list('run_id', flat=True).distinct()[:1]
            for run_id in runs:
                try:
                    recover_one(project_id=item.project_id, run_id=run_id)
                except Exception:
                    logger.warning('segmentation_recovery_unavailable', exc_info=False)
        segmentation.expire_reservations(item.project_id)
        return JsonResponse(segmentation.request_state(item), headers={'Cache-Control': 'private, no-store'})

    def post(self, request, public_id, request_id):
        item = get_object_or_404(MediaSegmentationRequest, pk=request_id, project__public_id=public_id,
                                 member=self.member)
        MediaSegmentationRequest.objects.filter(pk=item.pk, cancelled_at__isnull=True).update(cancelled_at=timezone.now())
        return JsonResponse({'status': 'cancelled'})


class SegmentationMaskView(SegmentationView, View):
    def get(self, request, public_id, request_id, asset_id):
        item = get_object_or_404(MediaSegmentationRequest, pk=request_id, project__public_id=public_id)
        mask = get_object_or_404(item.masks.exclude(file=''), pk=asset_id, status='ready', source_key=item.source_key)
        request.GET = request.GET.copy()
        request.GET['preview'] = '1'
        response = protected_file_response(request, mask.file, force_stream=True)
        response['Cache-Control'] = 'private, max-age=300'
        return response


class SegmentationEditView(SegmentationView, PreviewMutationMixin, View):
    def post(self, request, public_id):
        project = project_for(public_id)
        if not project.current_timeline_revision:
            raise Http404
        try:
            revision = segmentation.edit_cutout(project, self.member, json_body(request))
        except (ValueError, TypeError) as exc:
            return failure(exc)
        return preview_revision_response(project, self.member, revision)
