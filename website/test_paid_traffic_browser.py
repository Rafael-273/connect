import json
import os
import subprocess
from pathlib import Path
from unittest import skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone

from website.models import PaidCampaign, PaidInsight, PaidResearch


@skipUnless(os.environ.get('FILADELFIA_PLAYWRIGHT_MODULE'), 'Set FILADELFIA_PLAYWRIGHT_MODULE to run Chrome checks')
class PaidTrafficBrowserTests(StaticLiveServerTestCase):
    def test_secretariat_visual_consistency_and_responsiveness(self):
        user = get_user_model().objects.create_superuser('browser@example.org', 'test-password')
        self.client.force_login(user)
        campaign = PaidCampaign.objects.create(
            name='Encontro de início de ano · Maricá e Niterói', objective='OUTCOME_AWARENESS', planned_budget=60000,
        )
        today = timezone.localdate()
        PaidInsight.objects.create(campaign=campaign, level='campaign', entity='33', since=today, until=today,
                                   values={'spend': '120.25', 'reach': '800', 'impressions': '1200'})
        research = PaidResearch.objects.create(
            user=user, question='Como planejar a divulgação regional?', mode='quick', status='done',
            campaign=campaign, report={
                'summary': [{'text': 'Priorize uma região próxima do evento.', 'kind': 'recomendação', 'evidence': ['F1']}],
                'strategy': [{'text': 'Teste um vídeo vertical.', 'kind': 'hipótese', 'evidence': ['F1']}],
                'draft': {'name': campaign.name, 'strategy': 'Teste regional'},
            }, sources=[{'id': 'F1', 'label': 'Guia de planejamento', 'url': 'https://example.org', 'consulted': '2026-12-07'}],
        )
        pages = {
            'secretaria': reverse('media_secretariat'),
            'dashboard': reverse('paid_traffic'),
            'campanhas': reverse('paid_campaigns'),
            'campanha': reverse('paid_campaign_detail', args=[campaign.pk]),
            'assistente': reverse('paid_campaign_guided'),
            'pesquisa': reverse('paid_research'),
            'relatorio': reverse('paid_research_detail', args=[research.pk]),
            'configuracoes': reverse('paid_integration'),
        }
        result = subprocess.run(
            ['node', str(Path(settings.BASE_DIR) / 'static/tests/paid_traffic.browser.cjs')],
            env={**os.environ, 'FILADELFIA_QA_URL': self.live_server_url,
                 'FILADELFIA_PAID_PAGES': json.dumps(pages),
                 'FILADELFIA_QA_SESSION': self.client.cookies[settings.SESSION_COOKIE_NAME].value},
            capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
