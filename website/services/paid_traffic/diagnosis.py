import hashlib
import json
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from website.ai import AIService
from website.models import PaidAccountState, PaidAd, PaidCampaign, PaidRecommendation

from .metrics import summarize
from .research import TEXT, obj

SCHEMA = obj({
    'title': TEXT, 'evidence': TEXT, 'action': TEXT, 'reason': TEXT, 'impact': TEXT, 'risks': TEXT,
    'confidence': {'type': 'string', 'enum': ['baixa', 'média', 'alta']},
    'action_type': {'type': 'string', 'enum': ['plan', 'pause_ad']},
    'ad_id': {'type': 'integer'},
})


def analyze_due():
    if not settings.OPENAI_API_KEY or not settings.PAID_META_ACCOUNT_ID:
        return 0
    state = PaidAccountState.objects.filter(account_id=settings.PAID_META_ACCOUNT_ID).first()
    if not state or not state.last_sync:
        return 0
    recent = timezone.localdate() - timedelta(days=7)
    now = timezone.now()
    minimum_date = now - timedelta(minutes=settings.PAID_ANALYSIS_INTERVAL_MINUTES)
    if state.last_analysis and state.last_analysis >= minimum_date:
        return 0
    state.last_analysis = now
    state.save(update_fields=['last_analysis'])
    count = 0
    for campaign in PaidCampaign.objects.filter(meta_status__in=['ACTIVE', 'PAUSED']).order_by('pk'):
        if campaign.recommendations.filter(created_at__gte=minimum_date).exists():
            continue
        rows = campaign.insights.filter(level='campaign', breakdown='', since__gte=recent)
        values = summarize(rows, campaign)
        if rows.count() < 3 or values['impressions'] < 100:
            continue
        ads = []
        if not campaign.external:
            for ad in PaidAd.objects.filter(ad_set__campaign=campaign, meta_status='ACTIVE').exclude(meta_id=None)[:20]:
                ad_rows = campaign.insights.filter(level='ad', entity=ad.meta_id, breakdown='', since__gte=recent)
                aggregate = summarize(ad_rows, campaign)
                if ad_rows.count() >= 3 and aggregate['impressions'] >= 100:
                    ads.append({'id': ad.pk, 'name': ad.name, 'values': aggregate})
        evidence = {'objective': campaign.objective, 'values': values, 'ads': ads,
                    'raw': list(rows.order_by('since').values_list('values', flat=True))}
        key = hashlib.sha256(json.dumps([campaign.pk, campaign.revision, evidence], sort_keys=True).encode()).hexdigest()
        if PaidRecommendation.objects.filter(fingerprint=key).exists():
            continue
        response = AIService().client.with_options(timeout=50, max_retries=0).responses.create(
            model=settings.PAID_STRATEGY_MODEL, store=False,
            instructions=('Analise métricas de uma campanha da igreja em português. Considere objetivo, '
                          'período e volume, sem limites universais. Use as evidências fornecidas. '
                          'Forneça uma recomendação para revisão humana. Nunca proponha aumento automático. '
                          'Use pause_ad somente se houver comparação convincente entre os anúncios fornecidos. '
                          'Use plan e ad_id 0 para qualquer outro caso.'),
            input=json.dumps(evidence), max_output_tokens=900,
            text={'format': {'type': 'json_schema', 'name': 'paid_diagnosis', 'strict': True, 'schema': SCHEMA}},
        )
        proposal = json.loads(response.output_text)
        if (set(proposal) == set(SCHEMA['required'])
                and all(isinstance(value, str) for key, value in proposal.items() if key != 'ad_id')
                and type(proposal['ad_id']) is int and proposal['action_type'] in {'plan', 'pause_ad'}):
            if proposal['action_type'] == 'pause_ad' and proposal['ad_id'] not in {ad['id'] for ad in ads}:
                continue
            with transaction.atomic():
                PaidRecommendation.objects.get_or_create(fingerprint=key, defaults={
                    'campaign': campaign, 'revision': campaign.revision, 'proposal': proposal,
                })
            count += 1
        if count >= 5:
            break
    return count
