"""Durable records for provider runs and their independently billed attempts."""
import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q


class ProcessingRate(models.Model):
    provider = models.CharField(max_length=32)
    plan = models.CharField(max_length=64)
    effective_from = models.DateTimeField()
    effective_until = models.DateTimeField(null=True, blank=True)
    fixed_hour_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True, blank=True)
    cpu_hour_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True, blank=True)
    memory_gb_hour_usd = models.DecimalField(max_digits=16, decimal_places=8, null=True, blank=True)
    minimum_usd = models.DecimalField(max_digits=16, decimal_places=10, null=True, blank=True)
    source = models.URLField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'plan', 'effective_from'], name='processing_rate_start_unique')]


class ProcessingRun(models.Model):
    intent_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    idempotency_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    dispatch_status = models.CharField(max_length=24, default='legacy', db_index=True)
    dispatch_task = models.CharField(max_length=255, blank=True)
    dispatch_payload = models.TextField(blank=True)  # Fernet-encrypted JSON; never log.
    dispatch_attempts = models.PositiveIntegerField(default=0)
    dispatch_error = models.CharField(max_length=255, blank=True)
    dispatch_first_sent_at = models.DateTimeField(null=True, blank=True)
    dispatch_confirmed_at = models.DateTimeField(null=True, blank=True)
    dispatch_lease_until = models.DateTimeField(null=True, blank=True, db_index=True)
    dispatch_owner = models.UUIDField(null=True, blank=True)
    provider = models.CharField(max_length=32)
    external_id = models.CharField(max_length=160, null=True, blank=True)
    provider_task_id = models.CharField(max_length=160, blank=True, db_index=True)
    parent_external_id = models.CharField(max_length=160, blank=True)
    root_external_id = models.CharField(max_length=160, blank=True)
    operation = models.CharField(max_length=80, db_index=True)
    stage = models.CharField(max_length=32, db_index=True)
    project = models.ForeignKey('website.ExternalMediaProject', null=True, blank=True, on_delete=models.SET_NULL, related_name='processing_runs')
    media = models.ForeignKey('website.ProjectBlockMedia', null=True, blank=True, on_delete=models.SET_NULL, related_name='processing_runs')
    revision = models.ForeignKey('website.TimelineRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='processing_runs')
    triggered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='processing_runs')
    primary_id = models.CharField(max_length=160, blank=True)
    secondary_id = models.CharField(max_length=160, blank=True)
    comparison_context = models.JSONField(default=dict, blank=True)
    code_version = models.CharField(max_length=160, blank=True)
    compute_plan = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=32, default='pending', db_index=True)
    requested_at = models.DateTimeField(db_index=True, null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sync_failures = models.PositiveIntegerField(default=0)
    sync_error = models.CharField(max_length=255, blank=True)
    error_message = models.TextField(blank=True)
    reconciliation_status = models.CharField(max_length=32, default='unreconciled')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'external_id'], condition=Q(external_id__isnull=False), name='processing_run_provider_id_unique')]
        indexes = [models.Index(fields=['project', 'requested_at'], name='processing_project_date_idx')]


class ProcessingAttempt(models.Model):
    run = models.ForeignKey(ProcessingRun, on_delete=models.CASCADE, related_name='attempts')
    number = models.PositiveIntegerField()
    status = models.CharField(max_length=32, default='pending')
    enqueued_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    cpu_seconds = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    memory_gb_seconds = models.DecimalField(max_digits=24, decimal_places=6, null=True, blank=True)
    peak_memory_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    rate = models.ForeignKey(ProcessingRate, null=True, blank=True, on_delete=models.PROTECT, related_name='attempts')
    estimated_usd = models.DecimalField(max_digits=20, decimal_places=10, null=True, blank=True)
    confirmed_usd = models.DecimalField(max_digits=20, decimal_places=10, null=True, blank=True)
    exchange_rate_brl = models.DecimalField(max_digits=20, decimal_places=10, null=True, blank=True)
    exchange_rate_at = models.DateTimeField(null=True, blank=True)
    calculation_method = models.CharField(max_length=80, blank=True)
    error_message = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['run', 'number'], name='processing_attempt_number_unique')]


class ProcessingImportCheckpoint(models.Model):
    """Durable cursor for an explicitly scoped historical import."""
    name = models.CharField(max_length=80, unique=True)
    workflow_id = models.CharField(max_length=160)
    cursor = models.TextField(blank=True)
    completed = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    last_error = models.CharField(max_length=255, blank=True)


class ProcessingSyncState(models.Model):
    """Shared scheduling and provider backoff for the Render ledger."""
    provider = models.CharField(max_length=32, primary_key=True)
    next_allowed_at = models.DateTimeField(null=True)
    last_checked_at = models.DateTimeField(null=True)
    last_recheck_requested_at = models.DateTimeField(null=True)
    last_error = models.CharField(max_length=255, blank=True)


class ProcessingInvoice(models.Model):
    """Official aggregate bill, never silently attributed to a task or project."""
    provider = models.CharField(max_length=32)
    reference = models.CharField(max_length=160)
    period_start = models.DateField()
    period_end = models.DateField()
    amount_usd = models.DecimalField(max_digits=20, decimal_places=6)
    source = models.CharField(max_length=500)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'reference'], name='processing_invoice_reference_unique')]


class ProcessingExchangeRate(models.Model):
    """Append-only administrative rate; historical conversions use the rate at the event date."""
    effective_from = models.DateTimeField(unique=True)
    brl_per_usd = models.DecimalField(max_digits=18, decimal_places=8)
    source = models.CharField(max_length=255)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)


class ProxyUsageEvent(models.Model):
    event_key = models.CharField(max_length=64, unique=True)
    proxy = models.ForeignKey('website.SharedSourceProxy', on_delete=models.SET_NULL, null=True, related_name='usage_events')
    project = models.ForeignKey('website.ExternalMediaProject', on_delete=models.SET_NULL, null=True, related_name='proxy_usage_events')
    kind = models.CharField(max_length=24, db_index=True)
    reason = models.CharField(max_length=100, blank=True)
    operation = models.CharField(max_length=80, blank=True)
    original_operation = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class ProcessingMetric(models.Model):
    run = models.ForeignKey(ProcessingRun, null=True, blank=True, on_delete=models.SET_NULL, related_name='metrics')
    attempt = models.ForeignKey(ProcessingAttempt, null=True, blank=True, on_delete=models.SET_NULL, related_name='metrics')
    project = models.ForeignKey('website.ExternalMediaProject', null=True, blank=True, on_delete=models.SET_NULL, related_name='processing_metrics')
    operation = models.CharField(max_length=80, blank=True, db_index=True)
    phase = models.CharField(max_length=80, db_index=True)
    duration_ms = models.PositiveBigIntegerField(null=True, blank=True)
    cpu_seconds = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    peak_memory_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    transferred_bytes = models.PositiveBigIntegerField(null=True, blank=True)
    measurement_scope = models.CharField(max_length=32, default='wall')
    details = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, default='ok')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class ProcessingAlertRule(models.Model):
    kind = models.CharField(max_length=48, unique=True)
    threshold = models.DecimalField(max_digits=20, decimal_places=4)
    cooldown_minutes = models.PositiveIntegerField(default=1440)
    enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class ProcessingAlert(models.Model):
    rule = models.ForeignKey(ProcessingAlertRule, on_delete=models.CASCADE, related_name='alerts')
    fingerprint = models.CharField(max_length=128, unique=True)
    subject = models.CharField(max_length=160, blank=True)
    value = models.DecimalField(max_digits=20, decimal_places=4)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class ProcessingCurrencyQuote(models.Model):
    """Latest observed reference quote, separate from historical accounting rates."""
    currency = models.CharField(max_length=3, primary_key=True)
    brl_per_usd = models.DecimalField(max_digits=18, decimal_places=8)
    quoted_at = models.DateTimeField()
    checked_at = models.DateTimeField()
