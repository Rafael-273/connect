"""Bounded recovery of an already authorized and persisted operation."""
from datetime import timedelta
from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from website.models.processing_costs import ProcessingRun
from .dispatch import dispatch_intent
from .sync import TERMINAL, sync_one


def recover_one(*, project_id, run_id):
    """Called by a contextual status request, never from a generic middleware."""
    if not settings.RENDER_WORKFLOW_ENABLED or not settings.RENDER_API_KEY:
        return 'unavailable'
    run = ProcessingRun.objects.filter(pk=run_id, project_id=project_id, provider='render').first()
    if not run:
        return 'unavailable'
    if run.dispatch_status in ('pending', 'uncertain') and not run.external_id:
        dispatch_intent(run.pk)  # existing lease, token and idempotency window
        return 'dispatch_checked'
    if not run.external_id or run.status in TERMINAL:
        return 'terminal'
    now = timezone.now()
    # CAS persists a polling lease before any network operation. Multiple tabs
    # cannot all claim the same run, even across web instances.
    claimed = ProcessingRun.objects.filter(pk=run.pk, project_id=project_id, external_id=run.external_id).filter(
        Q(next_sync_at__isnull=True) | Q(next_sync_at__lte=now)).exclude(status__in=TERMINAL).update(
        next_sync_at=now + timedelta(minutes=2))
    if not claimed:
        return 'throttled'
    return sync_one(run)


def recover_media_status(*, project_id, operation, primary_id):
    """Recover at most one relevant run; caller must validate current domain state."""
    run_id = ProcessingRun.objects.filter(project_id=project_id, provider='render', operation=operation,
        primary_id=str(primary_id)).filter(
        Q(dispatch_status__in=['pending', 'uncertain']) |
        (Q(external_id__isnull=False) & ~Q(status__in=TERMINAL)),
    ).order_by('-created_at').values_list('pk', flat=True).first()
    return recover_one(project_id=project_id, run_id=run_id) if run_id else 'unavailable'
