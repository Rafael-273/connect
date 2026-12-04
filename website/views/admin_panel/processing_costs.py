"""Administrative processing ledger (no provider credentials in the browser)."""
from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.paginator import Paginator
from django.db.models import Avg, Count, Q, Sum, Max, F, ExpressionWrapper, DurationField
from django.db.models.functions import TruncDate, Cast
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View
from django.utils.dateparse import parse_date
from django.utils import timezone
from datetime import timedelta

from ...models.external_media import ExternalMediaProject
from ...models.processing_costs import ProcessingAttempt, ProcessingInvoice, ProcessingExchangeRate, ProxyUsageEvent, ProcessingMetric, ProcessingAlert, ProcessingAlertRule
from ...processing_costs.analytics import conversion_total, comparable_samples
from ...processing_costs.alerts import KINDS
from ...processing_costs.operations import OPERATIONS

from ...models.processing_costs import ProcessingRun
from ...external_media.ffmpeg_versions import local_ffmpeg_versions


class AdminProcessingCostsView(LoginRequiredMixin, UserPassesTestMixin, View):
    def test_func(self):
        user = self.request.user
        return user.is_superuser or user.user_type == 'admin'

    @staticmethod
    def segmentation_totals(base, request, attempts):
        from django.db.models import BigIntegerField
        from django.db.models.fields.json import KeyTextTransform
        from ...models.media_segmentation import MediaSegmentationReservation, MediaSegmentationRequest, MediaSegmentationAsset

        if request.GET.get('operation') not in (None, '', 'person-segmentation'):
            return None
        if request.GET.get('stage') not in (None, '', 'timeline'):
            return None
        if not settings.PERSON_SEGMENTATION_ENABLED and not MediaSegmentationRequest.objects.exists():
            return None
        operation = 'person-segmentation'
        runs = base.filter(operation=operation)
        charged = attempts.filter(run__operation=operation)
        requests = MediaSegmentationRequest.objects.all()
        blocks = ProcessingMetric.objects.filter(operation=operation, phase='segmentation_limit_block')
        for param, lookup in [('project', 'project_id'), ('template', 'project__template_version__template_id')]:
            value = request.GET.get(param, '')
            if value.isdigit():
                requests = requests.filter(**{lookup: value})
                blocks = blocks.filter(**{lookup: value})
        for param, lookup in [('start', 'created_at__date__gte'), ('end', 'created_at__date__lte')]:
            try:
                date = parse_date(request.GET.get(param, ''))
            except ValueError:
                date = None
            if date:
                requests = requests.filter(**{lookup: date})
                blocks = blocks.filter(**{lookup: date})
        ready = MediaSegmentationAsset.objects.filter(status='ready', reservation__run__in=runs)
        stored = ready.aggregate(bytes=Sum('bytes'), frames=Sum(Cast(KeyTextTransform('frames', 'metadata'), BigIntegerField())),
                                 ms=Sum(F('end_ms')-F('start_ms')))
        usage = MediaSegmentationReservation.objects.filter(run__in=runs)
        today = timezone.localdate()
        details = requests.aggregate(requests=Count('pk'), reused=Count('pk', filter=Q(reused_ms__gt=0)),
                                     reused_ms=Sum('reused_ms'))
        details.update(charged.aggregate(mean_usd=Avg('estimated_usd'), confirmed_usd=Sum('confirmed_usd'),
            mean_duration=Avg(F('finished_at')-F('started_at')), retries=Count('pk', filter=Q(number__gt=0))))
        details.update(stored, executions=runs.filter(external_id__isnull=False).count(),
            failures=usage.filter(status='failed').count(), blocked=blocks.count(),
            today_ms=usage.filter(created_at__date=today).aggregate(ms=Sum('reserved_ms'))['ms'],
            month_ms=usage.filter(created_at__date__gte=today.replace(day=1)).aggregate(ms=Sum('reserved_ms'))['ms'])
        return details

    def get(self, request):
        base = ProcessingRun.objects.all()
        for param, lookup in [('operation', 'operation'), ('status', 'status'), ('stage', 'stage'),
                              ('plan', 'compute_plan'), ('version', 'code_version'), ('project', 'project_id'),
                              ('template', 'project__template_version__template_id')]:
            value = request.GET.get(param, '').strip()
            if value and (param not in ('project', 'template') or value.isdigit()):
                base = base.filter(**{lookup: value})
        for param, lookup in [('start', 'requested_at__date__gte'), ('end', 'requested_at__date__lte')]:
            try:
                date = parse_date(request.GET.get(param, ''))
            except ValueError:
                date = None
            if date:
                base = base.filter(**{lookup: date})
        runs = base.select_related('project', 'mediasegmentationreservation').annotate(
            estimate=Sum('attempts__estimated_usd'), confirmed=Sum('attempts__confirmed_usd'),
            attempt_count=Count('attempts'),
            estimated_count=Count('attempts', filter=Q(attempts__estimated_usd__isnull=False)),
            confirmed_count=Count('attempts', filter=Q(attempts__confirmed_usd__isnull=False)),
        ).order_by('-requested_at', '-pk')
        attempts = ProcessingAttempt.objects.filter(run_id__in=base.values('pk'))
        today = timezone.localdate()
        totals = {label: attempts.filter(run__requested_at__date__gte=start, run__requested_at__date__lte=today).aggregate(value=Sum('estimated_usd'))['value']
                  for label, start in [('today', today), ('week', today-timedelta(days=6)), ('month', today.replace(day=1))]}
        totals['all'] = attempts.aggregate(value=Sum('estimated_usd'))['value']
        project_count = base.exclude(project__isnull=True).values('project_id').distinct().count()
        priced_project_count = attempts.filter(estimated_usd__isnull=False, run__project__isnull=False).values('run__project_id').distinct().count()
        project_estimated_total = attempts.filter(run__project__isnull=False).aggregate(value=Sum('estimated_usd'))['value']
        duration = ExpressionWrapper(F('finished_at')-F('started_at'), output_field=DurationField())
        timing = attempts.filter(started_at__isnull=False, finished_at__isnull=False).aggregate(total=Sum(duration), mean=Avg(duration), cpu=Sum('cpu_seconds'))
        groups = attempts.values('run__stage').annotate(value=Sum('estimated_usd'), count=Count('pk')).order_by('run__stage')
        operations = attempts.values('run__operation').annotate(value=Sum('estimated_usd'), count=Count('pk'), duration=Sum(duration), mean=Avg(duration)).order_by(F('value').desc(nulls_last=True))[:25]
        versions = attempts.values('run__code_version').annotate(value=Sum('estimated_usd'), count=Count('pk')).order_by(F('value').desc(nulls_last=True))[:25]
        daily = attempts.filter(run__requested_at__isnull=False).annotate(day=TruncDate('run__requested_at')).values('day').annotate(value=Sum('estimated_usd')).order_by('day')
        daily = list(daily)
        max_daily = max((row['value'] or 0 for row in daily), default=0)
        for row in daily:
            row['bar'] = round(float((row['value'] or 0) * 100 / max_daily), 1) if max_daily else 0
        projects = attempts.filter(run__project__isnull=False).values('run__project_id', 'run__project__name').annotate(value=Sum('estimated_usd')).order_by(F('value').desc(nulls_last=True))[:10]
        brl, brl_count = conversion_total(attempts)
        confirmed_brl, confirmed_brl_count = conversion_total(attempts, 'confirmed_usd')
        # Proxy events are recorded independently of runs: do not multiply joins.
        events = ProxyUsageEvent.objects.all()
        event_operation = request.GET.get('operation', '').strip()
        event_stage = request.GET.get('stage', '').strip()
        event_template = request.GET.get('template', '').strip()
        if event_operation:
            events = events.filter(operation=event_operation)
        if event_stage:
            events = events.filter(operation__in=[name for name, spec in OPERATIONS.items() if spec.stage == event_stage])
        if event_template.isdigit():
            events = events.filter(project__template_version__template_id=event_template)
        project_filter = request.GET.get('project', '').strip()
        if project_filter.isdigit():
            events = events.filter(project_id=project_filter)
        for param, lookup in [('start', 'created_at__date__gte'), ('end', 'created_at__date__lte')]:
            try:
                date = parse_date(request.GET.get(param, ''))
            except ValueError:
                date = None
            if date:
                events = events.filter(**{lookup: date})
        proxy_counts = dict(events.values_list('kind').annotate(n=Count('id')))
        segmentation = self.segmentation_totals(base, request, attempts)
        page = Paginator(runs, 50).get_page(request.GET.get('page'))
        return render(request, 'admin_panel/external_media/processing_costs.html', {
            'page': page, 'operation': request.GET.get('operation', ''), 'status': request.GET.get('status', ''),
            'local_media_versions': local_ffmpeg_versions(), 'totals': totals, 'groups': groups,
            'operations': operations, 'versions': versions, 'daily': daily, 'projects': projects,
            'timing': timing, 'mean_project': project_estimated_total/priced_project_count if project_estimated_total is not None and priced_project_count else None,
            'failure_cost': attempts.filter(status__in=['failed', 'error']).aggregate(v=Sum('estimated_usd'))['v'],
            'retry_cost': attempts.filter(number__gt=0).aggregate(v=Sum('estimated_usd'))['v'],
            'brl': brl, 'brl_count': brl_count, 'confirmed_brl': confirmed_brl, 'confirmed_brl_count': confirmed_brl_count, 'proxy_counts': proxy_counts,
            'segmentation_totals': segmentation,
            'comparisons': comparable_samples(attempts), 'rates': ProcessingExchangeRate.objects.select_related('recorded_by').order_by('-effective_from')[:20],
            'alert_rules': ProcessingAlertRule.objects.order_by('kind'), 'alert_kinds': KINDS.items(),
            'alerts': ProcessingAlert.objects.select_related('rule').order_by('-created_at')[:30],
            'dispatch_pending': base.filter(dispatch_status='pending').count(),
            'dispatch_uncertain': base.filter(dispatch_status__in=['uncertain', 'expired']).count(),
            'dispatch_confirmed': base.filter(dispatch_status='confirmed').count(),
            'unlinked_remote': base.filter(external_id__isnull=False, project__isnull=True).count(),
            'run_count': base.count(), 'workflow_count': base.filter(external_id__isnull=False).count(), 'priced_project_count': priced_project_count, 'project_count': project_count,
            'unidentified_count': base.filter(project__isnull=True).count(),
            'sync_error_count': base.exclude(sync_error='').count(),
            'pending_count': base.filter(last_synced_at__isnull=True).count(),
            'unpriced_count': attempts.filter(estimated_usd__isnull=True).count(),
            'last_sync': base.filter(last_synced_at__isnull=False).order_by('-last_synced_at').values_list('last_synced_at', flat=True).first(),
            'invoices': ProcessingInvoice.objects.order_by('-period_end')[:20],
        })


class AdminProcessingProjectView(AdminProcessingCostsView):
    def get(self, request, project_id):
        project = get_object_or_404(ExternalMediaProject, pk=project_id)
        runs = list(ProcessingRun.objects.filter(project=project).prefetch_related('attempts__rate').order_by('stage', 'requested_at'))
        attempts = ProcessingAttempt.objects.filter(run__project=project)
        amounts = attempts.aggregate(estimated=Sum('estimated_usd'), confirmed=Sum('confirmed_usd'), cpu=Sum('cpu_seconds'))
        brl, brl_count = conversion_total(attempts)
        confirmed_brl, confirmed_brl_count = conversion_total(attempts, 'confirmed_usd')
        stages = {key: {'key': key, 'label': label, 'runs': [], 'duration': None, 'queue': None, 'estimated': None, 'confirmed': None, 'known': None}
                  for key, label in [('source_media', 'Blocos'), ('preprocessing', 'Pré-processamento'),
                                     ('timeline', 'Timeline'), ('final_render', 'Renderização final'), ('export', 'Exportação'), ('unidentified', 'Não identificada')]}
        for run in runs:
            group = stages.setdefault(run.stage, {'key': run.stage, 'label': run.stage, 'runs': [], 'duration': None, 'queue': None, 'estimated': None, 'confirmed': None, 'known': None})
            group['runs'].append(run)
            for attempt in run.attempts.all():
                if attempt.started_at and attempt.finished_at:
                    group['duration'] = (group['duration'] or 0) + max(0, (attempt.finished_at-attempt.started_at).total_seconds())
                if attempt.enqueued_at and attempt.started_at:
                    group['queue'] = (group['queue'] or 0) + max(0, (attempt.started_at-attempt.enqueued_at).total_seconds())
                known = attempt.confirmed_usd if attempt.confirmed_usd is not None else attempt.estimated_usd
                for key, value in [('estimated', attempt.estimated_usd), ('confirmed', attempt.confirmed_usd), ('known', known)]:
                    if value is not None:
                        group[key] = (group[key] or 0) + value
        elapsed = ((project.finished_at or timezone.now())-project.started_at).total_seconds() if project.started_at else None
        proxy_counts = dict(ProxyUsageEvent.objects.filter(project=project).values_list('kind').annotate(n=Count('id')))
        return render(request, 'admin_panel/external_media/processing_project.html', {
            'project': project, 'runs': runs, 'stages': stages.values(), 'elapsed': elapsed,
            'estimated': amounts['estimated'], 'confirmed': amounts['confirmed'], 'cpu': amounts['cpu'],
            'known': sum((x['known'] for x in stages.values() if x['known'] is not None), 0) if any(x['known'] is not None for x in stages.values()) else None,
            'brl': brl, 'brl_count': brl_count, 'confirmed_brl': confirmed_brl, 'confirmed_brl_count': confirmed_brl_count, 'proxy_counts': proxy_counts,
            'proxy_events': ProxyUsageEvent.objects.filter(project=project).select_related('proxy').order_by('-created_at')[:100],
            'attempt_count': attempts.count(), 'failure_count': attempts.filter(status__in=['failed', 'error']).count(),
            'retry_count': attempts.filter(number__gt=0).count(), 'run_count': len(runs),
            'final_count': sum(run.stage == 'final_render' for run in runs),
            'processing_seconds': (sum(x['duration'] for x in stages.values() if x['duration'] is not None) if any(x['duration'] is not None for x in stages.values()) else None),
            'queue_seconds': sum(x['queue'] for x in stages.values() if x['queue'] is not None) if any(x['queue'] is not None for x in stages.values()) else None,
            'metrics': ProcessingMetric.objects.filter(project=project).values('phase', 'measurement_scope').annotate(count=Count('id'), total=Sum('duration_ms'), cpu=Sum('cpu_seconds'), peak=Max('peak_memory_bytes'), transferred=Sum('transferred_bytes')).order_by('phase'),
            'unpriced_count': attempts.filter(estimated_usd__isnull=True).count(),
        })


class AdminProcessingSyncView(AdminProcessingCostsView):
    def post(self, request):
        from django.contrib import messages
        from ...processing_costs.sync import sync_pending
        try:
            result = sync_pending(limit=1)
            try:
                from ...processing_costs.alerts import evaluate_alerts
                evaluate_alerts()
            except Exception:
                # Alert delivery must not invalidate a successful sync.
                pass
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                from django.http import JsonResponse
                return JsonResponse({'updated': result['ok'], 'error': bool(result['error'] or result['unavailable'])})
            if result['error'] or result['unavailable']:
                messages.warning(request, 'Não foi possível atualizar o Render; dados locais preservados.')
            else:
                messages.success(request, 'Consulta limitada concluída.')
        except Exception:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                from django.http import JsonResponse
                return JsonResponse({'updated': 0, 'error': True}, status=503)
            messages.error(request, 'Não foi possível consultar o Render.')
        return redirect('admin_external_media_costs')


class AdminProcessingInvoiceView(AdminProcessingCostsView):
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from django.contrib import messages
        from django.db import IntegrityError, transaction
        try:
            start, end = parse_date(request.POST.get('period_start', '')), parse_date(request.POST.get('period_end', ''))
            amount = Decimal(request.POST.get('amount_usd', ''))
            reference, source = request.POST.get('reference', '').strip(), request.POST.get('source', '').strip()
            if not start or not end or end < start or not amount.is_finite() or amount < 0 or not reference or not source:
                raise ValueError('Dados inválidos')
            if len(reference) > 160 or len(source) > 500 or amount.as_tuple().exponent < -6 or amount.adjusted() >= 14:
                raise ValueError('Dados fora dos limites')
            with transaction.atomic():
                ProcessingInvoice.objects.create(provider='render', reference=reference, source=source,
                    period_start=start, period_end=end, amount_usd=amount, recorded_by=request.user)
            messages.success(request, 'Valor oficial registrado sem atribuição automática a execuções.')
        except (ValueError, InvalidOperation, IntegrityError):
            messages.error(request, 'Não foi possível registrar a fatura. Confira datas, valor e referência única.')
        return redirect('admin_external_media_costs')


class AdminProcessingRateView(AdminProcessingCostsView):
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from django.contrib import messages
        from django.db import IntegrityError
        try:
            rate = Decimal(request.POST.get('rate', ''))
            source = request.POST.get('source', '').strip()
            if not rate.is_finite() or rate <= 0 or rate.adjusted() >= 10 or rate.as_tuple().exponent < -8 or not source or len(source) > 255:
                raise ValueError()
            # No backdating: adding a rate cannot change an existing conversion.
            ProcessingExchangeRate.objects.create(effective_from=timezone.now(), brl_per_usd=rate, source=source, recorded_by=request.user)
            messages.success(request, 'Taxa registrada para vigência a partir de agora.')
        except (ValueError, InvalidOperation, IntegrityError):
            messages.error(request, 'Taxa ou origem inválida.')
        return redirect('admin_external_media_costs')


class AdminProcessingAlertRuleView(AdminProcessingCostsView):
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        from django.contrib import messages
        try:
            kind = request.POST.get('kind', '')
            threshold = Decimal(request.POST.get('threshold', ''))
            cooldown = int(request.POST.get('cooldown', '1440'))
            if kind not in KINDS or not threshold.is_finite() or threshold <= 0 or threshold.adjusted() >= 16 or threshold.as_tuple().exponent < -4 or not 1 <= cooldown <= 43200:
                raise ValueError()
            ProcessingAlertRule.objects.update_or_create(kind=kind, defaults={'threshold': threshold,
                'cooldown_minutes': cooldown, 'enabled': request.POST.get('enabled') == 'on'})
            messages.success(request, 'Regra de alerta salva.')
        except (ValueError, InvalidOperation):
            messages.error(request, 'Regra inválida.')
        return redirect('admin_external_media_costs')
