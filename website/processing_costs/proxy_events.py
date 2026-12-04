"""Idempotent proxy observations, with no accounting entries on cache hits."""
import hashlib
import logging
from django.db import transaction

logger = logging.getLogger(__name__)


def record_proxy_event(shared, project_id, kind, operation, consumer, *, generation='', reason=''):
    try:
        from website.models.processing_costs import ProxyUsageEvent
        raw = '|'.join(map(str, [shared.key, project_id or '', kind, operation, consumer, generation]))
        event_key = hashlib.sha256(raw.encode()).hexdigest()
        with transaction.atomic():
            original = ProxyUsageEvent.objects.filter(proxy=shared, kind__in=['generated', 'regenerated']).order_by('created_at').values_list('operation', flat=True).first() or ''
            ProxyUsageEvent.objects.get_or_create(event_key=event_key, defaults={
                'proxy': shared, 'project_id': project_id, 'kind': kind, 'operation': operation,
                'original_operation': original or (operation if kind in ('generated', 'regenerated') else ''),
                'reason': reason,
            })
    except Exception:
        logger.warning('proxy_usage_event_unavailable', exc_info=False)
