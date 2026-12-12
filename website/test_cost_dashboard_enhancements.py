from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from website.models import User
from website.models.external_media import SharedSourceProxy, ExternalMediaProject, TimelineRevision
from website.models.processing_costs import (ProcessingRun, ProcessingAttempt, ProcessingExchangeRate,
    ProxyUsageEvent, ProcessingMetric, ProcessingAlertRule, ProcessingAlert)
from website.processing_costs.instrumentation import measure, metric_context
from website.processing_costs.analytics import conversion_total, comparable_samples
from website.processing_costs.proxy_events import record_proxy_event
from website.processing_costs.alerts import evaluate_alerts
from website.test_editor_persistence import EditorFixture


class CostDashboardTests(EditorFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(email='processing-admin@example.com', password='x', user_type='admin')
        self.client.force_login(self.admin)
        self.now = timezone.now()
        self.run = ProcessingRun.objects.create(provider='render', operation='project-run', stage='preprocessing',
            project=self.project, requested_at=self.now, compute_plan='4c-8g', code_version='v1', status='completed')
        self.attempt = ProcessingAttempt.objects.create(run=self.run, number=0, status='completed',
            enqueued_at=self.now-timedelta(seconds=10), started_at=self.now,
            finished_at=self.now+timedelta(seconds=10), estimated_usd=Decimal('2.25'))

    def test_aggregation_filter_and_unavailable(self):
        ProcessingRun.objects.create(provider='render', operation='other', stage='timeline', project=self.project,
                                     requested_at=self.now, status='pending')
        response = self.client.get(reverse('admin_external_media_costs'), {'operation': 'project-run', 'plan': '4c-8g'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['run_count'], 1)
        self.assertEqual(response.context['totals']['all'], Decimal('2.25'))
        self.assertContains(response, 'Indisponível')
        self.assertContains(response, 'Valores confirmados exigem faturamento atribuível à execução')

    def test_projects_are_grouped_without_multiplying_attempt_costs(self):
        other = ProcessingRun.objects.create(provider='render', operation='project-render', stage='final_render',
                                             project=self.project, requested_at=self.now)
        ProcessingAttempt.objects.create(run=other, number=0, estimated_usd=Decimal('0.1'))
        ProcessingAttempt.objects.create(run=other, number=1, estimated_usd=Decimal('0.2'))
        response = self.client.get(reverse('admin_external_media_costs'))
        rows = list(response.context['project_page'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['run_count'], 2)
        self.assertEqual(rows[0]['attempt_count'], 3)
        self.assertEqual(rows[0]['estimated'], Decimal('2.55'))
        self.assertContains(response, reverse('admin_external_media_costs_project', args=[self.project.pk]))
        detail = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
        self.assertContains(detail, 'Execuções por etapa')
        self.assertContains(detail, 'project-render')

    def test_current_ptax_is_shown_for_project_and_dashboard(self):
        from website.models.processing_costs import ProcessingCurrencyQuote
        ProcessingCurrencyQuote.objects.create(currency='USD', brl_per_usd=Decimal('5.0000'),
                                                quoted_at=self.now, checked_at=self.now)
        response = self.client.get(reverse('admin_external_media_costs'))
        self.assertContains(response, 'R$ 11.25')
        self.assertContains(response, 'PTAX de venda')
        detail = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
        self.assertContains(detail, 'R$ 11.25')
        self.assertContains(detail, 'US$ 2.2500000000')

    def test_stage_summary_is_collapsed_and_indicates_partial_cost(self):
        from website.models.processing_costs import ProcessingCurrencyQuote
        ProcessingCurrencyQuote.objects.create(currency='USD', brl_per_usd=Decimal('5'),
                                                quoted_at=self.now, checked_at=self.now)
        ProcessingRun.objects.create(provider='render', operation='project-run', stage='preprocessing',
                                     project=self.project, status='pending')
        response = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
        self.assertContains(response, 'R$ 11.25')
        self.assertContains(response, 'Estimativa parcial')
        self.assertContains(response, '<details class="project-panel">')
        self.assertNotContains(response, '<details class="project-panel" open>')

    def test_average_ignores_unlinked_runs_in_both_numerator_and_denominator(self):
        unrelated = ProcessingRun.objects.create(provider='render', operation='unidentified', stage='unidentified', requested_at=self.now)
        ProcessingAttempt.objects.create(run=unrelated, number=0, estimated_usd=Decimal('100'))
        response = self.client.get(reverse('admin_external_media_costs'))
        self.assertEqual(response.context['mean_project'], Decimal('2.25'))
        self.assertEqual(response.context['totals']['all'], Decimal('102.25'))

    def test_decimal_exchange_history_and_nonretroactive_registration(self):
        ProcessingExchangeRate.objects.create(effective_from=self.now-timedelta(days=1), brl_per_usd=Decimal('5'), source='manual', recorded_by=self.admin)
        before = conversion_total(ProcessingAttempt.objects.all())
        self.assertEqual(before, (Decimal('11.25'), 1))
        response = self.client.post(reverse('admin_external_media_costs_rate'), {'rate': '6.25', 'source': 'manual'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(conversion_total(ProcessingAttempt.objects.all()), before)
        self.assertEqual(ProcessingExchangeRate.objects.count(), 2)

    def test_recorded_exchange_snapshot_precedes_admin_rates(self):
        self.attempt.exchange_rate_brl = Decimal('4.50')
        self.attempt.save(update_fields=['exchange_rate_brl'])
        ProcessingExchangeRate.objects.create(effective_from=self.now-timedelta(days=1), brl_per_usd=Decimal('9'), source='manual', recorded_by=self.admin)
        self.assertEqual(conversion_total(ProcessingAttempt.objects.all()), (Decimal('10.125'), 1))

    def test_reuse_is_idempotent_and_does_not_create_cost(self):
        proxy = SharedSourceProxy.objects.create(key='b'*64)
        other = ExternalMediaProject.objects.create(name='Outro', template_version=self.project.template_version, created_by=self.member)
        record_proxy_event(proxy, self.project.pk, 'generated', 'project-preview', 'x', generation='token')
        for _ in range(3):
            record_proxy_event(proxy, other.pk, 'reused', 'project-run', 'x')
        self.assertEqual(ProxyUsageEvent.objects.count(), 2)
        event = ProxyUsageEvent.objects.get(kind='reused')
        self.assertEqual(event.original_operation, 'project-preview')
        self.assertFalse(ProcessingAttempt.objects.filter(run__project=other).exists())

    def test_project_revision_coverage_counts_shared_sources_once(self):
        from website.processing_costs.registry import register_render_run

        original = self.project.timeline_revisions.first()
        later = TimelineRevision.objects.create(project=self.project, revision=original.revision + 1)
        run = register_render_run('trn-review', 'timeline-review-proxy', self.project.pk, original.pk, self.now)
        self.assertEqual(register_render_run('trn-review', 'timeline-review-proxy', self.project.pk, later.pk,
                                            self.now).pk, run.pk)
        ProcessingAttempt.objects.create(run=run, number=0, estimated_usd=Decimal('0.0002'),
                                         confirmed_usd=Decimal('0.0001'))
        pending = register_render_run('trn-pending', 'timeline-review-proxy', self.project.pk, later.pk, self.now)
        legacy = register_render_run('trn-legacy', 'legacy-prepare', self.project.render_job_id, None, self.now)
        self.assertEqual(legacy.project_id, self.project.pk)
        response = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
        self.assertEqual(response.context['estimated'], Decimal('2.2502'))
        self.assertEqual(response.context['confirmed'], Decimal('0.0001'))
        self.assertEqual(response.context['cost_coverage'], dict(estimated=2, without_estimate=2,
                                                                confirmed=1, without_confirmation=3))
        groups = {item['revision__revision']: item for item in response.context['revisions']}
        self.assertEqual(groups[original.revision]['estimated'], Decimal('0.0002'))
        self.assertIsNone(groups[later.revision]['estimated'])
        self.assertEqual(pending.revision_id, later.pk)
        self.assertContains(response, 'Custos por versão da timeline')

    @override_settings(RENDER_WORKFLOW_READ_API_KEY='read-key-test')
    def test_admin_recheck_schedules_database_work_without_http(self):
        self.run.external_id = 'trn-for-recheck'
        self.run.sync_error = 'Render HTTP 404'
        self.run.save(update_fields=['external_id', 'sync_error'])
        with patch('website.processing_costs.sync.requests.Session') as session:
            response = self.client.post(reverse('admin_external_media_costs_sync'), follow=True)
            self.assertContains(response, '1 registro será reconsultado')
            detail = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
            self.assertContains(detail, 'Registro remoto indisponível')
            session.assert_not_called()
        self.run.refresh_from_db()
        self.assertIsNotNone(self.run.next_sync_at)

    def test_metric_monotonic_and_failure_does_not_interrupt(self):
        with patch('website.processing_costs.instrumentation.time.monotonic_ns', side_effect=[1_000_000_000, 1_123_000_000]):
            with metric_context(project_id=self.project.pk, operation='project-run'):
                with measure('proxy_generation'):
                    pass
        metric = ProcessingMetric.objects.get(phase='proxy_generation')
        self.assertEqual(metric.duration_ms, 123)
        self.assertEqual(metric.project_id, self.project.pk)
        with patch('website.models.processing_costs.ProcessingMetric.objects.create', side_effect=RuntimeError('offline')):
            with measure('ffmpeg_subprocess'):
                value = 7
        self.assertEqual(value, 7)

    def test_comparison_rejects_heterogeneous_and_incomplete_context(self):
        context = {'source_duration_ms': 1000, 'width': 1920, 'height': 1080, 'file_count': 1,
                   'cut_count': 0, 'timeline_complexity': 'simple', 'cache': False}
        self.run.comparison_context = context
        self.run.save(update_fields=['comparison_context'])
        other = ProcessingRun.objects.create(provider='render', operation='project-run', stage='preprocessing',
                 compute_plan='4c-8g', code_version='v2', comparison_context={**context, 'width': 1280})
        ProcessingAttempt.objects.create(run=other, number=0, status='completed', started_at=self.now,
                                         finished_at=self.now+timedelta(seconds=20))
        rows = comparable_samples(ProcessingAttempt.objects.all())
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]['dimensions'], rows[1]['dimensions'])
        self.assertEqual(rows[0]['count'], 1)
        self.assertIsNone(rows[0]['p90'])

    def test_alert_deduplication_and_no_blocking(self):
        ProcessingAlertRule.objects.create(kind='execution_volume', threshold=1, cooldown_minutes=60, enabled=True)
        self.assertEqual(evaluate_alerts(), 1)
        self.assertEqual(evaluate_alerts(), 0)
        self.assertEqual(ProcessingAlert.objects.count(), 1)
        self.assertEqual(self.run.status, 'completed')

    def test_parallel_attempts_distinguish_elapsed_from_accumulated(self):
        self.project.started_at = self.now
        self.project.finished_at = self.now+timedelta(seconds=10)
        self.project.save(update_fields=['started_at', 'finished_at'])
        other = ProcessingRun.objects.create(provider='render', operation='project-render', stage='final_render', project=self.project)
        ProcessingAttempt.objects.create(run=other, number=0, started_at=self.now, finished_at=self.now+timedelta(seconds=10))
        response = self.client.get(reverse('admin_external_media_costs_project', args=[self.project.pk]))
        self.assertEqual(response.context['elapsed'], 10)
        self.assertEqual(response.context['processing_seconds'], 20)
        self.assertContains(response, 'Edição ativa: Indisponível')

    def test_rate_and_alert_are_admin_only(self):
        user = User.objects.create_user(email='processing-limited@example.com', password='x', user_type='events')
        self.client.force_login(user)
        self.assertEqual(self.client.post(reverse('admin_external_media_costs_rate'), {'rate': '5', 'source': 'manual'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('admin_external_media_costs_alert_rule'), {'kind': 'daily_cost', 'threshold': '2'}).status_code, 403)
        self.assertFalse(ProcessingExchangeRate.objects.exists())

    def test_worker_intent_correlates_metrics_to_run(self):
        from functools import partial
        from website.processing_costs.instrumentation import record_workflow_revision, workflow_instrumented
        self.run.primary_id = '123'
        self.run.save(update_fields=['primary_id'])
        revision = self.project.timeline_revisions.first()

        @partial(workflow_instrumented, compute_plan='4c-8g')
        def work(operation, primary_id, secondary_id, intent_id):
            record_workflow_revision(revision)
            with measure('ffmpeg_subprocess', scope='subprocess_wall'):
                pass
        self.run.compute_plan = ''
        self.run.save(update_fields=['compute_plan'])
        work('project-run', 123, None, str(self.run.intent_id))
        self.run.refresh_from_db()
        metric = ProcessingMetric.objects.get(phase='ffmpeg_subprocess')
        self.assertEqual(metric.run_id, self.run.pk)
        self.assertEqual(metric.project_id, self.project.pk)
        self.assertIsNone(metric.attempt_id)
        self.assertEqual(self.run.compute_plan, '4c-8g')
        self.assertEqual(self.run.revision_id, revision.pk)

    def test_shared_proxy_hit_emits_idempotent_events(self):
        import hashlib
        import json
        from django.core.files.base import ContentFile
        from website.external_media.preview import ProjectProxyService
        from website.external_media.source_proxies import SharedSourceProxyService
        item = self.project.block_media.first()
        profile = ProjectProxyService._profile(self.project)
        identity = {'name': 'source', 'sha256': 'c'*64}
        recipe = SharedSourceProxyService.recipe(profile)
        key = hashlib.sha256(json.dumps([identity, recipe], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        proxy = SharedSourceProxy.objects.create(key=key, source_identity=identity, recipe=recipe, status='READY')
        proxy.file.save('cached.mp4', ContentFile(b'proxy'), save=True)
        with patch.object(SharedSourceProxyService, 'identity', return_value=identity):
            for _ in range(2):
                self.assertEqual(SharedSourceProxyService.resolve(item.file, profile, item.pk,
                    project_id=self.project.pk, operation='project-preview').pk, proxy.pk)
        self.assertEqual(list(ProxyUsageEvent.objects.order_by('kind').values_list('kind', flat=True)), ['hit', 'reused'])
        self.assertEqual(ProcessingAttempt.objects.count(), 1)


from django.test import TransactionTestCase

class AlertConcurrencyTests(TransactionTestCase):
    def test_parallel_evaluation_creates_one_alert(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connection, close_old_connections
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL row locks required')
        ProcessingRun.objects.create(provider='render', operation='project-run', stage='preprocessing', requested_at=timezone.now())
        ProcessingAlertRule.objects.create(kind='execution_volume', threshold=1, enabled=True, cooldown_minutes=60)
        barrier = Barrier(2)
        def worker(_):
            close_old_connections()
            barrier.wait(timeout=10)
            result = evaluate_alerts()
            close_old_connections()
            return result
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, range(2)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(ProcessingAlert.objects.count(), 1)
