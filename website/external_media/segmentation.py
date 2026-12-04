"""Admission, interval coverage and coordination for source-coordinate masks."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from website.models.media_segmentation import (
    MediaSegmentationAsset as Asset,
    MediaSegmentationRequest as Request,
    MediaSegmentationReservation as Reservation,
)
from website.models.processing_costs import ProcessingRate, ProcessingRun
from website.processing_costs.dispatch import create_intent
from website.processing_costs.instrumentation import record

OPERATION = 'person-segmentation'
ACTIVE = ('queued', 'processing')
RECIPE = {
    'model': 'MediaPipe Selfie Segmenter square', 'model_version': 1,
    'sha256': '191ac9529ae506ee0beefa6b2c945a172dab9d07d1e802a290a4e4038226658b',
    'target': 'prominent_people', 'fps': 30, 'max_side': 720, 'revision': 3,
    'refinement': 'overlapping-regions-guided-luma-v2',
    'alpha': 'continuous', 'codec': 'h264-bt709-limited', 'timebase': '1/90000',
}
WORKER_TIMEOUT = 300
MAX_MASKS_PER_REVISION = 48
MAX_PARTS = 12
PLAN = '4c-8g'


class SegmentationError(ValueError):
    pass


class SegmentationLimit(SegmentationError):
    pass


def source_record(revision, source_id):
    source = next((source for source in revision.source_manifest.get('sources', [])
                   if source['id'] == source_id), None)
    if source is None or source.get('kind') not in {'upload', 'custom_upload', 'project_upload'}:
        raise SegmentationError('Selecione um vídeo enviado ao projeto.')
    return source


def source_interval(revision, clip_id, start, end):
    """Map clip-local seconds supplied in integer milliseconds to the source clock."""
    clip = next((clip for clip in revision.timeline.get('clips', []) if clip['id'] == clip_id), None)
    if not clip or type(start) is not int or type(end) is not int:
        raise SegmentationError('Selecione um clipe e informe um intervalo válido.')
    duration = clip['timeline_out_ms'] - clip['timeline_in_ms']
    if not 0 <= start < end <= duration:
        raise SegmentationError('Escolha um intervalo dentro do clipe selecionado.')
    if end - start > settings.PERSON_SEGMENTATION_MAX_MS:
        raise SegmentationLimit('A seleção excede a duração máxima de geração.')
    span = clip['source_out_ms'] - clip['source_in_ms']
    source_start = clip['source_in_ms'] + start * span // duration
    source_end = clip['source_in_ms'] + (end * span + duration - 1) // duration
    if not 0 < source_end - source_start <= settings.PERSON_SEGMENTATION_MAX_MS:
        raise SegmentationLimit('O intervalo de origem excede o limite de processamento.')
    return clip['asset_id'], source_start, source_end


def identity_for(project, revision, source_id, recipe=None):
    from .source_proxies import SharedSourceProxyService

    source = source_record(revision, source_id)
    media = project.block_media.filter(pk=source['source_reference'], file=source['storage_name']).first()
    if not media:
        raise SegmentationError('O vídeo original desta revisão não está disponível.')
    identity = SharedSourceProxyService.identity(media.file)
    digest = hashlib.sha256(json.dumps(
        [project.created_by_id, identity, recipe or RECIPE], sort_keys=True, separators=(',', ':'),
    ).encode()).hexdigest()
    return media, identity, digest


def coverage(start, end, masks):
    """Prefer ready coverage, cap each overlap to the requested half-open range."""
    boundaries = sorted({start, end, *(max(start, min(end, point))
        for mask in masks for point in (mask.start_ms, mask.end_ms))})
    spans = []
    for left, right in zip(boundaries, boundaries[1:]):
        match = next((mask for mask in masks if mask.start_ms <= left and mask.end_ms >= right), None)
        if spans and spans[-1][2] == match:
            spans[-1] = (spans[-1][0], right, match)
        else:
            spans.append((left, right, match))
    return spans


def cache(source_key, start, end):
    return list(Asset.objects.filter(
        source_key=source_key, status__in=(*ACTIVE, 'ready'), start_ms__lt=end, end_ms__gt=start,
    ).order_by('-status', 'start_ms', 'pk'))


def expire_reservations(project_id=None):
    from website.processing_costs.sync import TERMINAL

    now = timezone.now()
    candidates = Reservation.objects.filter(
        Q(status__in=ACTIVE, run__status__in=TERMINAL) |
        Q(status__in=ACTIVE, run__dispatch_status='expired') |
        Q(status='processing', deadline__lte=now) |
        Q(status='uncertain', run__status__in=TERMINAL),
    )
    if project_id is not None:
        candidates = candidates.filter(project_id=project_id)
    for reservation_id in list(candidates.values_list('id', flat=True)):
        with transaction.atomic():
            item = candidates.select_for_update(of=('self',)).filter(pk=reservation_id).first()
            if item:
                uncertain = item.run.status not in TERMINAL
                item.status = 'uncertain' if uncertain else 'failed'
                item.error = ('O envio expirou sem confirmação.' if uncertain
                              else 'O processamento terminou sem publicar todas as máscaras.')
                item.save(update_fields=['status', 'error'])
                item.masks.filter(status__in=ACTIVE).update(status=item.status, updated_at=now)


def check_budget(project, member, missing_ms):
    now = timezone.now()
    day = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    reservations = Reservation.objects.all()
    active = reservations.filter(status__in=(*ACTIVE, 'uncertain'))
    if (active.count() >= settings.PERSON_SEGMENTATION_GLOBAL_ACTIVE
            or active.filter(project=project).count() >= settings.PERSON_SEGMENTATION_PROJECT_ACTIVE
            or active.filter(member=member).exists()):
        raise SegmentationLimit('Limite de recortes simultâneos atingido.')
    today = reservations.filter(created_at__gte=day)
    monthly = reservations.filter(created_at__gte=month)
    for queryset, limit in (
        (today.filter(member=member), settings.PERSON_SEGMENTATION_USER_DAILY_MS),
        (today, settings.PERSON_SEGMENTATION_DAILY_MS),
        (monthly, settings.PERSON_SEGMENTATION_MONTHLY_MS),
    ):
        used = queryset.aggregate(total=Sum('reserved_ms'))['total'] or 0
        if used + missing_ms > limit:
            raise SegmentationLimit('Limite acumulado de duração atingido.')
    try:
        budget = Decimal(settings.PERSON_SEGMENTATION_MONTHLY_USD)
        if not budget.is_finite() or budget < 0:
            raise InvalidOperation
    except InvalidOperation as exc:
        raise SegmentationLimit('O orçamento de recortes está indisponível.') from exc
    if not budget:
        raise SegmentationLimit('O orçamento mensal estimado de recortes foi atingido.')
    tariffs = list(ProcessingRate.objects.filter(
        provider='render', plan=PLAN, effective_from__lte=now,
    ).filter(Q(effective_until__isnull=True) | Q(effective_until__gt=now))[:2])
    if len(tariffs) != 1 or tariffs[0].fixed_hour_usd is None:
        unknown = monthly.filter(reserved_usd__isnull=True).aggregate(total=Sum('reserved_ms'))['total'] or 0
        if unknown + missing_ms > 60000:
            raise SegmentationLimit('Limite conservador para recortes sem tarifa confirmada atingido.')
        return None
    tariff = tariffs[0]
    reserve = max(tariff.fixed_hour_usd * WORKER_TIMEOUT / Decimal(3600), tariff.minimum_usd or 0)
    reserve = reserve.quantize(Decimal('0.0000000001'), rounding='ROUND_UP')
    total = monthly.aggregate(total=Sum('reserved_usd'))['total'] or 0
    # An older in-flight reservation can also incur costs in the current month.
    total += active.filter(created_at__lt=month).aggregate(total=Sum('reserved_usd'))['total'] or 0
    if total + reserve > budget:
        raise SegmentationLimit('O orçamento mensal estimado de recortes foi atingido.')
    return reserve


def request_masks(project, member, revision, clip_id, start, end):
    from website.models.external_media import ExternalMediaProject

    source_id, start, end = source_interval(revision, clip_id, start, end)
    media, identity, key = identity_for(project, revision, source_id)
    expire_reservations(project.pk)
    with transaction.atomic():
        if connection.vendor != 'postgresql':
            raise SegmentationError('O processamento de recortes requer PostgreSQL.')
        # A single transaction-wide lock covers overlap AND shared cost limits.
        # Storage identification and remote dispatch stay outside this lock.
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_advisory_xact_lock(%s)', [731694450145])
        project = ExternalMediaProject.objects.select_for_update().get(pk=project.pk)
        if (project.current_timeline_revision_id != revision.pk
                or project.status not in {project.Status.AWAITING_REVIEW, project.Status.FINISHED}):
            raise SegmentationError('A revisão mudou. Selecione novamente o intervalo.')
        spans = coverage(start, end, cache(key, start, end))
        gaps = [(left, right) for left, right, mask in spans if mask is None]
        if len(spans) > MAX_PARTS:
            raise SegmentationLimit('O intervalo contém fragmentos demais. Selecione um trecho menor.')
        masks = [mask for _, _, mask in spans if mask is not None]
        previous = Request.objects.filter(project=project, member=member, cancelled_at__isnull=True,
            source_id=source_id, source_key=key, start_ms=start, end_ms=end).order_by('-pk').first()
        if not gaps and previous and set(previous.masks.values_list('pk', flat=True)) == {mask.pk for mask in masks}:
            return previous
        missing = sum(right - left for left, right in gaps)
        if missing:
            if any(Asset.objects.filter(source_key=key, status='uncertain', start_ms__lt=right,
                                        end_ms__gt=left).exists() for left, right in gaps):
                raise SegmentationLimit('Há um processamento de resultado incerto neste trecho.')
            local = False
            if not settings.USE_S3:
                raise SegmentationError('O Recorte Inteligente precisa de armazenamento S3 e Render Workflows.')
            if not (settings.RENDER_WORKFLOW_ENABLED and settings.RENDER_API_KEY
                    and settings.RENDER_WORKFLOW_TASK and settings.RENDER_DISPATCH_ENCRYPTION_KEY):
                raise SegmentationError('O processamento de recortes precisa do Render Workflows e do dispatcher configurados.')
            reserved_usd = check_budget(project, member, missing)
            reservation = Reservation.objects.create(
                project=project, member=member, media=media, source_key=key, source_identity=identity,
                request_start_ms=start, request_end_ms=end, reserved_ms=missing, reserved_usd=reserved_usd,
            )
            if local:
                run = ProcessingRun.objects.create(
                    provider='local', operation=OPERATION, stage='timeline',
                    primary_id=str(reservation.pk), dispatch_status='confirmed', requested_at=timezone.now(),
                )
            else:
                task = settings.RENDER_WORKFLOW_TASK.rsplit('/', 1)
                task[-1] = 'process_person_segmentation'
                run = create_intent(OPERATION, reservation.pk, None, '/'.join(task), [OPERATION, reservation.pk, None])
            run.project = project
            run.media = media
            run.triggered_by = member.user
            run.compute_plan = '' if local else PLAN
            run.comparison_context = {
                'requested_ms': end - start, 'reused_ms': end - start - missing, 'processed_ms_reserved': missing,
                'ranges': gaps, 'model': RECIPE['model'], 'model_version': RECIPE['model_version'],
                'reserved_usd': str(reserved_usd) if reserved_usd is not None else None,
            }
            run.save(update_fields=['project', 'media', 'triggered_by', 'compute_plan', 'comparison_context'])
            reservation.run = run
            reservation.save(update_fields=['run'])
            masks.extend(Asset.objects.bulk_create([
                Asset(reservation=reservation, source_key=key, recipe=RECIPE, start_ms=left, end_ms=right)
                for left, right in gaps
            ]))
            # The contextual status endpoint recovers this authorized intent.
        request = Request.objects.create(project=project, member=member, source_id=source_id, source_key=key,
            start_ms=start, end_ms=end, reused_ms=end - start - missing, processed_ms=missing)
        request.masks.set(masks)
        record('segmentation_cache_miss' if missing else 'segmentation_cache_hit',
               operation=OPERATION, project_id=project.pk)
        return request


def request_state(request):
    from django.urls import reverse

    masks = list(request.masks.select_related('reservation__run').order_by('start_ms'))
    spans = coverage(request.start_ms, request.end_ms, masks)
    ready = sum(right - left for left, right, mask in spans if mask and mask.status == 'ready' and mask.file)
    statuses = {mask.status for mask in masks}
    ready_masks = [mask for mask in masks if mask.status == 'ready' and mask.file]
    errors = [mask.reservation.error for mask in masks if mask.reservation.error and mask.status != 'ready']
    if request.cancelled_at:
        status = 'cancelled'
    elif ready == request.end_ms - request.start_ms:
        status = 'ready'
    elif 'processing' in statuses:
        status = 'processing'
    elif any(mask.status == 'queued' and mask.reservation.run.dispatch_status == 'uncertain' for mask in masks):
        status = 'dispatch_uncertain'
    elif 'queued' in statuses:
        status = 'queued'
    elif 'uncertain' in statuses:
        status = 'uncertain'
    else:
        status = 'partial' if ready else 'failed'
    done = sum((mask.metadata or {}).get('frames', 0) for mask in masks)
    frames = sum(((mask.end_ms-mask.start_ms)*RECIPE['fps']+999)//1000 for mask in masks)
    return {
        'id': request.pk, 'status': status, 'ready_ms': ready, 'reused_ms': request.reused_ms,
        'processed_ms': request.processed_ms, 'duration_ms': request.end_ms - request.start_ms,
        'start_ms': request.start_ms, 'end_ms': request.end_ms,
        'progress': 100 if status == 'ready' else min(99, round(100*done/max(1, frames))),
        'preview_url': reverse('external_media_segmentation_mask',
            args=[request.project.public_id, request.pk, ready_masks[0].pk]) if ready_masks else None,
        'quality_uncertain': any(mask.metadata.get('quality') == 'uncertain' for mask in ready_masks),
        'error': errors[0] if errors else '',
    }


def applied_masks(project, timeline):
    """Read only the requests explicitly applied in this revision."""
    configured = [item for item in timeline.get('person_cutouts', []) if item['enabled']]
    requests = {request.pk: request for request in Request.objects.filter(
        project=project, pk__in={item['request_id'] for item in configured},
    ).prefetch_related('masks')}
    result = []
    for clip_config in configured:
        request = requests.get(clip_config['request_id'])
        if not request:
            continue
        if request.source_id != clip_config['source_id']:
            continue
        start, end = clip_config['start_ms'], clip_config['end_ms']
        if not request.start_ms <= start < end <= request.end_ms:
            continue
        masks = sorted((mask for mask in request.masks.all() if mask.status == 'ready' and mask.file
                        and mask.source_key == request.source_key), key=lambda mask: mask.start_ms)
        for left, right, mask in coverage(start, end, masks):
            result.append((request, left, right, mask))
    return sorted(result, key=lambda item: (item[0].source_id, item[1]))


def timeline_mask_payload(project, timeline):
    from django.urls import reverse

    return [
        {'source_id': request.source_id, 'start_ms': left, 'end_ms': right, 'asset_start_ms': mask.start_ms,
         'url': reverse('external_media_segmentation_mask', args=[project.public_id, request.pk, mask.pk])}
        for request, left, right, mask in applied_masks(project, timeline) if mask
    ]


def edit_cutout(project, member, payload):
    from .preview import TimelineRevisionService

    revision = project.current_timeline_revision
    decisions = dict(revision.edit_decision_set)
    cutouts = list(decisions.get('person_cutouts') or [])
    action = payload.get('action')
    elements = {}
    if action == 'depth':
        depth = dict(decisions.get('person_depth') or {})
        collection = {'overlay': 'overlays', 'broll': 'brolls'}.get(payload.get('kind'))
        element_id = str(payload.get('id'))
        if not collection or not any(str(item['id']) == element_id for item in revision.timeline.get(collection, [])):
            raise SegmentationError('Selecione um elemento visual da timeline.')
        if payload.get('position') not in {'behind', 'front'}:
            raise SegmentationError('Escolha a posição do elemento.')
        key = f'{payload["kind"]}:{element_id}'
        if payload['position'] == 'behind':
            depth[key] = 'behind'
        else:
            depth.pop(key, None)
        decisions['person_depth'] = depth
        elements[collection] = [
            {**item, 'person_depth': payload['position']} if str(item['id']) == element_id else item
            for item in revision.timeline[collection]
        ]
    elif action in {'apply', 'disable', 'remove'}:
        source_id, start, end = source_interval(revision, payload.get('clip_id'), payload.get('start_ms'), payload.get('end_ms'))
        if action == 'apply':
            cutout = Request.objects.filter(project=project, pk=payload.get('request_id'),
                                            source_id=source_id, cancelled_at__isnull=True).first()
            if (not cutout or not cutout.start_ms <= start < end <= cutout.end_ms
                    or request_state(cutout)['status'] != 'ready'):
                raise SegmentationError('Aguarde uma máscara pronta para o intervalo escolhido.')
            # Supersede only overlapping coverage on this source. Keep both
            # non-overlapping tails from an older editorial configuration.
            kept = []
            for item in cutouts:
                if item['source_id'] != source_id or item['end_ms'] <= start or item['start_ms'] >= end:
                    kept.append(item)
                    continue
                if item['start_ms'] < start:
                    kept.append({**item, 'end_ms': start})
                if item['end_ms'] > end:
                    kept.append({**item, 'start_ms': end})
            cutouts = [*kept, {'source_id': source_id, 'start_ms': start, 'end_ms': end,
                               'request_id': cutout.pk, 'enabled': True}]
            if len(cutouts) > MAX_MASKS_PER_REVISION:
                raise SegmentationLimit('O projeto atingiu o limite de intervalos de recorte.')
        elif action == 'remove':
            request_id = payload.get('request_id')
            if type(request_id) is not int:
                raise SegmentationError('Selecione um recorte válido.')
            remaining = []
            found = False
            for item in cutouts:
                if (item['source_id'] != source_id or item['request_id'] != request_id or not item['enabled']
                        or item['end_ms'] <= start or item['start_ms'] >= end):
                    remaining.append(item)
                    continue
                found = True
                if item['start_ms'] < start:
                    remaining.append({**item, 'end_ms': start})
                if item['end_ms'] > end:
                    remaining.append({**item, 'start_ms': end})
            if not found:
                raise SegmentationError('O recorte selecionado não está mais disponível.')
            cutouts = remaining
        else:
            cutouts = [{**item, 'enabled': False} if item['source_id'] == source_id
                       and item['start_ms'] < end and item['end_ms'] > start else item for item in cutouts]
        decisions['person_cutouts'] = cutouts
    else:
        raise SegmentationError('Comando de recorte inválido.')
    if decisions == revision.edit_decision_set:
        return revision
    session = TimelineRevisionService.session(project, member, revision)
    updated = TimelineRevisionService._create(project, revision.source_manifest, decisions,
                                              'Recorte Inteligente', member, revision, **elements)
    TimelineRevisionService._record(session, revision, updated, 'person_segmentation', payload, {}, member)
    return updated
