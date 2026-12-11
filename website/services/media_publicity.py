from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import BooleanField, Case, CharField, Count, Exists, F, OuterRef, Q, Subquery, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone

from website.models import MediaContent, MediaDelivery, MediaDeliveryRequirement, MediaFormatRequest, MediaPublication
from website.models import MediaPublicationChange, MediaTask
from website.services.content_deliveries import FORMATS, GUIDANCE

LOCAL_ZONE = ZoneInfo('America/Sao_Paulo')
STATUS = {
    'waiting': 'Aguardando material',
    'scheduled': 'Programada',
    'overdue': 'Atrasada',
    'published': 'Publicada',
    'cancelled': 'Cancelada',
}
NON_PUBLICITY_CONTENT_TYPES = {'coordination', 'contact', 'approval'}
FINAL_STAGE_TERMS = (
    'design', 'designer', 'arte', 'editor', 'edição', 'edicao', 'editar',
    'fotóg', 'fotograf', 'foto', 'photograph',
)

PLANNING = {
    'pending': 'Aguardando planejamento', 'partial': 'Parcialmente planejada',
    'planned': 'Planejada', 'skipped': 'Sem divulgação',
}


def local_time(value):
    return timezone.localtime(value, LOCAL_ZONE) if value else None


def local_input(value):
    return local_time(value).strftime('%Y-%m-%dT%H:%M') if value else ''


def parse_local(value):
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(tzinfo=LOCAL_ZONE)
    except (TypeError, ValueError):
        raise ValidationError('Informe uma data e um horário válidos.')


def final_stage_filter(field='task__title'):
    query = Q()
    for term in FINAL_STAGE_TERMS:
        query |= Q(**{f'{field}__icontains': term})
    return query


def requirements():
    latest = MediaDelivery.objects.filter(requirement_id=OuterRef('pk')).order_by('-version')
    approved = latest.annotate(
        usable_id=Case(When(status='approved', asset__ready=True, then=F('pk'))),
    ).values('usable_id')[:1]
    return MediaDeliveryRequirement.objects.filter(
        active=True, task__publicity_delivery=True, task__deleted__isnull=True, task__content__deleted__isnull=True,
    ).filter(final_stage_filter()).annotate(approved_id=Case(When(task__status='completed', then=Subquery(approved))))


def planning_demands():
    eligible = requirements().filter(task__content_id=OuterRef('pk'))
    planned = MediaPublication.objects.filter(
        requirement_id=OuterRef('pk'), cancelled_at__isnull=True,
    )
    outstanding = eligible.filter(publicity_not_required=False).filter(~Exists(planned))
    active_plans = MediaPublication.objects.filter(
        requirement__in=requirements(), requirement__task__content_id=OuterRef('pk'), cancelled_at__isnull=True,
    )
    return MediaContent.objects.filter(
        ~Q(content_type__in=NON_PUBLICITY_CONTENT_TYPES) | Exists(eligible) | Exists(active_plans),
    ).annotate(
        fully_published=Case(
            When(Exists(active_plans) & ~Exists(outstanding) & ~Exists(active_plans.filter(confirmed_at__isnull=True)), then=Value(True)),
            default=Value(False), output_field=BooleanField(),
        ),
        planning_status=Case(
            When(publicity_not_required=True, then=Value('skipped')),
            When(~Exists(eligible.filter(publicity_not_required=False)) & Exists(eligible), then=Value('skipped')),
            When(~Exists(active_plans), then=Value('pending')),
            When(Exists(outstanding), then=Value('partial')),
            default=Value('planned'), output_field=CharField(),
        ),
        publication_count=Count('tasks__delivery_requirements__publications', filter=Q(
            tasks__delivery_requirements__in=requirements(),
            tasks__delivery_requirements__publications__cancelled_at__isnull=True,
        )),
    )


def publications(now=None):
    now = now or timezone.now()
    current_id = requirements().filter(pk=OuterRef('requirement_id')).values('approved_id')[:1]
    return MediaPublication.objects.annotate(
        available_delivery_id=Case(
            When(confirmed_at__isnull=False, then=F('confirmed_delivery_id')),
            default=Subquery(current_id),
        ),
    ).annotate(
        display_status=Case(
            When(cancelled_at__isnull=False, then=Value('cancelled')),
            When(confirmed_at__isnull=False, then=Value('published')),
            When(scheduled_at__lt=now, then=Value('overdue')),
            When(available_delivery_id__isnull=True, then=Value('waiting')),
            default=Value('scheduled'), output_field=CharField(),
        ),
    ).select_related('requirement__task__content__event', 'responsible__member', 'confirmed_by__member')


def publication_deadline(requirement):
    # The demand's main deadline is the date by which its content must be published.
    return requirement.task.content.due_date


def publication_warnings(scheduled_at, channel, requirement, pk=None):
    deadline = publication_deadline(requirement)
    conflicts = MediaPublication.objects.filter(scheduled_at=scheduled_at, cancelled_at__isnull=True).exclude(pk=pk)
    warnings = []
    if deadline and scheduled_at > deadline:
        warnings.append('A divulgação está prevista depois do prazo principal da demanda.')
    channels = set(conflicts.values_list('channel', flat=True))
    if channels:
        warnings.append('Já existe divulgação neste horário' + (' para o mesmo canal.' if channel in channels else '.'))
    return warnings


def snapshot(publication):
    return {
        'scheduled_at': publication.scheduled_at.isoformat(),
        'responsible': publication.responsible_id,
        'channel': publication.channel,
        'caption': publication.caption,
        'notes': publication.notes,
        'confirmed_at': publication.confirmed_at.isoformat() if publication.confirmed_at else None,
        'confirmed_by': publication.confirmed_by_id,
        'delivery': publication.confirmed_delivery_id,
        'cancelled_at': publication.cancelled_at.isoformat() if publication.cancelled_at else None,
    }


def log_change(publication, actor, action, before=None):
    MediaPublicationChange.objects.create(
        publication=publication, actor=actor, action=action, before=before or {}, after=snapshot(publication),
    )


@transaction.atomic
def create_publication(requirement_id, user, request_id, values):
    content_id = get_object_or_404(MediaDeliveryRequirement, pk=requirement_id).task.content_id
    content = get_object_or_404(MediaContent.objects.select_for_update(), pk=content_id)
    existing = MediaPublication.objects.filter(request_id=request_id).first()
    if existing:
        if existing.requirement_id != requirement_id or existing.created_by_id != user.pk:
            raise ValidationError('Esta solicitação já foi utilizada.')
        return existing
    requirement = get_object_or_404(requirements(), pk=requirement_id)
    if content.publicity_not_required or requirement.publicity_not_required:
        raise ValidationError('Esta entrega está marcada como sem divulgação.')
    publication, created = MediaPublication.objects.get_or_create(
        request_id=request_id, defaults=dict(requirement=requirement, created_by=user,
                                             original_scheduled_at=values['scheduled_at'], **values),
    )
    if not created:
        if publication.requirement_id != requirement_id or publication.created_by_id != user.pk:
            raise ValidationError('Esta solicitação já foi utilizada.')
        return publication
    log_change(publication, user, 'created')
    return publication


@transaction.atomic
def change_publication(pk, user, action, revision, values):
    owning_content = get_object_or_404(MediaPublication, pk=pk).requirement.task.content_id
    # Serialize confirmation with changes to the production step and its deliveries.
    MediaContent.all_objects.select_for_update().get(pk=owning_content)
    publication = get_object_or_404(MediaPublication.objects.select_for_update(), pk=pk)
    if publication.revision != revision:
        raise ValidationError('A publicação foi alterada. Atualize a página e tente novamente.')
    if publication.cancelled_at or (publication.confirmed_at and action != 'reopened'):
        raise ValidationError('Esta publicação já foi encerrada.')
    before = snapshot(publication)
    if action in ('edited', 'rescheduled'):
        for field, value in values.items():
            setattr(publication, field, value)
        if publication.scheduled_at.isoformat() != before['scheduled_at']:
            action = 'rescheduled'
    elif action == 'cancelled':
        publication.cancelled_at = timezone.now()
    elif action == 'confirmed':
        material = requirements().filter(pk=publication.requirement_id).values_list('approved_id', flat=True).first()
        if material is None:
            raise ValidationError('A publicação exige uma entrega concluída e aprovada.')
        publication.confirmed_at = timezone.now()
        publication.confirmed_by = user
        publication.confirmed_delivery_id = material
    elif action == 'reopened' and publication.confirmed_at:
        publication.confirmed_at = None
        publication.confirmed_by = None
        publication.confirmed_delivery = None
    else:
        raise ValidationError('Ação inválida para esta publicação.')
    if before != snapshot(publication):
        publication.revision += 1
        publication.save()
        log_change(publication, user, action, before)
    return publication


@transaction.atomic
def resolve_format_request(pk, user, decision, task_id):
    content_id = get_object_or_404(MediaFormatRequest, pk=pk).content_id
    content = get_object_or_404(MediaContent.objects.select_for_update(), pk=content_id)
    entry = get_object_or_404(MediaFormatRequest.objects.select_for_update(), pk=pk)
    if entry.status != MediaFormatRequest.Status.PENDING:
        return
    if decision == MediaFormatRequest.Status.ACCEPTED:
        task = get_object_or_404(
            MediaTask.objects.select_for_update().filter(publicity_delivery=True).filter(final_stage_filter('title')),
            content=content, pk=task_id,
        )
        requirement, created = MediaDeliveryRequirement.all_objects.get_or_create(
            task=task, format=entry.format, label=entry.label, defaults={'metadata': GUIDANCE.get(entry.format, {})},
        )
        if not created and (not requirement.active or requirement.deleted):
            requirement.active = True
            requirement.save()
        if task.status != 'pending':
            from website.services.delivery_reviews import update_review_progress
            update_review_progress(task)
        entry.requirement = requirement
    entry.status = decision
    entry.resolved_by = user
    entry.resolved_at = timezone.now()
    entry.save()


def attach_publication_summaries(contents):
    if not contents:
        return
    by_id = {content.pk: content for content in contents}
    eligible_ids = set(requirements().filter(task__content_id__in=by_id).values_list('task__content_id', flat=True))
    request_counts = {
        row['content_id']: row['total']
        for row in MediaFormatRequest.objects.filter(content_id__in=by_id, status=MediaFormatRequest.Status.PENDING)
        .order_by().values('content_id').annotate(total=Count('pk'))
    }
    for content in contents:
        content.publicity_summary = []
        content.publicity_suggestion_input = local_input(content.publication_date)
        content.publicity_request_count = request_counts.get(content.pk, 0)
    for publication in publications().filter(requirement__task__content_id__in=by_id).exclude(display_status='cancelled'):
        publication.status_label = STATUS[publication.display_status]
        publication.local_schedule = local_time(publication.scheduled_at)
        by_id[publication.requirement.task.content_id].publicity_summary.append(publication)

    for content in contents:
        content.publicity_eligible = (content.content_type not in NON_PUBLICITY_CONTENT_TYPES
                                      or content.pk in eligible_ids or bool(content.publicity_summary))
        content.publicity_published = sum(p.display_status == 'published' for p in content.publicity_summary)
        content.publicity_pending = sum(p.display_status in ('waiting', 'scheduled') for p in content.publicity_summary)
        content.publicity_overdue = sum(p.display_status == 'overdue' for p in content.publicity_summary)
