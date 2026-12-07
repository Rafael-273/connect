from collections import defaultdict
from functools import wraps
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from website.forms.paid_traffic import AdForm, CampaignForm, GroupForm, GuidedCampaignForm, LearningForm, ResearchForm
from website.models import (
    ContentFile, MediaSubTeam, PaidAccountState, PaidAd, PaidAdSet, PaidAudit, PaidCampaign, PaidInsight, PaidLearning, PaidOperation, PaidRecommendation, PaidResearch,
)
from website.services.event_media_integration import media_eligible_events
from website.services.ministry_organization import media_ministry, media_teams
from website.services.demands_hub import sync_content_assignments
from website.services.schedule_visibility import can_manage_media_schedules
from website.models.media_content import CONTENT_TYPE_CHOICES, MediaContent
from website.services.paid_traffic import campaigns
from website.services.paid_traffic.access import PAID_PERMISSIONS, allowed
from website.services.paid_traffic.meta import MetaClient, MetaError, cents
from website.services.paid_traffic.metrics import RESULT_KIND, action, summarize, summarize_values
from website.services.paid_traffic.previews import audience_estimate, preview_url
from website.services.paid_traffic.research import SECTIONS, enqueue


def permit(user, permission='view_paidcampaign'):
    if not allowed(user, permission):
        raise PermissionDenied


def local_time(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        with timezone.override(ZoneInfo('America/Sao_Paulo')):
            return view(*args, **kwargs)
    return wrapped


def page(request, template, section, title, **context):
    return render(request, f'member/paid_traffic/{template}.html', {
        'ministry': media_ministry(), 'section': section, 'title': title,
        'can_view_paid_campaigns': allowed(request.user),
        'paid_perms': {name: allowed(request.user, name) for name in PAID_PERMISSIONS}, **context,
    })


def store_asset(uploaded, user):
    asset = ContentFile(original_name=uploaded.name, mime_type=uploaded.content_type,
                        size=uploaded.size, created_by=user, origin='paid_traffic', ready=True)
    asset.file.save(f'paid_traffic/{uuid4().hex}{Path(uploaded.name).suffix.lower()}', uploaded, save=True)
    return asset


def report_error(request, exc):
    messages.error(request, ' '.join(exc.messages))


def filter_campaigns(request):
    rows = PaidCampaign.objects.select_related('event')
    filters = {name: request.GET.get(name, '') for name in ('q', 'status', 'event', 'period', 'campaign')}
    if filters['q']:
        rows = rows.filter(name__icontains=filters['q'][:200])
    status = filters['status']
    if status == 'active':
        rows = rows.filter(Q(status='active', meta_status='') | Q(meta_status='ACTIVE'))
    elif status == 'finished':
        rows = rows.filter(Q(status='finished') | Q(ends_at__lt=timezone.now()))
    elif status in PaidCampaign.Status.values:
        rows = rows.filter(status=status)
    for key, field in [('event', 'event_id'), ('campaign', 'pk')]:
        value = filters[key]
        if value.isdecimal() and len(value) <= 12:
            rows = rows.filter(**{field: int(value)})
    return rows, filters


def chart_points(items):
    peak = max((value for _, value in items), default=0)
    return [{'label': label, 'value': value, 'percent': round(100 * value / peak) if peak else 0}
            for label, value in items]


@login_required(login_url='member_login')
@never_cache
@local_time
def dashboard(request):
    permit(request.user)
    rows, filters = filter_campaigns(request)
    can_metrics = allowed(request.user, 'view_paid_metrics')
    today = timezone.localdate()
    days = int(filters['period']) if filters['period'] in {'7', '30', '90'} else 30
    since = today - timedelta(days=days - 1)
    stats, series, graph_groups = None, [], []
    planned = rows.aggregate(total=Sum('planned_budget'))['total'] or 0
    row_count = rows.count()
    if can_metrics:
        daily = PaidInsight.objects.filter(campaign__in=rows, level='campaign', breakdown='',
                                          since__gte=since, until__lte=today)
        coverage = PaidInsight.objects.filter(breakdown='period', since=since, until=today)
        exact = None
        if row_count == 1:
            exact = coverage.filter(level='campaign', campaign=rows.first()).first()
        elif not any(filters[key] for key in ('q', 'campaign', 'event', 'status')):
            exact = coverage.filter(level='account', entity=settings.PAID_META_ACCOUNT_ID).first()
        single = rows.first() if row_count == 1 else None
        stats = summarize(daily, single, exact.values if exact else None)
        managed_spend = summarize(daily.filter(campaign__external=False))['spend']
        stats['remaining'] = max(0, planned - managed_spend)
        by_day, daily_reach, by_campaign, daily_cost = {}, {}, {}, {}
        for record in daily.order_by('since'):
            value = cents(record.values.get('spend')) or 0
            by_day[record.since] = by_day.get(record.since, 0) + value
            by_campaign[record.campaign_id] = by_campaign.get(record.campaign_id, 0) + value
            if single and record.values.get('reach') is not None:
                daily_reach[record.since] = int(record.values['reach'])
            if single:
                result_type = RESULT_KIND.get(single.objective)
                results = action(record.values, result_type) if result_type else daily_reach.get(record.since)
                if results:
                    daily_cost[record.since] = round(value / results)
        series = chart_points([(day.strftime('%d/%m'), value) for day, value in by_day.items()])
        if daily_reach:
            graph_groups.append(('Alcance por dia', False, chart_points(
                [(day.strftime('%d/%m'), value) for day, value in daily_reach.items()])))
        if daily_cost:
            graph_groups.append(('Custo por resultado ao longo do tempo', True, chart_points(
                [(day.strftime('%d/%m'), value) for day, value in daily_cost.items()])))
        if by_campaign:
            names = dict(rows.values_list('pk', 'name'))
            distribution = sorted(by_campaign.items(), key=lambda item: -item[1])[:10]
            graph_groups.append(('Distribuição do investimento', True, chart_points(
                [(names[key], value) for key, value in distribution])))
        historical_ads = PaidInsight.objects.filter(
            campaign__in=rows, level='ad', breakdown='', since__gte=since, until__lte=today,
        )
        by_ad = {}
        for entity, values in historical_ads.values_list('entity', 'values'):
            by_ad[entity] = by_ad.get(entity, 0) + int(values.get('clicks') or 0)
        if by_ad:
            ads = dict(PaidAd.objects.filter(meta_id__in=by_ad).values_list('meta_id', 'name'))
            graph_groups.append(('Cliques por anúncio', False, chart_points(
                [(ads.get(key, key), value) for key, value in sorted(by_ad.items(), key=lambda item: -item[1])[:10]])))
    alerts = Q(needs_review=True) | Q(ad_sets__ads__delivery_issue__gt='')
    if can_metrics:
        alerts |= Q(recommendations__status='pending')
    issues = rows.filter(alerts).distinct()[:10]
    state = PaidAccountState.objects.filter(account_id=settings.PAID_META_ACCOUNT_ID).first()
    if not (state and state.last_sync) and not series:
        stats = None
    return page(request, 'dashboard', 'dashboard', 'Tráfego Pago', stats=stats, planned=planned, series=series,
                filters=filters, issues=issues, graph_groups=graph_groups, statuses=PaidCampaign.Status.choices,
                active=rows.filter(Q(status='active', meta_status='') | Q(meta_status='ACTIVE')).count(),
                finished=rows.filter(Q(status='finished') | Q(ends_at__lt=timezone.now())).count(),
                state=state,
                events=media_eligible_events().order_by('-event_date')[:100],
                choices=PaidCampaign.objects.all()[:100])


@login_required(login_url='member_login')
@never_cache
def campaign_list(request, create_form=None, guided=None):
    permit(request.user)
    if guided is None:
        guided = allowed(request.user, 'research_paid_market')
    rows, filters = filter_campaigns(request)
    paginator = Paginator(rows, 20).get_page(request.GET.get('page'))
    query = request.GET.copy()
    query.pop('page', None)
    return page(request, 'campaign_list', 'campaigns', 'Campanhas', campaigns=paginator,
                filters=filters, statuses=PaidCampaign.Status.choices, query=query.urlencode(),
                create_form=create_form if create_form is not None and not guided else CampaignForm(),
                guided_form=create_form if guided and create_form is not None else GuidedCampaignForm(prefix='guided'),
                show_create=bool(create_form and create_form.errors) or request.GET.get('criar') == '1',
                guided_create=guided)


@login_required(login_url='member_login')
@require_GET
@never_cache
def location_search(request):
    permit(request.user)
    if not (allowed(request.user, 'research_paid_market') or
            (allowed(request.user, 'change_paidcampaign') and allowed(request.user, 'change_paid_budget'))):
        raise PermissionDenied
    query = request.GET.get('q', '').strip()
    if len(query) < 2 or len(query) > 80:
        return JsonResponse({'results': []})
    try:
        return JsonResponse({'results': MetaClient().locations(query)})
    except MetaError:
        return JsonResponse({'error': 'Não foi possível consultar as localidades. Você pode digitá-las.'}, status=503)


@login_required(login_url='member_login')
@never_cache
@local_time
def campaign_detail(request, pk, group_form=None, group_edit=None):
    permit(request.user)
    campaign = get_object_or_404(PaidCampaign.objects.select_related('event', 'owner'), pk=pk)
    groups = campaign.ad_sets.prefetch_related('ads__asset')
    publication = campaign.operations.filter(kind='publish').order_by('-pk').first()
    can_manage_groups = (not campaign.external and not campaign.meta_id
                         and allowed(request.user, 'change_paidcampaign')
                         and allowed(request.user, 'change_paid_budget'))
    edit_id = request.GET.get('editar_grupo', '')
    if group_form is None and can_manage_groups:
        if edit_id.isdecimal() and len(edit_id) <= 12:
            group_edit = get_object_or_404(campaign.ad_sets, pk=int(edit_id))
        group_form = GroupForm(instance=group_edit or PaidAdSet(campaign=campaign),
                               initial={'starts_at': campaign.starts_at, 'ends_at': campaign.ends_at})
    can_metrics = allowed(request.user, 'view_paid_metrics')
    stats = None
    ad_stats = []
    breakdowns = []
    if can_metrics:
        period = campaign.insights.filter(level='campaign', breakdown='period').order_by('-until', 'since').first()
        daily = campaign.insights.filter(level='campaign', breakdown='')
        final = campaign.insights.filter(level='campaign', breakdown='final').order_by('-until').first()
        if period:
            daily = daily.filter(since__gte=period.since, until__lte=period.until)
        stats = summarize(daily, campaign, period.values if period else None)
        if final:
            stats = summarize(campaign.insights.filter(pk=final.pk), campaign, final.values)
        breakdowns = list(campaign.insights.filter(level='campaign', breakdown__in=['region', 'publisher_platform'])
                          .order_by('-until', 'segment')[:30])
        ads = list(PaidAd.objects.filter(ad_set__campaign=campaign).exclude(meta_id=None))
        if ads:
            ad_values = defaultdict(list)
            for entity, values in campaign.insights.filter(
                level='ad', breakdown='', entity__in=[ad.meta_id for ad in ads],
            ).values_list('entity', 'values'):
                ad_values[entity].append(values)
            ad_stats = [(ad, summarize_values(ad_values[ad.meta_id], campaign)) for ad in ads]
    return page(request, 'campaign_detail', 'campaigns', campaign.name, campaign=campaign, groups=groups,
                back=reverse('paid_campaigns'), group_form=group_form, group_edit=group_edit,
                can_manage_groups=can_manage_groups,
                show_group_dialog=bool(group_form and group_form.errors) or bool(group_edit) or request.GET.get('novo_grupo') == '1',
                stats=stats, ad_stats=ad_stats, breakdowns=breakdowns, learning_form=LearningForm(campaign=campaign, user=request.user),
                publication=publication, operations=campaign.operations.all().order_by('-pk')[:12],
                history=campaign.audit_entries.select_related('user')[:20], writes=settings.PAID_META_WRITES_ENABLED,
                recommendations=campaign.recommendations.order_by('-pk')[:10] if can_metrics else [])


@login_required(login_url='member_login')
@local_time
def campaign_edit(request, pk=None, guided=False):
    permit(request.user)
    permit(request.user, 'change_paidcampaign' if pk else 'add_paidcampaign')
    if guided:
        permit(request.user, 'research_paid_market')
    campaign = get_object_or_404(PaidCampaign, pk=pk) if pk else PaidCampaign(owner=request.user)
    if pk and (campaign.external or campaign.meta_id):
        raise PermissionDenied
    initial = {}
    event_pk = request.GET.get('evento', '')
    if not pk and event_pk.isdecimal() and len(event_pk) <= 12:
        event = get_object_or_404(media_eligible_events(), pk=int(event_pk))
        event_day = timezone.make_aware(timezone.datetime.combine(event.event_date, event.event_time or timezone.datetime.min.time()))
        initial = {'event': event, 'name': event.title, 'strategy': event.description,
                   'ends_at': event_day.replace(hour=23, minute=59) if not event.event_time else event_day}
    form_class = GuidedCampaignForm if guided else CampaignForm
    form = form_class(request.POST if request.method == 'POST' else None, instance=campaign, initial=initial,
                      prefix='guided' if guided and request.POST.get('popup_guided') else None)
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                if pk:
                    current = campaigns.lock_campaign(pk)
                    campaigns.editable(current)
                    if current.planned_budget != int(form.cleaned_data['budget'] * 100):
                        permit(request.user, 'change_paid_budget')
                    before = campaigns.snapshot(current)
                    campaign = form.save(commit=False)
                    campaign.revision = current.revision
                    campaigns.change_revision(campaign)
                else:
                    before = {}
                    campaign = form.save()
                if guided:
                    result = enqueue(request.user, 'Crie uma estratégia para a divulgação desta campanha.',
                                     'deep', [], campaign=campaign,
                                     regions=form.cleaned_data['regions'], brief=f"Materiais: {form.cleaned_data['materials']}")
                campaigns.audit(campaign, request.user, 'edit' if pk else 'create',
                                before=before, after=campaigns.snapshot(campaign))
            if guided:
                return redirect('paid_research_detail', pk=result.pk)
            messages.success(request, 'Campanha salva.')
            return redirect('paid_campaign_detail', pk=campaign.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    if not pk and request.method == 'POST':
        return campaign_list(request, create_form=form, guided=guided)
    return page(request, 'guided' if guided else 'form', 'campaigns',
                'Criação inteligente' if guided else ('Editar campanha' if pk else 'Nova campanha'),
                form=form, back=reverse('paid_campaign_detail', args=[pk]) if pk else reverse('paid_campaigns'))


@login_required(login_url='member_login')
@local_time
def edit_child(request, pk, group=None, ad=None, is_ad=False):
    permit(request.user)
    permit(request.user, 'change_paidcampaign')
    if not is_ad:
        permit(request.user, 'change_paid_budget')
    campaign = get_object_or_404(PaidCampaign, pk=pk)
    if campaign.external or campaign.meta_id:
        raise PermissionDenied
    if not is_ad and request.method == 'GET':
        url = reverse('paid_campaign_detail', args=[pk])
        return redirect(f'{url}?editar_grupo={group}' if group else f'{url}?novo_grupo=1')
    group_obj = get_object_or_404(campaign.ad_sets, pk=group) if group else None
    if is_ad and not group_obj:
        raise Http404
    instance = get_object_or_404(group_obj.ads, pk=ad) if ad else (PaidAd(ad_set=group_obj) if is_ad
                else group_obj or PaidAdSet(campaign=campaign))
    data = request.POST if request.method == 'POST' else None
    if is_ad:
        form = AdForm(data, request.FILES or None, instance=instance, campaign=campaign, user=request.user)
    else:
        form = GroupForm(data, instance=instance, initial={'starts_at': campaign.starts_at, 'ends_at': campaign.ends_at})
    if request.method == 'POST' and form.is_valid():
        try:
            with transaction.atomic():
                current = campaigns.lock_campaign(pk)
                campaigns.editable(current)
                before = campaigns.snapshot(current)
                child = form.save(commit=False)
                if not is_ad:
                    allocated = current.ad_sets.exclude(pk=child.pk).aggregate(total=Sum('budget'))['total'] or 0
                    if allocated + child.budget > current.planned_budget:
                        raise ValidationError('A soma dos grupos ultrapassa o orçamento planejado da campanha.')
                    if not current.starts_at or not current.ends_at or child.starts_at < current.starts_at or child.ends_at > current.ends_at:
                        raise ValidationError('O período do grupo deve estar dentro do período da campanha.')
                if is_ad and form.cleaned_data.get('upload'):
                    child.asset = store_asset(form.cleaned_data['upload'], request.user)
                child.save()
                campaigns.change_revision(current)
                campaigns.audit(current, request.user, 'save_ad' if is_ad else 'save_group', before=before,
                                after={**campaigns.snapshot(current), 'item': child.pk})
            messages.success(request, 'Anúncio salvo.' if is_ad else 'Grupo salvo.')
            return redirect('paid_campaign_detail', pk=pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    if not is_ad and request.method == 'POST':
        return campaign_detail(request, pk, group_form=form, group_edit=group_obj)
    return page(request, 'form', 'campaigns', 'Dados do anúncio' if is_ad else 'Grupo de divulgação',
                form=form, back=reverse('paid_campaign_detail', args=[pk]))


@login_required(login_url='member_login')
@require_POST
def campaign_action(request, pk, action):
    permit(request.user)
    get_object_or_404(PaidCampaign, pk=pk)
    try:
        if action == 'approve':
            campaigns.approve(pk, request.user)
            messages.success(request, 'Investimento aprovado para esta revisão.')
        else:
            campaigns.queue_campaign_operation(pk, request.user, action)
            messages.success(request, 'Operação agendada.')
    except ValidationError as exc:
        report_error(request, exc)
    return redirect('paid_campaign_detail', pk=pk)


@login_required(login_url='member_login')
@require_POST
def save_learning(request, pk):
    permit(request.user)
    permit(request.user, 'change_paidcampaign')
    campaign = get_object_or_404(PaidCampaign, pk=pk)
    form = LearningForm(request.POST, instance=PaidLearning(campaign=campaign), campaign=campaign, user=request.user)
    if form.is_valid():
        learning = form.save()
        campaigns.audit(campaign, request.user, 'save_learning', after={'learning': learning.pk})
        messages.success(request, 'Aprendizado registrado.')
    else:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return redirect('paid_campaign_detail', pk=pk)


@login_required(login_url='member_login')
def asset_preview(request, pk, ad):
    permit(request.user)
    asset = get_object_or_404(PaidAd.objects.select_related('asset'), pk=ad, ad_set__campaign_id=pk).asset
    if not asset or not asset.ready:
        raise Http404
    try:
        stream = asset.storage.open(asset.file.name, 'rb')
    except FileNotFoundError:
        raise Http404 from None
    response = FileResponse(stream, content_type=asset.mime_type)
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required(login_url='member_login')
@never_cache
def meta_preview(request, pk, ad):
    permit(request.user)
    item = get_object_or_404(PaidAd.objects.select_related('ad_set'), pk=ad, ad_set__campaign_id=pk, meta_id__isnull=False)
    frame = None
    error = ''
    try:
        frame = preview_url(MetaClient(), item.meta_id, instagram=request.GET.get('plataforma') == 'instagram')
    except MetaError as exc:
        error = str(exc)
    return page(request, 'meta_detail', 'campaigns', 'Prévia na Meta', item=item, error=error, frame=frame,
                back=reverse('paid_campaign_detail', args=[pk]))


@login_required(login_url='member_login')
@never_cache
def meta_estimate(request, pk, group):
    permit(request.user)
    permit(request.user, 'view_paid_metrics')
    item = get_object_or_404(PaidAdSet, pk=group, campaign_id=pk, meta_id__isnull=False)
    audience = None
    error = ''
    try:
        audience = audience_estimate(MetaClient(), item.meta_id)
    except MetaError as exc:
        error = str(exc)
    return page(request, 'meta_detail', 'campaigns', 'Estimativa de público', item=item, error=error,
                audience=audience, show_estimate=True, back=reverse('paid_campaign_detail', args=[pk]))


@login_required(login_url='member_login')
@never_cache
def research_list(request, pk=None, parent=None):
    permit(request.user, 'research_paid_market')
    if pk:
        permit(request.user)
    campaign = get_object_or_404(PaidCampaign, pk=pk) if pk else None
    previous = get_object_or_404(PaidResearch, pk=parent, user=request.user, status='done') if parent else None
    if previous:
        authorize_research_report(request.user, previous)
    if previous:
        campaign = previous.campaign
    form = ResearchForm(request.POST if request.method == 'POST' else None, request.FILES or None, initial={'mode': 'quick'})
    if request.method == 'POST' and form.is_valid():
        try:
            data = form.cleaned_data
            with transaction.atomic():
                uploaded = data.get('upload')
                asset = store_asset(uploaded, request.user) if uploaded else None
                result = enqueue(request.user, data['question'], data['mode'], data['references'],
                                 campaign=campaign, parent=previous, brief=data['brief'], assets=[asset] if asset else [])
            return redirect('paid_research_detail', pk=result.pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    rows = PaidResearch.objects.filter(user=request.user)
    if not allowed(request.user):
        rows = rows.filter(campaign__isnull=True)
    return page(request, 'research_list', 'research', 'Inteligência de Mercado', form=form, campaign=campaign,
                previous=previous, rows=rows[:20],
                saved=[source for item in rows.filter(status='done')[:40] for source in item.sources
                       if source.get('id') in item.saved_references and source.get('url')],
                learnings=PaidLearning.objects.all().order_by('-pk')[:10]
                if allowed(request.user) and allowed(request.user, 'view_paid_metrics') else [])


def authorize_research_report(user, research):
    if research.campaign_id:
        permit(user)
    if any(source.get('type') in {'history', 'learning'} for source in research.sources):
        permit(user, 'view_paid_metrics')


@login_required(login_url='member_login')
@never_cache
def research_detail(request, pk):
    permit(request.user, 'research_paid_market')
    result = get_object_or_404(PaidResearch, pk=pk, user=request.user)
    authorize_research_report(request.user, result)
    sections = [(label, result.report.get(key, [])) for key, label in SECTIONS.items()]
    ministry = media_ministry()
    can_demand = bool(result.campaign_id and ministry and can_manage_media_schedules(request.user, ministry)
                      and allowed(request.user, 'apply_paid_recommendation'))
    return page(request, 'research_detail', 'research', 'Relatório de estratégia', result=result, sections=sections,
                can_demand=can_demand)


@login_required(login_url='member_login')
@never_cache
def research_status(request, pk):
    permit(request.user, 'research_paid_market')
    result = get_object_or_404(PaidResearch, pk=pk, user=request.user)
    authorize_research_report(request.user, result)
    return JsonResponse({'status': result.status, 'progress': result.progress})


@login_required(login_url='member_login')
@require_POST
@transaction.atomic
def research_cancel(request, pk):
    permit(request.user, 'research_paid_market')
    result = get_object_or_404(PaidResearch, pk=pk, user=request.user)
    if result.campaign_id:
        permit(request.user)
    operation = PaidOperation.objects.select_for_update().get(research=result)
    if PaidResearch.objects.filter(pk=result.pk, status__in=['queued', 'running']).update(status='cancelled'):
        operation.state = 'cancelled'
        operation.save(update_fields=['state'])
    return redirect('paid_research_detail', pk=pk)


@login_required(login_url='member_login')
@local_time
def research_apply(request, pk):
    permit(request.user, 'research_paid_market')
    permit(request.user, 'apply_paid_recommendation')
    permit(request.user)
    result = get_object_or_404(PaidResearch, pk=pk, user=request.user, status='done')
    authorize_research_report(request.user, result)
    draft = result.report['draft']
    current = result.campaign
    if current and (current.external or current.meta_id):
        current = None
    permit(request.user, 'change_paidcampaign' if current else 'add_paidcampaign')
    if request.method == 'POST':
        try:
            plans = draft.get('groups', []) if request.POST.get('create_groups') == 'yes' else []
            prepared = prepare_research_groups(request.user, current, plans) if plans else []
            with transaction.atomic():
                result = PaidResearch.objects.select_for_update().get(pk=result.pk)
                if not current:
                    previous_use = PaidAudit.objects.filter(user=request.user, action='apply_research',
                                                           result__research=result.pk, campaign__isnull=False).first()
                    if previous_use:
                        return redirect('paid_campaign_detail', pk=previous_use.campaign_id)
                if current:
                    current = campaigns.lock_campaign(current.pk)
                    campaigns.editable(current)
                    if current.revision != result.context.get('revision'):
                        raise ValidationError('A campanha mudou. Atualize a pesquisa antes de aplicar.')
                    before = campaigns.snapshot(current)
                    current.strategy = draft['strategy']
                    if prepared:
                        if current.ad_sets.exists():
                            raise ValidationError('A campanha já tem grupos de divulgação.')
                        for plan, places, budget in prepared:
                            group = PaidAdSet.objects.create(
                                campaign=current, name=plan['name'][:200] or 'Grupo de divulgação',
                                locations=places, platforms=plan['platforms'],
                                starts_at=current.starts_at, ends_at=current.ends_at, budget=budget,
                            )
                            for index, copy in enumerate(plan['ad_copy']):
                                name = plan['ad_names'][index] if index < len(plan['ad_names']) else f'Anúncio {index + 1}'
                                PaidAd.objects.create(ad_set=group, name=name[:200], body=copy[:5000])
                    campaigns.change_revision(current)
                else:
                    before = {}
                    current = PaidCampaign.objects.create(
                        owner=request.user, name=draft['name'][:255] or 'Nova campanha',
                        objective=draft['objective'], strategy=draft['strategy'],
                    )
                campaigns.audit(current, request.user, 'apply_research', origin='research', before=before,
                                after=campaigns.snapshot(current), result={'research': result.pk})
            return redirect('paid_campaign_detail', pk=current.pk)
        except ValidationError as exc:
            report_error(request, exc)
        except MetaError as exc:
            messages.error(request, str(exc))
    return page(request, 'research_apply', 'research', 'Revisar estratégia', result=result, current=current, draft=draft)


@login_required(login_url='member_login')
@never_cache
def integration(request):
    permit(request.user, 'manage_paid_integration')
    return page(request, 'integration', 'settings', 'Configurações', configured=bool(
        settings.PAID_META_ACCOUNT_ID and settings.PAID_META_TOKEN),
                state=PaidAccountState.objects.filter(account_id=settings.PAID_META_ACCOUNT_ID).first(),
                writes=settings.PAID_META_WRITES_ENABLED, financial_limit=settings.PAID_ACCOUNT_LIMIT_CENTS)


def prepare_research_groups(user, campaign, plans):
    permit(user, 'change_paid_budget')
    if not campaign or not campaign.starts_at or not campaign.ends_at or campaign.planned_budget <= 0:
        raise ValidationError('Defina datas e orçamento da campanha antes de criar os grupos.')
    client = MetaClient()
    prepared = []
    remainder = campaign.planned_budget
    for index, plan in enumerate(plans):
        locations = []
        for name in dict.fromkeys(plan['regions']):
            matches = [place for place in client.locations(name) if place['name'].casefold() == name.casefold()]
            if len(matches) != 1:
                raise ValidationError(f'A Meta não confirmou a localidade {name}. Revise a estratégia.')
            locations.append(matches[0])
        if not locations or not plan['platforms']:
            raise ValidationError('Cada grupo precisa de regiões e plataformas verificadas.')
        budget = remainder if index == len(plans) - 1 else campaign.planned_budget * plan['investment_percent'] // 100
        if budget <= 0:
            raise ValidationError('O orçamento é insuficiente para os grupos sugeridos.')
        prepared.append((plan, locations, budget))
        remainder -= budget
    return prepared


@login_required(login_url='member_login')
@require_POST
@transaction.atomic
def save_research_reference(request, pk, source):
    permit(request.user, 'research_paid_market')
    result = get_object_or_404(PaidResearch.objects.select_for_update(), pk=pk, user=request.user, status='done')
    authorize_research_report(request.user, result)
    if not any(item.get('id') == source and item.get('url') for item in result.sources):
        raise Http404
    saved = set(result.saved_references)
    if source in saved:
        saved.remove(source)
    else:
        saved.add(source)
    result.saved_references = sorted(saved)
    result.save(update_fields=['saved_references'])
    return redirect('paid_research_detail', pk=pk)


class CreativeDemandForm(forms.Form):
    title = forms.CharField(label='Título da demanda', max_length=200)
    description = forms.CharField(label='Escopo da produção', max_length=5000, widget=forms.Textarea(attrs={'rows': 6}))
    content_type = forms.ChoiceField(label='Tipo de conteúdo', choices=CONTENT_TYPE_CHOICES)
    team = forms.ModelChoiceField(label='Equipe responsável', queryset=MediaSubTeam.objects.none())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['team'].queryset = media_teams().filter(is_active=True).order_by('name')


@login_required(login_url='member_login')
@transaction.atomic
def research_demand(request, pk):
    permit(request.user)
    permit(request.user, 'research_paid_market')
    permit(request.user, 'apply_paid_recommendation')
    ministry = media_ministry()
    if not ministry or not can_manage_media_schedules(request.user, ministry):
        raise PermissionDenied
    result = get_object_or_404(PaidResearch, pk=pk, user=request.user, status='done', campaign__isnull=False)
    authorize_research_report(request.user, result)
    draft = result.report['draft']
    form = CreativeDemandForm(request.POST if request.method == 'POST' else None,
                              initial={'title': f'Materiais · {result.campaign.name}'[:200],
                                       'description': draft['strategy'][:5000]})
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        demand = MediaContent.objects.create(title=data['title'], description=data['description'],
                                             content_type=data['content_type'], sub_team=data['team'],
                                             event=result.campaign.event, priority='medium', status='pending')
        sync_content_assignments(demand, [{'role': 'Produção', 'description': data['description']}])
        campaigns.audit(result.campaign, request.user, 'create_demand', origin='research',
                        after={'demand': demand.pk}, result={'research': result.pk})
        messages.success(request, 'Demanda criada no planejamento da Mídia.')
        return redirect('media_demand_detail_page', pk=demand.pk)
    return page(request, 'form', 'research', 'Revisar demanda de produção', form=form,
                back=reverse('paid_research_detail', args=[pk]))


class BudgetChangeForm(forms.Form):
    investment = forms.DecimalField(label='Novo investimento do grupo (R$)', min_value=1, max_digits=9, decimal_places=2)
    approve_increase = forms.BooleanField(label='Aprovo o aumento do total da campanha', required=False)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if not allowed(user, 'approve_paid_budget'):
            self.fields.pop('approve_increase')


@login_required(login_url='member_login')
def edit_budget(request, pk, group):
    permit(request.user)
    permit(request.user, 'change_paid_budget')
    group_obj = get_object_or_404(PaidAdSet, pk=group, campaign_id=pk, campaign__external=False)
    form = BudgetChangeForm(request.POST if request.method == 'POST' else None, user=request.user,
                            initial={'investment': group_obj.budget / 100})
    if request.method == 'POST' and form.is_valid():
        try:
            campaigns.queue_budget_change(pk, group, request.user, int(form.cleaned_data['investment'] * 100),
                                          form.cleaned_data.get('approve_increase', False))
            messages.success(request, 'Alteração de investimento agendada.')
            return redirect('paid_campaign_detail', pk=pk)
        except ValidationError as exc:
            form.add_error(None, exc)
    return page(request, 'form', 'campaigns', 'Alterar investimento', form=form,
                back=reverse('paid_campaign_detail', args=[pk]))


@login_required(login_url='member_login')
@transaction.atomic
def recommendation_review(request, pk, recommendation):
    permit(request.user)
    permit(request.user, 'view_paid_metrics')
    permit(request.user, 'apply_paid_recommendation')
    campaign = get_object_or_404(PaidCampaign, pk=pk)
    item = get_object_or_404(PaidRecommendation.objects.select_for_update(), pk=recommendation, campaign=campaign)
    if request.method == 'POST' and item.status == 'pending':
        decision = request.POST.get('decision')
        if decision == 'ignore':
            item.status = 'ignored'
        elif decision == 'pause_ad':
            try:
                current = campaigns.lock_campaign(pk)
                if current.revision != item.revision:
                    raise ValidationError('A campanha mudou desde a análise.')
                campaigns.queue_recommended_pause(current, item, request.user)
                item.status = 'queued'
            except ValidationError as exc:
                report_error(request, exc)
                return redirect('paid_recommendation_review', pk=pk, recommendation=recommendation)
        elif decision == 'apply':
            if not allowed(request.user, 'change_paidcampaign'):
                raise PermissionDenied
            try:
                current = campaigns.lock_campaign(pk)
                if current.revision != item.revision:
                    raise ValidationError('A campanha mudou desde a análise.')
                text = request.POST.get('action', '').strip()
                if not text or len(text) > 3500:
                    raise ValidationError('Informe uma ação de até 3.500 caracteres.')
                current.strategy = f'{current.strategy}\n\n{text}'.strip()
                current.save(update_fields=['strategy', 'updated_at'])
                item.status = 'applied'
                item.proposal = {**item.proposal, 'applied_action': text}
            except ValidationError as exc:
                report_error(request, exc)
                return redirect('paid_recommendation_review', pk=pk, recommendation=recommendation)
        else:
            raise PermissionDenied
        item.save(update_fields=['status', 'proposal'])
        campaigns.audit(campaign, request.user, 'review_recommendation', origin='recommendation',
                        recommendation=item, after={'decision': item.status, 'action': item.proposal.get('applied_action')})
        return redirect('paid_campaign_detail', pk=pk)
    return page(request, 'recommendation', 'campaigns', 'Revisar recomendação', item=item,
                back=reverse('paid_campaign_detail', args=[pk]), writes=settings.PAID_META_WRITES_ENABLED)


urlpatterns = [
    path('', dashboard, name='paid_traffic'),
    path('campanhas/', campaign_list, name='paid_campaigns'),
    path('campanhas/assistente/', campaign_edit, {'guided': True}, name='paid_campaign_guided'),
    path('localidades/', location_search, name='paid_location_search'),
    path('campanhas/nova/', campaign_edit, name='paid_campaign_new'),
    path('campanhas/<int:pk>/', campaign_detail, name='paid_campaign_detail'),
    path('campanhas/<int:pk>/editar/', campaign_edit, name='paid_campaign_edit'),
    path('campanhas/<int:pk>/acao/<slug:action>/', campaign_action, name='paid_campaign_action'),
    path('campanhas/<int:pk>/aprendizados/', save_learning, name='paid_learning'),
    path('campanhas/<int:pk>/grupo/', edit_child, name='paid_group_new'),
    path('campanhas/<int:pk>/grupo/<int:group>/', edit_child, name='paid_group_edit'),
    path('campanhas/<int:pk>/grupo/<int:group>/anuncio/', edit_child, {'is_ad': True}, name='paid_ad_new'),
    path('campanhas/<int:pk>/grupo/<int:group>/anuncio/<int:ad>/', edit_child, {'is_ad': True}, name='paid_ad_edit'),
    path('campanhas/<int:pk>/grupo/<int:group>/investimento/', edit_budget, name='paid_group_budget'),
    path('campanhas/<int:pk>/recomendacao/<int:recommendation>/', recommendation_review, name='paid_recommendation_review'),
    path('campanhas/<int:pk>/meta/previa/<int:ad>/', meta_preview, name='paid_meta_preview'),
    path('campanhas/<int:pk>/meta/estimativa/<int:group>/', meta_estimate, name='paid_meta_estimate'),
    path('campanhas/<int:pk>/material/<int:ad>/', asset_preview, name='paid_ad_asset'),
    path('campanhas/<int:pk>/pesquisar/', research_list, name='paid_campaign_research'),
    path('inteligencia/', research_list, name='paid_research'),
    path('inteligencia/<int:pk>/', research_detail, name='paid_research_detail'),
    path('inteligencia/<int:pk>/andamento/', research_status, name='paid_research_status'),
    path('inteligencia/<int:pk>/cancelar/', research_cancel, name='paid_research_cancel'),
    path('inteligencia/<int:pk>/referencia/<slug:source>/', save_research_reference, name='paid_research_reference'),
    path('inteligencia/<int:pk>/demanda/', research_demand, name='paid_research_demand'),
    path('inteligencia/<int:pk>/aplicar/', research_apply, name='paid_research_apply'),
    path('inteligencia/<int:parent>/continuar/', research_list, name='paid_research_followup'),
    path('configuracoes/', integration, name='paid_integration'),
]
