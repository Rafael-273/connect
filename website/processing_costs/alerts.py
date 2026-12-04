"""Administrative alerts only; no intervention in processing."""
import uuid
from datetime import timedelta
from decimal import Decimal
from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone
from website.models.processing_costs import ProcessingAlert, ProcessingAlertRule, ProcessingAttempt, ProcessingRun

KINDS = {
    'project_cost': 'Custo por projeto (USD)', 'daily_cost': 'Custo diário (USD)',
    'monthly_cost': 'Custo mensal (USD)', 'workflow_duration': 'Duração do workflow (segundos)',
    'execution_volume': 'Execuções por dia', 'repeated_operation': 'Operações repetidas por projeto/dia',
    'recurring_failures': 'Falhas por dia', 'sync_errors': 'Erros de sincronização',
    'uncertain_dispatch': 'Disparos incertos',
}


def observations(kind, now):
    today = timezone.localtime(now).date()
    attempts = ProcessingAttempt.objects.all()
    runs = ProcessingRun.objects.all()
    if kind == 'project_cost':
        return [(str(x['run__project_id']), x['value']) for x in attempts.filter(run__project_id__isnull=False).values('run__project_id').annotate(value=Sum('estimated_usd')) if x['value'] is not None]
    if kind in ('daily_cost', 'monthly_cost'):
        start = today if kind == 'daily_cost' else today.replace(day=1)
        value = attempts.filter(run__requested_at__date__gte=start, run__requested_at__date__lte=today).aggregate(v=Sum('estimated_usd'))['v']
        return [('global', value)] if value is not None else []
    if kind == 'workflow_duration':
        rows = runs.filter(started_at__isnull=False, finished_at__isnull=False).order_by('-finished_at')[:1000]
        return [(str(x.pk), Decimal(str((x.finished_at-x.started_at).total_seconds()))) for x in rows]
    if kind == 'repeated_operation':
        return [(f"{x['project_id']}:{x['operation']}", Decimal(x['n'])) for x in runs.filter(requested_at__date=today, project_id__isnull=False).values('project_id', 'operation').annotate(n=Count('id'))]
    queries = {
        'execution_volume': runs.filter(requested_at__date=today),
        'recurring_failures': runs.filter(status__in=['failed', 'error'], requested_at__date=today),
        'sync_errors': runs.exclude(sync_error=''),
        'uncertain_dispatch': runs.filter(dispatch_status__in=['uncertain', 'expired']),
    }
    return [('global', Decimal(queries[kind].count()))] if kind in queries else []


def evaluate_alerts():
    now = timezone.now()
    created = 0
    for rule_id in ProcessingAlertRule.objects.filter(enabled=True).values_list('pk', flat=True):
        with transaction.atomic():
            rule = ProcessingAlertRule.objects.select_for_update().get(pk=rule_id)
            for subject, value in observations(rule.kind, now):
                if value is None or value < rule.threshold:
                    continue
                since = now - timedelta(minutes=rule.cooldown_minutes)
                if ProcessingAlert.objects.filter(rule=rule, subject=subject, created_at__gte=since).exists():
                    continue
                ProcessingAlert.objects.create(rule=rule, subject=subject, value=value, fingerprint=uuid.uuid4().hex)
                created += 1
    return created
