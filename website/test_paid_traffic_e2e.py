import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone as utc
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from website.models import Event, PaidCampaign, PaidOperation, PaidResearch
from website.services.paid_traffic.campaigns import check_account_limit
from website.services.paid_traffic.jobs import runner_lock
from website.services.paid_traffic.meta import MetaError
from website.services.paid_traffic.research import SECTIONS, history


class SimulatedMeta:
    account = 'act_123'

    def __init__(self):
        self.rows = {edge: {} for edge in ('campaigns', 'adsets', 'ads', 'adcreatives')}
        self.lose_ad_response = True

    def locations(self, name):
        return [{'key': {'Maricá': '10', 'Niterói': '20', 'São Gonçalo': '30'}[name],
                 'type': 'city', 'name': name}]

    def get(self, path, **params):
        if path == self.account:
            return {'currency': 'BRL', 'timezone_name': 'America/Sao_Paulo', 'business': {'id': '88'}}
        if path == '900':
            return {'picture': 'https://example.org/video.jpg'}
        for rows in self.rows.values():
            if path in rows:
                return rows[path]
        raise AssertionError(path)

    def pages(self, path, **params):
        parent, edge = path.split('/')
        if edge == 'insights':
            if 'breakdowns' in params:
                return
            campaign = next(iter(self.rows['campaigns']))
            ad = next(iter(self.rows['ads']))
            window = params['time_range']
            end = date.fromisoformat(window['until'])
            days = [end - timedelta(days=i) for i in range(3)] if params.get('time_increment') == 1 else [end]
            for day in days:
                yield {'campaign_id': campaign, 'ad_id': ad, 'account_id': '123',
                       'date_start': day.isoformat() if len(days) > 1 else window['since'],
                       'date_stop': day.isoformat(), 'spend': '10.00', 'impressions': '120',
                       'reach': '85', 'clicks': '10', 'frequency': '1.41'}
            return
        for row in self.rows[edge].values():
            if parent == self.account or parent in (row.get('campaign_id'), row.get('adset_id')):
                yield row

    def post(self, path, payload=None, files=None):
        edge = path.split('/')[1]
        if edge == 'adimages':
            return {'images': {'arte.png': {'hash': 'image-hash'}}}
        if edge == 'advideos':
            return {'id': '900'}
        remote_id = str(100 + sum(map(len, self.rows.values())))
        row = {'id': remote_id, 'account_id': '123', **payload,
               'configured_status': payload.get('status'), 'effective_status': 'PAUSED'}
        if edge == 'ads':
            row['creative'] = {'id': payload['creative']['creative_id']}
        self.rows[edge][remote_id] = row
        if edge == 'ads' and self.lose_ad_response:
            self.lose_ad_response = False
            raise MetaError('Resposta perdida após criar o anúncio.', uncertain=True)
        return {'id': remote_id}

    def update(self, path, payload):
        row = self.get(path)
        if 'status' in payload:
            row['configured_status'] = row['effective_status'] = payload['status']
        row.update(payload)


@override_settings(PAID_META_ACCOUNT_ID='123', PAID_META_BUSINESS_ID='88', PAID_META_PAGE_ID='77',
                   PAID_META_INSTAGRAM_ID='66', PAID_META_WRITES_ENABLED=True,
                   PAID_ACCOUNT_LIMIT_CENTS=60000, PAID_PREVENTIVE_PAUSE_PERCENT=0,
                   PAID_RESEARCH_DAILY_LIMIT=20, PAID_RESEARCH_MONTHLY_LIMIT_USD=25, OPENAI_API_KEY='simulated')
class PaidTrafficJourneyTests(TestCase):
    def post(self, route, args=(), **data):
        response = self.client.post(reverse(route, args=args), data)
        self.assertEqual(response.status_code, 302, getattr(response, 'context', None))
        self.assertNotIn('next=', response.url, response.url)
        return response

    def test_external_campaign_pending_review_counts_toward_limit(self):
        candidate = PaidCampaign.objects.create(name='Romper da Promessa', planned_budget=60000)
        external = PaidCampaign.objects.create(
            name='Externa', external=True, meta_account_id='123',
            meta_status='PENDING_REVIEW', meta_configured_status='ACTIVE', configured_budget=100,
        )
        with self.assertRaisesMessage(ValidationError, 'excede o limite'):
            check_account_limit(candidate)
        external.meta_configured_status = 'PAUSED'
        external.save(update_fields=['meta_configured_status'])
        check_account_limit(candidate)

    @patch('website.services.paid_traffic.diagnosis.AIService')
    @patch('website.services.paid_traffic.research.AIService')
    def test_romper_da_promessa(self, research_ai, diagnosis_ai):
        user = get_user_model().objects.create_superuser('audit@example.org', 'password')
        self.client.force_login(user)
        event = Event.objects.create(title='Romper da Promessa', description='Culto especial',
                                     banner='fixture.png', event_date=date(2027, 1, 3),
                                     display_start=date(2026, 12, 1), display_end=date(2027, 1, 3))
        meta = SimulatedMeta()
        strategy = 'Divulgar com arte e vídeo nas cidades próximas.'
        source = SimpleNamespace(type='url_citation', url='https://example.org/estudo', title='Estudo')
        web = SimpleNamespace(usage=None, output_text='Referência', output=[
            SimpleNamespace(type='web_search_call', action=SimpleNamespace(sources=[source])),
            SimpleNamespace(type='message', content=[SimpleNamespace(annotations=[source])]),
        ])
        plan = {section: [{'kind': 'observação', 'text': 'Referência consultada.', 'evidence': ['F1']}]
                for section in SECTIONS}
        plan['summary'] = [{'kind': 'observação', 'text': 'Referência consultada.', 'evidence': ['F1']}]
        plan['draft'] = {'name': event.title, 'objective': 'OUTCOME_AWARENESS', 'strategy': strategy, 'ad_copy': []}
        research_ai.return_value.client.with_options.return_value.responses.create.side_effect = [
            web, SimpleNamespace(usage=None, output_text=json.dumps(plan)),
        ]
        now = datetime(2026, 12, 7, 15, tzinfo=utc.utc)
        with (patch('django.utils.timezone.now', return_value=now) as clock,
              patch('website.services.paid_traffic.campaigns.MetaClient', return_value=meta),
              patch('website.services.paid_traffic.jobs.MetaClient', return_value=meta),
              patch('website.forms.paid_traffic.MetaClient', return_value=meta)):
            self.post('paid_research', question='Como divulgar o Romper da Promessa?', mode='quick')
            call_command('sync_paid_traffic', '--no-meta', '--no-analysis')
            result = PaidResearch.objects.get()
            self.assertEqual(result.status, 'done', result.error)
            self.post('paid_research_apply', (result.pk,))
            self.post('paid_research_apply', (result.pk,))
            campaign = PaidCampaign.objects.get()
            pk = campaign.pk
            self.assertEqual(campaign.strategy, strategy)
            self.assertContains(self.client.get(reverse('paid_campaign_edit', args=[pk])), strategy)
            self.post('paid_campaign_edit', (pk,), name=event.title, objective='OUTCOME_AWARENESS',
                      event=event.pk, budget='600', starts_at='2026-12-07T12:00', ends_at='2027-01-03T19:00',
                      regions='Maricá, Niterói, São Gonçalo', strategy=strategy)
            for phase, budget in enumerate((120, 180, 100, 200), 1):
                start_day = 7 + (phase - 1) * 7
                end = f'2026-12-{start_day + 6:02d}T23:00' if phase < 4 else '2027-01-03T19:00'
                self.post('paid_group_new', (pk,), name=f'Fase {phase}', investment=str(budget),
                          starts_at=f'2026-12-{start_day:02d}T12:00', ends_at=end, age_min=18, age_max=65,
                          platforms=['facebook', 'instagram'])
                group = campaign.ad_sets.get(name=f'Fase {phase}')
                art = io.BytesIO()
                Image.new('RGB', (32, 32)).save(art, 'PNG')
                # Header fixture exercises accepted MP4 upload and simulated remote processing.
                asset = (SimpleUploadedFile('convite.mp4', b'\x00\x00\x00\x18ftypmp42' + b'\0' * 16, 'video/mp4')
                         if phase == 2 else SimpleUploadedFile('arte.png', art.getvalue(), 'image/png'))
                self.post('paid_ad_new', (pk, group.pk), name=f'Convite {phase}', body='Venha participar.', upload=asset)
            self.post('paid_campaign_action', (pk, 'approve'))
            self.post('paid_campaign_action', (pk, 'publish'))
            self.post('paid_campaign_action', (pk, 'publish'))
            call_command('sync_paid_traffic', '--no-analysis')
            operation = PaidOperation.objects.get(kind='publish')
            self.assertEqual(operation.state, 'uncertain', operation.error)
            self.assertEqual(meta.get('100')['configured_status'], 'PAUSED')
            call_command('reconcile_paid_traffic', operation.pk)
            call_command('sync_paid_traffic', '--no-analysis')
            operation.refresh_from_db()
            self.assertEqual(operation.state, 'done', operation.error)
            self.assertEqual([len(meta.rows[edge]) for edge in ('campaigns', 'adsets', 'ads')], [1, 4, 4])
            ads = meta.rows['ads']
            ads['999'] = {**next(iter(ads.values())), 'id': '999'}
            self.post('paid_campaign_action', (pk, 'activate'))
            call_command('sync_paid_traffic', '--no-analysis')
            self.assertEqual(PaidOperation.objects.filter(kind='activate').latest('pk').state, 'failed')
            self.assertEqual(meta.get('100')['configured_status'], 'PAUSED')
            del ads['999']
            self.post('paid_campaign_action', (pk, 'activate'))
            call_command('sync_paid_traffic', '--no-analysis')
            self.assertEqual(PaidOperation.objects.filter(kind='activate').latest('pk').state, 'done')
            clock.return_value = now + timedelta(days=4)
            for ad in ads.values():
                ad['effective_status'] = 'ACTIVE'
            proposal = dict(title='Manter plano', evidence='360 impressões', action='Manter a divulgação regional.',
                            reason='Amostra inicial', impact='Monitoramento', risks='Dados ainda limitados',
                            confidence='média', action_type='plan', ad_id=0)
            diagnosis_ai.return_value.client.with_options.return_value.responses.create.return_value = SimpleNamespace(
                output_text=json.dumps(proposal),
            )
            call_command('sync_paid_traffic', '--force')
            recommendation = campaign.recommendations.get()
            self.post('paid_recommendation_review', (pk, recommendation.pk),
                      decision='apply', action=proposal['action'])
            recommendation.refresh_from_db()
            self.assertEqual(recommendation.status, 'applied')
            duplicate = self.client.post(reverse('paid_recommendation_review', args=[pk, recommendation.pk]),
                                         {'decision': 'apply', 'action': proposal['action']})
            self.assertEqual(duplicate.status_code, 200)
            campaign.refresh_from_db()
            self.assertEqual(campaign.strategy.count(proposal['action']), 1)
            self.assertContains(self.client.get(reverse('paid_campaign_detail', args=[pk])), event.title)
            meta.update('100', {'status': 'PAUSED'})
            call_command('sync_paid_traffic', '--force', '--no-analysis')
            campaign.refresh_from_db()
            self.assertEqual(campaign.status, 'paused')
            clock.return_value = datetime(2027, 1, 4, 15, tzinfo=utc.utc)
            self.client.force_login(user)
            call_command('sync_paid_traffic', '--force', '--no-analysis')
            campaign.refresh_from_db()
            self.assertEqual(campaign.status, 'finished')
            self.assertTrue(campaign.insights.filter(breakdown='final').exists())
            self.post('paid_learning', (pk,), statement='Manter cobertura regional', evidence='Relatório final',
                      confidence='medium', conclusion='supported')
            self.post('paid_campaign_guided', name='Próximo evento', objective='OUTCOME_AWARENESS', budget='100',
                      starts_at='2027-01-05T12:00', ends_at='2027-01-07T19:00', regions='Maricá')
            followup = PaidResearch.objects.exclude(pk=result.pk).get()
            self.assertTrue(any(item.get('type') == 'learning' for item in history(followup)))
            for route, args in (
                ('paid_traffic', []), ('paid_campaigns', []), ('paid_campaign_detail', [pk]),
                ('paid_campaign_guided', []), ('paid_campaign_edit', [followup.campaign_id]),
            ):
                url = reverse(route, args=args)
                durations = []
                for _ in range(25):
                    with CaptureQueriesContext(connection) as queries:
                        start = perf_counter()
                        self.assertEqual(self.client.get(url).status_code, 200)
                        durations.append((perf_counter() - start) * 1000)
                print(f'{url} p50={median(durations):.1f}ms p95={sorted(durations)[23]:.1f}ms queries={len(queries)}')


class PaidTrafficRunnerConcurrencyTests(TransactionTestCase):
    def test_second_worker_cannot_run_or_recover_live_operations(self):
        if connection.vendor != 'postgresql':
            self.skipTest('Bloqueio consultivo requer PostgreSQL.')

        def concurrent_attempt():
            try:
                with runner_lock() as acquired:
                    return acquired
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with runner_lock() as acquired:
                self.assertTrue(acquired)
                self.assertFalse(pool.submit(concurrent_attempt).result(timeout=10))
            self.assertTrue(pool.submit(concurrent_attempt).result(timeout=10))
