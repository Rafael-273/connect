from datetime import date, datetime, time, timedelta
import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Max, Prefetch, Q
from django.db.models.functions import Coalesce, TruncDate
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from website.forms.media_publicity import AdditionalFormatForm, PublicationForm, PublicityCalendarFilters, PublicityPlanningFilters
from website.models import MediaContent, MediaDelivery, MediaDeliveryRequirement, MediaFormatRequest, MediaPublication, User
from website.services import media_publicity as service
from website.services.demands_hub import content_type_meta
from website.services.media_publicity_access import CORRECT, can_use_publicity, is_publicity_leader
from .deliveries import delivery_file_response

TEMPLATES = 'member/media_planning/publicity/'
COLORS = {
    'waiting': '#B45309', 'scheduled': '#1D4ED8', 'overdue': '#C90905',
    'published': '#047857', 'cancelled': '#6B7280',
}


@method_decorator(never_cache, name='dispatch')
class PublicityAccess(LoginRequiredMixin):
    login_url = 'member_login'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not can_use_publicity(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


def demand_row(content):
    content.type_meta = content_type_meta(content.content_type)
    content.planning_label = service.PLANNING[content.planning_status]
    content.publication_deadline = service.local_time(content.publication_deadline)
    content.suggested_at = service.local_time(content.publication_date)


def demand_queryset():
    return service.planning_demands().select_related('event').annotate(
        publication_deadline=F('due_date'),
    )


class PublicityPlanningView(PublicityAccess, View):
    def get(self, request):
        filters = PublicityPlanningFilters(request.GET)
        queryset = demand_queryset()
        if filters.is_valid():
            data = filters.cleaned_data
            if data['published'] != 'all':
                queryset = queryset.filter(fully_published=data['published'] == 'yes')
            for key, lookup in (
                ('q', 'title__icontains'), ('event', 'event'), ('content_type', 'content_type'),
                ('production', 'status'), ('planning', 'planning_status'),
            ):
                if data[key]:
                    queryset = queryset.filter(**{lookup: data[key]})
            queryset = queryset.annotate(reference_date=Coalesce(
                TruncDate('publication_date', tzinfo=service.LOCAL_ZONE),
                'event__event_date', TruncDate('publication_deadline', tzinfo=service.LOCAL_ZONE),
            ))
            for field, lookup in (('period_from', 'reference_date__gte'), ('period_to', 'reference_date__lte')):
                if data[field]:
                    queryset = queryset.filter(**{lookup: data[field]})
        else:
            queryset = queryset.filter(fully_published=False)
        page = Paginator(queryset.order_by('-created_at', '-pk'), 20).get_page(request.GET.get('page'))
        for content in page:
            demand_row(content)
        query = request.GET.copy()
        query.pop('page', None)
        return render(request, TEMPLATES + 'planning.html', {
            'page_title': 'Planejamento', 'section': 'planning',
            'filters': filters, 'page_obj': page, 'pagination_query': query.urlencode(),
            'has_calendar': True, 'publication_form': PublicationForm(),
            'today': timezone.localdate(timezone=service.LOCAL_ZONE).isoformat(),
        })


class PublicityDemandView(PublicityAccess, View):
    def get(self, request, pk):
        content = get_object_or_404(demand_queryset(), pk=pk)
        demand_row(content)
        requirements = list(service.requirements().filter(task__content=content)
            .select_related('task__content')
            .prefetch_related(Prefetch('deliveries', queryset=MediaDelivery.objects.filter(asset__ready=True).select_related('asset')))
            .order_by('task__sort_order', 'task_id', 'pk'))
        for requirement in requirements:
            requirement.deadline = service.local_input(service.publication_deadline(requirement))
            requirement.approved_delivery = next(
                (delivery for delivery in requirement.deliveries.all() if delivery.pk == requirement.approved_id),
                None,
            )
        scheduled = service.publications().filter(
            requirement__in=service.requirements(), requirement__task__content=content,
            cancelled_at__isnull=True,
        )
        rows = [decorate_publication(publication) for publication in scheduled]
        publications_by_requirement = {}
        for publication in rows:
            publications_by_requirement.setdefault(publication.requirement_id, []).append(publication)
        for requirement in requirements:
            requirement.planned_publications = publications_by_requirement.get(requirement.pk, [])
        template = 'demand_card.html' if request.headers.get('X-Requested-With') == 'XMLHttpRequest' else 'demand.html'
        return render(request, TEMPLATES + template, {
            'page_title': 'Planejamento da demanda', 'section': 'planning', 'has_calendar': True,
            'back_url': reverse('media_publicity_planning'),
            'content': content, 'requirements': requirements, 'publications': rows,
            'production_tasks': content.tasks.filter(publicity_delivery=True).filter(service.final_stage_filter('title')),
            'publication_form': PublicationForm(), 'format_form': AdditionalFormatForm(),
            'format_requests': content.format_requests.select_related('requested_by__member', 'resolved_by__member', 'requirement__task'),
            'is_publicity_leader': is_publicity_leader(request.user),
            'can_correct': can_use_publicity(request.user, CORRECT),
            'today': timezone.localdate(timezone=service.LOCAL_ZONE).isoformat(),
        })

    @transaction.atomic
    def post(self, request, pk):
        content = get_object_or_404(MediaContent.objects.select_for_update(), pk=pk)
        if not service.planning_demands().filter(pk=pk).exists():
            raise Http404
        action = request.POST.get('action')
        if action in ('skip', 'restore'):
            entry = content
            req_id = request.POST.get('requirement', '')
            if req_id:
                entry = get_object_or_404(service.requirements().filter(task__content=content), pk=positive_int(req_id))
            open_publications = MediaPublication.objects.filter(
                requirement__task__content=content, confirmed_at__isnull=True, cancelled_at__isnull=True,
            )
            if req_id:
                open_publications = open_publications.filter(requirement_id=entry.pk)
            if action == 'skip' and open_publications.exists():
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'error': 'Cancele as publicações em aberto antes de marcar como sem divulgação.'}, status=400)
                messages.error(request, 'Cancele as publicações em aberto antes de marcar como sem divulgação.')
            else:
                entry.publicity_not_required = action == 'skip'
                entry.save(update_fields=['publicity_not_required', 'update_at'])
        elif action == 'request_format':
            form = AdditionalFormatForm(request.POST)
            if not form.is_valid():
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'error': form_error(form)}, status=400)
                messages.error(request, form_error(form))
            else:
                data = form.cleaned_data
                if service.requirements().filter(task__content=content, format=data['format'], label__iexact=data['label']).exists():
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'error': 'A demanda já possui esse formato.'}, status=400)
                    messages.error(request, 'A demanda já possui esse formato.')
                elif content.format_requests.filter(status='pending', format=data['format'], label__iexact=data['label']).exists():
                    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                        return JsonResponse({'error': 'Já existe uma solicitação em análise para esse formato.'}, status=400)
                    messages.info(request, 'Já existe uma solicitação em análise para esse formato.')
                else:
                    content.format_requests.create(
                        format=data['format'], label=data['label'], notes=data['notes'], requested_by=request.user,
                    )
                    messages.success(request, 'Formato solicitado à produção.')
        else:
            raise Http404
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': True})
        destination = reverse('media_publicity_demand', args=[pk])
        return redirect(destination)


class PublicityFormatReviewView(PublicityAccess, View):
    def post(self, request, pk):
        if not is_publicity_leader(request.user):
            raise PermissionDenied
        entry = get_object_or_404(MediaFormatRequest, pk=pk)
        decision = request.POST.get('decision')
        if decision not in (MediaFormatRequest.Status.ACCEPTED, MediaFormatRequest.Status.DECLINED):
            raise Http404
        task = positive_int(request.POST.get('task')) if decision == MediaFormatRequest.Status.ACCEPTED else None
        service.resolve_format_request(entry.pk, request.user, decision, task)
        destination = reverse('media_publicity_demand', args=[entry.content_id])
        return redirect(destination)


class PublicityCalendarView(PublicityAccess, View):
    def get(self, request):
        selection = request.GET.get('publicacao')
        return render(request, TEMPLATES + 'calendar.html', {
            'page_title': 'Calendário de Divulgação', 'section': 'calendar', 'has_calendar': True,
            'selected_publication': positive_int(selection) if selection else None,
            'today': timezone.localdate(timezone=service.LOCAL_ZONE).isoformat(),
        })


class PublicityCalendarDataView(PublicityAccess, View):
    def get(self, request):
        filters = PublicityCalendarFilters(request.GET)
        if not filters.is_valid():
            return JsonResponse({'error': form_error(filters)}, status=400)
        try:
            start = date.fromisoformat(request.GET.get('start', '')[:10])
            end = date.fromisoformat(request.GET.get('end', '')[:10])
            if not 0 < (end - start).days <= 62:
                raise ValueError
        except ValueError:
            return JsonResponse({'error': 'Informe um período de até 62 dias.'}, status=400)
        queryset = service.publications().filter(
            requirement__in=service.requirements(),
            scheduled_at__gte=datetime.combine(start, time.min, service.LOCAL_ZONE),
            scheduled_at__lt=datetime.combine(end, time.min, service.LOCAL_ZONE),
        )
        if not filters.cleaned_data['status']:
            queryset = queryset.filter(cancelled_at__isnull=True)
        for field, lookup in (
            ('channel', 'channel'), ('format', 'requirement__format'), ('event', 'requirement__task__content__event'),
            ('responsible', 'responsible_id'), ('status', 'display_status'),
        ):
            value = filters.cleaned_data[field]
            if value:
                queryset = queryset.filter(**{lookup: value})
        counts = {key: 0 for key in service.STATUS}
        events = []
        waiting = 0
        for publication in queryset:
            status = publication.display_status
            counts[status] += 1
            if status in ('waiting', 'overdue') and not publication.available_delivery_id:
                waiting += 1
            requirement = publication.requirement
            events.append({
                'id': publication.pk, 'start': service.local_input(publication.scheduled_at),
                'title': f'{requirement.task.content.title} · {publication.get_channel_display()} · {requirement.label}',
                'color': COLORS[status], 'editable': status not in ('published', 'cancelled'),
                'url': reverse('media_publicity_publication', args=[publication.pk]),
                'extendedProps': {'status': status, 'materialAvailable': bool(publication.available_delivery_id)},
            })
        if request.GET.get('metrics') == '1':
            counts['waiting'] = waiting
            counts['pending'] = service.planning_demands().filter(planning_status__in=('pending', 'partial')).count()
        return JsonResponse({'events': events, 'counts': counts})


def positive_int(value):
    try:
        value = int(value)
        if 0 < value <= 2**63 - 1:
            return value
    except (ValueError, TypeError):
        pass
    raise Http404


def form_error(form):
    return ' '.join(str(error) for errors in form.errors.values() for error in errors)


def decorate_publication(publication):
    publication.status_label = service.STATUS[publication.display_status]
    publication.status_color = COLORS[publication.display_status]
    publication.local_schedule = service.local_time(publication.scheduled_at)
    return publication


class PublicityWarningsView(PublicityAccess, View):
    def get(self, request):
        requirement_id = positive_int(request.GET.get('requirement'))
        requirement = get_object_or_404(MediaDeliveryRequirement.objects.select_related('task__content'), pk=requirement_id)
        try:
            value = service.parse_local(request.GET.get('scheduled_at'))
        except ValidationError as exc:
            return JsonResponse({'error': exc.messages[0]}, status=400)
        pk = positive_int(request.GET['publication']) if request.GET.get('publication') else None
        warnings = service.publication_warnings(value, request.GET.get('channel'), requirement, pk=pk)
        return JsonResponse({'warnings': warnings})


class PublicityPublicationCreateView(PublicityAccess, View):
    def post(self, request):
        form = PublicationForm(request.POST)
        if not form.is_valid():
            return JsonResponse({'error': form_error(form)}, status=400)
        try:
            request_id = uuid.UUID(request.POST.get('request_id', ''))
            requirement = positive_int(request.POST.get('requirement'))
            publication = service.create_publication(requirement, request.user, request_id, form.cleaned_data)
        except ValueError:
            return JsonResponse({'error': 'Identificador da solicitação inválido.'}, status=400)
        except ValidationError as exc:
            return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
        return JsonResponse({'id': publication.pk})


class PublicityPublicationView(PublicityAccess, View):
    def get(self, request, pk):
        publication = decorate_publication(get_object_or_404(service.publications(), pk=pk))
        asset = MediaDelivery.all_objects.select_related('asset').filter(pk=publication.available_delivery_id, asset__ready=True).first()
        changes = list(publication.changes.select_related('actor__member'))
        people_ids = set()
        for change in changes:
            if change.before.get('responsible') and change.before.get('responsible') != change.after.get('responsible'):
                people_ids.update((change.before['responsible'], change.after['responsible']))
        people = User.objects.select_related('member').in_bulk(people_ids)
        for change in changes:
            change.previous_schedule = parse_datetime(change.before['scheduled_at']) if change.before.get('scheduled_at') else None
            change.next_schedule = parse_datetime(change.after['scheduled_at'])
            if change.previous_schedule == change.next_schedule:
                change.previous_schedule = change.next_schedule = None
            if change.before.get('responsible') != change.after.get('responsible'):
                change.previous_responsible = people.get(change.before.get('responsible'))
                change.next_responsible = people.get(change.after.get('responsible'))
        return render(request, TEMPLATES + 'publication.html', {
            'publication': publication, 'form': PublicationForm(publication=publication),
            'delivery': asset if not publication.cancelled_at else None,
            'changes': changes,
            'can_correct': can_use_publicity(request.user, CORRECT),
            'deadline': service.local_input(service.publication_deadline(publication.requirement)),
        })

    def post(self, request, pk):
        publication = get_object_or_404(MediaPublication, pk=pk)
        action = request.POST.get('action')
        values = {}
        if action == 'reopened' and not can_use_publicity(request.user, CORRECT):
            raise PermissionDenied
        if action == 'edited':
            form = PublicationForm(request.POST, publication=publication)
            if not form.is_valid():
                return JsonResponse({'error': form_error(form)}, status=400)
            values = form.cleaned_data
        try:
            revision = positive_int(request.POST.get('revision'))
            service.change_publication(pk, request.user, action, revision, values)
        except ValidationError as exc:
            return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
        return JsonResponse({'ok': True})


class PublicityFileView(PublicityAccess, View):
    def get(self, request, pk):
        publication = get_object_or_404(service.publications(), pk=pk, cancelled_at__isnull=True)
        if not publication.available_delivery_id:
            raise Http404
        delivery = get_object_or_404(MediaDelivery.all_objects.select_related('asset'), pk=publication.available_delivery_id, asset__ready=True)
        return delivery_file_response(delivery, preview=request.GET.get('preview') == '1')


class PublicityDeliveryFileView(PublicityAccess, View):
    def get(self, request, pk):
        requirement = get_object_or_404(service.requirements().filter(approved_id=pk))
        delivery = get_object_or_404(
            MediaDelivery.objects.select_related('asset'),
            pk=pk, requirement=requirement, asset__ready=True, status='approved',
        )
        return delivery_file_response(delivery, preview=request.GET.get('preview') == '1')
