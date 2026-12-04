"""Reusable, source-coordinate person masks and their processing reservations."""
from django.db import models

from .external_media import get_external_media_storage


class MediaSegmentationReservation(models.Model):
    project = models.ForeignKey('website.ExternalMediaProject', null=True, on_delete=models.SET_NULL)
    member = models.ForeignKey('website.Member', null=True, on_delete=models.SET_NULL)
    media = models.ForeignKey('website.ProjectBlockMedia', null=True, on_delete=models.SET_NULL)
    run = models.OneToOneField('website.ProcessingRun', null=True, on_delete=models.PROTECT)
    source_key = models.CharField(max_length=64, db_index=True)
    source_identity = models.JSONField()
    request_start_ms = models.PositiveBigIntegerField()
    request_end_ms = models.PositiveBigIntegerField()
    reserved_ms = models.PositiveIntegerField()
    reserved_usd = models.DecimalField(max_digits=16, decimal_places=10, null=True)
    deadline = models.DateTimeField(null=True)
    executor = models.UUIDField(null=True)
    status = models.CharField(max_length=16, default='queued', db_index=True)
    error = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class MediaSegmentationAsset(models.Model):
    reservation = models.ForeignKey(MediaSegmentationReservation, on_delete=models.PROTECT, related_name='masks')
    source_key = models.CharField(max_length=64)
    start_ms = models.PositiveBigIntegerField()
    end_ms = models.PositiveBigIntegerField()
    recipe = models.JSONField()
    file = models.FileField(storage=get_external_media_storage, max_length=255, blank=True)
    bytes = models.PositiveBigIntegerField(default=0)
    metadata = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default='queued')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(check=models.Q(end_ms__gt=models.F('start_ms')), name='segmentation_positive_range'),
            models.UniqueConstraint(fields=['source_key', 'start_ms', 'end_ms'],
                condition=models.Q(status__in=['queued', 'processing', 'ready']), name='segmentation_active_range'),
        ]
        indexes = [models.Index(fields=['source_key', 'start_ms', 'end_ms'], name='segmentation_coverage_idx')]


class MediaSegmentationRequest(models.Model):
    project = models.ForeignKey('website.ExternalMediaProject', on_delete=models.CASCADE)
    member = models.ForeignKey('website.Member', null=True, on_delete=models.SET_NULL)
    source_id = models.CharField(max_length=160)
    source_key = models.CharField(max_length=64)
    start_ms = models.PositiveBigIntegerField()
    end_ms = models.PositiveBigIntegerField()
    reused_ms = models.PositiveIntegerField(default=0)
    processed_ms = models.PositiveIntegerField(default=0)
    masks = models.ManyToManyField(MediaSegmentationAsset)
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_at = models.DateTimeField(null=True)
