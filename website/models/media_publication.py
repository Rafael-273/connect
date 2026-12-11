import uuid

from django.conf import settings
from django.db import models

from .media_content import PUBLICATION_CHANNEL_CHOICES


class MediaPublication(models.Model):
    CHANNELS = [*PUBLICATION_CHANNEL_CHOICES, ('telao', 'Telão')]

    # The database retains the reference while the production models can still soft-delete.
    requirement = models.ForeignKey('MediaDeliveryRequirement', on_delete=models.DO_NOTHING, related_name='publications')
    channel = models.CharField(max_length=30, choices=CHANNELS)
    scheduled_at = models.DateTimeField(db_index=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='media_publications')
    caption = models.TextField(blank=True, max_length=10000)
    notes = models.TextField(blank=True, max_length=4000)
    request_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    original_scheduled_at = models.DateTimeField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    confirmed_delivery = models.ForeignKey('MediaDelivery', on_delete=models.DO_NOTHING, null=True, blank=True, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['scheduled_at', 'pk']
        permissions = [
            ('manage_media_publications', 'Pode gerenciar o planejamento de divulgação'),
            ('correct_media_publication', 'Pode corrigir confirmações de divulgação'),
            ('manage_media_secretariat_schedules', 'Pode gerenciar escalas pela Secretaria da Mídia'),
        ]


class MediaPublicationChange(models.Model):
    ACTIONS = [
        ('created', 'Planejada'), ('edited', 'Editada'), ('rescheduled', 'Reagendada'),
        ('cancelled', 'Cancelada'), ('confirmed', 'Publicada'), ('reopened', 'Confirmação corrigida'),
    ]

    publication = models.ForeignKey(MediaPublication, on_delete=models.PROTECT, related_name='changes')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    action = models.CharField(max_length=12, choices=ACTIONS)
    changed_at = models.DateTimeField(auto_now_add=True)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)

    class Meta:
        ordering = ['-changed_at', '-pk']


class MediaFormatRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Em análise'
        ACCEPTED = 'accepted', 'Aceita'
        DECLINED = 'declined', 'Recusada'

    content = models.ForeignKey('MediaContent', on_delete=models.DO_NOTHING, related_name='format_requests')
    format = models.SlugField(max_length=40)
    label = models.CharField(max_length=100)
    notes = models.TextField(blank=True, max_length=4000)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    requested_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    requirement = models.ForeignKey('MediaDeliveryRequirement', on_delete=models.DO_NOTHING, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-requested_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['content', 'format', 'label'], condition=models.Q(status='pending'),
                                    name='unique_pending_media_format_request'),
        ]
