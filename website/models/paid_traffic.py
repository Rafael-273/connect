import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class PaidCampaign(models.Model):
    class Objective(models.TextChoices):
        AWARENESS = 'OUTCOME_AWARENESS', 'Reconhecimento'
        TRAFFIC = 'OUTCOME_TRAFFIC', 'Visitas ao site'
        ENGAGEMENT = 'OUTCOME_ENGAGEMENT', 'Engajamento'

    class Status(models.TextChoices):
        DRAFT = 'draft', 'Rascunho'
        PAUSED = 'paused', 'Pausada'
        ACTIVE = 'active', 'Ativa'
        FINISHED = 'finished', 'Finalizada'
        EXTERNAL = 'external', 'Importada'

    name = models.CharField('Nome', max_length=255)
    objective = models.CharField('Objetivo', max_length=40, choices=Objective.choices)
    event = models.ForeignKey('Event', verbose_name='Evento', null=True, blank=True, on_delete=models.SET_NULL)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    starts_at = models.DateTimeField('Início', null=True, blank=True)
    ends_at = models.DateTimeField('Término', null=True, blank=True)
    planned_budget = models.PositiveBigIntegerField(default=0)
    approved_budget = models.PositiveBigIntegerField(default=0)
    configured_budget = models.PositiveBigIntegerField(null=True)
    revision = models.PositiveIntegerField(default=1)
    approved_revision = models.PositiveIntegerField(null=True)
    regions = models.CharField('Regiões de divulgação', max_length=250, blank=True)
    strategy = models.TextField('Estratégia', blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    meta_id = models.CharField(max_length=40, null=True, unique=True)
    meta_status = models.CharField(max_length=40, blank=True)
    meta_configured_status = models.CharField(max_length=40, blank=True)
    meta_account_id = models.CharField(max_length=40, blank=True)
    external = models.BooleanField(default=False)
    needs_review = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-updated_at', '-pk')
        permissions = [
            ('view_paid_metrics', 'Visualizar métricas de tráfego pago'),
            ('publish_paid_campaign', 'Publicar campanhas de tráfego pago'),
            ('pause_paid_campaign', 'Pausar campanhas de tráfego pago'),
            ('change_paid_budget', 'Alterar orçamento de tráfego pago'),
            ('approve_paid_budget', 'Aprovar investimento de tráfego pago'),
            ('apply_paid_recommendation', 'Aplicar recomendações de tráfego pago'),
            ('manage_paid_integration', 'Administrar integração de tráfego pago'),
            ('research_paid_market', 'Pesquisar estratégias de tráfego pago'),
        ]
        constraints = [
            models.CheckConstraint(check=Q(ends_at__gt=F('starts_at')) | Q(ends_at__isnull=True) | Q(starts_at__isnull=True),
                                   name='paid_campaign_valid_interval'),
        ]

    def __str__(self):
        return self.name


class PaidAdSet(models.Model):
    campaign = models.ForeignKey(PaidCampaign, related_name='ad_sets', on_delete=models.CASCADE)
    name = models.CharField('Nome', max_length=200)
    locations = models.JSONField(default=list)
    age_min = models.PositiveSmallIntegerField('Idade mínima', default=18)
    age_max = models.PositiveSmallIntegerField('Idade máxima', default=65)
    platforms = models.JSONField(default=list)
    placements = models.JSONField(default=list, blank=True)
    starts_at = models.DateTimeField('Início', null=True, blank=True)
    ends_at = models.DateTimeField('Término', null=True, blank=True)
    budget = models.PositiveBigIntegerField(null=True)
    remote_daily_budget = models.PositiveBigIntegerField(null=True)
    meta_id = models.CharField(max_length=40, null=True, unique=True)
    meta_status = models.CharField(max_length=40, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(check=Q(ends_at__gt=F('starts_at')), name='paid_ad_set_valid_interval'),
            models.CheckConstraint(check=Q(budget__gt=0), name='paid_ad_set_positive_budget'),
        ]

    def __str__(self):
        return self.name


class PaidAd(models.Model):
    ad_set = models.ForeignKey(PaidAdSet, related_name='ads', on_delete=models.CASCADE)
    name = models.CharField('Nome', max_length=200)
    asset = models.ForeignKey('ContentFile', verbose_name='Material', null=True, blank=True, on_delete=models.PROTECT)
    body = models.TextField('Texto principal', blank=True)
    headline = models.CharField('Título', max_length=200, blank=True)
    description = models.CharField('Descrição', max_length=250, blank=True)
    cta = models.CharField('Chamada para ação', max_length=30, blank=True)
    destination = models.URLField('Destino', max_length=500, blank=True)
    meta_id = models.CharField(max_length=40, null=True, unique=True)
    meta_creative_id = models.CharField(max_length=40, blank=True)
    meta_media_id = models.CharField(max_length=128, blank=True)
    meta_status = models.CharField(max_length=40, blank=True)
    delivery_issue = models.TextField(blank=True)

    def __str__(self):
        return self.name


class PaidInsight(models.Model):
    campaign = models.ForeignKey(PaidCampaign, related_name='insights', null=True, on_delete=models.CASCADE)
    level = models.CharField(max_length=15)
    entity = models.CharField(max_length=40)
    since = models.DateField()
    until = models.DateField()
    breakdown = models.CharField(max_length=30, blank=True)
    segment = models.CharField(max_length=150, blank=True)
    values = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=('level', 'entity', 'since', 'until', 'breakdown', 'segment'),
                                    name='paid_unique_insight'),
        ]


class PaidResearch(models.Model):
    campaign = models.ForeignKey(PaidCampaign, null=True, blank=True, on_delete=models.SET_NULL, related_name='research')
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    question = models.TextField('O que você quer pesquisar?')
    mode = models.CharField('Profundidade', max_length=12, choices=[('quick', 'Rápida'), ('deep', 'Aprofundada')])
    context = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64, db_index=True)
    status = models.CharField(max_length=20, default='queued')
    progress = models.CharField(max_length=100, blank=True)
    report = models.JSONField(default=dict)
    sources = models.JSONField(default=list)
    saved_references = models.JSONField(default=list, blank=True)
    reference_assets = models.ManyToManyField('ContentFile', blank=True, related_name='market_references')
    usage = models.JSONField(default=dict)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-pk',)


class PaidRecommendation(models.Model):
    campaign = models.ForeignKey(PaidCampaign, related_name='recommendations', on_delete=models.CASCADE)
    revision = models.PositiveIntegerField()
    fingerprint = models.CharField(max_length=64, unique=True)
    proposal = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default='pending')
    created_at = models.DateTimeField(auto_now_add=True)


class PaidLearning(models.Model):
    campaign = models.ForeignKey(PaidCampaign, related_name='learnings', on_delete=models.CASCADE)
    research = models.ForeignKey(PaidResearch, null=True, blank=True, on_delete=models.SET_NULL)
    statement = models.TextField('Hipótese ou aprendizado')
    evidence = models.TextField('Evidências')
    confidence = models.CharField(max_length=20, choices=[('low', 'Baixa'), ('medium', 'Média'), ('high', 'Alta')])
    conclusion = models.CharField(max_length=20, choices=[
        ('hypothesis', 'Hipótese'), ('supported', 'Sustentada'), ('refuted', 'Refutada'),
    ], default='hypothesis')
    created_at = models.DateTimeField(auto_now_add=True)


class PaidOperation(models.Model):
    key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    campaign = models.ForeignKey(PaidCampaign, null=True, blank=True, on_delete=models.CASCADE, related_name='operations')
    research = models.OneToOneField(PaidResearch, null=True, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=30)
    state = models.CharField(max_length=20, default='queued')
    payload = models.JSONField(default=dict)
    next_attempt = models.DateTimeField(db_index=True)
    claimed_at = models.DateTimeField(null=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    error = models.TextField(blank=True)
    finished_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PaidAudit(models.Model):
    campaign = models.ForeignKey(PaidCampaign, null=True, on_delete=models.SET_NULL, related_name='audit_entries')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recommendation = models.ForeignKey(PaidRecommendation, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=40)
    origin = models.CharField(max_length=20, default='manual')
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-pk',)


class PaidAccountState(models.Model):
    account_id = models.CharField(max_length=40, primary_key=True)
    currency = models.CharField(max_length=3, blank=True)
    timezone_name = models.CharField(max_length=100, blank=True)
    last_sync = models.DateTimeField(null=True)
    last_operational_sync = models.DateTimeField(null=True)
    last_analysis = models.DateTimeField(null=True)
    error = models.TextField(blank=True)
