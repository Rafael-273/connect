"""Transactional outbox for Render task creation.

Lease ownership protects local state; Render's idempotency key protects the
remote side effect even if a lease expires during a network partition.
"""
import base64
import hashlib
import json
import uuid
from datetime import timedelta

import requests
from cryptography.fernet import Fernet
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone

from website.models.processing_costs import ProcessingAttempt, ProcessingRun
from .registry import register_render_run

# Leave margin for clock skew and delivery delay within the documented 24h.
RETRY_WINDOW = timedelta(hours=23, minutes=50)
LEASE = timedelta(minutes=2)


def _cipher():
    secret = getattr(settings, 'RENDER_DISPATCH_ENCRYPTION_KEY', '')
    if not secret:
        raise RuntimeError('RENDER_DISPATCH_ENCRYPTION_KEY is required')
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))


def create_intent(operation, primary_id, secondary_id, task, payload):
    intent_id = uuid.uuid4()
    payload = [*payload, str(intent_id)]
    encrypted = _cipher().encrypt(json.dumps(payload, separators=(',', ':')).encode()).decode()
    return register_render_run(None, operation, primary_id, secondary_id, timezone.now(),
        intent_id=intent_id, idempotency_key=uuid.uuid4(), dispatch_status='pending', dispatch_task=task,
        dispatch_payload=encrypted)


def _claim(run_id):
    now = timezone.now()
    with transaction.atomic():
        run = ProcessingRun.objects.select_for_update().get(pk=run_id)
        if run.dispatch_status in ('confirmed', 'expired', 'legacy'):
            return None
        if run.dispatch_lease_until and run.dispatch_lease_until > now:
            return None
        if run.dispatch_first_sent_at and now - run.dispatch_first_sent_at >= RETRY_WINDOW:
            run.dispatch_status = 'expired'
            run.dispatch_error = 'Resultado incerto; janela segura de idempotência expirada.'
            run.dispatch_lease_until = None
            run.dispatch_owner = None
            run.save(update_fields=['dispatch_status', 'dispatch_error', 'dispatch_lease_until', 'dispatch_owner', 'updated_at'])
            return None
        owner = uuid.uuid4()
        run.dispatch_owner = owner
        run.dispatch_lease_until = now + LEASE
        run.dispatch_first_sent_at = run.dispatch_first_sent_at or now
        run.dispatch_attempts += 1
        # A crash from this point onwards is uncertain, even before the HTTP call.
        run.dispatch_status = 'uncertain'
        run.save(update_fields=['dispatch_owner', 'dispatch_lease_until', 'dispatch_first_sent_at', 'dispatch_attempts', 'dispatch_status', 'updated_at'])
        return owner, run.dispatch_task, run.dispatch_payload, str(run.idempotency_key)


def _confirm(run_id, owner, external_id):
    with transaction.atomic():
        run = ProcessingRun.objects.select_for_update().get(pk=run_id)
        if run.dispatch_owner != owner or run.dispatch_status == 'confirmed':
            return None
        # History may have imported the same remote run while the response was
        # lost. Move its billed attempts rather than counting both records.
        imported = ProcessingRun.objects.select_for_update().filter(provider='render', external_id=external_id).exclude(pk=run.pk).first()
        if imported:
            if imported.dispatch_status != 'legacy' or imported.project_id:
                raise ValueError('Remote ID already belongs to another linked dispatch')
            for attempt in imported.attempts.all():
                if ProcessingAttempt.objects.filter(run=run, number=attempt.number).exists():
                    raise ValueError('Conflicting billed attempt')
                attempt.run = run
                attempt.save(update_fields=['run'])
            run.status = imported.status
            run.started_at = imported.started_at
            run.finished_at = imported.finished_at
            run.last_synced_at = imported.last_synced_at
            run.provider_task_id = imported.provider_task_id
            run.next_sync_at = imported.next_sync_at
            run.parent_external_id = imported.parent_external_id
            run.root_external_id = imported.root_external_id
            imported.delete()
        run.external_id = external_id
        run.dispatch_status = 'confirmed'
        run.dispatch_confirmed_at = timezone.now()
        run.dispatch_error = ''
        run.dispatch_owner = None
        run.dispatch_lease_until = None
        run.save()
        return external_id


def dispatch_intent(run_id, *, session=None):
    if connection.in_atomic_block:
        raise RuntimeError('Dispatch must run after the outer transaction commits')
    claim = _claim(run_id)
    if claim is None:
        return None
    owner, task, encrypted, key = claim
    try:
        payload = json.loads(_cipher().decrypt(encrypted.encode()).decode())
        # A suspended process must not send after another worker took over or
        # the safe provider window elapsed. This check does not hold a DB lock.
        now = timezone.now()
        if not ProcessingRun.objects.filter(pk=run_id, dispatch_owner=owner,
                dispatch_lease_until__gt=now, dispatch_first_sent_at__gt=now-RETRY_WINDOW).exists():
            return None
        response = (session or requests).post('https://api.render.com/v1/task-runs',
            headers={'Authorization': 'Bearer ' + settings.RENDER_API_KEY},
            json={'task': task, 'input': payload, 'idempotencyKey': key}, timeout=(5, 30))
        if response.status_code != 202:
            raise ValueError('Render HTTP %s' % response.status_code)
        body = response.json()
        remote_id = body.get('id') if isinstance(body, dict) else None
        if not isinstance(remote_id, str) or not remote_id or len(remote_id) > 160:
            raise ValueError('Resposta do Render sem identificador válido')
        return _confirm(run_id, owner, remote_id)
    except Exception as exc:
        # Never log response bodies, payloads, credentials or exception messages.
        try:
            delay_seconds = 120
            if 'response' in locals() and response.status_code == 429:
                retry_after = response.headers.get('Retry-After', '')
                if retry_after.isdigit():
                    delay_seconds = min(3600, max(120, int(retry_after)))
            ProcessingRun.objects.filter(pk=run_id, dispatch_owner=owner).update(
                dispatch_error=('Render HTTP %s' % response.status_code) if 'response' in locals() and response.status_code != 202 else 'Resultado do envio incerto; recuperação pendente.',
                dispatch_lease_until=timezone.now() + timedelta(seconds=delay_seconds))
        except Exception:
            pass  # Durable uncertain state survives a database outage.
        return None


def recover_pending(limit=50):
    if not getattr(settings, 'RENDER_WORKFLOW_ENABLED', False) or not settings.RENDER_API_KEY:
        return 0
    now = timezone.now()
    ids = list(ProcessingRun.objects.filter(provider='render', dispatch_status__in=['pending', 'uncertain'])
        .filter(Q(dispatch_lease_until__isnull=True) | Q(dispatch_lease_until__lte=now))
        .order_by('created_at').values_list('pk', flat=True)[:limit])
    for pk in ids:
        dispatch_intent(pk)
    return len(ids)
