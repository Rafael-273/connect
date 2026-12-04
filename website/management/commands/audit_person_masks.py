"""Read-only report for person mask retention."""
from datetime import timedelta
import json

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Sum
from django.utils import timezone

from website.models.external_media import TimelineRevision
from website.models.media_segmentation import MediaSegmentationAsset, MediaSegmentationRequest
from website.external_media.segmentation import ACTIVE, RECIPE


class Command(BaseCommand):
    help = 'Inventário dry-run de máscaras. Consulte também os objetos sem registro e uploads incompletos com --storage.'

    def add_arguments(self, parser):
        parser.add_argument('--grace-days', type=int, default=30)
        parser.add_argument('--storage', action='store_true')

    def handle(self, *args, **options):
        days = options['grace_days']
        if days < 1:
            raise CommandError('A carência deve ser de pelo menos um dia.')
        cutoff = timezone.now() - timedelta(days=days)
        assets = MediaSegmentationAsset.objects.all()
        report = {
            'mode': 'dry-run',
            'inventory': list(assets.values('status').annotate(count=Count('pk'), bytes=Sum('bytes'))),
            'old_unreferenced': 0, 'old_incompatible': 0, 'old_unreferenced_bytes': 0,
            'orphan_objects': 0, 'incomplete_uploads': 0, 'stale_processing': 0,
        }
        applied = set()
        snapshots = TimelineRevision.objects.filter(timeline__has_key='person_cutouts')
        for cutouts in snapshots.values_list('timeline__person_cutouts', flat=True).iterator():
            applied.update(item['request_id'] for item in cutouts)
        retained_ids = MediaSegmentationRequest.objects.filter(pk__in=applied, masks__isnull=False).values('masks__pk')
        candidates = assets.filter(updated_at__lt=cutoff).exclude(status__in=ACTIVE)
        report['old_incompatible'] = candidates.exclude(recipe=RECIPE).count()
        unreferenced = candidates.exclude(pk__in=retained_ids).exclude(
            mediasegmentationrequest__created_at__gte=cutoff,
        ).distinct().aggregate(count=Count('pk'), bytes=Sum('bytes'))
        report['old_unreferenced'] = unreferenced['count']
        report['old_unreferenced_bytes'] = unreferenced['bytes'] or 0
        report['stale_processing'] = assets.filter(status='processing', reservation__deadline__lt=timezone.now()).count()

        if options['storage']:
            self.scan_storage(report, assets, cutoff)
        self.stdout.write(json.dumps(report, ensure_ascii=False))

    @staticmethod
    def scan_storage(report, assets, cutoff):
        storage = MediaSegmentationAsset._meta.get_field('file').storage
        if not getattr(storage, 'bucket_name', None):
            raise CommandError('A opção --storage requer S3.')
        location = storage.location.strip('/')
        prefix = f'{location}/' if location else ''
        bucket_params = {'Bucket': storage.bucket_name, 'Prefix': f'{prefix}external_media/person-masks/'}
        client = storage.connection.meta.client
        for page in client.get_paginator('list_objects_v2').paginate(**bucket_params):
            names = {entry['Key'][len(prefix):] for entry in page.get('Contents', [])
                     if entry['LastModified'] < cutoff}
            accounted = set(assets.filter(file__in=names).values_list('file', flat=True))
            report['orphan_objects'] += len(names - accounted)
        for page in client.get_paginator('list_multipart_uploads').paginate(**bucket_params):
            report['incomplete_uploads'] += sum(upload['Initiated'] < cutoff for upload in page.get('Uploads', []))
