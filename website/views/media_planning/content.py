from django.db import transaction
from django.core.exceptions import ValidationError
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from ...models.media_content import MediaContent
from ...models.media_task import MediaTask, TASK_STATUS_CHOICES
from ...services.demands_hub import (
    DEMAND_QUICK_TYPES,
    DEMAND_TYPES_ORGANIZATIONAL,
    DEMAND_TYPES_TECHNICAL,
    ASSIGNMENT_ROLE_PRESETS,
    CONTENT_STATUS_PROTECTED,
    build_assignment_rows,
    build_event_detail,
    build_free_detail,
    build_sidebar_items,
    content_hub_url,
    content_status_label,
    extra_demand_type_options_for,
    get_demand_type_roles_map,
    get_filter_context,
    get_responsible_picker_options,
    hub_redirect_url,
    parse_selected,
    sync_content_status_from_tasks,
)
from ...services.media_planning import get_available_template_items, get_template_for_event
from ...forms.media_planning import (
    MediaContentForm,
    MediaDemandQuickForm,
    MediaEventQuickForm,
    MediaTaskForm,
)
from .mixins import MediaLeaderRequiredMixin, MediaMemberRequiredMixin


def _task_post_with_datetime(post_data):
    """Une os campos de data e hora usados no editor rápido de etapas."""
    data = post_data.copy()
    if 'due_date_date' in data:
        due_date = data.get('due_date_date', '')
        due_time = data.get('due_date_time', '') or '12:00'
        data['due_date'] = f'{due_date}T{due_time}' if due_date else ''
    return data


class MediaContentListView(MediaMemberRequiredMixin, View):
    """Hub Demandas e Eventos — lista + master-detail."""

    template_name = 'member/media_planning/demands_hub.html'

    def get(self, request, detail_kind=None, detail_pk=None):
        filter_kind = request.GET.get('kind', 'all')
        if filter_kind not in ('all', 'events', 'free'):
            filter_kind = 'all'
        filter_status = request.GET.get('status', 'open')
        if filter_status not in ('open', 'completed', 'all'):
            filter_status = 'open'
        create_mode = request.GET.get('create', '')
        if create_mode not in ('demand', 'event'):
            create_mode = ''

        detail_page = detail_kind in ('event', 'free') and bool(detail_pk)
        # A listagem não usa mais o antigo painel mestre-detalhe: cada item
        # abre sua própria rota de detalhes.
        selected = f'{detail_kind}-{detail_pk}' if detail_page else ''
        sidebar_months = build_sidebar_items(request)
        nav_context = self._nav_context()

        if request.GET.get('fragment') == 'sidebar':
            sidebar_context = {
                **nav_context,
                'sidebar_months': sidebar_months,
                'selected': '',
                'filter_kind': filter_kind,
                'filter_status': filter_status,
                'filter_q': request.GET.get('q', ''),
                'filter_responsible': request.GET.get('responsible', ''),
                'filter_team': request.GET.get('team', ''),
                'filter_event_type': request.GET.get('event_type', ''),
                'filter_period_from': request.GET.get('period_from', ''),
                'filter_period_to': request.GET.get('period_to', ''),
            }
            return JsonResponse({
                'sidebar': render_to_string(
                    'member/media_planning/partials/demands_sidebar.html',
                    sidebar_context,
                    request=request,
                ),
                'detail': render_to_string(
                    'member/media_planning/partials/demands_empty.html',
                    nav_context,
                    request=request,
                ),
            })

        filters = get_filter_context()

        # Keep the first visit useful, but do not rebuild a full detail panel just
        # because the user switched between list tabs.
        if detail_page and not create_mode and not selected and not request.GET.get('kind') and sidebar_months:
            first_month = sidebar_months[0]
            if first_month.get('items') and request.GET.get('auto_select', '1') != '0':
                selected = first_month['items'][0]['key']

        kind, pk = parse_selected(selected)
        if (filter_kind == 'events' and kind != 'event') or (filter_kind == 'free' and kind != 'free'):
            selected = ''
            kind, pk = None, None
        detail = None
        detail_type = None
        event_template = None
        available_template_count = 0
        event_edit_form = None

        if not create_mode and kind == 'event' and pk:
            try:
                detail = build_event_detail(pk)
                detail_type = 'event'
                event_template = get_template_for_event(detail['event'])
                available_template_count = get_available_template_items(detail['event']).count()
                event = detail['event']
                event_edit_form = MediaEventQuickForm(
                    prefix='event-edit',
                    initial={field: getattr(event, field) for field in (
                        'title', 'event_type', 'event_date', 'event_time', 'end_date', 'end_time', 'location', 'description',
                    )},
                )
            except Exception:
                selected = ''
                detail = None
        elif not create_mode and kind == 'free' and pk:
            try:
                detail = build_free_detail(pk)
                detail_type = 'free'
            except Exception:
                selected = ''
                detail = None

        demand_form = MediaDemandQuickForm(prefix='demand')
        event_form = MediaEventQuickForm(prefix='event')
        extra_event_dates = []
        if detail_type == 'event' and detail:
            event = detail['event']
            event_form = MediaEventQuickForm(
                prefix='event',
                initial={field: getattr(event, field) for field in (
                    'title', 'event_type', 'event_date', 'event_time', 'end_date', 'end_time', 'location', 'description',
                )},
            )
            extra_event_dates = [
                {
                    'date': event_date.event_date.strftime('%Y-%m-%d'),
                    'time': event_date.event_time.strftime('%H:%M') if event_date.event_time else '',
                }
                for event_date in detail['event'].dates.all()
            ]
        event_types = list(event_form.fields['event_type'].queryset)
        edit_form = MediaDemandQuickForm(prefix='edit')
        inline_general_form = MediaDemandQuickForm(prefix='inline-general')
        edit_assignments = [{'id': '', 'role': '', 'user_id': '', 'due_days': '', 'due_relation': 'before'}]
        if detail_type == 'free' and detail:
            edit_form = MediaDemandQuickForm(instance=detail['content'], prefix='edit')
            inline_general_form = MediaDemandQuickForm(instance=detail['content'], prefix='inline-general')
            edit_assignments = build_assignment_rows(detail['content'])

        failed_form = getattr(request, 'failed_demand_form', None)
        failed_assignments = getattr(request, 'failed_demand_assignments', [])
        if failed_form is not None:
            if failed_form.prefix == 'edit':
                edit_form = failed_form
                edit_assignments = failed_assignments
            else:
                demand_form = failed_form
        demand_event_id = ''
        demand_event_title = ''
        if create_mode == 'demand' and kind == 'event' and pk:
            from ...models.event import Event
            demand_event_id = str(pk)
            event_obj = Event.objects.filter(pk=pk, is_recurring=False).only('title').first()
            if event_obj:
                demand_event_title = event_obj.title

        from website.services.content_deliveries import FORMATS
        ctx = {
            'delivery_format_choices': FORMATS,
            **nav_context,
            **filters,
            'create_mode': create_mode,
            'demand_event_id': demand_event_id,
            'demand_event_title': demand_event_title,
            'demand_form': demand_form,
            'event_form': event_form,
            'event_types': event_types,
            'extra_event_dates': extra_event_dates,
            'edit_form': edit_form,
            'inline_general_form': inline_general_form,
            'edit_assignments': edit_assignments,
            'demand_assignments': failed_assignments if failed_form is not None and failed_form.prefix == 'demand' else [{'id': '', 'role': '', 'user_id': '', 'due_days': '', 'due_relation': 'before', 'due_date': '', 'description': '', 'is_custom_role': False}],
            'blank_assignment': {'id': '', 'role': '', 'user_id': '', 'due_days': '', 'due_relation': 'before', 'due_date': '', 'description': '', 'is_custom_role': False},
            'demand_type_roles': get_demand_type_roles_map(),
            'assignment_role_presets': ASSIGNMENT_ROLE_PRESETS,
            'edit_mode': request.GET.get('edit', '') == '1',
            'edit_for_event': detail_type == 'event',
            'hub_url': hub_redirect_url(request),
            'demand_quick_types': DEMAND_QUICK_TYPES,
            'demand_types_technical': DEMAND_TYPES_TECHNICAL,
            'demand_types_organizational': DEMAND_TYPES_ORGANIZATIONAL,
            'extra_demand_type_options': extra_demand_type_options_for(
                getattr(edit_form.instance, 'content_type', None),
                getattr(demand_form.instance, 'content_type', None),
            ),
            'responsible_options': get_responsible_picker_options(),
            'sidebar_months': sidebar_months,
            'selected': selected,
            'detail': detail,
            'detail_type': detail_type,
            'detail_page': detail_page,
            'event_template': event_template,
            'available_template_count': available_template_count,
            'event_edit_form': event_edit_form,
            'event_edit_extra_dates': [
                {
                    'date': date.event_date.strftime('%Y-%m-%d'),
                    'time': date.event_time.strftime('%H:%M') if date.event_time else '',
                }
                for date in detail['event'].dates.all()
            ] if detail_type == 'event' and detail else [],
            'filter_kind': filter_kind,
            'filter_status': filter_status,
            'filter_q': request.GET.get('q', ''),
            'filter_responsible': request.GET.get('responsible', ''),
            'filter_team': request.GET.get('team', ''),
            'filter_event_type': request.GET.get('event_type', ''),
            'filter_period_from': request.GET.get('period_from', ''),
            'filter_period_to': request.GET.get('period_to', ''),
        }
        return render(request, self.template_name, ctx)


class MediaDemandsPanelView(MediaMemberRequiredMixin, View):
    """Retorna HTML parcial do painel de detalhe (desktop AJAX)."""

    def get(self, request):
        kind, pk = parse_selected(request.GET.get('selected', ''))
        event_template = None
        available_template_count = 0

        if kind == 'event' and pk:
            detail = build_event_detail(pk)
            event = detail['event']
            event_form = MediaEventQuickForm(
                prefix='event',
                initial={field: getattr(event, field) for field in (
                    'title', 'event_type', 'event_date', 'event_time', 'end_date', 'end_time', 'location', 'description',
                )},
            )
            event_template = get_template_for_event(detail['event'])
            available_template_count = get_available_template_items(detail['event']).count()
            return render(request, 'member/media_planning/partials/demands_detail_event.html', {
                **self._nav_context(),
                'detail': detail,
                'event_template': event_template,
                'available_template_count': available_template_count,
                'event_form': event_form,
                'event_types': list(event_form.fields['event_type'].queryset),
                'extra_event_dates': [
                    {
                        'date': event_date.event_date.strftime('%Y-%m-%d'),
                        'time': event_date.event_time.strftime('%H:%M') if event_date.event_time else '',
                    }
                    for event_date in detail['event'].dates.all()
                ],
                'selected': request.GET.get('selected'),
            })
        if kind == 'free' and pk:
            detail = build_free_detail(pk)
            return render(request, 'member/media_planning/partials/demands_detail_free.html', {
                **self._nav_context(),
                'detail': detail,
                'selected': request.GET.get('selected'),
                'hub_url': hub_redirect_url(request),
                'filter_kind': request.GET.get('kind', 'all'),
            })
        return render(request, 'member/media_planning/partials/demands_empty.html', {
            **self._nav_context(),
        })


class MediaContentCreateView(MediaLeaderRequiredMixin, View):
    template_name = 'member/media_planning/content_form.html'

    def get(self, request):
        initial = {}
        month_plan_pk = request.GET.get('month_plan', '')
        event_pk = request.GET.get('event', '')
        category_pk = request.GET.get('category', '')  # MediaContentCategory PK
        content_type = request.GET.get('content_type', '')

        if event_pk:
            initial['event'] = event_pk
        if content_type:
            initial['content_type'] = content_type
        if category_pk:
            try:
                from ...models.media_month_plan import MediaContentCategory
                cat = MediaContentCategory.objects.get(pk=category_pk)
                initial['content_type'] = cat.content_type
            except Exception:
                pass

        ctx = {
            **self._nav_context(),
            'form': MediaContentForm(initial=initial),
            'action': 'create',
            '_month_plan_pk': month_plan_pk,
            '_category_pk': category_pk,
            'prefill_event': event_pk,
        }
        return render(request, self.template_name, ctx)

    def post(self, request):
        form = MediaContentForm(request.POST)
        if form.is_valid():
            content = form.save(commit=False)
            month_plan_pk = request.POST.get('_month_plan_pk', '')
            category_pk = request.POST.get('_category_pk', '')
            if month_plan_pk:
                from ...models.media_month_plan import MediaMonthPlan
                try:
                    content.month_plan = MediaMonthPlan.objects.get(pk=month_plan_pk)
                except MediaMonthPlan.DoesNotExist:
                    pass
            if category_pk:
                from ...models.media_month_plan import MediaContentCategory
                try:
                    content.category = MediaContentCategory.objects.get(pk=category_pk)
                except MediaContentCategory.DoesNotExist:
                    pass
            content.save()
            messages.success(request, f'Conteúdo "{content.title}" criado com sucesso!')
            if content.month_plan_id:
                plan = content.month_plan
                if content.event_id:
                    return redirect(
                        'media_plan_macro_event',
                        year=plan.year,
                        month=plan.month,
                        event_pk=content.event_id,
                    )
                if content.category_id:
                    return redirect(
                        'media_plan_macro_category',
                        year=plan.year,
                        month=plan.month,
                        category_pk=content.category_id,
                    )
                return redirect('media_plan_step', year=plan.year, month=plan.month, step=2)
            if content.event_id:
                return redirect(f"{reverse('media_content_list')}?selected=event-{content.event_id}")
            return redirect('media_category_contents', content_type=content.content_type)
        ctx = {
            **self._nav_context(),
            'form': form,
            'action': 'create',
            '_month_plan_pk': request.POST.get('_month_plan_pk', ''),
            '_category_pk': request.POST.get('_category_pk', ''),
        }
        return render(request, self.template_name, ctx)


class MediaContentUpdateView(MediaLeaderRequiredMixin, View):
    template_name = 'member/media_planning/content_form.html'

    def get(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        ctx = {
            **self._nav_context(),
            'form': MediaContentForm(instance=content),
            'content': content,
            'action': 'edit',
        }
        return render(request, self.template_name, ctx)

    def post(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        form = MediaContentForm(request.POST, instance=content)
        if form.is_valid():
            content = form.save()
            messages.success(request, f'Conteúdo "{content.title}" atualizado!')
            return redirect(content_hub_url(content))
        ctx = {
            **self._nav_context(),
            'form': form,
            'content': content,
            'action': 'edit',
        }
        return render(request, self.template_name, ctx)


class MediaContentDeleteView(MediaLeaderRequiredMixin, View):
    def post(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        title = content.title
        content.delete()
        messages.success(request, f'Conteúdo "{title}" excluído.')
        next_url = request.POST.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('media_content_list')


class MediaTaskCreateView(MediaLeaderRequiredMixin, View):
    def post(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        form = MediaTaskForm(_task_post_with_datetime(request.POST), content=content)
        if form.is_valid():
            task = form.save(commit=False)
            task.content = content
            task.publicity_delivery = request.POST.get('publicity_delivery', '1') != '0'
            task.save()
            messages.success(request, f'Tarefa "{task.title}" criada!')
        else:
            messages.error(request, 'Erro ao criar a tarefa. Verifique os campos.')
        next_url = request.POST.get('next', '')
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect(content_hub_url(content))


class MediaTaskUpdateView(MediaMemberRequiredMixin, View):
    """Atualiza uma única etapa a partir do painel de detalhes."""

    @transaction.atomic
    def post(self, request, pk):
        task = get_object_or_404(MediaTask, pk=pk)
        if request.POST.get('status') == 'in_review' and task.status != 'in_review':
            messages.error(request, 'A etapa entra em revisão após o envio das entregas obrigatórias.')
            return redirect(content_hub_url(task.content))
        if task.status == 'in_review' and request.POST.get('status') != 'in_review':
            messages.error(request, 'Avalie as entregas para alterar o status desta etapa.')
            return redirect(content_hub_url(task.content))
        if request.POST.get('status') == 'completed' and task.status != 'completed' and task.delivery_requirements.filter(active=True, required=True).exists():
            messages.error(request, 'Aprove as entregas para concluir esta etapa.')
            return redirect(content_hub_url(task.content))
        form = MediaTaskForm(_task_post_with_datetime(request.POST), instance=task, content=task.content)
        if form.is_valid():
            try:
                with transaction.atomic():
                    task = form.save(commit=False)
                    if request.POST.get('publicity_delivery') in ('0', '1'):
                        task.publicity_delivery = request.POST['publicity_delivery'] == '1'
                    task.save()
                    if request.POST.get('delivery_formats_present') == '1':
                        from website.services.content_deliveries import configure_requirements
                        configure_requirements(task, request.POST.getlist('delivery_formats'),
                                               request.POST.get('delivery_other_format', ''))
                    sync_content_status_from_tasks(task.content)
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            else:
                messages.success(request, f'Etapa "{task.title}" atualizada!')
        else:
            messages.error(request, 'Não foi possível atualizar a etapa. Verifique os campos.')

        next_url = request.POST.get('next', '')
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect(content_hub_url(task.content))


class MediaTaskDeleteView(MediaLeaderRequiredMixin, View):
    """Remove uma etapa e recalcula o status da demanda."""

    def post(self, request, pk):
        task = get_object_or_404(MediaTask.objects.select_related('content'), pk=pk)
        content = task.content
        title = task.title
        task.delete()
        if content.tasks.exists():
            sync_content_status_from_tasks(content)
        elif content.status not in CONTENT_STATUS_PROTECTED and content.status != 'pending':
            MediaContent.objects.filter(pk=content.pk).update(status='pending', update_at=timezone.now())
        messages.success(request, f'Etapa "{title}" excluída.')

        next_url = request.POST.get('next', '')
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect(content_hub_url(content))


class MediaTaskUpdateStatusView(MediaMemberRequiredMixin, View):
    @transaction.atomic
    def post(self, request, pk):
        task = get_object_or_404(MediaTask, pk=pk)
        new_status = request.POST.get('status', '')
        if new_status == 'toggle':
            new_status = 'pending' if task.status == 'completed' else 'completed'
        valid_statuses = [c[0] for c in TASK_STATUS_CHOICES]
        if new_status in valid_statuses:
            if task.status == 'in_review' or (new_status in ('completed', 'in_review') and task.delivery_requirements.filter(active=True, required=True).exists()):
                return JsonResponse({'error': 'Avalie as entregas para alterar o status desta etapa.'}, status=400)
            if new_status == 'completed':
                from website.services.content_deliveries import assert_complete
                try:
                    assert_complete(task)
                except ValidationError as exc:
                    return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
            task.status = new_status
            task.save(update_fields=['status', 'update_at'])
            content_status = sync_content_status_from_tasks(task.content)
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'status': new_status,
                    'label': task.get_status_display(),
                    'content_status': content_status,
                    'content_label': content_status_label(content_status),
                })
            messages.success(
                request,
                f'Status atualizado para "{task.get_status_display()}".',
            )
        next_url = request.POST.get('next')
        if next_url:
            return redirect(next_url)
        content = get_object_or_404(MediaContent, pk=task.content_id)
        return redirect(content_hub_url(content))


class MediaTaskUpdateDescriptionView(MediaMemberRequiredMixin, View):
    def post(self, request, pk):
        from django.utils.html import linebreaks, strip_tags, urlize

        task = get_object_or_404(MediaTask, pk=pk)
        description = request.POST.get('description', '').strip()
        task.description = description
        task.save(update_fields=['description', 'update_at'])
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            # Descrições legadas podem conter HTML do editor. Nos cards elas
            # são apenas um resumo textual, portanto nunca exibimos as tags.
            plain_description = strip_tags(description)
            html = linebreaks(urlize(plain_description, autoescape=True), autoescape=True) if description else ''
            return JsonResponse({'description': description, 'description_html': html})
        next_url = request.POST.get('next')
        if next_url:
            return redirect(next_url)
        content = get_object_or_404(MediaContent, pk=task.content_id)
        return redirect(content_hub_url(content))


class MediaCommentCreateView(MediaMemberRequiredMixin, View):
    def post(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        from ...forms.media_planning import MediaCommentForm as _Form
        form = _Form(request.POST)
        if form.is_valid():
            comment = form.save(commit=False)
            comment.author = request.user
            comment.content = content
            comment.save()
        else:
            messages.error(request, 'Não foi possível adicionar o comentário.')
        return redirect(content_hub_url(content))


class MediaAttachmentCreateView(MediaMemberRequiredMixin, View):
    def post(self, request, pk):
        content = get_object_or_404(MediaContent, pk=pk)
        from ...forms.media_planning import MediaAttachmentForm as _Form
        form = _Form(request.POST, request.FILES)
        if form.is_valid():
            attachment = form.save(commit=False)
            attachment.content = content
            attachment.uploaded_by = request.user
            attachment.save()
            messages.success(request, f'Arquivo "{attachment.name}" anexado!')
        else:
            messages.error(request, 'Erro ao enviar o arquivo. Verifique o tipo e tamanho.')
        return redirect(content_hub_url(content))
