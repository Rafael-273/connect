"""Read-only inventory of shared proxy records eligible for investigation.

This is deliberately not a deletion protocol. References are currently stored
as filenames and a resolver can return before its caller persists the filename.
"""
from datetime import timedelta
from django.utils import timezone
from ..models.external_media import ProjectBlockMedia, ProjectBrollAsset, ProjectSourceProxy, SharedSourceProxy


def proxy_referenced(name):
    if not name:
        return False
    return any(model.all_objects.filter(**{field: name}).exists() for model, field in (
        (ProjectBlockMedia, 'preview_file'), (ProjectBrollAsset, 'preview_file'),
        (ProjectSourceProxy, 'proxy_file'),
    ))


def inventory(grace_days=30):
    if grace_days < 1:
        raise ValueError('O período de carência deve ser de pelo menos um dia.')
    cutoff = timezone.now() - timedelta(days=grace_days)
    records = SharedSourceProxy.objects.exclude(status='PROCESSING').filter(updated_at__lt=cutoff).iterator()
    stats = {'candidates': 0, 'bytes': 0, 'missing': 0, 'unknown': 0}
    for proxy in records:
        if not proxy.file or proxy_referenced(proxy.file.name):
            continue
        stats['candidates'] += 1
        try:
            if not proxy.file.storage.exists(proxy.file.name):
                stats['missing'] += 1
            else:
                stats['bytes'] += proxy.file.storage.size(proxy.file.name)
        except Exception:
            stats['unknown'] += 1
    return stats
