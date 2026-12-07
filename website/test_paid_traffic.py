import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from website.forms.paid_traffic import CampaignForm, GroupForm
from website.models import (
    ContentFile, PaidAccountState, PaidAd, PaidAdSet, PaidCampaign, PaidInsight, PaidOperation,
)
from website.services.paid_traffic.campaigns import (
    approve, publish_paused, queue_budget_change, queue_campaign_operation, verify_budget,
)
from website.services.paid_traffic.jobs import process_jobs
from website.services.paid_traffic.meta import MetaClient, MetaError
from website.services.paid_traffic.metrics import summarize
from website.services.paid_traffic.previews import audience_estimate, preview_url
from website.services.paid_traffic.research import SECTIONS, enqueue


class AccessTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('secretaria@example.org', 'test-password')
        self.client.force_login(self.user)

    def grant(self, *permissions):
        self.user.user_permissions.add(*Permission.objects.filter(content_type__app_label='website', codename__in=permissions))

    def test_secretariat_entitlement_does_not_grant_schedules(self):
        self.assertEqual(self.client.get(reverse('paid_traffic')).status_code, 403)
        self.grant('view_paidcampaign')
        response = self.client.get(reverse('media_secretariat'))
        self.assertContains(response, 'Tráfego Pago')
        self.assertEqual(self.client.get(reverse('media_schedule_list')).status_code, 403)
        self.assertContains(self.client.get(reverse('paid_traffic')), 'Orçamento planejado')
        self.assertNotContains(self.client.get(reverse('paid_traffic')), 'Valor investido')

    def test_daily_planning_converts_to_total_before_saving(self):
        form = CampaignForm({
            'name': 'Divulgação', 'objective': 'OUTCOME_AWARENESS',
            'starts_at': '2031-01-01T18:00', 'ends_at': '2031-01-03T20:00',
            'budget_basis': 'daily', 'budget': '20.00',
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().planned_budget, 6000)

    def test_dashboard_and_details_render(self):
        self.grant('view_paidcampaign', 'view_paid_metrics', 'add_paidcampaign', 'change_paidcampaign',
                   'research_paid_market', 'manage_paid_integration')
        campaign = PaidCampaign.objects.create(name='Culto especial', objective='OUTCOME_AWARENESS', planned_budget=60000)
        with override_settings(PAID_META_ACCOUNT_ID='123'):
            PaidAccountState.objects.create(account_id='123', last_sync=timezone.now())
            self.assertContains(self.client.get(reverse('paid_traffic')), 'Valor investido')
        self.assertContains(self.client.get(reverse('paid_campaigns')), campaign.name)
        self.assertContains(self.client.get(reverse('paid_campaign_detail', args=[campaign.pk])), 'Investimento')
        self.assertContains(self.client.get(reverse('paid_campaign_new')), 'Valor planejado')
        self.assertContains(self.client.get(reverse('paid_research')), 'Nova pesquisa de mercado')
        self.assertContains(self.client.get(reverse('paid_integration')), 'Integração com a Meta')

    def test_cannot_edit_finances_without_permission(self):
        self.grant('view_paidcampaign', 'change_paidcampaign')
        campaign = PaidCampaign.objects.create(name='Campanha', objective='OUTCOME_AWARENESS', planned_budget=50000)
        response = self.client.post(reverse('paid_campaign_edit', args=[campaign.pk]), {
            'name': campaign.name, 'objective': campaign.objective,
            'starts_at': '2031-01-01T18:00', 'ends_at': '2031-01-03T22:00', 'budget': '600',
        })
        self.assertEqual(response.status_code, 403)
        campaign.refresh_from_db()
        self.assertEqual(campaign.planned_budget, 50000)

    def test_research_is_private_and_cancelled_persistently(self):
        self.grant('research_paid_market')
        user = get_user_model().objects.get(pk=self.user.pk)
        research = enqueue(user, 'Estratégia para Maricá', 'quick', [])
        other = get_user_model().objects.create_superuser('other@example.org', 'test-password')
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse('paid_research_detail', args=[research.pk])).status_code, 404)
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse('paid_research_detail', args=[research.pk])), 'Aguardando')
        self.client.post(reverse('paid_research_cancel', args=[research.pk]))
        research.refresh_from_db()
        self.assertEqual(research.status, 'cancelled')
        self.assertEqual(process_jobs(2), 0)


class IntegrationTests(TestCase):
    @patch('website.forms.paid_traffic.MetaClient')
    def test_group_inherits_campaign_fields_and_remaining_budget(self, client):
        from decimal import Decimal

        client.return_value.locations.return_value = [{'key': '1', 'name': 'Maricá', 'type': 'city'}]
        now = timezone.now().replace(second=0, microsecond=0)
        campaign = PaidCampaign.objects.create(name='Evento', objective='OUTCOME_AWARENESS',
            starts_at=now, ends_at=now + timedelta(days=3), planned_budget=60000, regions='Maricá')
        form = GroupForm({'name': 'Primeiro grupo', 'platforms': ['facebook'], 'age_min': 18, 'age_max': 65},
                         instance=PaidAdSet(campaign=campaign))
        self.assertTrue(form.is_valid(), form.errors)
        first = form.save()
        self.assertEqual(first.budget, 60000)
        self.assertEqual(first.starts_at, campaign.starts_at)
        self.assertEqual(first.ends_at, campaign.ends_at)
        self.assertEqual(first.locations[0]['name'], 'Maricá')
        first.budget = 25000
        first.save()
        second = GroupForm(instance=PaidAdSet(campaign=campaign))
        self.assertEqual(Decimal(str(second.initial['investment'])), Decimal('350'))
        self.assertEqual(second.initial['regions'], 'Maricá')

    def test_reach_is_never_summed(self):
        now = timezone.localdate()
        for day in [now, now - timedelta(days=1)]:
            PaidInsight.objects.create(level='campaign', entity='3', since=day, until=day,
                                       values={'reach': '80', 'spend': '10', 'impressions': '100'})
        self.assertIsNone(summarize(PaidInsight.objects.all())['reach'])
        self.assertEqual(summarize(PaidInsight.objects.all(), coverage={'reach': '95'})['reach'], '95')
        self.assertEqual(summarize(PaidInsight.objects.all())['spend'], 2000)

    @patch('website.services.paid_traffic.jobs.deliver_campaign')
    def test_research_only_command_does_not_process_meta_writes(self, deliver):
        operation = PaidOperation.objects.create(kind='publish', next_attempt=timezone.now())
        call_command('sync_paid_traffic', '--no-meta')
        operation.refresh_from_db()
        self.assertEqual(operation.state, 'queued')
        deliver.assert_not_called()

    def test_meta_preview_whitelists_its_frame_and_estimate_requires_data(self):
        client = Mock()
        client.get.return_value = {'data': [
            {'body': '<iframe src="https://example.org/ads/api/preview_iframe.php?d=bad"></iframe>'},
            {'body': '<iframe src="https://www.facebook.com/ads/api/preview_iframe.php?access_token=bad"></iframe>'},
            {'body': '<iframe src="https://www.facebook.com/ads/api/preview_iframe.php?d=ok"></iframe>'},
        ]}
        self.assertEqual(preview_url(client, '1'), 'https://www.facebook.com/ads/api/preview_iframe.php?d=ok')
        client.get.return_value = {'data': [{'estimate_ready': False, 'estimate_mau_lower_bound': 1000,
                                             'estimate_mau_upper_bound': 3000}]}
        self.assertIsNone(audience_estimate(client, '2'))
        client.get.return_value['data'][0]['estimate_ready'] = True
        self.assertEqual(audience_estimate(client, '2'), (1000, 3000))

    @override_settings(PAID_META_ACCOUNT_ID='123', PAID_META_TOKEN='sample')
    def test_pagination_keeps_meta_host_and_cursor(self):
        transport = Mock()
        transport.request.side_effect = [
            SimpleNamespace(status_code=200, headers={}, json=lambda: {
                'data': [{'id': '1'}], 'paging': {'next': 'https://invalid.test/', 'cursors': {'after': 'c'}},
            }),
            SimpleNamespace(status_code=200, headers={}, json=lambda: {'data': [{'id': '2'}]}),
        ]
        client = MetaClient(transport)
        self.assertEqual(list(client.pages('act_123/campaigns')), [{'id': '1'}, {'id': '2'}])
        self.assertEqual(transport.request.call_args.args[1], 'https://graph.facebook.com/v27.0/act_123/campaigns')
        self.assertEqual(transport.request.call_args.kwargs['params'], {'after': 'c'})

    @override_settings(PAID_META_ACCOUNT_ID='123', PAID_META_TOKEN='sample')
    @patch('website.services.paid_traffic.jobs.MetaClient')
    def test_command_imports_idempotently(self, mock_client):
        client = mock_client.return_value
        client.account = 'act_123'
        client.get.return_value = {'currency': 'BRL', 'timezone_name': 'America/Sao_Paulo'}
        client.pages.side_effect = lambda path, **kwargs: iter(
            [{'id': '9', 'name': 'Campanha Meta', 'objective': 'OUTCOME_TRAFFIC', 'effective_status': 'ACTIVE'}]
            if path.endswith('/campaigns') else [],
        )
        for _ in range(2):
            call_command('sync_paid_traffic', '--force', '--no-analysis')
        self.assertEqual(PaidCampaign.objects.filter(meta_id='9').count(), 1)
        self.assertTrue(PaidCampaign.objects.get(meta_id='9').external)

    @override_settings(PAID_META_ACCOUNT_ID='123', PAID_META_WRITES_ENABLED=True, PAID_ACCOUNT_LIMIT_CENTS=60000)
    def test_uncertain_publication_is_not_replayed(self):
        user = get_user_model().objects.create_superuser('owner@example.org', 'test-password')
        now = timezone.now()
        campaign = PaidCampaign.objects.create(name='Campanha', objective='OUTCOME_AWARENESS',
                                               starts_at=now, ends_at=now + timedelta(days=3), planned_budget=55000)
        group = PaidAdSet.objects.create(campaign=campaign, name='Maricá', budget=55000,
                                        starts_at=now, ends_at=campaign.ends_at, platforms=['facebook'],
                                        locations=[{'key': '9', 'name': 'Maricá', 'type': 'city'}])
        asset = ContentFile.objects.create(file='test.jpg', original_name='test.jpg', ready=True, size=2, mime_type='image/jpeg')
        PaidAd.objects.create(ad_set=group, name='Convite', body='Venha', asset=asset)
        approve(campaign.pk, user)
        operation = queue_campaign_operation(campaign.pk, user, 'publish')
        with patch('website.services.paid_traffic.jobs.deliver_campaign',
                   side_effect=MetaError('Timeout', retryable=True, uncertain=True)) as delivery:
            self.assertEqual(process_jobs(3), 1)
            self.assertEqual(process_jobs(3), 0)
            delivery.assert_called_once()
        operation.refresh_from_db()
        self.assertEqual(operation.state, 'uncertain')
        with self.assertRaises(ValidationError):
            queue_campaign_operation(campaign.pk, user, 'publish')

    @override_settings(PAID_META_PAGE_ID='888', PAID_META_BUSINESS_ID='99', PAID_META_ACCOUNT_ID='123')
    def test_publication_sends_only_a_paused_campaign_and_reuses_remote_ids(self):
        now = timezone.now()
        campaign = PaidCampaign.objects.create(name='Campanha', objective='OUTCOME_AWARENESS',
                                               starts_at=now, ends_at=now + timedelta(days=3), planned_budget=55000)
        group = PaidAdSet.objects.create(campaign=campaign, name='Maricá', budget=55000,
                                        starts_at=now, ends_at=campaign.ends_at, platforms=['facebook'],
                                        placements=['feed'], locations=[{'key': '9', 'name': 'Maricá', 'type': 'city'}])
        asset = ContentFile.objects.create(file='test.jpg', original_name='test.jpg', ready=True, size=2, mime_type='image/jpeg')
        ad = PaidAd.objects.create(ad_set=group, name='Convite', body='Venha', asset=asset)
        operation = PaidOperation.objects.create(campaign=campaign, kind='publish', next_attempt=now)
        client = Mock(account='act_123')
        client.get.return_value = {'currency': 'BRL', 'business': {'id': '99'},
                                   'account_id': '123', 'configured_status': 'PAUSED'}
        client.post.side_effect = [
            {'id': '110'}, {'id': '120'}, {'images': {'test.jpg': {'hash': 'testhash'}}}, {'id': '130'}, {'id': '140'},
        ]
        with patch.object(type(asset.storage), 'open', return_value=io.BytesIO(b'xx')):
            publish_paused(client, campaign, operation)
            publish_paused(client, campaign, operation)
        self.assertEqual(client.post.call_count, 5)
        campaign_payload = client.post.call_args_list[0].args[1]
        self.assertEqual(campaign_payload['status'], 'PAUSED')
        self.assertFalse(campaign_payload['is_adset_budget_sharing_enabled'])
        adset_payload = client.post.call_args_list[1].args[1]
        self.assertEqual(adset_payload['targeting']['facebook_positions'], ['feed'])
        ad.refresh_from_db()
        self.assertEqual(ad.meta_id, '140')
        client.get.return_value = {'account_id': '123', 'daily_budget': '0', 'lifetime_budget': '0'}
        client.pages.return_value = iter([{'id': '120', 'daily_budget': '0', 'lifetime_budget': '55000'}])
        verify_budget(client, campaign)

    @override_settings(PAID_META_ACCOUNT_ID='123', PAID_META_WRITES_ENABLED=True, PAID_ACCOUNT_LIMIT_CENTS=60000)
    def test_unapproved_budget_increase_cannot_queue(self):
        user = get_user_model().objects.create_superuser('owner@example.org', 'test-password')
        now = timezone.now()
        campaign = PaidCampaign.objects.create(name='Campanha', objective='OUTCOME_AWARENESS', meta_id='111',
                                               approved_budget=50000, planned_budget=50000, approved_revision=1)
        group = PaidAdSet.objects.create(campaign=campaign, name='Maricá', budget=50000, meta_id='222',
                                        starts_at=now, ends_at=now + timedelta(days=2))
        with self.assertRaises(ValidationError):
            queue_budget_change(campaign.pk, group.pk, user, 55000)
        self.assertFalse(PaidOperation.objects.exists())
        queue_budget_change(campaign.pk, group.pk, user, 55000, approve_increase=True)
        campaign.refresh_from_db()
        self.assertEqual(campaign.approved_budget, 55000)
        self.assertEqual(campaign.planned_budget, 50000)


class ResearchTests(TestCase):
    @patch('website.services.paid_traffic.research.AIService')
    def test_process_persists_web_citation_and_discards_unfounded_observation(self, ai):
        user = get_user_model().objects.create_superuser('research@example.org', 'test-password')
        result = enqueue(user, 'Quais formatos testar?', 'quick', [])
        source = SimpleNamespace(url='https://example.org/study', title='Estudo')
        source.type = 'url_citation'
        web = SimpleNamespace(output_text='Fonte consultada.', usage=None, output=[
            SimpleNamespace(type='web_search_call', action=SimpleNamespace(sources=[source])),
            SimpleNamespace(type='message', content=[SimpleNamespace(annotations=[source])]),
        ])
        entry = {'kind': 'observação', 'text': 'Uma observação.', 'evidence': ['F1']}
        report = {name: [entry] for name in SECTIONS}
        report['trends'] = [{'kind': 'observação', 'text': 'Resultado inventado', 'evidence': ['F99']}]
        report['draft'] = {'name': 'Estratégia', 'objective': 'OUTCOME_AWARENESS', 'strategy': 'Teste local', 'ad_copy': []}
        ai.return_value.client.with_options.return_value.responses.create.side_effect = [
            web, SimpleNamespace(output_text=json.dumps(report), usage=None),
        ]
        self.assertEqual(process_jobs(5), 1)
        result.refresh_from_db()
        self.assertEqual(result.status, 'done', result.error)
        self.assertEqual(result.sources[0]['url'], source.url)
        self.assertEqual(result.report['trends'], [])
